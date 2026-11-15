"""Exercise software decisions with synthetic PNGs and fixed observations.

The observations are deliberate test inputs. They are not visual assessments
of the synthetic images and do not measure image generation quality.
"""

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
EXAMPLE = ROOT / "examples" / "project"
PAGE = "p01"
sys.path.insert(0, str(SCRIPTS))

from init_project import init_project
from prompt_compiler import ContractError, compile_page
from qa_inspector import ANATOMY, CHARACTER, GRID, TEXT, assess, export_frame, sha256_file, validate_report


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def png(path, aspect, color="#dbe2e8"):
    width, height = map(int, aspect.split(":"))
    Image.new("RGB", (width * 192, height * 192), color).save(path)


def fixed_observations(page, manifest, candidate):
    """Supply exact panel boxes and transcriptions as test inputs."""
    bubbles = []
    for panel, region in zip(page["panels"], manifest["panel_bounds"], strict=True):
        origin_x, origin_y, panel_width, panel_height = region["bounds"]
        for bubble in panel["bubbles"]:
            x, y, width, height = bubble["position"]
            bounds = [
                origin_x + x * panel_width, origin_y + y * panel_height,
                width * panel_width, height * panel_height,
            ]
            target = bubble["tail_target"]
            tail = None if target is None else [
                origin_x + target[0] * panel_width, origin_y + target[1] * panel_height,
            ]
            bubbles.append({
                "id": bubble["id"], "panel_index": panel["panel_index"],
                "text": bubble["text"], "speaker": bubble["speaker"],
                "bounds": bounds, "tail_target": tail, "legible": True, "glyphs_valid": True,
            })
    return {
        "candidate_sha256": sha256_file(candidate),
        "scores": {GRID: 30, CHARACTER: 30, ANATOMY: 15},
        "panel_rects": copy.deepcopy(manifest["panel_bounds"]),
        "bubbles": bubbles,
    }


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="comic-pipeline-test-")
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "project"
        init_project(self.project, [EXAMPLE / "raw_novel"], EXAMPLE / "config.yaml")
        for folder in ("01_outline", "02_assets", "03_scripts"):
            shutil.copytree(EXAMPLE / folder, self.project / folder, dirs_exist_ok=True)
        self.page_path = self.project / "03_scripts" / f"{PAGE}.json"
        self.page = read_json(self.page_path)
        self.compiled_path = self.project / "04_output" / f"{PAGE}.compiled.json"
        self.compiled = compile_page(self.project, PAGE)
        write_json(self.compiled_path, self.compiled)
        self.observations_path = self.project / "observations.json"
        self.report_path = self.project / "report.json"

    def cli(self, script, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / script), *map(str, args)],
            cwd=self.project,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
            check=False,
        )

    def track(self, command, *args, error=None):
        result = self.cli("progress_tracker.py", command, "--project", self.project,
                          "--page", PAGE, *args)
        if error is not None:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(error, result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def claim(self, *args, error=None):
        return self.track("claim", "--compiled", self.compiled_path, *args, error=error)

    def record(self, attempt, error=None):
        return self.track("record", "--attempt", attempt["id"], "--report", self.report_path,
                          error=error)

    def assess(self, candidate, observations, page=None, compiled=None):
        write_json(self.observations_path, observations)
        return assess(page or self.page_path, candidate, self.observations_path,
                      compiled or self.compiled_path)

    def reject_art(self, attempt, page_path):
        candidate = self.project / attempt["candidate"]
        compiled_path = candidate.parent / "compiled.json"
        compiled = read_json(compiled_path)
        png(candidate, compiled["aspect_ratio"])
        observations = fixed_observations(read_json(page_path), compiled, candidate)
        observations["panel_rects"].pop()
        report = self.assess(candidate, observations, page_path, compiled_path)
        self.assertEqual(report["decision"], "REGENERATE_PAGE")
        write_json(self.report_path, report)
        return self.record(attempt)

    def test_16_han_rejected_but_punctuation_does_not_use_a_character(self):
        bubble = self.page["panels"][0]["bubbles"][0]
        bubble["text"] = "水" * 15 + "。"
        write_json(self.page_path, self.page)
        self.assertEqual(compile_page(self.project, PAGE)["page_id"], PAGE)
        bubble["text"] = "水" * 16 + "。"
        write_json(self.page_path, self.page)
        with self.assertRaisesRegex(ContractError, "16 Han characters, limit 15"):
            compile_page(self.project, PAGE)

    def test_absent_reference_rejected_before_render(self):
        reference = next(entry for entry in self.compiled["references"]
                         if entry["role"] == "character")
        (self.project / reference["path"]).unlink()
        with self.assertRaisesRegex(ContractError, "Missing or unreadable image"):
            compile_page(self.project, PAGE)

    def test_high_total_cannot_override_an_individual_floor(self):
        candidate = self.project / "candidate.png"
        png(candidate, self.compiled["aspect_ratio"])
        observations = fixed_observations(self.page, self.compiled, candidate)
        observations["scores"][CHARACTER] = 24
        report = self.assess(candidate, observations)
        self.assertGreaterEqual(report["total_score"], 80)
        self.assertEqual(report["decision"], "REGENERATE_PAGE")
        report["decision"] = "PASS"
        with self.assertRaisesRegex(ValueError, "does not follow the QA rubric"):
            validate_report(report)

    def test_literal_glyph_speaker_and_outside_tail_fail_readback(self):
        candidate = self.project / "candidate.png"
        png(candidate, self.compiled["aspect_ratio"])
        for changes, expected in (
            ({"text": "水还在长。"}, "TEXT_FIX_ONLY"),
            ({"speaker": "chen_yan"}, "TEXT_FIX_ONLY"),
            ({"tail_target": [0.8, 0.99]}, "REGENERATE_PAGE"),
        ):
            with self.subTest(changes=changes):
                observations = fixed_observations(self.page, self.compiled, candidate)
                observations["bubbles"][0].update(changes)
                report = self.assess(candidate, observations)
                self.assertEqual(report["decision"], expected)
                self.assertEqual(report["scores"][TEXT], 0)
                self.assertFalse(report["bubble_readback"][0]["match"])

    def test_interrupted_claim_and_artifact_promotion(self):
        initial = self.claim()
        self.assertEqual(initial["action"], "initial")
        first = initial["attempt"]
        resumed = self.claim()
        self.assertEqual(resumed["action"], "resume")
        self.assertEqual(resumed["attempt"]["id"], first["id"])
        interrupted = self.track("interrupt", "--attempt", first["id"], "--reason", "test disconnect")
        self.assertEqual(interrupted["attempt"]["status"], "interrupted")

        second_claim = self.claim()
        second = second_claim["attempt"]
        self.assertEqual(second_claim["action"], "initial")
        self.assertNotEqual(first["id"], second["id"])
        candidate = self.project / second["candidate"]
        png(candidate, self.compiled["aspect_ratio"])
        self.track("interrupt", "--attempt", second["id"], "--reason", "test disconnect",
                   error="saved candidate must be inspected")
        self.assertEqual(self.claim()["attempt"]["id"], second["id"])

        observations = fixed_observations(self.page, self.compiled, candidate)
        report = self.assess(candidate, observations)
        self.assertEqual(report["decision"], "PASS")
        write_json(self.report_path, report)
        approved_bytes = candidate.read_bytes()
        replacement = self.project / "replacement.png"
        png(replacement, self.compiled["aspect_ratio"], color="#0a2036")
        shutil.copyfile(replacement, candidate)
        self.record(second, error="QA report belongs to another page or candidate")
        self.assertEqual(self.track("status")[PAGE]["action"], "resume")
        self.assertFalse(list(candidate.parent.parent.glob("*_final.png")))

        candidate.write_bytes(approved_bytes)
        accepted = self.record(second)
        self.assertEqual(accepted["action"], "accepted")
        final = self.project / accepted["final"]
        self.assertEqual(final.read_bytes(), approved_bytes)
        final.unlink()
        self.assertEqual(self.track("status")[PAGE]["action"], "accepted")
        self.assertEqual(final.read_bytes(), approved_bytes)
        self.assertEqual(len(self.track("status")[PAGE]["attempts"]), 2)

    def test_two_redraws_then_one_splash_and_block(self):
        for kind in ("initial", "redraw", "redraw"):
            claim = self.claim()
            self.assertEqual(claim["action"], kind)
            self.reject_art(claim["attempt"], self.page_path)

        self.assertEqual(self.claim(), {"action": "prepare_simplified", "grid_layout": "GRID_3A_SPLASH"})
        self.claim("--variant", self.compiled_path, error="Fallback must use GRID_3A_SPLASH")
        variant = copy.deepcopy(self.page)
        variant["grid_layout"] = "GRID_3A_SPLASH"
        variant["panels"] = [variant["panels"][index] for index in (0, 2, 3)]
        for index, (panel, slot) in enumerate(zip(variant["panels"], ("top", "main", "bottom")), 1):
            panel.update(panel_index=index, spatial_slot=slot)
        variant_page = self.page_path.with_name(f"{PAGE}.splash.json")
        variant_manifest = self.compiled_path.with_name(f"{PAGE}.splash.compiled.json")
        write_json(variant_page, variant)
        write_json(variant_manifest, compile_page(self.project, PAGE, script=variant_page))

        final_claim = self.claim("--variant", variant_manifest)
        self.assertEqual(final_claim["action"], "simplified")
        final_attempt = final_claim["attempt"]
        stored = read_json((self.project / final_attempt["candidate"]).with_name("compiled.json"))
        self.assertEqual(stored["grid_layout"], "GRID_3A_SPLASH")
        self.assertEqual(self.reject_art(final_attempt, variant_page)["action"], "blocked")
        self.assertEqual(self.claim()["action"], "blocked")
        self.assertEqual(len(self.track("status")[PAGE]["attempts"]), 4)

    def test_clean_overlay_renders_exact_editable_text(self):
        self.compiled = compile_page(self.project, PAGE, text_mode="post_overlay")
        write_json(self.compiled_path, self.compiled)
        candidate = self.project / "clean.png"
        output = self.project / "lettered.png"
        png(candidate, self.compiled["aspect_ratio"])
        observations = fixed_observations(self.page, self.compiled, candidate)
        observations["clean_plate"] = True
        write_json(self.observations_path, observations)
        command = ("apply", "--page-script", self.page_path, "--candidate", candidate,
                   "--compiled", self.compiled_path, "--observations", self.observations_path, "--output", output)
        result = self.cli("bubble_overlay.py", *command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(sha256_file(output), sha256_file(candidate))
        markup = output.with_suffix(".svg").read_text(encoding="utf-8")
        self.assertIn(self.page["panels"][0]["bubbles"][0]["text"], markup)

    def test_exact_ratio_export_preserves_original_pixels(self):
        source = self.project / "render.png"
        target = self.project / "framed.png"
        with Image.new("RGB", (992, 1586), "#30475b") as original:
            original.putpixel((170, 530), (11, 89, 247))
            original.save(source)
            receipt = export_frame(source, target, "9:16")
            x, y = receipt["offset"]
            with Image.open(target) as framed:
                self.assertEqual(framed.width * 16, framed.height * 9)
                self.assertIsNone(ImageChops.difference(
                    original, framed.crop((x, y, x + original.width, y + original.height)),
                ).getbbox())


if __name__ == "__main__":
    unittest.main()
