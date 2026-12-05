from __future__ import annotations

from typing import Any


class InvalidBoxError(ValueError):
    pass


HORIZONTAL_MARGIN_RATIO = 0.05
VERTICAL_MARGIN_RATIO = 0.02


def expand_boxes_with_margins(
    boxes: list[dict[str, Any]],
    image_width: int | None,
    image_height: int | None,
) -> list[dict[str, Any]]:
    """Expand boxes by image-relative margins, clamped to image bounds.

    Mirrors ``frontend/src/utils/boxGeometry.ts#expandBoxWithMargins`` so
    server-persisted boxes match what clients rendered in #479; expansion is
    skipped for zero or missing dimensions.
    """
    if (
        image_width is None
        or image_height is None
        or image_width <= 0
        or image_height <= 0
    ):
        return list(boxes)

    horizontal_margin = image_width * HORIZONTAL_MARGIN_RATIO
    vertical_margin = image_height * VERTICAL_MARGIN_RATIO

    expanded: list[dict[str, Any]] = []
    for box in boxes:
        x = max(0.0, float(box["x"]) - horizontal_margin)
        y = max(0.0, float(box["y"]) - vertical_margin)
        width = float(box["width"]) + horizontal_margin * 2
        height = float(box["height"]) + vertical_margin * 2
        if x + width > image_width:
            width = image_width - x
        if y + height > image_height:
            height = image_height - y
        expanded.append({**box, "x": x, "y": y, "width": width, "height": height})
    return expanded


def validate_boxes(
    boxes: list[dict[str, Any]],
    image_width: int | None,
    image_height: int | None,
) -> list[dict[str, Any]]:
    """Validate and normalize box payloads.

    Boxes must have positive width/height. If image dimensions are provided,
    every box must fit inside the image bounds.
    """
    validated: list[dict[str, Any]] = []
    for index, box in enumerate(boxes):
        try:
            x = float(box["x"])
            y = float(box["y"])
            width = float(box["width"])
            height = float(box["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidBoxError(f"Box {index} is missing numeric coordinates") from exc

        if width <= 0 or height <= 0:
            raise InvalidBoxError(f"Box {index} must have positive width and height")

        if image_width is not None and image_height is not None:
            if x < 0 or y < 0 or x + width > image_width or y + height > image_height:
                raise InvalidBoxError(f"Box {index} exceeds image bounds")

        box_id = str(box.get("boxId") or f"box-{index + 1}")
        validated.append(
            {"boxId": box_id, "x": x, "y": y, "width": width, "height": height}
        )
    return validated
