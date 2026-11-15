"""Turn page-specific visual observations into an auditable QA decision."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from jsonschema import Draft202012Validator
from PIL import Image


SCHEMAS = Path(__file__).resolve().parents[1] / "schemas"
GRID = "grid_and_layout"
CHARACTER = "character_consistency"
TEXT = "text_and_bubbles"
ANATOMY = "anatomy_and_artifacts"
FLOORS = {GRID: 25, CHARACTER: 25, ANATOMY: 10}
CAPS = {GRID: 30, CHARACTER: 30, ANATOMY: 15}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def read_page_script(path):
    data = Path(path).read_bytes()
    page = json.loads(data.decode("utf-8-sig"))
    schema_check(page, "page_script.schema.json")
    seen = set()
    for panel in page["panels"]:
        for bubble in panel["bubbles"]:
            identifier = bubble["id"]
            if identifier in seen:
                raise ValueError(f"page script reuses bubble ID {identifier}")
            seen.add(identifier)
    return page, hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def schema_check(data, filename):
    validator = Draft202012Validator(read_json(SCHEMAS / filename))
    error = next(validator.iter_errors(data), None)
    if error:
        raise ValueError(f"{filename} {error.json_path}: {error.message}")


def normalized(value, size, label):
    if (
        not isinstance(value, list)
        or len(value) != size
        or any(type(number) not in (int, float) or not math.isfinite(number)
               or not 0 <= number <= 1 for number in value)
    ):
        raise ValueError(f"{label}: expected {size} normalized coordinates")
    return value


def rectangle(value, label):
    x, y, width, height = normalized(value, 4, label)
    if width <= 0 or height <= 0 or x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
        raise ValueError(f"{label}: expected a nonempty rectangle inside the image")
    return value


def bounds_by_panel(records):
    if not isinstance(records, list):
        raise ValueError("panel_rects must be an array of objects")
    result = {}
    for entry in records:
        if not isinstance(entry, dict):
            raise ValueError("panel_rects entries must be objects")
        index = entry.get("panel_index")
        if type(index) is not int or index < 1 or index in result:
            raise ValueError("panel_rects panel_index must be a unique positive integer")
        result[index] = rectangle(entry.get("bounds"), f"panel {index} bounds")
    return result


def bounds_by_bubble(records):
    if not isinstance(records, list):
        raise ValueError("bubbles must be an array of objects")
    result = {}
    for entry in records:
        if not isinstance(entry, dict):
            raise ValueError("bubbles entries must be objects")
        identifier = entry.get("id")
        index = entry.get("panel_index")
        if not isinstance(identifier, str) or not identifier or identifier in result:
            raise ValueError("bubbles id must be a unique nonempty string")
        if type(index) is not int or index < 1:
            raise ValueError(f"bubble {identifier} needs a positive panel_index")
        rectangle(entry.get("bounds"), f"bubble {identifier} bounds")
        tail = entry.get("tail_target")
        if tail is not None:
            normalized(tail, 2, f"bubble {identifier} tail_target")
        result[identifier] = entry
    return result


def image_size(path):
    with Image.open(path) as image:
        if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
            raise ValueError(f"expected a single-frame PNG: {path}")
        size = image.size
        image.verify()
    return size


def aspect_matches(size, aspect):
    target_width, target_height = map(int, aspect.split(":"))
    width, height = size
    expected_width = target_width * height / target_height
    return abs(width - expected_width) <= 1


def intersection(first, second):
    x, y, width, height = first
    other_x, other_y, other_width, other_height = second
    intersection_width = max(0, min(x + width, other_x + other_width) - max(x, other_x))
    intersection_height = max(0, min(y + height, other_y + other_height) - max(y, other_y))
    return intersection_width * intersection_height


def contains(outer, inner, tolerance=1e-8):
    x, y, width, height = outer
    inner_x, inner_y, inner_width, inner_height = inner
    return (
        x - tolerance <= inner_x
        and y - tolerance <= inner_y
        and inner_x + inner_width <= x + width + tolerance
        and inner_y + inner_height <= y + height + tolerance
    )


def issue(category, observed, expected, prompt, panel=None, bbox=None, hard=False):
    return {
        "category": category, "panel_index": panel, "observed": observed,
        "expected": expected, "bbox": bbox, "targeted_fix_prompt": prompt, "hard": hard,
    }


def decide(scores, issues):
    if any(item["hard"] for item in issues) or any(scores[key] < floor for key, floor in FLOORS.items()):
        return "REGENERATE_PAGE"
    if scores[TEXT] == 0:
        return "TEXT_FIX_ONLY"
    return "PASS" if sum(scores.values()) >= 80 else "REGENERATE_PAGE"


def validate_report(report):
    """Validate schema, geometry, recorded scoring evidence, and decision."""
    schema_check(report, "qa_report.schema.json")
    scores = report["scores"]
    issues = report["issues_detected"]
    if report["total_score"] != sum(scores.values()):
        raise ValueError("total_score does not equal the four scores")
    if report["decision"] != decide(scores, issues):
        raise ValueError("decision does not follow the QA rubric")
    has_text_problem = any(item["category"] == TEXT for item in issues) or any(
        not item["match"] for item in report["bubble_readback"]
    )
    if (scores[TEXT] == 0) != has_text_problem:
        raise ValueError("text score disagrees with literal readback or recorded issues")
    for item in report["bubble_readback"]:
        if item["match"] and (
            item["expected_text"] is None or item["expected_speaker"] != item["observed_speaker"]
            or ignore_line_wrapping(item["expected_text"]) != ignore_line_wrapping(item["observed_text"])
            or item["bbox"] is None or not item["legible"] or not item["glyphs_valid"]
        ):
            raise ValueError(f"bubble {item['id']} matching flag contradicts its readback")
    if len({item["id"] for item in report["bubble_readback"]}) != len(report["bubble_readback"]):
        raise ValueError("report repeats bubble IDs")
    if len({item["panel_index"] for item in report["panel_comparison"]}) != len(report["panel_comparison"]):
        raise ValueError("report repeats panel indices")
    if report["decision"] != "REGENERATE_PAGE" and any(
        item["observed"] is None for item in report["panel_comparison"]
    ):
        raise ValueError("passing structure requires a visible rectangle for every panel")
    for item in [*issues, *report["bubble_readback"]]:
        if item["bbox"] is not None:
            rectangle(item["bbox"], "report bounding box")
    for item in report["panel_comparison"]:
        for key in ("observed", "expected"):
            if item[key] is not None:
                rectangle(item[key], f"report {key} panel bounds")
    return report


def inspect_panels(expected, observed, panels, issues):
    script_indices = [panel["panel_index"] for panel in panels]
    rows = {"top": 0, "middle": 1, "main": 1, "bottom": 2}
    row_by_index = {panel["panel_index"]: rows[panel["spatial_slot"].split("_")[0]] for panel in panels}
    comparison = []
    for index in sorted(set(script_indices) | observed.keys()):
        requested, actual = expected.get(index), observed.get(index)
        agreement = None
        if requested and actual:
            common_area = intersection(requested, actual)
            combined_area = requested[2] * requested[3] + actual[2] * actual[3] - common_area
            agreement = round(common_area / combined_area, 4)
        comparison.append({
            "panel_index": index, "expected": requested, "observed": actual, "overlap_ratio": agreement,
        })
    if set(script_indices) != observed.keys():
        issues.append(issue(GRID, f"observed panels {sorted(observed)}", f"panels {script_indices}",
                            "Restore the specified panel count and reading order.", hard=True))
        return comparison
    for position, index in enumerate(script_indices):
        first = observed[index]
        for later in script_indices[position + 1:]:
            second = observed[later]
            min_area = min(first[2] * first[3], second[2] * second[3])
            if intersection(first, second) > min_area * 0.04:
                detail = f"panels {index} and {later} overlap"
            elif not panel_order_matches(row_by_index[index] == row_by_index[later], first, second):
                detail = f"panels {index} and {later} depart from the requested row order or split"
            else:
                continue
            issues.append(issue(GRID, detail, "separate panels in the compiled positions",
                                "Restore the specified gutters and panel positions.",
                                panel=index, bbox=first, hard=True))
    return comparison


def panel_order_matches(same_row, first, second):
    """Use the requested relative arrangement while allowing small gutter drift."""
    if not same_row:
        return first[1] + first[3] <= second[1] + 0.02
    aligned = abs((first[1] + first[3] / 2) - (second[1] + second[3] / 2)) <= 0.1
    return aligned and first[0] + first[2] <= second[0] + 0.02


def check_readback_types(entry):
    for key in ("text", "speaker"):
        if key not in entry or (entry[key] is not None and not isinstance(entry[key], str)):
            raise ValueError(f"observed bubble {entry['id']} {key} must be a string or null")
    for key in ("glyphs_valid", "legible"):
        if type(entry.get(key)) is not bool:
            raise ValueError(f"observed bubble {entry['id']} {key} must be true or false")


def ignore_line_wrapping(value):
    return value.replace("\r", "").replace("\n", "") if value is not None else None


def inspect_bubbles(panels, observed, panel_rects, issues):
    requested = {
        bubble["id"]: (panel["panel_index"], bubble)
        for panel in panels for bubble in panel["bubbles"]
    }
    readback = []
    bubble_ids = [*requested, *(identifier for identifier in observed if identifier not in requested)]
    for identifier in bubble_ids:
        actual = observed.get(identifier, {})
        index, desired = requested.get(identifier, (actual.get("panel_index"), {}))
        if actual:
            check_readback_types(actual)
        bbox = actual.get("bounds")
        tail = actual.get("tail_target")
        within_panel = bool(bbox and index in panel_rects and contains(panel_rects[index], bbox, 0.005))
        if within_panel and tail is not None:
            within_panel = contains(panel_rects[index], [*tail, 0, 0], 0.005)
        match = bool(
            desired and actual and actual.get("panel_index") == index and within_panel
            and (desired["tail_target"] is None) == (tail is None)
            and actual["glyphs_valid"] and actual["legible"]
            and actual["speaker"] == desired["speaker"]
            and ignore_line_wrapping(actual["text"]) == ignore_line_wrapping(desired["text"])
        )
        readback.append({
            "id": identifier, "panel_index": index, "expected_text": desired.get("text"),
            "observed_text": actual.get("text"), "expected_speaker": desired.get("speaker"),
            "observed_speaker": actual.get("speaker"), "bbox": bbox, "tail_target": tail,
            "glyphs_valid": actual.get("glyphs_valid", False),
            "legible": actual.get("legible", False), "match": match,
        })
        if match:
            continue
        observed_description = (
            f"{identifier}: {actual['text']!r}, speaker {actual['speaker']!r}, "
            f"panel {actual['panel_index']}, legible={actual['legible']}, "
            f"valid glyphs={actual['glyphs_valid']}, tail={tail!r}"
            if actual else f"{identifier}: missing bubble"
        )
        expected_description = (
            f"{identifier}: {desired['text']!r}, speaker {desired['speaker']!r}, panel {index}"
            if desired else f"{identifier}: no additional text"
        )
        prompt = (
            f"Restore bubble {identifier} in panel {index}: {desired['text']!r}; "
            f"speaker {desired['speaker']!r}. Preserve panel art and all correct text."
            if desired else f"Remove only the unexpected text in panel {index}, preserving the underlying art."
        )
        hard = bool(desired and actual and (actual["panel_index"] != index or not within_panel))
        issues.append(issue(TEXT, observed_description, expected_description, prompt,
                            panel=index, bbox=bbox, hard=hard))
    return readback


def evidence_from_observer(observations):
    observed_scores = observations.get("scores")
    if not isinstance(observed_scores, dict) or set(observed_scores) != CAPS.keys():
        raise ValueError(f"observations.scores must contain {', '.join(CAPS)}")
    for key, maximum in CAPS.items():
        number = observed_scores[key]
        if type(number) is not int or not 0 <= number <= maximum:
            raise ValueError(f"observations score {key} must be an integer from 0 to {maximum}")
    notes = observations.get("issues", [])
    if not isinstance(notes, list) or any(not isinstance(note, dict) for note in notes):
        raise ValueError("observations.issues must be an array of objects")
    notes = [{"panel_index": None, "bbox": None, "hard": False, **note} for note in notes]
    return dict(observed_scores), notes


def assess(page_path, candidate_path, observations_path, compiled_path=None):
    page, script_digest = read_page_script(page_path)
    observations = read_json(observations_path)
    if not isinstance(observations, dict):
        raise ValueError("observations must be a JSON object")
    size = image_size(candidate_path)
    digest = sha256_file(candidate_path)
    if observations.get("candidate_sha256", digest) != digest:
        raise ValueError("observations refer to a different candidate")
    scores, issues = evidence_from_observer(observations)
    expected_indices = [panel["panel_index"] for panel in page["panels"]]
    observed = bounds_by_panel(observations.get("panel_rects"))
    requested = {}
    if compiled_path:
        compiled = read_json(compiled_path)
        if not isinstance(compiled, dict):
            raise ValueError("compiled manifest must be a JSON object")
        for key in ("page_id", "grid_layout", "aspect_ratio"):
            if compiled.get(key) != page[key]:
                raise ValueError(f"compiled {key} disagrees with the page script")
        requested = bounds_by_panel(compiled.get("panel_bounds"))
        if set(expected_indices) != requested.keys():
            raise ValueError("compiled panel_bounds disagree with the page script")
    if not aspect_matches(size, page["aspect_ratio"]):
        issues.append(issue(GRID, f"PNG {size[0]}×{size[1]}", f"requested aspect {page['aspect_ratio']}",
                            "Regenerate the complete page in the requested aspect.", hard=True))
    comparison = inspect_panels(requested, observed, page["panels"], issues)
    bubbles = bounds_by_bubble(observations.get("bubbles"))
    readback = inspect_bubbles(page["panels"], bubbles, observed, issues)
    for item in issues:
        category = item.get("category")
        if item["hard"] and category in FLOORS:
            scores[category] = min(scores[category], FLOORS[category] - 1)
    scores[TEXT] = 0 if any(item.get("category") == TEXT for item in issues) else 25
    return validate_report({
        "schema_version": 1,
        "page_id": page["page_id"],
        "page_script_sha256": script_digest,
        "candidate_sha256": digest,
        "scores": scores,
        "total_score": sum(scores.values()),
        "decision": decide(scores, issues),
        "issues_detected": issues,
        "panel_comparison": comparison,
        "bubble_readback": readback,
    })


def write_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_frame(source, output, ratio):
    """Place the whole opaque page on a centered exact-ratio export canvas."""
    if source.resolve() == output.resolve() or output.suffix.lower() != ".png":
        raise ValueError("use a new PNG path for the framed export")
    width, height = image_size(source)
    units_w, units_h = map(int, ratio.split(":"))
    scale = max(math.ceil(width / units_w), math.ceil(height / units_h))
    target = (scale * units_w, scale * units_h)
    if width * height / (target[0] * target[1]) < 0.88:
        raise ValueError("page would lose too much canvas area to margins. Request the correct ratio from ImageGen")
    offset = ((target[0] - width) // 2, (target[1] - height) // 2)
    with Image.open(source) as original:
        image = original.convert("RGBA")
        if image.getchannel("A").getextrema() != (255, 255):
            raise ValueError("only fully opaque pages can be framed")
        frame = Image.new("RGB", target, "white")
        frame.paste(image.convert("RGB"), offset)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            frame.save(handle, format="PNG")
            handle.close()
            os.replace(temporary, output)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)
    return {
        "source_size": [width, height], "export_size": list(target), "offset": list(offset),
        "source_sha256": sha256_file(source), "export_sha256": sha256_file(output),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("assess")
    command.add_argument("--page-script", type=Path, required=True)
    command.add_argument("--compiled", type=Path)
    command.add_argument("--candidate", type=Path, required=True)
    command.add_argument("--observations", type=Path, required=True)
    command.add_argument("--output", type=Path, required=True)
    framing = commands.add_parser("frame", help="Place an opaque comic page on an exact-ratio export canvas")
    framing.add_argument("--source", type=Path, required=True)
    framing.add_argument("--output", type=Path, required=True)
    framing.add_argument("--ratio", choices=["3:4", "9:16"], required=True)
    args = parser.parse_args()
    try:
        if args.command == "frame":
            print(json.dumps(export_frame(args.source, args.output, args.ratio), indent=2))
            return
        inputs = [args.page_script, args.compiled, args.candidate, args.observations]
        if args.output.resolve() in {path.resolve() for path in inputs if path is not None}:
            raise ValueError("output must be separate from all input files")
        report = assess(args.page_script, args.candidate, args.observations, args.compiled)
        write_report(args.output, report)
    except (OSError, ValueError, KeyError, Image.DecompressionBombError) as error:
        parser.exit(2, f"QA error: {error}\n")
    print(f"{report['decision']} {report['total_score']}/100 {args.output}")


if __name__ == "__main__":
    main()
