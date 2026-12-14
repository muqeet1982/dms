"""
Stock issued from a warehouse and not delivered yet (owner, 14 Dec 2026: NO. 7.31 MEDIUM GOLDEN BLOND showed 0 while 36
sat in the warehouse: "it should say stock available 0 but issued but not delivered yet 37"). These are the delivery notes'
lines whose goods have left the warehouse ledger (stock_out_done) and are not with the shop yet: pending, issued, or out
for delivery. The dashboard's Out for delivery counts the same lines. The stock screens show the figure beside Available,
and clicking it opens every order behind it (`detail`).
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import F, Sum
from django.utils import timezone

AWAITING_STATUSES = ("pending", "loaded", "dispatched")


def awaiting_lines(variant=None, warehouse=None, batch=None, warehouses=None):
    """The lines. `batch="none"` is the stock with no batch number; `warehouses` limits to a login's warehouses."""
    from .models import DeliveryNoteLine

    qs = DeliveryNoteLine.objects.filter(delivery_note__stock_out_done=True, delivery_note__status__in=AWAITING_STATUSES, qty_loaded__gt=0)
    if variant:
        qs = qs.filter(variant_id=variant)
    if warehouse:
        qs = qs.filter(delivery_note__warehouse_id=warehouse)
    if warehouses is not None:
        qs = qs.filter(delivery_note__warehouse_id__in=warehouses)
    if batch == "none":
        qs = qs.filter(batch__isnull=True)
    elif batch:
        qs = qs.filter(batch_id=batch)
    return qs


def by_variant(warehouse=None, warehouses=None):
    """{variant_id: pieces}"""
    return {r["variant_id"]: r["q"] or Decimal("0") for r in
            awaiting_lines(warehouse=warehouse, warehouses=warehouses).values("variant_id").annotate(q=Sum("qty_loaded"))}


def by_level(warehouse=None, warehouses=None):
    """
    {stock level id: pieces} — each warehouse × product × batch's figure on one of its stock rows (the one with no bin
    first), so a list of stock rows counts it once. A batch with no row left falls to the product's no-batch row there.
    """
    from apps.inventory.models import StockLevel

    keys = defaultdict(Decimal)
    for r in awaiting_lines(warehouse=warehouse, warehouses=warehouses).values(w=F("delivery_note__warehouse_id"), v=F("variant_id"), b=F("batch_id")).annotate(q=Sum("qty_loaded")):
        keys[(r["w"], r["v"], r["b"])] += r["q"] or Decimal("0")
    if not keys:
        return {}
    exact, anyrow = {}, {}
    rows = StockLevel.objects.filter(variant_id__in={v for _, v, _ in keys}, warehouse_id__in={w for w, _, _ in keys}).order_by(F("bin").asc(nulls_first=True), "created_at")
    for pk, w, v, b in rows.values_list("pk", "warehouse_id", "variant_id", "batch_id"):
        exact.setdefault((w, v, b), pk)
        anyrow.setdefault((w, v), pk)
    out = defaultdict(Decimal)
    for (w, v, b), q in keys.items():
        pk = exact.get((w, v, b)) or exact.get((w, v, None)) or anyrow.get((w, v))
        if pk:
            out[pk] += q
    return dict(out)


def detail(variant=None, warehouse=None, batch=None, warehouses=None):
    """Every delivery note behind the figure, oldest issue first: the order, the shop, the load form, the invoice, the trip."""
    from apps.sales.models import SalesInvoice

    lines = (awaiting_lines(variant, warehouse, batch, warehouses)
             .select_related("variant__product", "batch", "delivery_note__order__rep", "delivery_note__customer", "delivery_note__warehouse",
                             "delivery_note__picklist", "delivery_note__trip", "delivery_note__trip__driver"))
    notes = {}
    for l in lines:
        dn = l.delivery_note
        key = (dn.pk, l.variant_id)
        if key not in notes:
            pl, o, trip = dn.picklist, dn.order, dn.trip
            issued = timezone.localtime(pl.issued_at) if pl and pl.issued_at else timezone.localtime(dn.created_at)
            notes[key] = {
                "issued_at": issued.isoformat(), "days_waiting": (timezone.localdate() - issued.date()).days,
                "product": l.variant.name, "item_code": l.variant.product.item_code or l.variant.sku, "variant_id": str(l.variant_id),
                "warehouse": dn.warehouse.name, "batches": set(), "qty": Decimal("0"),
                "order_id": str(o.pk), "order": o.number, "order_status": o.get_status_display(), "payment_mode": (o.payment_mode or "").title(),
                "customer": dn.customer.name, "customer_id": str(dn.customer_id), "sale_person": o.rep.name if o.rep_id else "",
                "load_form_id": str(pl.pk) if pl else None, "load_form": pl.number if pl else "", "load_form_status": pl.get_status_display() if pl else "",
                "delivery_note_id": str(dn.pk), "delivery_note": dn.number, "delivery_status": dn.get_status_display(),
                "trip_id": str(trip.pk) if trip else None, "trip": trip.number if trip else "", "trip_status": trip.get_status_display() if trip else "",
                "driver": trip.driver.name if trip and trip.driver_id else "",
            }
        notes[key]["qty"] += l.qty_loaded
        notes[key]["batches"].add(l.batch.batch_no if l.batch_id else "")
    invoices = {}
    for inv in SalesInvoice.objects.filter(order_id__in={n["order_id"] for n in notes.values()}).exclude(status="cancelled").order_by("created_at"):
        invoices.setdefault(str(inv.order_id), inv)
    rows = []
    for n in sorted(notes.values(), key=lambda n: n["issued_at"]):
        inv = invoices.get(n["order_id"])
        n.update(batch=", ".join(sorted(b for b in n.pop("batches") if b)), qty=str(n["qty"]),
                 invoice_id=str(inv.pk) if inv else None, invoice=inv.number if inv else "", invoice_status=inv.get_status_display() if inv else "",
                 invoice_total=str(inv.total) if inv else None, invoice_due=str(inv.total - inv.paid_amount) if inv else None)
        rows.append(n)
    return {"rows": rows, "total": str(sum((Decimal(r["qty"]) for r in rows), Decimal("0"))), "orders": len({r["order_id"] for r in rows})}
