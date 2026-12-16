#!/usr/bin/env python3
"""Validate project contracts and compile a full-page native Codex image request."""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath

import yaml
from jsonschema import Draft202012Validator
from PIL import Image

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_FILES = {
    "outline": "story_outline.schema.json",
    "assets": "asset_bible.schema.json",
    "page": "page_script.schema.json",
}
# Order in each row is the reader's order. Margins and gutters are fractions
# of the whole page, horizontally and vertically.
GRID_ROWS = {
    "GRID_4A_DIALOGUE": ((0.27, ("top",)), (0.35, ("middle_left", "middle_right")), (0.30, ("bottom",))),
    "GRID_4B_CLIMAX": ((0.25, ("top_left", "top_right")), (0.53, ("middle",)), (0.14, ("bottom",))),
    "GRID_5A_PROGRESSION": ((0.29, ("top_left", "top_right")), (0.29, ("middle_left", "middle_right")), (0.34, ("bottom",))),
    "GRID_3A_SPLASH": ((0.15, ("top",)), (0.65, ("main",)), (0.12, ("bottom",))),
}
STYLE_PRESETS = {
    "hot_blood": "Energetic Chinese comics, decisive silhouettes, bold action contours, clear value contrast.",
    "cel": "Clean cel shading, fine linework, restrained color, controlled soft highlights.",
    "painterly": "Lightly realistic painted comics, coherent film lighting, readable tonal masses.",
    "toon_3d": "Rounded 3D cartoon forms, expressive clear poses, simple diffuse lighting.",
    "custom": "",
}
BUBBLE_SHAPES = {
    "speech": "clear white oval speech balloon",
    "shout": "white jagged shout balloon",
    "thought": "white dashed-outline thought balloon",
    "caption": "small rectangular narration caption",
    "sfx": "standalone expressive sound effect lettering",
}
CONFIG_VALUES = {
    "aspect_ratio": {"3:4", "9:16"},
    "language": {"zh-CN", "zh-TW"},
    "style_preset": set(STYLE_PRESETS),
    "default_text_mode": {"native_text", "post_overlay"},
    "default_grid": set(GRID_ROWS),
    "backend": {"codex-imagegen"},
}
IMAGE_FORMATS = {"PNG", "JPEG", "WEBP"}


class ContractError(ValueError):
    """The user can fix this invalid project input."""


def unique_mapping(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ContractError(f"Duplicate mapping key: {key}")
        data[key] = value
    return data


class UniqueYamlLoader(yaml.SafeLoader):
    """Preserve duplicate key errors in project configuration."""


def _load_yaml_mapping(loader, node):
    return unique_mapping(loader.construct_pairs(node, deep=True))


UniqueYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _load_yaml_mapping
)


def _read_json(path, content=None):
    try:
        content = path.read_bytes() if content is None else content
        return json.loads(
            content.decode("utf-8-sig"),
            object_pairs_hook=unique_mapping,
            parse_constant=_reject_json_constant,
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise ContractError(f"{path}: {error}") from error


def _reject_json_constant(value):
    raise ContractError(f"Unsupported JSON number: {value}")


def _schema_validate(kind, data, path):
    schema = _read_json(PACKAGE_ROOT / "schemas" / SCHEMA_FILES[kind])
    error = next(Draft202012Validator(schema).iter_errors(data), None)
    if error:
        location = "/" + "/".join(str(part) for part in error.absolute_path)
        raise ContractError(f"{path}: {location}: {error.message}")


def load_config(path):
    try:
        config = yaml.load(Path(path).read_text(encoding="utf-8-sig"), Loader=UniqueYamlLoader)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError, TypeError) as error:
        raise ContractError(f"{path}: {error}") from error
    if not isinstance(config, dict) or set(config) != {"schema_version", *CONFIG_VALUES}:
        raise ContractError(f"{path}: expected schema_version and {', '.join(CONFIG_VALUES)}")
    if type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise ContractError(f"{path}: schema_version must be 1")
    for key, allowed in CONFIG_VALUES.items():
        if not isinstance(config[key], str) or config[key] not in allowed:
            raise ContractError(f"{path}: {key} must be one of {', '.join(sorted(allowed))}")
    return config


def _inside(root, path):
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ContractError(f"Path is outside the project: {path}")
    return resolved


def _document_path(root, relative):
    posix = PurePosixPath(relative)
    if posix.is_absolute() or ".." in posix.parts or any(char in relative for char in "\\:\0"):
        raise ContractError(f"Expected a project-relative path: {relative}")
    return _inside(root, root.joinpath(*posix.parts))


def _argument_path(root, value):
    path = Path(value)
    return _inside(root, path if path.is_absolute() else root / path)


def _load_doc(root, kind, *, page=None, script=None):
    paths = {"outline": "01_outline/story_outline.json", "assets": "02_assets/asset_bible.json"}
    path = _document_path(root, paths[kind]) if kind != "page" else (
        _argument_path(root, script) if script else _document_path(root, f"03_scripts/{page}.json")
    )
    content = path.read_bytes()
    data = _read_json(path, content)
    _schema_validate(kind, data, path)
    return data, hashlib.sha256(content).hexdigest()


def _ids(items, label):
    result = {item["id"]: item for item in items}
    if len({key.casefold() for key in result}) != len(items):
        raise ContractError(f"Duplicate {label} IDs")
    return result


def _outline_index(outline):
    episodes = _ids(outline["episodes"], "episode")
    scenes = _ids([scene for episode in episodes.values() for scene in episode["scenes"]], "scene")
    _ids([page for scene in scenes.values() for page in scene["pages"]], "page")
    classification = outline["classification"]
    if classification["primary_pattern"] in classification["secondary_patterns"]:
        raise ContractError("Primary narrative pattern must not be repeated as a secondary pattern")
    emotion = classification["drivers"]["emotion"]
    if emotion["trough"] > emotion["peak"]:
        raise ContractError("Emotion trough cannot exceed its peak")
    pages = {}
    for episode in episodes.values():
        for scene in episode["scenes"]:
            positions = scene["axis"]["positions"]
            if len({key.casefold() for key in positions}) != len(positions):
                raise ContractError(f"Duplicate axis character IDs in {scene['id']}")
            for page in scene["pages"]:
                _option_page_id(page["id"])
                pages[page["id"]] = (episode, scene, page)
    return pages


def _source_spans(root, page, line_cache=None):
    result = []
    if line_cache is None:
        line_cache = {}
    for span in page["source_spans"]:
        relative = span["path"]
        if relative not in line_cache:
            try:
                line_cache[relative] = _document_path(root, relative).read_text(
                    encoding="utf-8-sig"
                ).splitlines()
            except (OSError, UnicodeError) as error:
                raise ContractError(f"Cannot read source {relative}: {error}") from error
        lines = line_cache[relative]
        start, end = span["start_line"], span["end_line"]
        if not start <= end <= len(lines):
            raise ContractError(f"{page['id']}: invalid source span {relative}:{start}-{end}")
        excerpt = "\n".join(lines[start - 1:end])
        if not excerpt.strip():
            raise ContractError(f"{page['id']}: source span is empty: {relative}:{start}-{end}")
        result.append({**span, "sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()})
    return result


def _asset_index(assets, config):
    if assets["style"]["preset"] != config["style_preset"]:
        raise ContractError("Asset bible style.preset must agree with project style_preset")
    for check in ("thumbnail_64px", "grayscale", "group"):
        if not assets["visual_checks"][check]:
            raise ContractError(f"Unaccepted character test: {check}")
    characters = _ids(assets["characters"], "character")
    for character in characters.values():
        _ids(character["outfits"], f"{character['id']} outfit")
        colors = character["colors"]
        if len({color.upper() for color in colors}) != len(colors):
            raise ContractError(f"Duplicate colors for {character['id']}")
    return characters, _ids(assets["scenes"], "scene asset")


def _image_sha(path):
    try:
        content = path.read_bytes()
        with Image.open(io.BytesIO(content)) as picture:
            if picture.format not in IMAGE_FORMATS or getattr(picture, "is_animated", False):
                raise ContractError(f"{path}: expected a static PNG, JPEG or WebP")
            picture.load()
        return hashlib.sha256(content).hexdigest()
    except (OSError, Image.DecompressionBombError) as error:
        raise ContractError(f"Missing or unreadable image {path}: {error}") from error


def _all_asset_paths(assets):
    yield assets["style"]["reference"]
    yield assets["visual_checks"]["group_reference"]
    for character in assets["characters"]:
        yield from character["references"].values()
        for outfit in character["outfits"]:
            if "reference" in outfit:
                yield outfit["reference"]
    for scene in assets["scenes"]:
        if "reference" in scene:
            yield scene["reference"]


def _option_page_id(page_id):
    if not isinstance(page_id, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", page_id):
        raise ContractError("Provide a valid page ID")
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", page_id):
        raise ContractError(f"Page ID is reserved as a filename: {page_id}")
    return page_id


def han_count(text):
    """Count Han ideographs. Punctuation and other scripts do not consume this limit."""
    return sum(
        char == "〇"
        or unicodedata.name(char, "").startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH"))
        for char in text
    )


def _validate_page(page, page_id, outlines, characters, scenes):
    if page["page_id"] != page_id or page_id not in outlines:
        raise ContractError(f"Page ID {page_id} must match the script and an outline page")
    episode, scene, planned = outlines[page_id]
    if (page["episode_id"], page["scene_id"], page["hook"]) != (
        episode["id"], scene["id"], planned["hook"]
    ):
        raise ContractError(f"{page_id}: episode, scene and hook must match the outline")
    if page["scene_id"] not in scenes:
        raise ContractError(f"{page_id}: missing scene asset {page['scene_id']}")
    positions = scene["axis"]["positions"]
    used_outfits = {}
    page_bubble_ids = set()
    for panel in page["panels"]:
        label = f"{page_id} panel {panel['panel_index']}"
        cast = _ids(panel["characters"], f"{label} character")
        for character_id, actor in cast.items():
            if character_id not in characters:
                raise ContractError(f"{label}: unknown character {character_id}")
            if positions.get(character_id) != actor["side"]:
                raise ContractError(f"{label}: {character_id} violates the scene axis side")
            outfits = _ids(characters[character_id]["outfits"], f"{character_id} outfit")
            if actor["outfit"] not in outfits:
                raise ContractError(f"{label}: unknown outfit {actor['outfit']} for {character_id}")
            used_outfits.setdefault(character_id, {})[actor["outfit"]] = outfits[actor["outfit"]]
        for bubble in panel["bubbles"]:
            bubble_id = bubble["id"]
            if bubble_id.casefold() in page_bubble_ids:
                raise ContractError(f"{label}: duplicate bubble ID {bubble_id}")
            page_bubble_ids.add(bubble_id.casefold())
            if bubble["speaker"] is not None and bubble["speaker"] not in cast:
                raise ContractError(f"{label}: {bubble_id} points to a speaker outside its panel")
            if any(char in bubble["text"] for char in "\r\n\t"):
                raise ContractError(f"{label}: {bubble_id} has layout whitespace; split the bubble instead")
            count = han_count(bubble["text"])
            if count > 15:
                raise ContractError(f"{label}: {bubble_id} has {count} Han characters, limit 15")
            x, y, width, height = bubble["position"]
            if width <= 0 or height <= 0 or max(x + width, y + height) > 1 + 1e-9:
                raise ContractError(f"{label}: {bubble_id} placement exceeds the panel")
    return scene, planned, used_outfits


def panel_bounds(grid):
    margin, gutter = 0.025, 0.015
    y = margin
    result = []
    for height, slots in GRID_ROWS[grid]:
        width = (1 - 2 * margin - gutter * (len(slots) - 1)) / len(slots)
        for col, slot in enumerate(slots):
            bounds = [margin + col * (width + gutter), y, width, height]
            result.append({
                "panel_index": len(result) + 1,
                "slot": slot,
                "bounds": [round(number, 4) for number in bounds],
            })
        y += height + gutter
    return result


def _density_warnings(page, panels):
    # Approximate the space available on a 390px-wide preview. Codex still
    # judges safe areas against the real image and can enlarge/recompose them.
    width, height = map(int, page["aspect_ratio"].split(":"))
    viewport_width = 390
    viewport_height = viewport_width * height / width
    warnings = []
    for panel, slot in zip(page["panels"], panels):
        _, _, panel_w, panel_h = slot["bounds"]
        for bubble in panel["bubbles"]:
            _, _, area_w, area_h = bubble["position"]
            units = sum(
                1 if unicodedata.east_asian_width(char) in {"W", "F"} else 0.6
                for char in bubble["text"]
            )
            line_count = max(0, int((area_h * panel_h * viewport_height - 6) // 12))
            line_width = max(0, (area_w * panel_w * viewport_width - 8) / 11)
            if units > line_count * line_width:
                warnings.append(f"Panel {panel['panel_index']} bubble {bubble['id']} may not fit at mobile size")
    return warnings


def _bind_references(root, assets, characters, scene, used_outfits, previous):
    references = []
    image_hashes = {}

    def image_digest(relative):
        if relative not in image_hashes:
            image_hashes[relative] = _image_sha(_document_path(root, relative))
        return image_hashes[relative]

    def add(relative, role, character_id=None):
        entry = {
            "index": len(references) + 1,
            "path": relative,
            "role": role,
            "sha256": image_digest(relative),
        }
        if character_id:
            entry["character_id"] = character_id
        references.append(entry)

    add(assets["style"]["reference"], "style")
    for character_id, outfits in used_outfits.items():
        character = characters[character_id]
        portrait = character["references"]["portrait"]
        add(portrait, "character", character_id)
        for relative in character["references"].values():
            image_digest(relative)
        attached = {portrait}
        for outfit in outfits.values():
            if "reference" in outfit and outfit["reference"] not in attached:
                add(outfit["reference"], "outfit", character_id)
                attached.add(outfit["reference"])
    if "reference" in scene:
        add(scene["reference"], "scene")
    if previous:
        previous_path = _argument_path(root, previous)
        add(previous_path.relative_to(root).as_posix(), "continuity")
    return references, image_hashes


def _render_prompt(config, page, scene, outlined_scene, outlined_page, assets, characters, outfits, refs, bounds, text_mode):
    style = assets["style"]
    headers = ["GLOBAL STYLE", STYLE_PRESETS[style["preset"]], style["prompt"], "", "PAGE GRID"]
    lines = [
        *headers,
        f"Generate a single, complete {page['aspect_ratio']} vertical comic page on an opaque canvas.",
        f"Use exactly {len(bounds)} fully enclosed panels of topology {page['grid_layout']}.",
        "Read left to right within each row, then top to bottom. Use the entire page with clear white gutters.",
        "Page-space boxes are normalized (left, top, width, height) and give composition targets.",
    ]
    for panel in bounds:
        slot = panel["slot"].replace("_", " ")
        lines.append(f"Panel {panel['panel_index']} {slot}: {panel['bounds']}")
    lines.extend(["", "REFERENCE IMAGES AND LOCKED CAST"])
    for entry in refs:
        label = {
            "style": "linework, materials, lighting and color only",
            "character": f"identity and facial structure of {entry.get('character_id')}",
            "outfit": f"specified outfit appearance of {entry.get('character_id')}",
            "scene": "fixed environment geometry and recurring props",
            "continuity": "spatial and action continuity only; draw a new page",
        }[entry["role"]]
        lines.append(f"Image {entry['index']}: {label}.")
    for character_id, selected_outfits in outfits.items():
        character = characters[character_id]
        lines.extend([
            f"{character_id}: {character['anchor']}",
            f"Lock silhouette {character['silhouette']}, colors {', '.join(character['colors'])}, "
            f"signature {character['signature']}. Keep {', '.join(character['locked_features'])}.",
        ])
        for outfit in selected_outfits.values():
            lines.append(f"Outfit {outfit['id']} of {character_id}: {outfit['description']}")
    lines.extend([
        "", "DIRECT EACH PANEL",
        f"Scene anchor: {scene['anchor']}",
        f"Action axis: {outlined_scene['axis']['description']}",
        f"First-panel continuity: {outlined_scene['continuity_in']}",
        f"Page beat: {outlined_page['beat']}",
        f"Final-panel hook: {page['hook']}",
    ])
    for panel in page["panels"]:
        lines.append(
            f"Panel {panel['panel_index']} ({panel['spatial_slot'].replace('_', ' ')}): "
            f"{panel['shot_type']}. {panel['action_description']}"
        )
        for actor in panel["characters"]:
            lines.append(
                f"  {actor['id']} stays on screen {actor['side']}, "
                f"gazing {actor['gaze']}, wearing outfit {actor['outfit']}."
            )
        for bubble in panel["bubbles"]:
            if text_mode == "post_overlay":
                lines.append(
                    f"  Leave uncluttered background in the safe area {bubble['position']} "
                    "in panel coordinates. Keep faces, hands, and key props outside this area."
                )
                continue
            shape = BUBBLE_SHAPES[bubble["bubble_type"]]
            tail = (
                f"tail pointing only to {bubble['speaker']} near {bubble['tail_target']}"
                if bubble["speaker"] is not None else "without any tail"
            )
            exact_text = json.dumps(bubble["text"], ensure_ascii=False)
            lines.append(
                f"  Draw a {shape} within panel coordinates {bubble['position']}, {tail}. "
                f"Set exactly {exact_text}."
            )
    lines.extend([
        "", "GLOBAL CONSTRAINTS",
        "Keep panel edges distinct. No fused frames, shifted screen axis, character swaps, "
        "outfit drift, clipped faces or hands, watermark, or reference-sheet content.",
    ])
    if text_mode == "post_overlay" or not any(panel["bubbles"] for panel in page["panels"]):
        lines.append("No text of any kind. No letters, characters, numbers, captions, sound effects or speech bubbles. Render clean artwork with open safe areas.")
    else:
        language = "Simplified Chinese" if config["language"] == "zh-CN" else "Traditional Chinese"
        lines.append(
            f"Reproduce the specified {language} lettering verbatim, including punctuation. "
            "No extra signs, lettering, glyphs, labels, or text from the instructions. Keep "
            "speech balloons inside their own panels and off faces, hands and key props."
        )
    return "\n".join(lines)


def _load_page_context(root, config, page_id, script):
    _option_page_id(page_id)
    outline, _ = _load_doc(root, "outline")
    assets, _ = _load_doc(root, "assets")
    page, page_sha = _load_doc(root, "page", page=page_id, script=script)
    characters, scenes = _asset_index(assets, config)
    scene, planned, used_outfits = _validate_page(page, page_id, _outline_index(outline), characters, scenes)
    spans = _source_spans(root, planned)
    return page, page_sha, assets, characters, scenes[page["scene_id"]], scene, planned, used_outfits, spans


def validate_contract(project, kind, page=None, *, script=None):
    root = Path(project).resolve()
    config = load_config(_document_path(root, "config.yaml"))
    if kind == "outline":
        data, _ = _load_doc(root, kind)
        line_cache = {}
        for _, _, planned in _outline_index(data).values():
            _source_spans(root, planned, line_cache)
        return data
    if kind == "assets":
        data, _ = _load_doc(root, kind)
        _asset_index(data, config)
        for relative in sorted(set(_all_asset_paths(data))):
            _image_sha(_document_path(root, relative))
        return data
    if kind == "page":
        storyboard, _, assets, characters, scene, _, _, outfits, _ = _load_page_context(
            root, config, page, script
        )
        _bind_references(root, assets, characters, scene, outfits, previous=None)
        return storyboard
    raise ContractError(f"Unknown contract {kind}")


def compile_page(project, page_id, *, script=None, previous=None, text_mode=None):
    root = Path(project).resolve()
    config = load_config(_document_path(root, "config.yaml"))
    (page, page_sha, assets, characters, scene, planned_scene, planned_page,
     used_outfits, spans) = _load_page_context(root, config, page_id, script)
    bounds = panel_bounds(page["grid_layout"])
    warnings = _density_warnings(page, bounds)
    mode = text_mode or (
        "post_overlay" if warnings else page["recommended_text_mode"]
    )
    if mode not in CONFIG_VALUES["default_text_mode"]:
        raise ContractError(f"Invalid text mode: {mode}")
    references, image_hashes = _bind_references(root, assets, characters, scene, used_outfits, previous)
    prompt = _render_prompt(
        config, page, scene, planned_scene, planned_page, assets, characters, used_outfits,
        references, bounds, mode,
    )
    effective_input = {
        "config": config,
        "page": page,
        "source_spans": spans,
        "references": references,
        "context_asset_hashes": image_hashes,
        "assembled_page_prompt": prompt,
    }
    payload = json.dumps(effective_input, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "page_id": page_id,
        "episode_id": page["episode_id"],
        "scene_id": page["scene_id"],
        "grid_layout": page["grid_layout"],
        "aspect_ratio": page["aspect_ratio"],
        "text_mode": mode,
        "density_warnings": warnings,
        "assembled_page_prompt": prompt,
        "references": references,
        "panel_bounds": bounds,
        "page_script_path": (_argument_path(root, script) if script else _document_path(root, f"03_scripts/{page_id}.json")).relative_to(root).as_posix(),
        "page_script_sha256": page_sha,
        "input_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def _write_manifest(project, output, rendered):
    root = Path(project).resolve()
    output_path = _argument_path(root, output)
    if not output_path.is_relative_to(root / "04_output") or output_path.suffix.lower() != ".json":
        raise ContractError("Manifest destination must be a JSON file inside 04_output")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        import hashlib
        previous = output_path.read_bytes()
        if previous == rendered.encode("utf-8"):
            return
        digest = hashlib.sha256(previous).hexdigest()
        revision = output_path.with_name(f"{output_path.stem}.{digest}.previous.json")
        try:
            with revision.open("xb") as backup:
                backup.write(previous)
        except FileExistsError:
            if revision.read_bytes() != previous:
                raise ContractError("Previous manifest backup differs. Choose a new output path.")

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=output_path.parent, delete=False
    ) as temp:
        temp.write(rendered)
    try:
        os.replace(temp.name, output_path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    validate = subcommands.add_parser("validate")
    validate.add_argument("--project", required=True)
    validate.add_argument("--kind", choices=SCHEMA_FILES, required=True)
    validate.add_argument("--page")
    validate.add_argument("--script")
    compile_parser = subcommands.add_parser("compile")
    compile_parser.add_argument("--project", required=True)
    compile_parser.add_argument("--page", required=True)
    compile_parser.add_argument("--script", help="Project-local revised page script")
    compile_parser.add_argument("--previous", help="Project-local accepted continuity image")
    compile_parser.add_argument("--text-mode", choices=sorted(CONFIG_VALUES["default_text_mode"]))
    compile_parser.add_argument("--output", help="Optional manifest JSON within the project's 04_output")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            validate_contract(args.project, args.kind, args.page, script=args.script)
            result = {"kind": args.kind, "valid": True}
            if args.page:
                result["page_id"] = args.page
        else:
            result = compile_page(
                args.project, args.page, script=args.script, previous=args.previous,
                text_mode=args.text_mode
            )
        rendered = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if args.command == "compile" and args.output:
            _write_manifest(args.project, args.output, rendered)
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(rendered)
    except (ContractError, OSError, UnicodeError) as error:
        parser.exit(2, f"Contract error: {error}\n")


if __name__ == "__main__":
    main()
