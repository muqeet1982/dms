"""
Fold a batch whose number is the product's own Item Code, SKU or UPC back into the product's stock with no batch.

Owner, 13 Dec 2026: Air Wax (27468) showed twice on Stock levels. TDN-GRN-00010 had 27468 typed in the Batch box,
so 6 pcs sat in a "batch 27468" beside the 8 with no batch; 13 products carried the same slip. The owner's yes:
merge them so each product shows once (and StockService.refuse_code_as_batch stops a new one).

Fixed in place: every movement, document line, reservation and alert that named the batch now names none, the
batch's stock row is added into the no-batch row of the same warehouse and bin, the receipt line's typed batch
number is cleared, and the batch itself is deleted. Quantities never change, only the batch label.

Safe by default: prints the plan and rolls back unless --commit is given. Always one transaction.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core.tenancy import tenant_context
from apps.inventory.models import Batch, StockLevel
from apps.platform.models import Tenant
from apps.purchasing.models import GoodsReceiptLine


def code_batches(tenant_id):
    """The tenant's batches whose number is the product's Item Code, SKU or UPC (case and spaces ignored)."""
    out = []
    for b in Batch.all_objects.filter(tenant_id=tenant_id).select_related("variant__product"):
        typed = (b.batch_no or "").strip().lower()
        codes = {str(c).strip().lower() for c in (b.variant.product.item_code, b.variant.sku, b.variant.product.upc) if c}
        if typed and typed in codes:
            out.append(b)
    return out


def merge_batch(b):
    """Move everything off batch `b` onto "no batch", then delete it. Returns what was touched."""
    touched = {"levels": []}
    for lv in StockLevel.all_objects.filter(tenant_id=b.tenant_id, batch=b).select_related("warehouse"):
        into = (StockLevel.all_objects.filter(tenant_id=b.tenant_id, warehouse_id=lv.warehouse_id, bin_id=lv.bin_id,
                                              variant_id=lv.variant_id, batch__isnull=True).order_by("created_at").first())
        touched["levels"].append((lv.warehouse.name, lv.qty_on_hand, into.qty_on_hand if into else None))
        if into is None:
            lv.batch = None
            lv.save(update_fields=["batch"])
            continue
        a, c = into.qty_on_hand, lv.qty_on_hand
        if a > 0 and c > 0:
            into.avg_cost = ((a * into.avg_cost + c * lv.avg_cost) / (a + c)).quantize(Decimal("0.0001"))
        elif c > 0:
            into.avg_cost = lv.avg_cost
        into.qty_on_hand = a + c
        into.qty_reserved = into.qty_reserved + lv.qty_reserved
        into.save(update_fields=["qty_on_hand", "qty_reserved", "avg_cost"])
        lv.delete()
    # the receipt said "batch 27468": clear what was typed, or an edit of that receipt would bring it back
    touched["grn_lines"] = GoodsReceiptLine._base_manager.filter(variant_id=b.variant_id, batch_no=b.batch_no).update(batch_no="")
    # include_hidden: most links to a batch are related_name="+", which related_objects leaves out
    for rel in (f for f in Batch._meta.get_fields(include_hidden=True) if f.auto_created and not f.concrete):
        if rel.related_model is StockLevel:
            continue
        name = rel.field.name
        n = rel.related_model._base_manager.filter(**{name: b}).update(**{name: None})
        if n:
            touched[rel.related_model.__name__] = n
    b.delete()
    return touched


class Command(BaseCommand):
    help = "Merge batches numbered with the product's own Item Code/SKU/UPC into its no-batch stock (dry-run unless --commit)."

    def add_arguments(self, parser):
        parser.add_argument("tenant", help="Tenant slug")
        parser.add_argument("--commit", action="store_true", help="Persist the changes (otherwise dry-run)")

    def handle(self, *args, **opts):
        tenant = Tenant.objects.filter(slug=opts["tenant"]).first()
        if tenant is None:
            raise CommandError(f"No tenant with slug {opts['tenant']!r}")
        with tenant_context(tenant, None), transaction.atomic():
            bad = code_batches(tenant.id)
            for b in bad:
                name, no = b.variant.name, b.batch_no
                t = merge_batch(b)
                self.stdout.write(f"{name} — batch {no}: " + "; ".join(
                    [f"{w}: {q} added to {'no-batch ' + str(i) if i is not None else 'a new no-batch row'}" for w, q, i in t.pop("levels")]
                    + [f"{k} {v}" for k, v in t.items() if v]))
            self.stdout.write(f"{len(bad)} batch(es) merged.")
            if not opts["commit"]:
                transaction.set_rollback(True)
                self.stdout.write("DRY RUN — rolled back. Add --commit to keep it.")
