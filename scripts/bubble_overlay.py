"""Render exact, editable lettering on a visually checked clean comic page."""

from __future__ import annotations

import argparse
from itertools import combinations
import math
import os
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

from fontTools.ttLib import TTFont, TTLibError
from PIL import Image, ImageDraw, ImageFont

from qa_inspector import (
    aspect_matches, bounds_by_bubble, bounds_by_panel, contains, image_size,
    intersection, read_json, read_page_script, rectangle, sha256_file, validate_report,
)


DEFAULT_FONT = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "NotoSansCJKsc-Regular.otf"
INK = "#17181b"
PAPER = "#ffffff"
SFX = "#912e25"
NO_LINE_START = "，。！？；：、）》】」』〉〕…"


def clean_geometry(page, observations, candidate_digest, report, script_digest, text_mode):
    if not isinstance(observations, dict) or observations.get("clean_plate") is not True:
        raise ValueError("observations must explicitly certify a visually checked clean_plate")
    if observations.get("candidate_sha256") != candidate_digest:
        raise ValueError("clean geometry is bound to a different candidate PNG")
    if report is not None:
        validate_report(report)
        if report["decision"] != "TEXT_FIX_ONLY" or report["page_id"] != page["page_id"]:
            raise ValueError("QA report must authorize a text-only fix for this page")
        if report["page_script_sha256"] != script_digest:
            raise ValueError("QA report is for a different version of the page script")
        source_digest = observations.get("source_candidate_sha256")
        if source_digest != report["candidate_sha256"] or source_digest == candidate_digest:
            raise ValueError("clean plate needs a distinct source candidate matching the QA report")
    elif text_mode != "post_overlay":
        raise ValueError("native text pages need a TEXT_FIX_ONLY QA report before overlay")

    panels = bounds_by_panel(observations.get("panel_rects"))
    slots = bounds_by_bubble(observations.get("bubbles"))
    protected_records = observations.get("protected_regions", [])
    if not isinstance(protected_records, list):
        raise ValueError("protected_regions must be an array")
    protected = []
    for entry in protected_records:
        if not isinstance(entry, dict) or entry.get("panel_index") not in panels:
            raise ValueError("a protected region needs a valid panel_index")
        bounds = rectangle(entry.get("bounds"), "protected region")
        if not contains(panels[entry["panel_index"]], bounds):
            raise ValueError("protected region lies outside its panel")
        protected.append(bounds)

    required_panels = {panel["panel_index"] for panel in page["panels"]}
    if required_panels != panels.keys() or any(intersection(a, b) > 1e-8 for a, b in combinations(panels.values(), 2)):
        raise ValueError("clean geometry must contain every page panel with separated bounds")

    expected = [
        (panel["panel_index"], bubble) for panel in page["panels"] for bubble in panel["bubbles"]
    ]
    if {bubble["id"] for _, bubble in expected} != slots.keys():
        raise ValueError("clean geometry needs exactly one position for each scripted bubble")

    placements = []
    for index, bubble in expected:
        identifier = bubble["id"]
        slot = slots[identifier]
        bounds = slot["bounds"]
        tail = slot.get("tail_target")
        if slot["panel_index"] != index or not contains(panels[index], bounds):
            raise ValueError(f"bubble {identifier} lies outside its observed script panel")
        if (tail is None) != (bubble["tail_target"] is None):
            raise ValueError(f"bubble {identifier} requires the scripted tail type")
        if tail is not None and not contains(panels[index], [*tail, 0, 0]):
            raise ValueError(f"bubble {identifier} tail lies outside its observed panel")
        if any(intersection(bounds, region) > 1e-8 for region in protected):
            raise ValueError(f"bubble {identifier} would cover a protected region")
        placements.append((bubble, bounds, tail))
    if any(intersection(a[1], b[1]) > 1e-8 for a, b in combinations(placements, 2)):
        raise ValueError("bubble rectangles overlap")
    return placements, protected


def font_coverage(path, placements):
    with TTFont(path, fontNumber=0) as face:
        cmap = face.getBestCmap() or {}
        missing = sorted({
            char for bubble, _, _ in placements for char in bubble["text"]
            if not char.isspace() and ord(char) not in cmap
        })
    if missing:
        glyphs = ", ".join(f"{char} (U+{ord(char):04X})" for char in missing)
        raise ValueError(f"font lacks required glyphs: {glyphs}")
    return ImageFont.truetype(str(path), 20).getname()[0]


def wrap_lines(text, font, available_width):
    lines = []
    for paragraph in text.replace("\r\n", "\n").split("\n"):
        if not paragraph:
            lines.append("")
            continue
        start = 0
        while start < len(paragraph):
            end = start
            while end < len(paragraph) and font.getlength(paragraph[start:end + 1]) <= available_width:
                end += 1
            if end < len(paragraph) and paragraph[end] in NO_LINE_START:
                while end > start and paragraph[end] in NO_LINE_START:
                    end -= 1
            if end == start:
                return None
            lines.append(paragraph[start:end])
            start = end
    return lines


def fit_text(text, box, bubble_type, font_path, page_width):
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    width_fraction, height_fraction = (0.61, 0.62) if bubble_type in ("speech", "thought", "shout") else (0.87, 0.77)
    available_width = int(width * width_fraction)
    available_height = int(height * height_fraction)
    minimum = max(13, math.ceil(page_width * 0.025))
    for number in range(min(available_height, math.ceil(page_width * 0.07)), minimum - 1, -1):
        font = ImageFont.truetype(str(font_path), number)
        lines = wrap_lines(text, font, available_width)
        if lines is None:
            continue
        ascent, descent = font.getmetrics()
        line_spacing = round(number * 1.26)
        occupied = ascent + descent + (len(lines) - 1) * line_spacing
        if occupied <= available_height:
            middle = (left + right) / 2
            initial_baseline = (top + bottom - occupied) / 2 + ascent
            return font, [(middle, initial_baseline + line_index * line_spacing, line)
                          for line_index, line in enumerate(lines)]
    raise ValueError(f"safe region too small to render {text!r} at readable size")


def pixel_box(bounds, size):
    x, y, width, height = bounds
    columns, rows = size
    return (
        math.ceil(x * columns), math.ceil(y * rows),
        math.floor((x + width) * columns) - 1, math.floor((y + height) * rows) - 1,
    )


def tail_triangle(box, target):
    left, top, right, bottom = box
    center_x, center_y = (left + right) / 2, (top + bottom) / 2
    width, height = right - left, bottom - top
    delta_x, delta_y = target[0] - center_x, target[1] - center_y
    if left <= target[0] <= right and top <= target[1] <= bottom:
        raise ValueError("bubble tail_target must lie outside its body")
    if abs(delta_x / width) >= abs(delta_y / height):
        base_x = center_x + math.copysign(width * 0.42, delta_x)
        base_y = center_y + max(-height * 0.14, min(height * 0.14, delta_y * 0.16))
        return [(base_x, base_y - height * 0.1), target, (base_x, base_y + height * 0.1)]
    base_x = center_x + max(-width * 0.14, min(width * 0.14, delta_x * 0.16))
    base_y = center_y + math.copysign(height * 0.42, delta_y)
    return [(base_x - width * 0.1, base_y), target, (base_x + width * 0.1, base_y)]


def verify_tail(points, size, obstacles):
    columns, rows = size
    all_x, all_y = [p[0] for p in points], [p[1] for p in points]
    x, y = min(all_x) / columns, min(all_y) / rows
    envelope = [x, y, max(all_x) / columns - x, max(all_y) / rows - y]
    if any(intersection(envelope, rect) > 1e-8 for rect in obstacles):
        raise ValueError("a bubble tail would cross protected artwork or another bubble")


def number(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def polygon(draw, svg, points, stroke):
    raster_points = [(round(x), round(y)) for x, y in points]
    draw.polygon(raster_points, fill=PAPER, outline=INK, width=stroke)
    ET.SubElement(svg, "polygon", {
        "points": " ".join(f"{number(x)},{number(y)}" for x, y in points),
        "fill": PAPER, "stroke": INK, "stroke-width": str(stroke),
        "stroke-linejoin": "round",
    })


def draw_body(draw, svg, box, bubble_type, stroke):
    left, top, right, bottom = box
    rx, ry = (right - left) / 2, (bottom - top) / 2
    cx, cy = left + rx, top + ry
    if bubble_type == "sfx":
        return
    if bubble_type == "shout":
        points = []
        for index in range(32):
            angle = index * math.tau / 32
            depth = 1 if index % 2 == 0 else 0.86
            points.append((cx + rx * depth * math.cos(angle), cy + ry * depth * math.sin(angle)))
        polygon(draw, svg, points, stroke)
        return
    colors = {"fill": PAPER, "stroke": INK, "stroke-width": str(stroke)}
    if bubble_type == "caption":
        draw.rectangle(box, fill=PAPER, outline=INK, width=stroke)
        ET.SubElement(svg, "rect", {
            **colors, "x": str(left), "y": str(top), "width": str(right - left), "height": str(bottom - top),
        })
        return
    draw.ellipse(box, fill=PAPER, outline=None if bubble_type == "thought" else INK, width=stroke)
    if bubble_type == "thought":
        for angle in range(0, 360, 24):
            draw.arc(box, angle, angle + 15, fill=INK, width=stroke)
        colors["stroke-dasharray"] = f"{stroke * 4} {stroke * 2}"
    ET.SubElement(svg, "ellipse", {
        **colors, "cx": number(cx), "cy": number(cy), "rx": number(rx), "ry": number(ry),
    })


def make_lettering(image, placements, protected, font_path):
    width, height = image.size
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "width": str(width), "height": str(height),
        "viewBox": f"0 0 {width} {height}",
    })
    draw = ImageDraw.Draw(image)
    family = font_coverage(font_path, placements)
    stroke = max(2, round(width / 360))
    for index, (bubble, bounds, tail) in enumerate(placements):
        group = ET.SubElement(svg, "g", {"data-bubble-id": bubble["id"]})
        box = pixel_box(bounds, image.size)
        kind, text = bubble["bubble_type"], bubble["text"]
        font, lines = fit_text(text, box, kind, font_path, width)
        if tail:
            target = [tail[0] * width, tail[1] * height]
            points = tail_triangle(box, target)
            other_bubbles = [item[1] for i, item in enumerate(placements) if i != index]
            verify_tail(points, image.size, [*protected, *other_bubbles])
            polygon(draw, group, points, stroke)
        draw_body(draw, group, box, kind, stroke)
        fill = SFX if kind == "sfx" else INK
        text_style = {"fill": fill, "font-size": str(font.size), "font-family": family, "text-anchor": "middle"}
        if kind == "sfx":
            text_style.update({"stroke": PAPER, "stroke-width": str(stroke), "paint-order": "stroke"})
        for x, baseline, line in lines:
            draw.text((x, baseline), line, fill=fill, font=font, anchor="ms",
                      stroke_width=stroke if kind == "sfx" else 0, stroke_fill=PAPER)
            element = ET.SubElement(group, "text", {**text_style, "x": number(x), "y": number(baseline)})
            element.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            element.text = line
    return svg


def save_outputs(image, svg, output, svg_output):
    output.parent.mkdir(parents=True, exist_ok=True)
    svg_output.parent.mkdir(parents=True, exist_ok=True)
    png_temp = svg_temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
            png_temp = Path(handle.name)
            image.save(handle, format="PNG")
        with tempfile.NamedTemporaryFile(dir=svg_output.parent, delete=False) as handle:
            svg_temp = Path(handle.name)
            ET.ElementTree(svg).write(handle, encoding="utf-8", xml_declaration=True)
        os.replace(svg_temp, svg_output)
        os.replace(png_temp, output)
    finally:
        for path in (png_temp, svg_temp):
            if path is not None:
                path.unlink(missing_ok=True)


def apply(args):
    svg_output = args.svg or args.output.with_suffix(".svg")
    candidates = [args.page_script, args.candidate, args.observations, args.qa_report, args.font, args.compiled]
    inputs = {path.resolve() for path in candidates if path is not None}
    outputs = {args.output.resolve(), svg_output.resolve()}
    if outputs & inputs or len(outputs) != 2:
        raise ValueError("PNG and SVG outputs must be distinct from all inputs")
    if args.output.suffix.lower() != ".png" or svg_output.suffix.lower() != ".svg":
        raise ValueError("use .png and .svg for the respective outputs")
    page, script_digest = read_page_script(args.page_script)
    text_mode = page["recommended_text_mode"]
    if args.compiled:
        compiled = read_json(args.compiled)
        if (compiled.get("page_id") != page["page_id"]
                or compiled.get("page_script_sha256") != script_digest
                or compiled.get("aspect_ratio") != page["aspect_ratio"]):
            raise ValueError("compiled manifest does not match this page script")
        text_mode = compiled["text_mode"]
    if not aspect_matches(image_size(args.candidate), page["aspect_ratio"]):
        raise ValueError("clean plate has the wrong aspect ratio")
    observations = read_json(args.observations)
    report = read_json(args.qa_report) if args.qa_report else None
    placements, protected = clean_geometry(
        page, observations, sha256_file(args.candidate), report, script_digest, text_mode,
    )
    with Image.open(args.candidate) as clean:
        bands = clean.getbands()
        mode = "RGBA" if "A" in bands or "transparency" in clean.info else "RGB"
        image = clean.convert(mode)
    svg = make_lettering(image, placements, protected, args.font)
    save_outputs(image, svg, args.output, svg_output)
    return svg_output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True).add_parser("apply")
    command.add_argument("--page-script", type=Path, required=True)
    command.add_argument("--candidate", type=Path, required=True)
    command.add_argument("--observations", type=Path, required=True)
    command.add_argument("--qa-report", type=Path)
    command.add_argument("--compiled", type=Path)
    command.add_argument("--font", type=Path, default=DEFAULT_FONT)
    command.add_argument("--output", type=Path, required=True)
    command.add_argument("--svg", type=Path)
    args = parser.parse_args()
    try:
        svg_output = apply(args)
    except (OSError, ValueError, KeyError, TTLibError, Image.DecompressionBombError) as error:
        parser.exit(2, f"Lettering error: {error}\n")
    print(f"Lettered PNG {args.output}\nEditable SVG {svg_output}")


if __name__ == "__main__":
    main()
