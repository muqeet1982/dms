"""
Ordered against received, purchase order by purchase order (owner, 16 Dec 2026: "need another report where it shows how much
ordered and via po and how much actual received", with searchable PO, supplier and product filters and the usual dates).

Received is what the order's posted receipts (GRNs) took in, matched by product inside the order. Not the order line's own
count: 242 lines of TDN's older receipts are not tied to their order line, and its first order read 3 received of 18,395
when every piece had come. For one product of one order

    Ordered + Extra = Received + Still To Come + Not Coming

Still To Come: the line is open. Not Coming: it was closed short, or its order was. Damaged came and was refused, so it is
not in Received. The dates are the order's; what it received is counted whenever it came.
"""
from collections import defaultdict
from decimal import Decimal

from .scope import many

Z = Decimal("0")
PRODUCT_WISE, PO_WISE = VIEWS = ("Product Wise", "PO Wise")
FULL, PARTLY, NONE_YET, SHORT, MORE = STATUSES = ("Fully Received", "Partly Received", "Not Received Yet", "Received Short", "More Than Ordered")
QTYS = ("qty_ordered", "qty_received", "qty_to_come", "qty_not_coming", "qty_extra", "qty_damaged")


def received_by_product(po_ids):
    """{(po id, variant id): {"got", "damaged", "grns": {number: date}}} from the posted receipts of these orders."""
    from apps.purchasing.models import GoodsReceiptLine

    out = defaultdict(lambda: {"got": Z, "damaged": Z, "short": Z, "grns": {}})
    for l in GoodsReceiptLine.objects.filter(grn__po_id__in=po_ids, grn__status="posted").select_related("grn"):
        r = out[(l.grn.po_id, l.variant_id)]
        r["got"] += l.qty_accepted
        r["damaged"] += l.qty_damaged
        r["short"] += l.qty_short
        if l.qty_accepted or l.qty_damaged:
            r["grns"][l.grn.number] = l.grn.date
    return out


def _status(q):
    if q["qty_extra"] > 0:
        return MORE
    if q["qty_to_come"] > 0:
        return PARTLY if q["qty_received"] > 0 else NONE_YET
    return SHORT if q["qty_not_coming"] > 0 else FULL


def ordered_vs_received(date_from=None, date_to=None, po=None, supplier=None, product=None, warehouse=None, status=None, show=PRODUCT_WISE, **_):
    from apps.catalog.models import ProductVariant
    from apps.purchasing.models import PurchaseOrder

    from .operational import _product_cell, _window

    orders = _window(PurchaseOrder.objects.exclude(status="draft"), "date", date_from, date_to).select_related("supplier", "warehouse")
    for field, value in (("pk__in", many(po)), ("supplier_id__in", many(supplier)), ("warehouse_id", warehouse)):
        if value:
            orders = orders.filter(**{field: value})
    orders = list(orders.prefetch_related("lines").order_by("-date", "-number"))
    came = received_by_product([o.pk for o in orders])
    of_order = defaultdict(set)
    for po_id, variant_id in came:
        of_order[po_id].add(variant_id)
    orders = [o for o in orders if o.status != "cancelled" or of_order[o.pk]]   # a cancelled order nothing came for was never ordered
    only = set(many(product))
    variants = {v.pk: v for v in ProductVariant.all_objects.filter(
        pk__in={l.variant_id for o in orders for l in o.lines.all()} | {v for _o, v in came}).select_related("product")}

    rows = []
    for o in orders:
        ordered, closed = defaultdict(lambda: Z), defaultdict(lambda: True)
        for l in o.lines.all():
            ordered[l.variant_id] += l.qty_ordered
            closed[l.variant_id] = closed[l.variant_id] and (l.closed or o.status == "cancelled")
        mine = []
        for vid in [*ordered, *sorted(of_order[o.pk] - set(ordered), key=str)]:   # what came and was never on the order too
            if only and str(vid) not in only:
                continue
            got = came.get((o.pk, vid)) or {"got": Z, "damaged": Z, "grns": {}}
            want, gap = ordered.get(vid, Z), ordered.get(vid, Z) - got["got"]
            q = {"qty_ordered": want, "qty_received": got["got"], "qty_damaged": got["damaged"], "qty_extra": max(-gap, Z),
                 "qty_to_come": Z if closed[vid] else max(gap, Z), "qty_not_coming": max(gap, Z) if closed[vid] else Z}
            mine.append((vid, q, got["grns"]))
        head = {"date": o.date, "po": o.number, "po_id": str(o.pk), "supplier": o.supplier.name, "warehouse": o.warehouse.name}
        if show == PO_WISE:
            if not mine:
                continue
            q = {k: sum((m[1][k] for m in mine), Z) for k in QTYS}
            groups = [(head, q, {n: d for m in mine for n, d in m[2].items()}, {"products": len(mine)})]
        else:
            groups = []
            for vid, q, grns in mine:
                cell = _product_cell(variants[vid])
                groups.append((head, q, grns, {"name": cell["product"], "item_code": cell["item_code"], "upc": cell["upc"], "codes": cell["codes"]}))
        for h, q, grns, extra in groups:
            said = _status(q)
            if status and said != status:
                continue
            rows.append({**h, **extra, **{k: str(v) for k, v in q.items()}, "received_pct": str((q["qty_received"] * 100 / q["qty_ordered"]).quantize(Decimal("0.01"))) if q["qty_ordered"] else "",
                         "status": said, "received_on": max(grns.values()) if grns else None, "receipts": ", ".join(sorted(grns))})
    middle = ["products"] if show == PO_WISE else ["name"]
    cols = ["date", "po", "supplier", *middle, "qty_ordered", "qty_received", "received_pct", "qty_to_come", "qty_not_coming", "qty_extra", "qty_damaged", "status", "received_on", "receipts", "warehouse"]
    totals = {k: str(sum((Decimal(r[k]) for r in rows), Z)) for k in QTYS}
    out = {"columns": cols, "rows": rows, "totals": {"orders": len({r["po_id"] for r in rows}), **totals}, "column_styles": {"name": "bold"},
           "column_labels": {"date": "PO Date", "po": "PO Number", "supplier": "Supplier", "name": "Product Name", "item_code": "Item Code", "upc": "UPC", "products": "Products",
                             "qty_ordered": "Ordered", "qty_received": "Received", "received_pct": "Received %", "qty_to_come": "Still To Come", "qty_not_coming": "Not Coming",
                             "qty_extra": "Extra", "qty_damaged": "Damaged", "status": "Status", "received_on": "Last Received", "receipts": "Receipts (GRN)", "orders": "Purchase Orders"},
           "links": {"po": {"to": "/app/purchasing/orders/", "id": "po_id"}}}
    if show != PO_WISE:
        at = cols.index("name") + 1
        out.update({"notes": {"name": "codes"}, "export_columns": [*cols[:at], "item_code", "upc", *cols[at:]], "text_columns": ["item_code", "upc"]})
    return out
