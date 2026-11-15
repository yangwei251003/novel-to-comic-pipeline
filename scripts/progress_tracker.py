#!/usr/bin/env python3
"""Own page attempts and publish only examined candidates."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image


def now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inside(root, location):
    path = (root / location).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Path escapes project: {location}")
    return path


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write(path, writer):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(scratch, path)
        finally:
            handle.close()
            scratch.unlink(missing_ok=True)


def write_json(path, payload):
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    atomic_write(path, lambda handle: handle.write(raw))


@contextmanager
def locked(root):
    lock_path = inside(root, ".state.lock")
    with lock_path.open("a+b") as lock:
        if lock_path.stat().st_size == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            release = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            release = lambda: fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        try:
            yield
        finally:
            lock.seek(0)
            release()


def page_id(value):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value):
        raise ValueError("Invalid page ID")
    return value


def final_path(root, page):
    prefix = re.fullmatch(r"p(\d+)", page)
    name = prefix.group(1) if prefix else page
    return inside(root, f"04_output/{page}/page_{name}_final.png")


def next_action(entry):
    attempts = entry["attempts"]
    if attempts and attempts[-1]["status"] == "claimed":
        return "resume"
    judged = [attempt for attempt in attempts if attempt["status"] == "judged"]
    if not judged:
        return "initial"
    last = judged[-1]
    decision = last["decision"]
    if decision == "PASS":
        return "accepted"
    waived_overlay = any(attempt.get("overlay_unavailable") for attempt in attempts[attempts.index(last) + 1:])
    if decision == "TEXT_FIX_ONLY" and last["kind"] != "overlay" and not waived_overlay:
        return "overlay"
    if any(attempt["kind"] == "simplified" for attempt in judged):
        return "blocked"
    if sum(attempt["kind"] == "redraw" for attempt in judged) < 2:
        return "redraw"
    return "simplified"


def manifest(root, path, page):
    source = inside(root, path)
    data = read_json(source)
    if data.get("page_id") != page:
        raise ValueError("Compiled manifest page ID does not match")
    for field in ("input_sha256", "page_script_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", data.get(field, "")):
            raise ValueError(f"Invalid compiled fingerprint: {field}")
    if data.get("aspect_ratio") not in {"3:4", "9:16"}:
        raise ValueError("Unsupported manifest aspect ratio")
    return data


def active_attempt(entry, attempt_id):
    if not entry or not entry["attempts"]:
        raise ValueError("Page has no claimed attempt")
    attempt = entry["attempts"][-1]
    if attempt["id"] != attempt_id or attempt["status"] != "claimed":
        raise ValueError("Attempt is not the current active claim")
    return attempt


def attempt_manifest(root, attempt):
    path = inside(root, attempt["candidate"]).parent / "compiled.json"
    if attempt.get("manifest_sha256") and sha256(path) != attempt["manifest_sha256"]:
        raise ValueError("The saved attempt manifest changed")
    data = read_json(path)
    if data.get("input_sha256") != attempt["compiled_sha256"]:
        raise ValueError("Attempt manifest differs from its recorded input")
    return data


def page_script_bytes(root, manifest_data, source_attempt=None):
    if source_attempt and source_attempt.get("page_script"):
        path = inside(root, source_attempt["page_script"])
    else:
        location = manifest_data.get("page_script_path", f"03_scripts/{manifest_data['page_id']}.json")
        path = inside(root, location)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != manifest_data["page_script_sha256"]:
        raise ValueError("Page script changed since compile. Recompile or archive the interrupted attempt.")
    return data


def verify_pass_readback(report, storyboard):
    panels = storyboard["panels"]
    expected_indices = {panel["panel_index"] for panel in panels}
    observed = report["panel_comparison"]
    if {item["panel_index"] for item in observed if item["observed"] is not None} != expected_indices:
        raise ValueError("PASS requires an observation for every scripted panel")
    expected_bubbles = {
        (panel["panel_index"], bubble["id"], bubble["text"], bubble["speaker"])
        for panel in panels for bubble in panel["bubbles"]
    }
    readback = report["bubble_readback"]
    if {(item["panel_index"], item["id"], item["expected_text"], item["expected_speaker"])
            for item in readback if item["match"]} != expected_bubbles:
        raise ValueError("PASS requires full literal dialogue and speaker readback")


def retire_stale_final(root, page, entry):
    if next_action(entry) == "accepted" or not entry.get("history"):
        return
    destination = final_path(root, page)
    if not destination.exists():
        return
    approved = {
        attempt["candidate_sha256"]
        for version in entry["history"]
        for attempt in version["attempts"]
        if attempt.get("decision") == "PASS"
    }
    if sha256(destination) not in approved:
        raise ValueError(f"Edited final cannot be retired automatically: {destination.name}")
    # The same bytes survive in the accepted historical attempt.
    destination.unlink()


def ensure_final(root, page, entry):
    attempt = entry["attempts"][-1]
    candidate = inside(root, attempt["candidate"])
    if sha256(candidate) != attempt["candidate_sha256"]:
        raise ValueError(f"Approved candidate changed: {attempt['candidate']}")
    destination = final_path(root, page)
    if destination.exists():
        if sha256(destination) != attempt["candidate_sha256"]:
            raise ValueError(f"Final file has changed outside this workflow: {destination.name}")
    else:
        def copy(handle):
            digest = hashlib.sha256()
            with candidate.open("rb") as source:
                for chunk in iter(lambda: source.read(65536), b""):
                    digest.update(chunk)
                    handle.write(chunk)
            if digest.hexdigest() != attempt["candidate_sha256"]:
                raise ValueError("Candidate changed during final copy")

        atomic_write(destination, copy)
    return destination.relative_to(root).as_posix()


def claim(root, state, page, baseline, variant):
    pages = state["pages"]
    previous = pages.get(page)
    input_hash = baseline["input_sha256"]
    if previous and previous["input_sha256"] != input_hash:
        old_action = next_action(previous)
        if old_action == "resume":
            return {"action": "resolve_inflight_before_input_change", "attempt": previous["attempts"][-1]}
        if old_action == "accepted" and final_path(root, page).exists():
            if sha256(final_path(root, page)) != previous["attempts"][-1]["candidate_sha256"]:
                raise ValueError("Edited final cannot be retired automatically")
        history = [*previous.get("history", []), {"input_sha256": previous["input_sha256"], "attempts": previous["attempts"]}]
        previous = {"input_sha256": input_hash, "attempts": [], "history": history}
    entry = pages.setdefault(page, {"input_sha256": input_hash, "attempts": []})
    if previous is not None:
        entry = pages[page] = previous
    action = next_action(entry)
    if action == "accepted":
        return {"action": action, "final": ensure_final(root, page, entry)}
    if action == "resume":
        attempt_manifest(root, entry["attempts"][-1])
        return {"action": action, "attempt": entry["attempts"][-1]}
    if action == "blocked":
        return {"action": action, "attempt": entry["attempts"][-1]}
    if action == "simplified":
        if variant is None:
            return {"action": "prepare_simplified", "grid_layout": "GRID_3A_SPLASH"}
        if variant["grid_layout"] != "GRID_3A_SPLASH" or variant["aspect_ratio"] != baseline["aspect_ratio"]:
            raise ValueError("Fallback must use GRID_3A_SPLASH and keep the original aspect ratio")
        if variant["input_sha256"] == baseline["input_sha256"]:
            raise ValueError("The three-panel fallback needs a revised composition")
    elif variant is not None:
        raise ValueError("Variant only belongs to the simplified attempt")
    prior_runs = [run for version in entry.get("history", []) for run in version["attempts"]]
    sequence = len(prior_runs) + len(entry["attempts"]) + 1
    attempt_id = f"attempt_{sequence:04d}"
    folder = inside(root, f"04_output/{page}/{attempt_id}")
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "candidate.png").exists():
        raise ValueError(f"An untracked candidate already exists: {folder.name}")
    candidate = folder / "candidate.png"
    effective = variant or baseline
    source_attempt = None
    if action == "overlay":
        last_judged = [item for item in entry["attempts"] if item["status"] == "judged"][-1]
        effective = attempt_manifest(root, last_judged)
        source_attempt = last_judged
    script_bytes = page_script_bytes(root, effective, source_attempt)
    script_path = folder / "page_script.json"
    atomic_write(script_path, lambda handle: handle.write(script_bytes))
    attempt_manifest_path = folder / "compiled.json"
    write_json(attempt_manifest_path, effective)
    attempt = {
        "id": attempt_id, "kind": action, "status": "claimed", "started_at": now(),
        "candidate": candidate.relative_to(root).as_posix(), "compiled_sha256": effective["input_sha256"],
        "manifest_sha256": sha256(attempt_manifest_path), "page_script_sha256": effective["page_script_sha256"],
        "page_script": script_path.relative_to(root).as_posix(),
        "aspect_ratio": effective["aspect_ratio"],
    }
    if action == "overlay":
        attempt["source_candidate"] = last_judged["candidate"]
        attempt["source_report"] = last_judged["report"]
    entry["attempts"].append(attempt)
    return {"action": action, "attempt": attempt}


def verify_candidate(candidate, attempt, passing):
    with Image.open(candidate) as image:
        if image.format != "PNG":
            raise ValueError("Candidate must be PNG")
        width, height = image.size
        image.verify()
    if passing:
        w_ratio, h_ratio = (int(part) for part in attempt["aspect_ratio"].split(":"))
        # Permit encoder rounding by one pixel, not a change of page format.
        if abs(width - height * w_ratio / h_ratio) > 1:
            raise ValueError(f"Cannot accept {width}×{height} as {attempt['aspect_ratio']}")
    return [width, height]


def record(root, state, page, attempt_id, report_path):
    from qa_inspector import validate_report

    entry = state["pages"].get(page)
    attempt = active_attempt(entry, attempt_id)
    candidate = inside(root, attempt["candidate"])
    report = read_json(inside(root, report_path))
    validate_report(report)
    candidate_sha = sha256(candidate)
    if report["page_id"] != page or report["candidate_sha256"] != candidate_sha:
        raise ValueError("QA report belongs to another page or candidate")
    compiled = attempt_manifest(root, attempt)
    expected_script_hash = attempt.get("page_script_sha256", compiled["page_script_sha256"])
    if report.get("page_script_sha256") != expected_script_hash:
        raise ValueError("QA report used a different page script")
    if report["decision"] == "PASS":
        verify_pass_readback(report, json.loads(page_script_bytes(root, compiled, attempt).decode("utf-8-sig")))
    size = verify_candidate(candidate, attempt, report["decision"] == "PASS")
    report_target = candidate.parent / "qa.json"
    write_json(report_target, report)
    attempt.update({
        "status": "judged", "decision": report["decision"], "score": report["total_score"],
        "candidate_sha256": candidate_sha, "size": size, "finished_at": now(),
        "report": report_target.relative_to(root).as_posix(),
    })
    return {"action": next_action(entry), "attempt": attempt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "claim", "record", "interrupt"):
        sub = commands.add_parser(command)
        sub.add_argument("--project", required=True, type=Path)
        sub.add_argument("--page", type=page_id, required=command != "status")
        if command == "claim":
            sub.add_argument("--compiled", required=True, type=Path)
            sub.add_argument("--variant", type=Path)
        if command in ("record", "interrupt"):
            sub.add_argument("--attempt", required=True)
        if command == "record":
            sub.add_argument("--report", required=True, type=Path)
        if command == "interrupt":
            sub.add_argument("--reason", required=True)
            sub.add_argument("--archive", action="store_true", help="Preserve an unreadable or obsolete candidate and close its attempt")
            sub.add_argument("--overlay-unavailable", action="store_true", help="Use the redraw budget when safe lettering is infeasible")
    args = parser.parse_args()
    root = args.project.resolve(strict=True)
    state_path = inside(root, "state.json")
    if not state_path.is_file():
        raise ValueError("Initialize the project before using the tracker")
    with locked(root):
        state = read_json(state_path)
        if state.get("schema_version") != 1 or not isinstance(state.get("pages"), dict):
            raise ValueError("Unsupported project state")
        if args.command == "status":
            result = {}
            for page, entry in state["pages"].items():
                if args.page and page != args.page:
                    continue
                action = next_action(entry)
                result[page] = {"action": action, **entry}
                if action == "accepted":
                    result[page]["final"] = ensure_final(root, page, entry)
                else:
                    retire_stale_final(root, page, entry)
        elif args.command == "claim":
            baseline = manifest(root, args.compiled, args.page)
            variant = manifest(root, args.variant, args.page) if args.variant else None
            result = claim(root, state, args.page, baseline, variant)
            write_json(state_path, state)
            retire_stale_final(root, args.page, state["pages"][args.page])
        elif args.command == "record":
            result = record(root, state, args.page, args.attempt, args.report)
            write_json(state_path, state)
            if result["action"] == "accepted":
                result["final"] = ensure_final(root, args.page, state["pages"][args.page])
        else:
            attempt = active_attempt(state["pages"].get(args.page), args.attempt)
            if inside(root, attempt["candidate"]).exists() and not args.archive:
                raise ValueError("A saved candidate must be inspected before generating again")
            if args.overlay_unavailable and attempt["kind"] != "overlay":
                raise ValueError("--overlay-unavailable requires an active overlay attempt")
            attempt.update(status="interrupted", reason=args.reason, finished_at=now())
            if args.overlay_unavailable:
                attempt["overlay_unavailable"] = True
            write_json(state_path, state)
            result = {"action": next_action(state["pages"][args.page]), "attempt": attempt}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError, OSError) as exc:
        print(f"progress_tracker: {exc}", file=sys.stderr)
        raise SystemExit(2)
