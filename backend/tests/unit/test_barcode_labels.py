"""Label PDFs: pages are exactly the chosen size, and custom sizes are validated."""

import re

import pytest

from app.services.barcode_label_service import generate_batch_labels, parse_custom_size

LABEL = {
    "hu_number": "10000011220000000003", "supplier_name": "Test Supplier", "supplier_code": "0000001122",
    "po_number": "2001669024", "material_code": "MAT-1", "qty": 131.0, "box_index": 1, "total_boxes": 2,
}


def _page_inches(pdf: bytes) -> tuple[float, float]:
    w, h = re.search(rb"/MediaBox \[ 0 0 ([\d.]+) ([\d.]+) \]", pdf).groups()
    return round(float(w) / 72, 2), round(float(h) / 72, 2)


@pytest.mark.parametrize("size,inches", [("6x4", (6, 4)), ("4x6", (4, 6)), ("4x3", (4, 3)), ("a4", (8.27, 11.69))])
def test_preset_pages_have_the_exact_size(size, inches):
    pdf = generate_batch_labels([dict(LABEL)], size=size)
    assert _page_inches(pdf) == inches
    assert b"/PrintScaling /None" in pdf  # print at 100%, no "fit to page"


@pytest.mark.parametrize(
    "size,inches",
    [((2, 3, "in"), (2, 3)), ((3, 2, "in"), (3, 2)), ((2, 1, "in"), (2, 1)), ((100, 50, "mm"), (3.94, 1.97)), ((10, 15, "cm"), (3.94, 5.91)), ((12, 12, "in"), (12, 12))],
)
def test_custom_pages_have_the_exact_size(size, inches):
    pdf = generate_batch_labels([dict(LABEL), dict(LABEL)], custom_size=parse_custom_size(*size))
    assert _page_inches(pdf) == inches
    assert len(re.findall(rb"/Type /Page\b(?!s)", pdf)) == 2


@pytest.mark.parametrize("bad", [(0, 0, "in"), (0.5, 3, "in"), (1.5, 1.5, "in"), (13, 4, "in"), (float("nan"), 4, "in"), (4, 6, "px")])
def test_unusable_custom_sizes_are_rejected(bad):
    with pytest.raises(ValueError):
        parse_custom_size(*bad)


def test_smallest_label_accepts_missing_values():
    assert generate_batch_labels([{"hu_number": "1"}], custom_size=parse_custom_size(1, 2, "in")).startswith(b"%PDF")
