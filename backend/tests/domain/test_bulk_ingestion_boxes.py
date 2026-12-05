from __future__ import annotations

import pytest

from app.domain.ingestion import (
    InvalidBoxError,
    expand_boxes_with_margins,
    validate_boxes,
)


def test_validate_boxes_accepts_valid_boxes() -> None:
    boxes = [{"x": 10, "y": 20, "width": 30, "height": 40}]
    assert validate_boxes(boxes, 100, 100) == [
        {"boxId": "box-1", "x": 10.0, "y": 20.0, "width": 30.0, "height": 40.0}
    ]


def test_validate_boxes_preserves_box_id() -> None:
    boxes = [{"boxId": "existing", "x": 10, "y": 20, "width": 30, "height": 40}]
    assert validate_boxes(boxes, 100, 100) == [
        {"boxId": "existing", "x": 10.0, "y": 20.0, "width": 30.0, "height": 40.0}
    ]


def test_validate_boxes_rejects_zero_width() -> None:
    with pytest.raises(InvalidBoxError):
        validate_boxes([{"x": 0, "y": 0, "width": 0, "height": 10}], 100, 100)


def test_validate_boxes_rejects_zero_height() -> None:
    with pytest.raises(InvalidBoxError):
        validate_boxes([{"x": 0, "y": 0, "width": 10, "height": 0}], 100, 100)


def test_validate_boxes_rejects_negative_coordinate() -> None:
    with pytest.raises(InvalidBoxError):
        validate_boxes([{"x": -1, "y": 0, "width": 10, "height": 10}], 100, 100)


def test_validate_boxes_rejects_box_exceeding_width() -> None:
    with pytest.raises(InvalidBoxError):
        validate_boxes([{"x": 50, "y": 0, "width": 60, "height": 10}], 100, 100)


def test_validate_boxes_rejects_box_exceeding_height() -> None:
    with pytest.raises(InvalidBoxError):
        validate_boxes([{"x": 0, "y": 90, "width": 10, "height": 20}], 100, 100)


def test_validate_boxes_skips_bounds_when_dimensions_missing() -> None:
    boxes = [{"x": 0, "y": 0, "width": 10, "height": 10}]
    assert validate_boxes(boxes, None, None) == [
        {"boxId": "box-1", "x": 0.0, "y": 0.0, "width": 10.0, "height": 10.0}
    ]


def test_expand_boxes_with_margins_interior_box() -> None:
    # Non-square image so a swapped horizontal/vertical margin multiplier
    # cannot pass (width-based 5% vs height-based 2% differ per axis).
    boxes = [{"boxId": "box-1", "x": 50, "y": 50, "width": 20, "height": 20}]
    assert expand_boxes_with_margins(boxes, 400, 200) == [
        {"boxId": "box-1", "x": 30.0, "y": 46.0, "width": 60.0, "height": 28.0}
    ]


def test_expand_boxes_with_margins_clamps_to_bounds() -> None:
    # A box at the bottom-right edge expands past the image and is clamped.
    boxes = [{"boxId": "box-1", "x": 95, "y": 98, "width": 5, "height": 2}]
    assert expand_boxes_with_margins(boxes, 100, 100) == [
        {"boxId": "box-1", "x": 90.0, "y": 96.0, "width": 10.0, "height": 4.0}
    ]


def test_expand_boxes_with_margins_clamps_at_origin() -> None:
    boxes = [{"boxId": "box-1", "x": 0, "y": 0, "width": 10, "height": 10}]
    assert expand_boxes_with_margins(boxes, 100, 100) == [
        {"boxId": "box-1", "x": 0.0, "y": 0.0, "width": 20.0, "height": 14.0}
    ]


def test_expand_boxes_with_margins_skips_zero_and_missing_dimensions() -> None:
    boxes = [{"boxId": "box-1", "x": 1, "y": 1, "width": 5, "height": 5}]
    assert expand_boxes_with_margins(boxes, 0, 0) == boxes
    assert expand_boxes_with_margins(boxes, None, None) == boxes


def test_expand_boxes_with_margins_matches_frontend_parity_1x1() -> None:
    # 1x1 test images with (0,0,1,1) boxes keep their exact coordinates.
    boxes = [{"boxId": "box-1", "x": 0, "y": 0, "width": 1, "height": 1}]
    assert expand_boxes_with_margins(boxes, 1, 1) == [
        {"boxId": "box-1", "x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
    ]
