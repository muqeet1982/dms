"""Owner, 9 Dec 2026, Stock levels in print, PDF and Excel: "variant sku and item code are same only give me SKU, also no need
for upc, updated at, min stock, bin and bin code"."""
import io

import pytest

from .conftest import seed_basic

pytestmark = pytest.mark.django_db
GONE = {"item_code", "upc", "updated_at", "min_stock", "bin", "bin_code"}


def test_the_stock_file_has_the_sku_alone(api, tenant):
    seed_basic(tenant)
    cols = api.get("/api/v1/inventory/stock/export", {"format": "columns"}).json()["columns"]
    keys = {c["key"] for c in cols}
    assert not GONE & keys and {"variant_name", "variant_sku", "qty_on_hand", "value"} <= keys
    assert {c["key"]: c["label"] for c in cols}["variant_sku"] == "SKU"

    from openpyxl import load_workbook

    r = api.get("/api/v1/inventory/stock/export", {"format": "xlsx"})
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(b"".join(r.streaming_content) if hasattr(r, "streaming_content") else r.content)).active
    heads = [str(c.value or "") for row in ws.iter_rows(max_row=6) for c in row]
    assert "SKU" in heads and not {"Upc", "UPC", "Item Code", "Updated At", "Min Stock", "Bin", "Bin Code"} & set(heads)
    assert api.get("/api/v1/inventory/stock/export", {"format": "pdf"}).status_code == 200


def test_the_stock_file_reads_plain_headings(api, tenant):
    """Owner, 13 Dec 2026: plainer headings in the files — "Product Name", "Unit" — the way the screen reads."""
    seed_basic(tenant)
    labels = {c["key"]: c["label"] for c in api.get("/api/v1/inventory/stock/export", {"format": "columns"}).json()["columns"]}
    assert labels["variant_name"] == "Product Name" and labels["uom"] == "Unit" and labels["warehouse_name"] == "Warehouse"
    assert labels["qty_on_hand"] == "On Hand" and labels["batch_no"] == "Batch"
    head = api.get("/api/v1/inventory/stock/export", {"format": "csv"}).content.decode("utf-8-sig").splitlines()[0]
    assert "Product Name" in head and "Unit" in head and "Variant Name" not in head and "Uom" not in head
