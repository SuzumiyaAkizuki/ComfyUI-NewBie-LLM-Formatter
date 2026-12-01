"""MOSS caption/Layout compiler migrated from DanbooruSearch core/moss_prompt.py."""

import json
import math


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(value, allowed, required, location):
    require(isinstance(value, dict), f"{location} must be an object")
    unknown = value.keys() - allowed
    missing = required - value.keys()
    require(not unknown, f"{location}: unknown fields {sorted(unknown)}")
    require(not missing, f"{location}: missing fields {sorted(missing)}")


def text(value, location, *, allow_blank=False):
    require(isinstance(value, str), f"{location} must be a string")
    if not allow_blank:
        require(bool(value.strip()), f"{location} must be nonempty text")


def strings(value, location):
    require(isinstance(value, list), f"{location} must be an array")
    for index, item in enumerate(value):
        text(item, f"{location}[{index}]")


def centered_box(box, width, height, location):
    require(isinstance(box, list) and len(box) == 4, f"{location} must be [x1,y1,x2,y2]")
    require(
        all(type(v) in (int, float) and math.isfinite(v) for v in box),
        f"{location} must contain four finite numbers",
    )
    x1, y1, x2, y2 = box
    require(x1 < x2 and y1 < y2, f"{location} must have positive width and height")
    require(
        0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height,
        f"{location} exceeds the {width}x{height} canvas",
    )
    # Enclose in pixel edges before centering, as in Echidna generation export.
    result = [
        math.floor(round(y1, 9)) - height // 2,
        math.floor(round(x1, 9)) - width // 2,
        math.ceil(round(y2, 9)) - height // 2,
        math.ceil(round(x2, 9)) - width // 2,
    ]
    require(result[0] < result[2] and result[1] < result[3],
            f"{location} is too small at export precision")
    return result


def validate_layout(draft, *, allow_empty_captions=False, allow_incomplete=False):
    root_fields = {"width", "height", "bbox_coord_space", "bbox_format", "summary", "items"}
    fields(draft, root_fields, root_fields, "Layout draft")
    width, height = draft["width"], draft["height"]
    for name, value in (("width", width), ("height", height)):
        require(type(value) is int and value > 0 and value % 16 == 0,
                f"{name} must be a positive integer multiple of 16")
    require(draft["bbox_coord_space"] == "abs", "Draft bbox_coord_space must be abs")
    require(draft["bbox_format"] == "xyxy", "Draft bbox_format must be xyxy")

    summary = draft["summary"]
    fields(summary, {"caption", "meta", "canvas", "palette"}, {"caption"}, "summary")
    text(summary["caption"], "summary.caption", allow_blank=allow_empty_captions)
    if "canvas" in summary:
        require(summary["canvas"] in ("single", "multi_panel", "collage"),
                "summary.canvas must be single, multi_panel or collage")
    for key in ("meta", "palette"):
        if key in summary:
            strings(summary[key], f"summary.{key}")

    items = draft["items"]
    require(isinstance(items, list), "items must be an array")
    if not allow_incomplete:
        require(bool(items), "items must contain at least one element")
    boxes = []
    for index, item in enumerate(items):
        location = f"items[{index}]"
        fields(item, {"label", "caption", "bbox", "text", "tags", "palette"},
               {"label", "caption", "bbox"}, location)
        require(item["label"] in ("object", "character", "text"),
                f"{location}.label must be object, character or text")
        text(item["caption"], f"{location}.caption", allow_blank=allow_empty_captions)
        if not allow_incomplete and item["label"] == "text":
            require("text" in item, f"{location}: text items require literal text")
        if "text" in item and (not allow_incomplete or item["text"] is not None):
            text(item["text"], f"{location}.text", allow_blank=allow_incomplete)
        for key in ("tags", "palette"):
            if key in item:
                strings(item[key], f"{location}.{key}")
        boxes.append(centered_box(item["bbox"], width, height, f"{location}.bbox"))
    return boxes


def compile_prompt(draft):
    require(isinstance(draft, dict), "Draft must be a JSON object")
    if "caption" in draft:
        fields(draft, {"caption"}, {"caption"}, "Caption draft")
        text(draft["caption"], "caption")
        return draft["caption"]

    boxes = validate_layout(draft)
    compiled_items = [{**item, "bbox": box} for item, box in zip(draft["items"], boxes)]
    result = {"summary": draft["summary"], "items": compiled_items,
              "bbox_coord_space": "abs_centralized", "bbox_format": "yxyx"}
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

