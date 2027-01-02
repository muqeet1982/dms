import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.audit import AuditService
from apps.core.events import emit
from apps.core.exceptions import DomainError
from apps.core.numbering import derived_base, derived_number, next_number, renumber
from apps.core.tenancy import get_current_tenant, get_current_user
from apps.inventory.services import StockService
from apps.sales.models import SalesOrder, StockReservation

from .models import DeliveryNote, DeliveryNoteLine, DeliveryTrip, PickList, PickListLine, VehicleLog

Q4 = Decimal("0.0001")


class PickListService:
    @staticmethod
    def plan(*, warehouse, order, quantities=None):
        """
        The lines a load form for this order would carry, nothing written (owner, 12 Nov 2026: "when click on create load
        form ... i should create load form not when click"): per order line what is still to issue — or `quantities`
        {order_line_id: qty}, never more — spread over batches first-expiry-first, the rest on a line of no batch.
        """
        from apps.sales.models import SalesInvoice
        from apps.sales.services import CreditNoteService

        # a cancelled delivery note's posted invoice still bills its goods: issued again, they would be billed twice
        for inv in SalesInvoice.objects.filter(order=order, delivery_note__status="cancelled").exclude(status__in=("draft", "cancelled")).select_related("delivery_note"):
            if not CreditNoteService.fully_returned(inv):
                raise DomainError(f"{inv.delivery_note.number} was cancelled and {inv.number} still bills its goods — raise the credit note on {inv.number} first.",
                                  code="awaiting_credit_note")
        tenant = get_current_tenant()
        out = []
        for line in order.lines.select_related("variant"):
            pending = line.qty_ordered + line.free_qty - line.qty_dispatched - line.qty_closed
            qty = pending
            if quantities is not None and str(line.pk) in quantities:
                qty = Decimal(str(quantities[str(line.pk)] or 0))
                if qty < 0:
                    raise DomainError(f"{line.variant.name}: the quantity cannot be negative.")
                if qty > pending:
                    raise DomainError(f"{line.variant.name}: {qty:g} asked but the order has only {pending:g} pending.")
            if qty <= 0:
                continue
            plan, short = StockService.fefo_batches(line.variant, warehouse, qty, order.customer.min_shelf_life_days or tenant.setting("min_shelf_life_days"))
            for batch, q, bin in plan:
                out.append({"order_line": line, "variant": line.variant, "batch": batch, "bin": bin, "qty": q, "pending": pending})
            if short > 0:
                out.append({"order_line": line, "variant": line.variant, "batch": None, "bin": None, "qty": short, "pending": pending})
        return out

    @staticmethod
    @transaction.atomic
    def create(*, warehouse, orders, notes="", quantities=None):
        orders = list(orders)
        # one load form, one order, numbered after it (owner, 5 Nov 2026: "only limit one its own order that is it")
        if len(orders) > 1:
            raise DomainError("A load form is for one order — make one for each.", code="one_order_per_load_form")
        # a partly delivered order's balance goes out on a form of its own (owner, 5 Nov 2026: no load form, no delivery)
        orders = [o for o in orders if o.status in ("confirmed", "partially_delivered") and o.warehouse_id == warehouse.pk]
        if not orders:
            raise DomainError("Select a confirmed order from this warehouse.")
        # one live load form per order. An order stays "confirmed" until its stock is issued, so it could be picked again
        # on Load forms → New, or twice by a double click: TDN-PL-00132, 00155 and 00158 each came out twice (4 Nov 2026).
        # The lock makes a second click wait for the first to finish, then find its form.
        list(SalesOrder.objects.select_for_update().filter(pk__in=[o.pk for o in orders]).order_by("pk").values_list("pk", flat=True))
        held = PickListService.forms_holding(orders)
        if held:
            words = "; ".join(f"{', '.join(sorted(nums))} {'is' if len(nums) == 1 else 'are'} already on load form {form.number}" for form, nums in held.items())
            raise DomainError(f"{words}.", code="duplicate", errors={"picklist": [str(form.pk) for form in held]})
        # an order whose form was cancelled (edited, or cancelled by hand) gets that same form back, so its number never
        # grows a "-2"; the audit log keeps what happened to it
        pl = next((f for f in PickList.objects.filter(orders=orders[0], status="cancelled").order_by("created_at") if f.orders.count() == 1), None)
        if pl is None:
            pl = PickList.objects.create(number=derived_number(orders[0].number, "pick_list", PickList), warehouse=warehouse, notes=notes)
        else:
            pl.lines.all().delete()
            pl.warehouse, pl.notes, pl.status = warehouse, notes, "open"
            pl.picker = pl.sent_by = pl.issued_by = pl.sent_at = pl.issued_at = pl.picked_at = None
            pl.save()
        pl.orders.set(orders)
        for o in orders:
            for p in PickListService.plan(warehouse=warehouse, order=o, quantities=quantities):
                PickListLine.objects.create(picklist=pl, order_line=p["order_line"], variant=p["variant"], batch=p["batch"], bin=p["bin"], qty_to_pick=p["qty"])
        if not pl.lines.exists():
            raise DomainError(f"{orders[0].number} has nothing left to issue.", code="nothing_to_issue")
        AuditService.log("created", pl, after={"orders": [o.number for o in orders]})
        return pl

    @staticmethod
    def forms_holding(orders):
        """{live load form: order numbers} — the forms still carrying goods for these orders."""
        held = {}
        for line in PickListLine.objects.filter(order_line__order__in=orders).exclude(picklist__status="cancelled").select_related("picklist", "order_line__order"):
            # what an issued form carried has been delivered or came back, so it does not hold a partly delivered order's balance
            if line.order_line.order.status == "partially_delivered" and line.picklist.status in ("issued", "partially_issued"):
                continue
            held.setdefault(line.picklist, set()).add(line.order_line.order.number)
        return held

    @staticmethod
    @transaction.atomic
    def cancel(pl, reason=""):
        """
        Take back a load form nothing has left the warehouse on (owner, 5 Nov 2026). No stock moves — stock only leaves at
        issue — so its orders are simply free for another load form. Its lines and orders stay on it as the record.
        """
        if pl.status == "cancelled":
            raise DomainError("This load form is already cancelled.")
        if pl.status in ("issued", "partially_issued") or pl.delivery_notes.filter(stock_out_done=True).exists():
            raise DomainError("Stock has already left on this load form, so it cannot be cancelled.", code="already_issued")
        if pl.trips.exclude(status="cancelled").exists():
            raise DomainError("This load form is on a dispatch — cancel the dispatch first.", code="on_trip")
        before = pl.status
        pl.status = "cancelled"
        pl.save(update_fields=["status", "updated_at"])
        AuditService.log("status.cancelled", pl, before={"status": before}, after={"reason": reason})
        return pl

    @staticmethod
    @transaction.atomic
    def update_lines(pl, lines, notes=None):
        """
        Correct a load form BEFORE it goes to the warehouse (owner, 27 Oct 2026: "i need to create load form and
        save it" — created, seen, edited, saved, and only then sent). lines: [{line_id, qty_to_pick}]; 0 takes the
        line off. A line can ask for at most what its order line still has pending, counting the form's other
        lines for the same order line (two batches of one item).
        """
        if pl.status != "open":
            raise DomainError("This load form has already gone to the warehouse — it can no longer be edited.", code="not_open")
        by_id = {str(l.pk): l for l in pl.lines.select_related("order_line", "variant")}
        for row in lines or []:
            line = by_id.get(str(row.get("line_id")))
            if line is None:
                raise DomainError("That line is not on this load form.")
            try:
                qty = Decimal(str(row.get("qty_to_pick", line.qty_to_pick) or 0))
            except ArithmeticError:
                raise DomainError(f"{line.variant.name}: the quantity must be a number.")
            if qty < 0:
                raise DomainError(f"{line.variant.name}: the quantity cannot be negative.")
            line.qty_to_pick = qty
        for line in by_id.values():
            ol = line.order_line
            if ol is None:
                continue
            pending = ol.qty_ordered + ol.free_qty - ol.qty_dispatched - ol.qty_closed
            asked = sum((x.qty_to_pick for x in by_id.values() if x.order_line_id == ol.pk), Decimal("0"))
            if asked > pending:
                raise DomainError(f"{line.variant.name}: {asked:g} asked but the order has only {pending:g} pending.")
        kept = [l for l in by_id.values() if l.qty_to_pick > 0]
        if not kept:
            raise DomainError("A load form needs at least one line — cancel the order's load form instead of emptying it.")
        for line in by_id.values():
            if line.qty_to_pick > 0:
                line.save(update_fields=["qty_to_pick"])
            else:
                line.delete()
        if notes is not None:
            pl.notes = notes
        pl.save(update_fields=["notes", "updated_at"])
        AuditService.log("load_form.edited", pl, after={"lines": [{"item": l.variant.name, "qty": str(l.qty_to_pick)} for l in kept]})
        return pl

    @staticmethod
    @transaction.atomic
    def record_picks(pl, picks):
        """picks: [{line_id, qty_picked, batch?, scanned?}]"""
        if pl.status == "picked":
            raise DomainError("Pick list already completed.")
        if pl.status == "cancelled":
            raise DomainError("This load form was cancelled.")
        if pl.status == "open":
            PickListService.send(pl)   # picking it is the warehouse having it
        from apps.inventory.models import Batch

        pl.status = "picking"
        pl.picker = pl.picker or get_current_user()
        for p in picks:
            line = pl.lines.get(pk=p["line_id"])
            line.qty_picked = Decimal(p["qty_picked"])
            if p.get("batch"):
                line.batch = Batch.objects.filter(pk=p["batch"]).first()
            if p.get("scanned"):
                line.scanned_at = timezone.now()
            line.save()
        pl.save(update_fields=["status", "picker", "updated_at"])
        return pl

    @staticmethod
    @transaction.atomic
    def scans(pl, scans):
        """Batch endpoint for scanner mode: [{code, qty}] → increments matching lines."""
        from apps.catalog.services import BarcodeParser

        if pl.status == "cancelled":
            raise DomainError("This load form was cancelled.")
        if pl.status == "open":
            PickListService.send(pl)

        for s in scans:
            hit = BarcodeParser.parse(s["code"])
            variant, batch = hit["variant"], hit["batch"]
            # one scan of a carton label picks the whole carton, as it does on receiving
            qty = Decimal(str(s.get("qty", 1))) * hit["qty_per_scan"]
            line = pl.lines.filter(variant=variant, batch=batch).first() if batch else None
            if line is None:
                line = pl.lines.filter(variant=variant).order_by("qty_picked").first()
            if line is None:
                raise DomainError(f"{variant.name} is not on this pick list.")
            line.qty_picked += qty
            if batch and line.batch_id is None:
                line.batch = batch
            line.scanned_at = timezone.now()
            line.save()
        pl.status = "picking"
        pl.picker = pl.picker or get_current_user()
        pl.save(update_fields=["status", "picker", "updated_at"])
        return pl

    @staticmethod
    @transaction.atomic
    def send(pl):
        """Hand the load form to the warehouse: it shows up in their queue and they get a notification."""
        if pl.status not in ("open", "sent"):
            raise DomainError("This load form has already gone to the warehouse.")
        pl.status = "sent"
        pl.sent_at = timezone.now()
        pl.sent_by = get_current_user()
        pl.save(update_fields=["status", "sent_at", "sent_by", "updated_at"])
        from apps.core.notifications import notify_permission

        tenant = get_current_tenant()
        notify_permission(
            # whoever may issue the stock is who needs telling — the same switch the issue endpoint checks
            "delivery.change_load_form", "load_form.sent", f"Load form {pl.number} to issue",
            f"{pl.orders.count()} order(s) for {pl.warehouse.name} — issue the stock when ready.",
            {"picklist": str(pl.pk)}, tenant_id=tenant.id if tenant else None,
        )
        AuditService.log("status.sent", pl, after={"warehouse": pl.warehouse.name})
        emit("load_form.sent", picklist=pl)
        return pl

    @staticmethod
    @transaction.atomic
    def issue(pl, issues=None, *, allow_short=True):
        """
        Warehouse issue: record what actually went out, take it off stock and open a delivery note per order
        (the document the invoice and the dispatch then hang off). `issues`: [{line_id, qty_issued, batch?}].
        """
        if pl.status in ("issued", "cancelled"):
            raise DomainError("This load form is already issued." if pl.status == "issued" else "This load form was cancelled.")
        if pl.status == "open":
            PickListService.send(pl)   # issued straight from an unsent form: it went to the warehouse now
        if issues:
            if pl.status == "picked":
                pl.status = "picking"   # packed is not issued: this is the step that follows it, and the only way out
            PickListService.record_picks(pl, [{"line_id": i["line_id"], "qty_picked": i.get("qty_issued", i.get("qty_picked", 0)), "batch": i.get("batch")} for i in issues])
            pl.refresh_from_db()
        PickListService._fit_batches(pl)
        lines = list(pl.lines.select_related("order_line", "order_line__order", "variant", "batch"))
        issued_total = sum((l.qty_picked for l in lines), Decimal("0"))
        if issued_total <= 0:
            raise DomainError("Nothing is marked as issued yet — enter the quantities the warehouse handed over.")
        short = [l for l in lines if l.qty_picked < l.qty_to_pick]
        if short and not allow_short:
            raise DomainError(f"{len(short)} item(s) are short of the requested quantity.")
        notes = []
        for order in pl.orders.all():
            order_lines = [l for l in lines if l.order_line and l.order_line.order_id == order.pk and l.qty_picked > 0]
            if not order_lines:
                continue
            dn = pl.delivery_notes.filter(order=order).exclude(status="cancelled").first()
            if dn is None:
                # a trip opened BEFORE the issue already holds a delivery note for this order, still unissued —
                # that note is the one that travels, so it carries the issue. A second note here took the goods
                # out of stock twice and billed them twice (TDN-SO-00044, 23–26 Oct 2026).
                dn = DeliveryNote.objects.filter(order=order, stock_out_done=False, status="pending").exclude(trip=None).first()
                if dn is not None:
                    dn.lines.all().delete()
                    for l in order_lines:
                        DeliveryNoteLine.objects.create(delivery_note=dn, order_line=l.order_line, variant=l.variant, batch=l.batch, qty_loaded=l.qty_picked,
                                                        unit_cost=l.variant.avg_cost or l.variant.cost_price)
                    dn.picklist = pl
                    dn.save(update_fields=["picklist", "updated_at"])
            if dn is None:
                dn = DeliveryService.create_note(
                    order, lines=[{"order_line": l.order_line, "qty": l.qty_picked, "batch": l.batch} for l in order_lines], picklist=pl
                )
            DeliveryService._stock_out(dn)
            notes.append(dn)
        # what the warehouse did not hand over comes off the order (owner, 2 Jan 2027: "no need for -2 order. only order
        # what in stock"): no balance is left waiting for a second load form
        from apps.sales.services import OrderService

        for order in pl.orders.all():
            OrderService.close_unissued(order, f"not issued on {pl.number}")
        pl.status = "issued" if not short else "partially_issued"
        pl.picked_at = pl.picked_at or timezone.now()
        pl.issued_at = timezone.now()
        pl.issued_by = get_current_user()
        pl.picker = pl.picker or get_current_user()
        pl.save(update_fields=["status", "picked_at", "issued_at", "issued_by", "picker", "updated_at"])
        AuditService.log("status.issued", pl, after={"issued": str(issued_total), "short_lines": len(short), "notes": [n.number for n in notes]})
        emit("load_form.issued", picklist=pl)
        return pl

    @staticmethod
    def in_stock(pl):
        """{line pk: what the warehouse can hand over now}, nothing written (TDN-PL-00214, 11 Nov 2026: the issue window
        offered the full 2 of an item with 0 left, so every Confirm Issue was refused). The batches the issue would draw
        on (StockService.fit_batches): the lines' own, then any other not expired nor too short-dated for the customer.
        One item's stock is shared out across its lines in order, so a line split over two batches is not counted twice.
        None when negative stock is allowed."""
        if StockService._negative_allowed(pl.warehouse):
            return None
        from apps.inventory.models import StockLevel

        tenant = get_current_tenant()
        today = timezone.localdate()
        lines = list(pl.lines.filter(qty_to_pick__gt=0).select_related("variant__product", "batch", "order_line__order__customer").order_by("pk"))
        out, pools = {}, {}
        for l in lines:
            tracked = l.variant.product.is_batch_tracked      # keeps the batch the warehouse chose
            k = (l.variant_id, l.batch_id) if tracked else l.variant_id
            if k not in pools:
                levels = StockLevel.objects.filter(warehouse=pl.warehouse, variant=l.variant)
                if tracked:
                    levels = levels.filter(batch=l.batch)
                else:
                    cust = l.order_line.order.customer if l.order_line_id else None
                    shelf = (cust.min_shelf_life_days if cust else None) or tenant.setting("min_shelf_life_days")
                    own = {x.batch_id for x in lines if x.variant_id == l.variant_id}
                    keep = lambda lv: lv.batch_id in own or lv.batch is None or not lv.batch.expiry_date or not (
                        lv.batch.expiry_date < today or (shelf and (lv.batch.expiry_date - today).days < shelf))
                    levels = [lv for lv in levels.select_related("batch") if keep(lv)]
                pools[k] = sum((max(lv.qty_on_hand, Decimal("0")) for lv in levels), Decimal("0"))
            out[l.pk] = min(l.qty_to_pick, pools[k])
            pools[k] -= out[l.pk]
        return out

    @staticmethod
    def _fit_batches(pl):
        """What goes out comes from the batches holding it now (StockService.fit_batches): a line's batch emptied since the
        form was made takes the rest from the others, and the form says which batches went."""
        tenant = get_current_tenant()
        lines = list(pl.lines.filter(qty_picked__gt=0).select_related("variant__product", "batch", "order_line__order__customer").order_by("pk"))
        by_order = {}
        for l in lines:
            cust = l.order_line.order.customer if l.order_line_id else None
            by_order.setdefault((cust.min_shelf_life_days if cust else None) or tenant.setting("min_shelf_life_days"), []).append(l)
        short = []
        for shelf, group in by_order.items():
            for line, pieces in StockService.fit_batches(pl.warehouse, group, lambda l: l.qty_picked, shelf, short=short).items():
                moved = line.qty_picked - pieces[0][1]
                old = line.batch.batch_no if line.batch else "none"
                line.batch, line.qty_picked = pieces[0]
                line.qty_to_pick = max(line.qty_to_pick - moved, line.qty_picked)
                line.bin = None
                line.save(update_fields=["batch", "qty_picked", "qty_to_pick", "bin", "updated_at"])
                for b, q in pieces[1:]:
                    PickListLine.objects.create(picklist=pl, order_line=line.order_line, variant=line.variant, batch=b, qty_to_pick=q, qty_picked=q)
                AuditService.log("batches_refitted", pl, after={"item": line.variant.name, "from_batch": old,
                                                                "to": [f"{b.batch_no if b else 'none'} x {q:g}" for b, q in pieces]})
        # an item short in every batch together (TDN-PL-00214, 11 Nov 2026: another order took the last 6 a minute before):
        # say so plainly, item by item, instead of naming the one empty batch
        if short and not StockService._negative_allowed(pl.warehouse):
            items = "; ".join(f"{line.variant.name}: {format(there.normalize(), 'f')} in stock, {format(need.normalize(), 'f')} entered" for line, there, need in short)
            raise DomainError(f"Not enough stock in {pl.warehouse.name}. {items}. Enter what the warehouse can hand over (0 takes the item off the order) and confirm again.",
                              code="insufficient_stock", errors={"lines": [str(line.pk) for line, _t, _n in short]})

    @staticmethod
    @transaction.atomic
    def complete(pl):
        """Kept for the older "picked" flow (scanner mode): marks the form packed without issuing stock."""
        if pl.status == "cancelled":
            raise DomainError("This load form was cancelled.")
        pl.status = "picked"
        pl.picked_at = timezone.now()
        pl.save(update_fields=["status", "picked_at", "updated_at"])
        AuditService.log("status.picked", pl)
        return pl


class DeliveryService:
    @staticmethod
    @transaction.atomic
    def create_note(order, trip=None, lines=None, sequence=0, picklist=None):
        """Delivery note for an order (all pending qty by default). lines: [{order_line, qty, batch?}]"""
        dn = DeliveryNote.objects.create(number=derived_number(order.number, "delivery_note", DeliveryNote, reclaim=True), trip=trip, order=order, customer=order.customer, warehouse=trip.warehouse if trip else (picklist.warehouse if picklist else order.warehouse), sequence=sequence, picklist=picklist)
        tenant = get_current_tenant()
        if lines:
            for l in lines:
                ol = order.lines.get(pk=l["order_line"] if not hasattr(l["order_line"], "pk") else l["order_line"].pk)
                DeliveryNoteLine.objects.create(delivery_note=dn, order_line=ol, variant=ol.variant, batch=l.get("batch"), qty_loaded=Decimal(l["qty"]), unit_cost=ol.variant.avg_cost or ol.variant.cost_price)
        else:
            for ol in order.lines.select_related("variant"):
                pending = ol.qty_ordered + ol.free_qty - ol.qty_dispatched - ol.qty_closed
                if pending <= 0:
                    continue
                plan, short = StockService.fefo_batches(ol.variant, dn.warehouse, pending, order.customer.min_shelf_life_days or tenant.setting("min_shelf_life_days"))
                for batch, q, bin in plan:
                    DeliveryNoteLine.objects.create(delivery_note=dn, order_line=ol, variant=ol.variant, batch=batch, qty_loaded=q, unit_cost=ol.variant.avg_cost or ol.variant.cost_price)
                if short > 0:
                    if ol.variant.product.is_batch_tracked:
                        raise DomainError(f"Not enough stock of {ol.variant.name} in {dn.warehouse.name} (short {short}).")
                    DeliveryNoteLine.objects.create(delivery_note=dn, order_line=ol, variant=ol.variant, qty_loaded=short, unit_cost=ol.variant.avg_cost or ol.variant.cost_price)
        if not dn.lines.exists():
            dn.delete()
            raise DomainError(f"Order {order.number} has nothing left to deliver.")
        return dn

    @staticmethod
    def _stock_out(dn, van_warehouse=None):
        """Dispatch = stock out (§6.3 point 3). With two-step setting, move to the van warehouse instead."""
        if dn.stock_out_done:
            return
        shelf = dn.order.customer.min_shelf_life_days or get_current_tenant().setting("min_shelf_life_days")
        notes_lines = list(dn.lines.filter(qty_loaded__gt=0).select_related("variant__product", "batch").order_by("pk"))
        for line, pieces in StockService.fit_batches(dn.warehouse, notes_lines, lambda l: l.qty_loaded, shelf).items():
            line.batch, line.qty_loaded = pieces[0]
            line.save(update_fields=["batch", "qty_loaded", "updated_at"])
            for b, q in pieces[1:]:
                DeliveryNoteLine.objects.create(delivery_note=dn, order_line=line.order_line, variant=line.variant, batch=b, qty_loaded=q, unit_cost=line.unit_cost)
        # an order line never leaves the warehouse beyond what was ordered — the guard that would have stopped
        # TDN-SO-00044 going out twice through two delivery notes (27 Oct 2026)
        taking = {}
        for line in dn.lines.select_related("order_line", "variant"):
            ol = line.order_line
            if ol is None or line.qty_loaded <= 0:
                continue
            taking[ol.pk] = taking.get(ol.pk, Decimal("0")) + line.qty_loaded   # two batches of one item are two lines
            if ol.qty_dispatched + taking[ol.pk] > ol.qty_ordered + ol.free_qty:
                raise DomainError(
                    f"{line.variant.name} on {dn.order.number} is already out of the warehouse ({ol.qty_dispatched:g} of "
                    f"{ol.qty_ordered + ol.free_qty:g}) — taking {taking[ol.pk]:g} more would issue it twice.", code="already_issued")
        value = Decimal("0")
        order_lines = {}
        for line in dn.lines.select_related("variant", "variant__product", "batch", "order_line"):
            if line.qty_loaded <= 0:
                continue
            # one copy per order line: each batch's line brought its own, and the last one's count overwrote the others
            # (TDN-SO-00133: 1 + 2 issued, dispatched 2)
            line.order_line = order_lines.setdefault(line.order_line_id, line.order_line)
            # release reservation for this order line first
            for r in StockReservation.objects.filter(order_line=line.order_line, released=False):
                StockService.unreserve(line.variant, r.warehouse, r.qty, r.batch)
                r.released = True
                r.save(update_fields=["released"])
            line.order_line.qty_allocated = Decimal("0")
            mv = StockService.move(warehouse=dn.warehouse, variant=line.variant, qty=-line.qty_loaded, movement_type="sale_dispatch", batch=line.batch, unit_cost=line.unit_cost, reference=dn.trip or dn, note=f"Order {dn.order.number}")
            line.unit_cost = mv.unit_cost
            line.save(update_fields=["unit_cost"])
            value += (line.qty_loaded * mv.unit_cost).quantize(Q4)
            if van_warehouse is not None:
                StockService.move(warehouse=van_warehouse, variant=line.variant, qty=line.qty_loaded, movement_type="transfer_in", batch=line.batch, unit_cost=mv.unit_cost, reference=dn.trip, note=f"Loaded for {dn.order.number}")
            line.order_line.qty_dispatched += line.qty_loaded
            line.order_line.save(update_fields=["qty_dispatched", "qty_allocated"])
        # the warehouse has now taken what it is taking: a line issued SHORT (or skipped) must not keep its
        # reservation — that was the leak behind permanently "spoken for" stock the audit found (21 Oct 2026)
        from apps.sales.models import StockReservation as _SR

        for r in _SR.objects.filter(order_line__order=dn.order, released=False).select_related("order_line__variant"):
            StockService.unreserve(r.order_line.variant, r.warehouse, r.qty, r.batch)
            r.released = True
            r.save(update_fields=["released"])
        dn.order.lines.update(qty_allocated=Decimal("0"))
        dn.stock_out_done = True
        dn.status = "loaded"
        dn.save(update_fields=["stock_out_done", "status", "updated_at"])
        order = dn.order
        if order.status in ("confirmed", "on_hold_stock", "issued"):
            before = order.status
            # Stock has left the warehouse. Until it is loaded on a vehicle that is "issued", not "dispatched".
            order.status = "dispatched" if dn.trip_id else "issued"
            order.dispatched_at = timezone.now()
            order.save(update_fields=["status", "dispatched_at", "updated_at"])
            AuditService.log(f"status.{order.status}", order, before={"status": before}, after={"status": order.status, "trip": dn.trip.number if dn.trip else None})
            emit("order.dispatched" if dn.trip_id else "order.issued", order=order)
        return value

    @staticmethod
    @transaction.atomic
    def deliver(dn, delivered=None, receiver_name="", signature_file=None, photo_file=None, gps=None, cash_collected=Decimal("0"), delivered_at=None, failure_reason="", failed=False, remarks="", refused=False, money_account=None):
        """
        delivered: [{line_id, qty_delivered, qty_returned, return_reason, return_condition}] or None = all loaded qty delivered.
        Creates the invoice, and the stock movement if a stop made before 5 Nov 2026 was never issued.

        `failed` is a stop that could not be delivered (shop closed, nobody there): the goods stay on the note for Deliver
        again. `failed` with `refused` is the customer refusing the whole delivery (owner, 13 Nov 2026): every unit comes
        back and is settled as the stop is saved, exactly like every unit entered as returned.
        """
        if dn.status in ("delivered", "partially_delivered", "returned"):
            raise DomainError("Delivery note already completed.")
        # a cancelled note's goods went back on the shelf with its order: TDN-DN-00042 (order cancelled 24 Oct) was
        # still marked Delivered on 12 Nov, with nothing on it (stock count, 5 Dec 2026)
        if dn.status == "cancelled":
            raise DomainError(f"{dn.number} was cancelled with its order, so nothing on it can be delivered.", code="cancelled")
        tenant = get_current_tenant()
        # a delivery is recorded on a trip (owner, 11 Nov 2026): 20 TDN deliveries that afternoon had no vehicle on record
        if tenant.setting("delivery_needs_trip") and not dn.trip_id:
            raise DomainError(f"{dn.number} is on no trip. Choose the delivery person, and the trip is made with the delivery.",
                              code="trip_required", errors={"driver": ["Required."]})
        two_step = tenant.setting("two_step_dispatch") and dn.trip_id
        if not dn.stock_out_done:
            van = dn.trip.vehicle.van_warehouse if (two_step and dn.trip and dn.trip.vehicle_id and hasattr(dn.trip.vehicle, "van_warehouse")) else None
            DeliveryService._stock_out(dn, van)
        if failed and refused:
            delivered = [{"line_id": str(l.pk), "qty_delivered": "0", "qty_returned": str(l.qty_loaded), "return_reason": "rejected", "return_condition": "good"} for l in dn.lines.all()]
            failed = False
            dn.failure_reason = failure_reason or "Customer refused the delivery"
        if gps:   # where the stop was, delivered or not: the trip's distance is measured through it
            dn.gps_lat, dn.gps_lng = gps.get("lat"), gps.get("lng")
            accuracy = gps.get("accuracy_m")
            dn.gps_accuracy_m = float(accuracy) if accuracy not in (None, "") else None
        if failed:
            dn.status = "failed"
            dn.failure_reason = failure_reason
            dn.remarks = remarks or dn.remarks
            for line in dn.lines.all():
                line.qty_returned = line.qty_loaded
                line.qty_delivered = Decimal("0")
                line.return_reason = line.return_reason or "rejected"
                line.save()
            dn.delivered_at = delivered_at or timezone.now()
            dn.delivered_by = get_current_user()
            dn.save()
            AuditService.log("delivery.failed", dn, after={"reason": failure_reason})
            emit("delivery.failed", delivery_note=dn, reason=failure_reason)
            DeliveryService._stop_done(dn)
            return dn
        by_id = {str(d["line_id"]): d for d in (delivered or [])}
        total_loaded = total_delivered = Decimal("0")
        order_lines = {}
        for line in dn.lines.select_related("order_line"):
            d = by_id.get(str(line.id))
            if d is None:
                line.qty_delivered = line.qty_loaded
                line.qty_returned = Decimal("0")
            else:
                line.qty_delivered = Decimal(d.get("qty_delivered", line.qty_loaded))
                line.qty_returned = Decimal(d.get("qty_returned", line.qty_loaded - line.qty_delivered))
                line.return_reason = d.get("return_reason", "") or ("rejected" if line.qty_returned else "")
                line.return_condition = d.get("return_condition", "good")
                # a broken or missing unit cannot go back on the shelf, whatever the screen or the phone sent
                if line.return_reason in ("damaged", "shortage"):
                    line.return_condition = "damaged"
            if line.qty_delivered < 0 or line.qty_returned < 0:
                raise DomainError(f"{line.variant.name}: a quantity cannot be negative.")
            if line.qty_delivered + line.qty_returned > line.qty_loaded + Decimal("0.001"):
                raise DomainError(f"Delivered + returned exceeds loaded for {line.variant.name}.")
            if line.qty_delivered + line.qty_returned < line.qty_loaded - Decimal("0.001"):
                # a unit neither delivered nor returned could not be reported as back in stock or wasted
                went_out = format(line.qty_loaded.normalize(), "f")
                raise DomainError(f"{line.variant.name}: {went_out} went out, so delivered and returned must add up to {went_out}.", code="qty_mismatch")
            line.save()
            # one copy per order line: each batch's line brought its own, and the last one's count overwrote the others
            # (TDN-SO-00149: NO. 4.19 delivered 6 on two batches, the order said 2, and it stayed Partially delivered)
            ol = order_lines.setdefault(line.order_line_id, line.order_line)
            ol.qty_delivered += line.qty_delivered
            ol.save(update_fields=["qty_delivered"])
            total_loaded += line.qty_loaded
            total_delivered += line.qty_delivered
        dn.status = "delivered" if total_delivered >= total_loaded else ("partially_delivered" if total_delivered > 0 else "returned")
        dn.delivered_at = delivered_at or timezone.now()
        dn.delivered_by = get_current_user()
        dn.receiver_name = receiver_name
        dn.remarks = remarks or dn.remarks
        if signature_file is not None:
            dn.signature_file = signature_file
        if photo_file is not None:
            dn.photo_file = photo_file
        if gps:
            dn.gps_lat, dn.gps_lng = gps.get("lat"), gps.get("lng")
            accuracy = gps.get("accuracy_m")
            dn.gps_accuracy_m = float(accuracy) if accuracy not in (None, "") else None
        dn.cash_collected = Decimal(cash_collected or 0)
        dn.collected_by = get_current_user() if dn.cash_collected else None
        dn.save()
        from apps.sales.services import InvoiceService, OrderService

        invoice = None
        if total_delivered > 0:
            had_invoice = getattr(dn, "invoice", None) is not None
            # goods delivered with no invoice yet are billed as a DRAFT for review, never posted behind anyone's
            # back (owner, 27 Oct 2026: "i want to see or edit before create invoice … same for other steps")
            invoice = InvoiceService.from_delivery_note(dn, post=False)
            # a bill posted before the trip starts its days to pay today, the day the goods arrived (owner, 6 Dec 2026)
            InvoiceService.start_due_clock(dn, invoice)
            if not had_invoice:
                from apps.core.notifications import notify_permission

                notify_permission("sales.change_invoice", "invoice.draft_at_delivery",
                                  f"Invoice {invoice.number} drafted at delivery — review and post",
                                  f"{dn.customer.name} · {dn.number} was delivered without an invoice. Check the draft, then Post to ledger.",
                                  {"invoice_id": str(invoice.id)})
            if not two_step:   # with van stock the goods are on the van's own books until its trip closes
                invoice = DeliveryService.settle_returns(dn, invoice)
        elif total_loaded > 0:
            # the customer kept none of it (owner, 13 Nov 2026: "complete cancel not working" — 35 TDN stops of 9-12 Nov
            # sat Returned with the goods off the shelf and the invoices still owed). Settled now, like a part refusal:
            # good units back on the shelf, a posted invoice credited in full by a credit note, a draft one cancelled
            invoice = DeliveryService._invoice_of_refusal(dn)
            if not two_step:
                invoice = DeliveryService.settle_returns(dn, invoice)
        OrderService.refresh_delivery_status(dn.order)
        if total_delivered <= 0 < total_loaded and not two_step:
            OrderService.rejected_at_door(dn.order, dn)
        if dn.cash_collected > 0 and invoice is not None:
            from apps.accounting.services import PaymentService

            # cash against a POSTED invoice settles it now; against a draft it waits on the customer's account and
            # is applied the moment the invoice is posted (InvoiceService.post) — a draft is not on the books
            allocs = ([{"document_type": "sales_invoice", "document_id": str(invoice.pk), "amount": min(dn.cash_collected, invoice.balance)}]
                      if invoice.status != "draft" and invoice.balance > 0 else [])
            # the cash or bank account the person marking it delivered picked (owner, 6 Dec 2026: "always ask")
            cash_acc, bank_acc = PaymentService.money_account(money_account)
            PaymentService.record(direction="in", partner_type="customer", partner_id=str(dn.customer_id), partner_name=dn.customer.name, amount=dn.cash_collected,
                                  method="bank_transfer" if bank_acc is not None else "cash", cash_account=cash_acc, bank_account=bank_acc,
                                  allocations=allocs, auto_allocate=invoice.status != "draft", reference=f"COD {dn.number}", trip=dn.trip, delivery_note=dn)
            if dn.trip_id:
                dn.trip.cash_collected = (dn.trip.cash_collected or 0) + dn.cash_collected
                dn.trip.save(update_fields=["cash_collected"])
        AuditService.log("delivery.completed", dn, after={"status": dn.status, "delivered": str(total_delivered), "invoice": invoice.number if invoice else None})
        emit("delivery.completed", delivery_note=dn, invoice=invoice)
        DeliveryService._stop_done(dn)
        return dn

    @staticmethod
    def _stop_done(dn):
        """A stop saved: the trip's status, then its time and distance (and its route, if it started unplanned)."""
        if not dn.trip_id:
            return
        TripService.refresh_status(dn.trip)
        from .routing import after_stop, point_of

        after_stop(dn.trip, origin=point_of(dn))

    @staticmethod
    def arrive(dn, gps=None, at=None):
        """
        The rider reached the shop (owner, 27 Nov 2026): the phone within ~100 m of the pin, or the Arrived button. The first
        call wins — a resent one, or one after the stop was saved, changes nothing. Minutes at the shop run from here.
        """
        from .routing import haversine_km, pin_of

        if dn.arrived_at is not None or dn.status not in ("pending", "loaded", "dispatched"):
            return dn
        dn.arrived_at = at or timezone.now()
        if gps:
            dn.arrived_lat, dn.arrived_lng = Decimal(str(round(gps[0], 7))), Decimal(str(round(gps[1], 7)))
            pin = pin_of(dn)
            dn.arrived_distance_m = round(haversine_km(gps, pin) * 1000, 1) if pin else None
        dn.save(update_fields=["arrived_at", "arrived_lat", "arrived_lng", "arrived_distance_m", "updated_at"])
        AuditService.log("delivery.arrived", dn, after={"at": dn.arrived_at.isoformat(), "distance_m": dn.arrived_distance_m})
        # Reached is all the delivery person reports (owner, 29 Nov 2026): the van is out, and the route goes on from here
        if dn.trip_id:
            TripService.refresh_status(dn.trip)
            from .routing import after_stop, point_of

            after_stop(dn.trip, origin=point_of(dn))
        return dn

    PROBLEMS = ("Shop closed", "Customer not there", "Customer refused", "Wrong address", "Other")

    @staticmethod
    @transaction.atomic
    def report(dn, result, reason="", gps=None, at=None):
        """
        The delivery person's word from the shop (owner, 29 Nov 2026: "reached, report delivery or problem ... and start
        next"): Delivered, or a Problem and what it was. A report only — the office confirms the delivery, or sends the stop
        later / to another day, so no stock or invoice moves on a phone tap. Reached comes with it when he skipped that
        button. He may correct it until the office has saved the stop; after that a resent report changes nothing.
        """
        if result not in ("delivered", "problem"):
            raise DomainError("Report Delivered or Problem.", code="bad_result", errors={"result": ["delivered or problem"]})
        if dn.status not in ("pending", "loaded", "dispatched") or not dn.trip_id:
            return dn
        if result == "problem" and not (reason or "").strip():
            reason = "Other"
        if dn.arrived_at is None:
            DeliveryService.arrive(dn, gps=gps, at=at)
            dn.refresh_from_db()
        dn.rider_result, dn.rider_reason, dn.rider_reported_at = result, (reason or "").strip()[:200] if result == "problem" else "", at or timezone.now()
        dn.save(update_fields=["rider_result", "rider_reason", "rider_reported_at", "updated_at"])
        AuditService.log("delivery.reported", dn, after={"result": result, "reason": dn.rider_reason})
        from apps.core.notifications import notify_permission

        who = (dn.trip.driver.name if dn.trip.driver_id else "") or "The delivery person"
        if result == "problem":
            notify_permission("delivery.complete_delivery", "delivery.problem", f"Problem at {dn.customer.name}: {dn.rider_reason}",
                              f"{who} reported a problem on {dn.number} ({dn.order.number}). Open the day's route: come back later, another day, or not delivered.",
                              {"delivery_note_id": str(dn.pk), "trip_id": str(dn.trip_id), "order_id": str(dn.order_id)})
        else:
            notify_permission("delivery.complete_delivery", "delivery.reported", f"Delivered at {dn.customer.name}",
                              f"{who} reported {dn.number} ({dn.order.number}) delivered. Confirm it on the day's route.",
                              {"delivery_note_id": str(dn.pk), "trip_id": str(dn.trip_id), "order_id": str(dn.order_id)})
        return dn

    @staticmethod
    @transaction.atomic
    def visit_later(dn, reason=""):
        """
        Come back to this shop later today (owner, 29 Nov 2026: "if 3rd not available ... skip and do 4th and come back to
        3rd"): the delivery person phoned in, the office sends the stop to the end of his day. A Reached on it is undone,
        so it is the next-but-last again on his phone.
        """
        if dn.status not in ("pending", "loaded", "dispatched") or not dn.trip_id:
            raise DomainError(f"{dn.number} is {dn.get_status_display().lower()} — only a stop still to deliver on a trip goes later.", code="not_open")
        dn.later_at, dn.later_count, dn.route_note = timezone.now(), dn.later_count + 1, (reason or dn.rider_reason or "")[:200]
        dn.arrived_at = dn.arrived_lat = dn.arrived_lng = dn.arrived_distance_m = None
        dn.rider_result, dn.rider_reason, dn.rider_reported_at = "", "", None   # he reports again on the second visit
        dn.save(update_fields=["later_at", "later_count", "route_note", "arrived_at", "arrived_lat", "arrived_lng", "arrived_distance_m",
                               "rider_result", "rider_reason", "rider_reported_at", "updated_at"])
        AuditService.log("delivery.later", dn, after={"reason": reason, "times": dn.later_count})
        from .models import RiderRoute
        from .routing import plan_route, rider_user_id

        rider = rider_user_id(dn.trip)
        route = RiderRoute.objects.filter(rider_id=rider, date=dn.trip.date).first() if rider else None
        if route is not None and route.manual:   # the office's own order stands: this one goes to its end
            route.order = [i for i in route.order if i != str(dn.pk)] + [str(dn.pk)]
            route.save(update_fields=["order", "updated_at"])
        plan_route(dn.trip)
        dn.refresh_from_db()
        return dn

    @staticmethod
    def _invoice_of_refusal(dn):
        """The invoice a refused stop credits: a posted one. A draft was never on the books, so it is simply cancelled."""
        from apps.sales.services import InvoiceService

        invoice = getattr(dn, "invoice", None)
        if invoice is not None and invoice.status == "draft":
            InvoiceService.cancel(invoice, reason=f"Customer refused {dn.number}")
            return None
        return invoice if invoice is not None and invoice.status != "cancelled" else None

    @staticmethod
    @transaction.atomic
    def refuse_failed(dn, reason=""):
        """
        A stop marked "could not deliver" whose customer has since refused the goods (Customer rejected on the order, owner
        13 Nov 2026): settled as a refusal at the door — the goods back on the shelf, a posted invoice credited by a credit
        note, a draft cancelled, the order Rejected.
        """
        from apps.sales.services import OrderService

        dn = DeliveryNote.objects.select_for_update().get(pk=dn.pk)
        if dn.status != "failed":
            raise DomainError(f"{dn.number} is {dn.get_status_display().lower()} — only a failed stop is refused this way.", code="not_failed")
        for l in dn.lines.all():
            l.qty_delivered, l.qty_returned = Decimal("0"), l.qty_loaded
            l.return_reason = l.return_reason or "rejected"
            l.save(update_fields=["qty_delivered", "qty_returned", "return_reason"])
        dn.status = "returned"
        dn.failure_reason = ("Customer refused" + (f": {reason}" if reason else ""))[:200]
        dn.save(update_fields=["status", "failure_reason", "updated_at"])
        DeliveryService.settle_returns(dn, DeliveryService._invoice_of_refusal(dn))
        OrderService.refresh_delivery_status(dn.order)
        OrderService.rejected_at_door(dn.order, dn, reason)
        AuditService.log("delivery.refused", dn, after={"reason": reason})
        DeliveryService._stop_done(dn)
        return dn

    @staticmethod
    def settle_returns(dn, invoice=None):
        """
        Goods that came back from a part-delivered stop (owner, 5 Nov 2026: "how to handle when return during delivery? …
        update customer ledger and update account and chart of account … report if item going back to stock or wastage").

        All of it happens as the stop is saved, because a trip's close cannot be relied on to do it: TDN had closed 3 of
        its 37 trips. A good unit goes back on the shelf. The customer is credited for what a posted invoice billed and
        they did not keep (TDN-SO-00149 sat Partially delivered until someone remembered, and billed the unit again). A
        draft comes down to what was delivered. A damaged unit is expensed once: by the credit note if an invoice billed
        it, written off here if none did. Returns the invoice as it now stands.
        """
        from apps.sales.services import CreditNoteService, InvoiceService

        lines = [l for l in dn.lines.select_related("order_line", "variant", "variant__product", "batch") if l.qty_returned > 0 and not l.return_settled]
        if not lines:
            return invoice
        dn.refresh_from_db(fields=["delivered_at"])   # it may have been given as text
        on = timezone.localtime(dn.delivered_at).date()
        if invoice is not None and invoice.status == "draft":
            InvoiceService.fit_draft_to_stop(invoice, dn)
        to_credit = CreditNoteService.billed_not_kept(invoice, dn)
        credit, write_off, order_lines = [], [], {}
        for l in lines:
            credited = min(l.qty_returned, max(to_credit.get(l.variant_id, Decimal("0")), Decimal("0")))
            if credited > 0:
                to_credit[l.variant_id] -= credited
                credit.append({"variant": l.variant, "batch": l.batch, "qty": credited, "reason": l.get_return_reason_display(),
                               "condition": "damaged" if l.return_condition == "damaged" else "good",
                               "restock": l.return_condition != "damaged", "stock_back": l.return_condition != "damaged"})
            if l.return_condition != "damaged":
                StockService.move(warehouse=dn.warehouse, variant=l.variant, qty=l.qty_returned, movement_type="delivery_return", batch=l.batch,
                                  unit_cost=l.unit_cost, reference=dn, note=f"Returned at delivery {dn.number}", occurred_at=dn.delivered_at)
            elif l.qty_returned > credited:
                write_off.append({"variant": l.variant, "batch": l.batch, "qty": l.qty_returned - credited, "unit_cost": l.unit_cost, "note": f"{dn.number} {l.return_reason}"})
            l.return_settled = True
            l.save(update_fields=["return_settled"])
            ol = order_lines.setdefault(l.order_line_id, l.order_line)
            ol.qty_returned += l.qty_returned
            ol.save(update_fields=["qty_returned"])
        if write_off:
            dn.return_adjustment = DeliveryService.write_off_damaged(dn, write_off, on)
            dn.save(update_fields=["return_adjustment", "updated_at"])
        if credit:
            cn = CreditNoteService.create(customer=dn.customer, invoice=invoice, warehouse=dn.warehouse, date=on, reason=f"Returned at delivery {dn.number}",
                                          lines=credit, delivery_note=dn)
            CreditNoteService.post(cn)
            invoice.refresh_from_db()
            from apps.core.notifications import notify_permission

            notify_permission("sales.change_invoice", "credit_note.at_delivery", f"Credit note {cn.number} posted at delivery",
                              f"{dn.customer.name} · {dn.number} · {cn.total:,.2f}", {"invoice_id": str(invoice.id)})
        AuditService.log("delivery.returns_settled", dn, after={"credit_note": cn.number if credit else None, "units": str(sum((l.qty_returned for l in lines), Decimal("0")))})
        return invoice

    @staticmethod
    def write_off_damaged(dn, lines, on=None):
        """Damaged units no invoice billed: Dr the loss, Cr Stock in Hand. They left the shelf when issued and are not stock
        anywhere, not even a quarantine warehouse (owner, 8 Nov 2026), so no stock moves here."""
        from apps.inventory.services import AdjustmentService

        reason = TripService.damage_reason()
        adj = AdjustmentService.create(warehouse=dn.warehouse, type="decrease", reason=reason, lines=lines, date=on, notes=f"Returned damaged at delivery {dn.number}",
                                       source=dn, skip_stock=True, auto_approve=True)
        return adj

    @staticmethod
    def return_preview(dn, delivered):
        """What saving the stop with these quantities would credit, by the sums the credit note itself will make."""
        from apps.sales.services import CreditNoteService

        def num(v):
            try:
                return Decimal(str(v))
            except ArithmeticError:
                return Decimal("0")

        by_id = {str(d.get("line_id")): d for d in delivered or []}
        kept, back = {}, {}
        for l in dn.lines.all():
            d = by_id.get(str(l.id), {})
            returned = max(num(d.get("qty_returned") or 0), Decimal("0"))
            kept[l.variant_id] = kept.get(l.variant_id, Decimal("0")) + max(l.qty_loaded - returned, Decimal("0"))
            back[l.variant_id] = back.get(l.variant_id, Decimal("0")) + returned
        invoice = getattr(dn, "invoice", None)
        credit = Decimal("0")
        if invoice is not None and any(back.values()) and any(kept.values()):
            left = CreditNoteService.billed_not_kept(invoice, dn, kept=kept)
            credit = CreditNoteService.credit_for(invoice, {vid: min(q, max(left.get(vid, Decimal("0")), Decimal("0"))) for vid, q in back.items()})
        billed = invoice is not None and invoice.status not in ("draft", "cancelled")
        return {"credit": str(credit), "invoice_number": invoice.number if invoice is not None else "", "invoice_status": invoice.status if invoice is not None else "",
                "balance_after": str(max(invoice.balance - credit, Decimal("0"))) if billed else None}

    @staticmethod
    @transaction.atomic
    def cancel_note(dn, reason="", confirm_credit_note=False):
        """
        Cancel a delivery note before any trip (owner, 13 Nov 2026, Scenario 2): the customer cancels after the warehouse
        issued the goods and the invoice was raised, before a trip. What the warehouse issued goes back on the shelf as
        its own movement ("Issue reversed") and is free to sell, the note reads Cancelled and its load form dies with it.
        A draft invoice of it is simply cancelled. Refused once the note is on a trip or anything was delivered.

        A POSTED invoice gets its credit note here and now (owner, 25 Dec 2026: "always create credit note and give clear
        message and ask to confirm and then do it"). Left to Accounts, TDN-INV-01231-2 stayed a sale for a week while its
        Freestyler was back on the shelf — stock 3,244.50 above the books. The first call says what will happen
        (credit_note_confirm, nothing changed); the call with confirm_credit_note=True cancels and credits. The credit note
        moves no stock (the cancel put the goods back); money paid on the bill stays as the customer's credit.
        """
        from apps.sales.services import CreditNoteService, InvoiceService, OrderService

        dn = DeliveryNote.objects.select_for_update().get(pk=dn.pk)
        if dn.trip_id and dn.trip.status != "cancelled":
            raise DomainError(f"{dn.number} is on trip {dn.trip.number}, so it cannot be cancelled.", code="on_trip")
        if dn.status not in ("pending", "loaded"):
            raise DomainError(f"{dn.number} is {dn.get_status_display().lower()} — only a delivery note not yet on a trip can be cancelled.", code="not_pending")
        bill = getattr(dn, "invoice", None)
        if bill is not None and bill.status not in ("draft", "cancelled"):
            if not confirm_credit_note:
                lines = DeliveryService.credit_note_message(dn, bill)
                raise DomainError(" ".join(lines), code="credit_note_confirm", errors={"checks": lines}, status_code=409)
        order = SalesOrder.objects.select_for_update().get(pk=dn.order_id)
        if dn.stock_out_done:
            for line in dn.lines.select_related("variant", "batch", "order_line"):
                if line.qty_loaded <= 0:
                    continue
                StockService.move(warehouse=dn.warehouse, variant=line.variant, qty=line.qty_loaded, movement_type="issue_cancelled", batch=line.batch,
                                  unit_cost=line.unit_cost, reference=dn, note=f"{dn.number} cancelled" + (f": {reason}" if reason else ""))
                ol = line.order_line
                ol.refresh_from_db(fields=["qty_dispatched"])
                ol.qty_dispatched = max(ol.qty_dispatched - line.qty_loaded, Decimal("0"))
                ol.save(update_fields=["qty_dispatched"])
        before = dn.status
        dn.status, dn.stock_out_done, dn.trip = "cancelled", False, None
        dn.save(update_fields=["status", "stock_out_done", "trip", "updated_at"])
        AuditService.log("delivery_note.cancelled", dn, before={"status": before}, after={"status": "cancelled", "reason": reason})
        # its load form carried this order only: with no live note left on it, it is dead paper — a new one can be made
        if dn.picklist_id and not dn.picklist.delivery_notes.exclude(status="cancelled").exists():
            dn.picklist.status = "cancelled"
            dn.picklist.save(update_fields=["status", "updated_at"])
        inv = getattr(dn, "invoice", None)
        if inv is not None and inv.status == "draft":
            InvoiceService.cancel(inv, reason=f"{dn.number} cancelled" + (f": {reason}" if reason else ""))
            inv = None
        billed = inv is not None and inv.status != "cancelled"
        if order.trip_id and not order.delivery_notes.exclude(status="cancelled").filter(trip=order.trip_id).exists():
            order.trip = None
            order.save(update_fields=["trip"])
        if order.status in ("issued", "dispatched") and not order.delivery_notes.exclude(status="cancelled").exists():
            OrderService._set(order, "confirmed", "unissued", {"reason": reason, "delivery_note": dn.number})
            # nothing billed: the order is simply back at confirmed and holds its stock again, ready to issue or cancel.
            # Billed, it waits for the invoice's credit note, which cancels it; the stock stays free (owner's step 3).
            if not billed and get_current_tenant().setting("reserve_stock_on_confirm"):
                OrderService.reserve(order)
        # a balance note cancelled after its item came off the order (TDN-SO-00599, 26 Nov 2026): what is left may all be
        # delivered, and the order read Partially Delivered with Mark Delivered and Close Balance that had nothing to do
        if order.status in ("partially_delivered", "delivered"):
            OrderService.refresh_delivery_status(order)
        if billed:
            DeliveryService._credit_cancelled_bill(dn, inv, reason)
        return dn

    @staticmethod
    def credit_note_message(dn, bill):
        """What cancelling this note does to its posted bill, in the owner's plain words — asked before it is done."""
        cash = bill.cash_paid
        lines = [f"{bill.number} ({bill.total:,.2f}) is already posted.",
                 f"Cancelling {dn.number} also makes a credit note for the full bill, so it is no longer a sale.",
                 "The goods go back to stock. The credit note does not add them again."]
        if bill.settled_amount:
            lines.append(f"The {bill.settled_amount:,.2f} settlement discount on this bill is taken back.")
        if cash > 0:
            lines.append(f"{bill.customer.name} paid {cash:,.2f} on this bill. It stays as their credit for the next order, or you can give it back.")
        return lines

    @staticmethod
    def _credit_cancelled_bill(dn, bill, reason=""):
        """The whole of a cancelled note's posted bill credited back. Its lines move no stock (back_already: the note is
        cancelled, so every unit is back) and the credit settles the bill first; money paid stays the customer's credit."""
        from apps.accounting.services import PaymentService
        from apps.catalog.models import ProductVariant
        from apps.sales.services import CreditNoteService

        PaymentService.take_back_settlement(bill, reason=f"{dn.number} cancelled")
        sold, back = CreditNoteService._sold(bill), CreditNoteService.returned_units(bill)
        variants = ProductVariant.objects.in_bulk(list(sold))
        why = f"{dn.number} cancelled" + (f": {reason}" if reason else "")
        lines = [{"variant": variants[vid], "qty": c["units"] - back.get(vid, Decimal("0")), "reason": why}
                 for vid, c in sold.items() if c["units"] - back.get(vid, Decimal("0")) > 0]
        if not lines:
            return None
        cn = CreditNoteService.create(customer=bill.customer, invoice=bill, warehouse=dn.warehouse, reason=why, lines=lines)
        CreditNoteService.post(cn)
        AuditService.log("delivery_note.credited", dn, after={"invoice": bill.number, "credit_note": cn.number, "total": str(cn.total)})
        return cn

    @staticmethod
    @transaction.atomic
    def undo_return(dn, reason=""):
        """
        A return saved on a stop by mistake: the customer kept those units after all. The stop reads Delivered, the credit
        note is cancelled and what it did comes off the books, the goods leave the shelf again. Refused once the credit
        has been used or refunded. A wrong quantity or condition is put right by undoing, then taking a return.

        A whole refusal saved by mistake is undone the same way (owner, 2 Jan 2027: TDN-DN-01562 was marked refused after
        Singhar House had paid for it): the order is no longer Rejected and the refusal stops counting against the shop.
        """
        from apps.accounting.services import PostingService
        from apps.inventory.models import StockMovement
        from apps.sales.services import CreditNoteService, InvoiceService, OrderService

        dn = DeliveryNote.objects.select_for_update(of=("self",)).get(pk=dn.pk)
        lines = [l for l in dn.lines.select_related("order_line", "variant", "batch") if l.return_settled and l.qty_returned > 0]
        if dn.status not in ("partially_delivered", "returned") or not lines:
            raise DomainError(f"{dn.number} has no return to undo.", code="no_return")
        refused = dn.status == "returned"
        invoice = getattr(dn, "invoice", None)
        cn = dn.return_credit_notes.filter(status="posted").first()
        if refused and cn is None:
            # a refusal cancelled its draft bill: nothing here can bring that bill back
            raise DomainError(f"{dn.number} was refused and has no credit note to undo — its bill was cancelled. Make a new order for the goods.", code="no_credit")
        if cn is None and invoice is not None and invoice.status not in ("draft", "cancelled"):
            raise DomainError(f"{invoice.number} went to the books without these units — reopen it first, then undo the return.", code="invoice_posted")
        if cn is not None:
            CreditNoteService.undo_stop_credit(cn, reason)
        for mv in StockMovement.objects.filter(reference_type="DeliveryNote", reference_id=str(dn.pk), movement_type="delivery_return").select_related("warehouse", "variant", "variant__product", "batch"):
            StockService.take_back(warehouse=mv.warehouse, variant=mv.variant, qty=mv.qty, movement_type="return_cancelled", batch=mv.batch, unit_cost=mv.unit_cost,
                                   reference=dn, note=f"Return undone{': ' + reason if reason else ''}")
        adj = dn.return_adjustment
        if adj is not None:
            if adj.journal_id:
                PostingService.reverse(adj.journal, memo=f"Return undone on {dn.number}")
            adj.status = "cancelled"
            adj.save(update_fields=["status", "updated_at"])
            AuditService.log("status.cancelled", adj, after={"reason": f"Return undone on {dn.number}"})
        order_lines, units = {}, Decimal("0")
        for l in lines:
            units += l.qty_returned
            ol = order_lines.setdefault(l.order_line_id, l.order_line)
            ol.qty_delivered += l.qty_returned
            ol.qty_returned = max(ol.qty_returned - l.qty_returned, Decimal("0"))
            ol.save(update_fields=["qty_delivered", "qty_returned"])
            l.qty_delivered += l.qty_returned
            l.qty_returned = Decimal("0")
            l.return_reason, l.return_condition, l.return_settled = "", "good", False
            l.save(update_fields=["qty_delivered", "qty_returned", "return_reason", "return_condition", "return_settled"])
        dn.status = "delivered"
        dn.return_adjustment = None
        dn.save(update_fields=["status", "return_adjustment", "updated_at"])
        if invoice is not None and invoice.status == "draft":
            InvoiceService.fit_draft_to_stop(invoice, dn)
        if refused:
            from apps.sales.models import SalesOrder

            order = SalesOrder.objects.select_for_update(of=("self",)).get(pk=dn.order_id)
            if order.status == "rejected" and order.rejection_reason.startswith(f"Customer refused {dn.number}"):
                # no longer Rejected, so no longer a refusal (apps/sales/refusals.py counts Rejected orders)
                order.rejection_reason, order.refused_at, order.delivered_at = "", None, order.delivered_at or dn.delivered_at
                order.save(update_fields=["rejection_reason", "refused_at", "delivered_at"])
        OrderService.refresh_delivery_status(dn.order)
        AuditService.log("delivery.return_undone", dn, after={"units": str(units), "credit_note": cn.number if cn is not None else None, "reason": reason})
        return dn

    @staticmethod
    def bring_home(dn):
        """A refused stop credited by a return while its trip is open: the goods are on the shelf now, not when (or if) the
        trip closes. Its close passes over them."""
        trip = dn.trip
        if trip is None or trip.status == "closed" or get_current_tenant().setting("two_step_dispatch"):
            return
        for l in dn.lines.select_related("order_line", "variant", "variant__product", "batch"):
            if l.qty_returned <= 0 or l.return_settled or l.return_condition == "damaged":
                continue
            StockService.move(warehouse=trip.warehouse, variant=l.variant, qty=l.qty_returned, movement_type="delivery_return", batch=l.batch, unit_cost=l.unit_cost,
                              reference=trip, note=f"Returned from {dn.number}")
            l.order_line.qty_dispatched -= l.qty_returned
            l.order_line.save(update_fields=["qty_dispatched"])
            l.return_settled = True
            l.save(update_fields=["return_settled"])

    @staticmethod
    def settled_returns(**order_filters):
        """Units per variant settled at the stop. They stay in an order line's dispatched count, so what is left to issue
        does not offer them again: anything reading "out and not yet delivered" takes them off."""
        return {r["variant_id"]: r["q"] or Decimal("0") for r in DeliveryNoteLine.objects.filter(return_settled=True, **{f"order_line__order__{k}": v for k, v in order_filters.items()})
                .values("variant_id").annotate(q=Sum("qty_returned"))}

    @staticmethod
    def failed_note(order):
        """The order's delivery that did not reach the customer and is not decided yet: sent again, or the order closed."""
        if order.status not in ("issued", "dispatched", "confirmed"):
            return None
        return order.delivery_notes.filter(status__in=("failed", "returned")).order_by("-created_at").first()

    @staticmethod
    def invoice_posted(dn):
        """The invoice for what this note carries is on the books: its own, or (older chains) one the order raised for no
        particular note. A draft does not count."""
        from apps.sales.models import SalesInvoice

        live = SalesInvoice.objects.exclude(status__in=("draft", "cancelled"))
        return live.filter(delivery_note=dn).exists() or live.filter(order_id=dn.order_id, delivery_note__isnull=True).exists()

    @staticmethod
    def invoiced_notes(qs):
        """`qs` narrowed to the notes whose invoice is posted (the same test as invoice_posted, for a list)."""
        from django.db.models import Exists, OuterRef

        from apps.sales.models import SalesInvoice

        live = SalesInvoice.objects.exclude(status__in=("draft", "cancelled"))
        return qs.filter(Exists(live.filter(delivery_note=OuterRef("pk"))) | Exists(live.filter(order_id=OuterRef("order_id"), delivery_note__isnull=True)))

    @staticmethod
    @transaction.atomic
    def trip_on_the_spot(dn, *, driver=None, vehicle=None, delivery_rep=None):
        """A note delivered with no trip gets one there and then, with the driver, vehicle and delivery person the
        delivery names (owner, 11 Nov 2026). Nothing to do when it has a trip or the company does not ask for one."""
        if dn.status == "cancelled":   # say why first, not "choose the delivery person" for a note that cannot go
            raise DomainError(f"{dn.number} was cancelled with its order, so nothing on it can be delivered.", code="cancelled")
        if dn.trip_id or not get_current_tenant().setting("delivery_needs_trip"):
            return None
        if driver is None:   # the driver is the delivery person (owner, 29 Nov 2026)
            raise DomainError(f"{dn.number} is on no trip. Choose the delivery person, and the trip is made with the delivery.",
                              code="trip_required", errors={"driver": ["Required."]})
        trip = TripService.create(warehouse=dn.warehouse, driver=driver, vehicle=vehicle, delivery_rep=delivery_rep, orders=[dn.order], prefer=dn,
                                  notes=f"Made when {dn.number} was delivered")
        AuditService.log("trip.made_at_delivery", trip, after={"note": dn.number, "driver": driver.name, "vehicle": trip.vehicle.reg_no if trip.vehicle_id else None})
        dn.refresh_from_db()
        return trip

    @staticmethod
    def refuse_second_delivery(order):
        """A failed delivery is sent again as it is — its goods, its invoice. A second delivery note beside it would
        bill the order twice (TDN-SO-00044 had two invoices, 28 Oct 2026)."""
        dn = DeliveryService.failed_note(order)
        if dn is not None:
            raise DomainError(f"{dn.number} did not reach the customer — press Deliver again on {order.number} to send the same goods "
                              "and invoice out again, or Customer rejected if the customer does not want them.", code="failed_delivery")

    @staticmethod
    @transaction.atomic
    def deliver_again(dn, reason=""):
        """
        The stop failed but the customer still wants the goods — shop closed, nobody to receive them (owner, 30 Oct
        2026: "what if out for delivery and not received by customer?"). The SAME delivery note goes out again with
        the same invoice, paid or not: one order, one invoice. Goods the closed trip put back on the shelf leave it
        again; goods still with the trip stay issued, and its close must not restock them.
        """
        from apps.sales.services import OrderService

        order = dn.order
        if dn.status not in ("failed", "returned"):
            raise DomainError(f"{dn.number} is {dn.get_status_display().lower()} — only a delivery that did not reach the customer goes out again.", code="not_failed")
        if order.status not in ("issued", "dispatched", "confirmed"):
            raise DomainError(f"{order.number} is {order.get_status_display().lower()} — it does not go out again.", code="closed")
        if order.delivery_notes.exclude(pk=dn.pk).exclude(status__in=("cancelled", "failed", "returned")).exists():
            raise DomainError(f"{order.number} already has another delivery on its way.", code="duplicate")
        if order.lines.filter(qty_delivered__gt=0).exists():   # owner, 14 Nov 2026: delivered goods do not go out again
            raise DomainError(f"Goods of {order.number} were delivered — nothing of it goes out again.", code="delivered")
        trip = dn.trip
        home = trip is not None and trip.status == "closed"
        if home and get_current_tenant().setting("two_step_dispatch"):
            raise DomainError("Sending a delivery out again is not supported with van stock (two-step dispatch).")
        lines = list(dn.lines.select_related("variant", "batch", "order_line"))
        if any(l.qty_returned > 0 and l.return_condition == "damaged" for l in lines):
            raise DomainError(f"Part of {dn.number} came back damaged and cannot go out again as it was — use Customer rejected, "
                              "and a new order for the replacement.", code="damaged")
        for l in lines:
            if (home or l.return_settled) and l.qty_returned > 0:
                # the trip's close, or a return, put these back on the shelf: they leave it again, at the cost they went out at
                StockService.move(warehouse=trip.warehouse, variant=l.variant, qty=-l.qty_returned, movement_type="sale_dispatch", batch=l.batch,
                                  unit_cost=l.unit_cost, reference=dn, note=f"{dn.number} out again" + (f": {reason}" if reason else ""))
                l.order_line.qty_dispatched += l.qty_returned
                l.order_line.save(update_fields=["qty_dispatched"])
            l.qty_returned = l.qty_delivered = Decimal("0")
            l.return_reason, l.return_condition, l.return_settled = "", "good", False
            l.save(update_fields=["qty_returned", "qty_delivered", "return_reason", "return_condition", "return_settled"])
        out = trip is not None and not home and trip.status in ("out_for_delivery", "completed")
        dn.status = "dispatched" if out else "loaded"
        dn.failure_reason = ""
        dn.delivered_at = dn.delivered_by = None
        if home:
            dn.trip = None   # the closed trip let it go; the next trip (Add to trip) takes this same note
        dn.save()
        if out and trip.status == "completed":
            trip.status = "out_for_delivery"   # a stop is open again
            trip.save(update_fields=["status", "updated_at"])
        if order.status == "confirmed":   # the trip's close had sent it back to the warehouse
            OrderService._set(order, "dispatched" if out else "issued", "deliver_again", {"delivery_note": dn.number, "reason": reason})
        AuditService.log("delivery.deliver_again", dn, after={"reason": reason, "out_of_stock_again": home})
        return dn


class TripService:
    DISPATCHABLE = ("confirmed", "issued", "invoiced", "partially_delivered")

    @staticmethod
    def _number_for(order):
        """
        A trip is numbered after its first order. A trip still waiting to leave that was named after this order but no
        longer carries it (the order was edited off it) gives the number back and takes that of the order it does
        carry, so neither reads -2: TDN-TRIP-00149-2, 5 Nov 2026.
        """
        holder = DeliveryTrip.objects.filter(number=derived_base(order.number, "trip"), status__in=("planned", "loading")).first()
        if holder is not None and not holder.delivery_notes.filter(order=order).exclude(status="cancelled").exists():
            first = holder.delivery_notes.exclude(status="cancelled").select_related("order").order_by("sequence", "created_at").first()
            if first is not None and not DeliveryTrip.all_objects.filter(tenant_id=holder.tenant_id, number=derived_base(first.order.number, "trip")).exists():
                renumber(holder, derived_base(first.order.number, "trip"))
        return derived_number(order.number, "trip", DeliveryTrip, reclaim=True)

    @staticmethod
    @transaction.atomic
    def create(*, warehouse, date=None, driver=None, vehicle=None, rep=None, delivery_rep=None, loader=None, helper=None, route=None, orders=(), notes="", picklist=None, prefer=None):
        trip = DeliveryTrip.objects.create(number=TripService._number_for(orders[0]) if orders else derived_number(None, "trip", DeliveryTrip), warehouse=warehouse, date=date or timezone.localdate(), driver=driver, vehicle=vehicle or (driver.default_vehicle if driver else None), rep=rep, delivery_rep=delivery_rep, loader=loader, helper=helper, route=route, notes=notes, picklist=picklist)
        if orders:
            TripService.assign_orders(trip, orders, prefer=prefer)
        AuditService.log("created", trip, after={"driver": driver.name if driver else None, "vehicle": vehicle.reg_no if vehicle else None})
        emit("delivery.assigned", trip=trip)
        return trip

    @staticmethod
    @transaction.atomic
    def from_picklist(pl, *, driver=None, vehicle=None, rep=None, delivery_rep=None, loader=None, helper=None, route=None, date=None, notes=""):
        """Warehouse finished packing a loader form → open the dispatch (trip) for its orders."""
        if pl.status not in ("issued", "partially_issued"):
            raise DomainError("The warehouse has to issue the load form before it can be dispatched.")
        # `invoiced` belongs here too: the invoice-before-dispatch flow invoices the issued goods and then
        # still has to put them on a vehicle. Leaving it out made an invoiced order impossible to dispatch.
        orders = [o for o in pl.orders.all() if o.status in TripService.DISPATCHABLE]
        if not orders:
            raise DomainError("The orders on this loader form are already dispatched or cancelled.")
        trip = TripService.create(warehouse=pl.warehouse, date=date, driver=driver, vehicle=vehicle, rep=rep, delivery_rep=delivery_rep, loader=loader or pl.picker, helper=helper, route=route, orders=orders, notes=notes or f"Packed on {pl.number}", picklist=pl)
        AuditService.log("dispatch.created", trip, after={"picklist": pl.number, "orders": [o.number for o in orders]})
        return trip

    @staticmethod
    @transaction.atomic
    def assign_orders(trip, orders, prefer=None):
        """`prefer`: the issued note to put on the trip for its order (a delivery making its own trip), else its first."""
        if trip.status not in ("planned", "loading"):
            raise DomainError("Orders can only be assigned before the trip starts.")
        needs_invoice = get_current_tenant().setting("trip_needs_posted_invoice")
        seq = trip.delivery_notes.count()
        for o in orders:
            if o.status not in TripService.DISPATCHABLE:
                raise DomainError(f"Order {o.number} is not ready to dispatch (status {o.get_status_display()}).")
            if o.warehouse_id != trip.warehouse_id:
                raise DomainError(f"Order {o.number} belongs to another warehouse.")
            if o.trip_id and o.trip_id != trip.pk:
                raise DomainError(f"Order {o.number} is already on trip {o.trip.number}.")
            DeliveryService.refuse_second_delivery(o)
            if trip.delivery_notes.filter(order=o).exists():
                continue
            # no load form, no issue, no dispatch (owner, 5 Nov 2026): a trip only takes the delivery note the warehouse
            # issued. It used to make its own, and starting the trip took the stock with no load form at all.
            waiting = DeliveryNote.awaiting_trip().filter(order=o)
            issued = waiting.filter(pk=prefer.pk).first() if prefer is not None and prefer.order_id == o.pk else waiting.order_by("created_at").first()
            if issued is None:
                raise DomainError(f"{o.number} has not been issued yet — issue its load form first.", code="not_issued")
            # the invoice is posted before the order goes on a trip, so the driver carries the bill (owner, 11 Nov 2026)
            if needs_invoice and not DeliveryService.invoice_posted(issued):
                raise DomainError(f"{o.number}: post its invoice first. An order goes on a trip once its invoice is posted.", code="invoice_first")
            seq += 1
            issued.trip = trip
            issued.sequence = seq
            issued.save(update_fields=["trip", "sequence", "updated_at"])
            o.trip = trip
            o.save(update_fields=["trip"])
        trip.stops_count = trip.delivery_notes.count()
        trip.save(update_fields=["stops_count", "updated_at"])
        AuditService.log("trip.orders_assigned", trip, after={"orders": [o.number for o in orders]})
        # the printed dispatch sheet goes in the best order from the start (owner, 27 Nov 2026)
        from .routing import replan_quietly

        replan_quietly(trip)
        return trip

    @staticmethod
    @transaction.atomic
    def _let_go(notes):
        """
        A trip releasing its stops. A note the warehouse already issued (its stock is out, maybe an invoice hangs
        off it) stays — off the trip, back at "issued" — so the next trip picks it up and nothing is issued twice
        (review, 27 Oct 2026). Only a note that never took stock out is deleted.
        """
        from apps.sales.services import OrderService

        for dn in list(notes.select_related("order")):
            if not dn.stock_out_done:
                dn.delete()
                continue
            dn.trip, dn.sequence = None, 0
            dn.save(update_fields=["trip", "sequence", "updated_at"])
            if dn.order.status == "dispatched":
                OrderService._set(dn.order, "issued", "taken_off_trip")

    @staticmethod
    @transaction.atomic
    def remove_order(trip, order):
        if trip.status not in ("planned", "loading"):
            raise DomainError("Cannot remove orders after the trip started.")
        TripService._let_go(trip.delivery_notes.filter(order=order))
        order.trip = None
        order.save(update_fields=["trip"])
        trip.stops_count = trip.delivery_notes.count()
        trip.save(update_fields=["stops_count"])
        from .routing import replan_quietly

        replan_quietly(trip)
        return trip

    @staticmethod
    @transaction.atomic
    def move_to_day(dn, date=None, reason=""):
        """
        Deliver this stop on another day (owner, 29 Nov 2026: "or change delivery for tomorrow"): it leaves its trip for
        the same delivery person's trip that day — one still at the warehouse, else a new one with the same crew. The goods
        stay issued and the invoice stays as it is; only the trip changes. Tomorrow when no date is given.
        """
        from datetime import date as Date, timedelta

        from apps.sales.services import OrderService

        old = dn.trip
        if old is None or dn.status not in ("pending", "loaded", "dispatched"):
            raise DomainError(f"{dn.number} is {dn.get_status_display().lower()} — only a stop still to deliver on a trip moves to another day.", code="not_open")
        if isinstance(date, str) and date:
            date = Date.fromisoformat(date[:10])
        date = date or max(old.date, timezone.localdate()) + timedelta(days=1)
        if date == old.date:
            raise DomainError(f"{dn.number} is already on {old.number} for that day.", code="same_day")
        if date < timezone.localdate():
            raise DomainError("Choose today or a later day.", code="past_day", errors={"date": ["Today or later."]})
        if get_current_tenant().setting("two_step_dispatch") and old.status not in ("planned", "loading"):
            raise DomainError("Moving a stop to another day is not supported with van stock (two-step dispatch) once the trip has left.")
        order = dn.order
        target = (DeliveryTrip.objects.filter(date=date, warehouse=old.warehouse, status__in=("planned", "loading"), driver=old.driver, delivery_rep=old.delivery_rep)
                  .exclude(pk=old.pk).order_by("created_at").first())
        dn.trip, dn.sequence = None, 0
        if dn.status == "dispatched":
            dn.status = "loaded"
        dn.arrived_at = dn.arrived_lat = dn.arrived_lng = dn.arrived_distance_m = None
        dn.later_at, dn.planned_km, dn.planned_minutes = None, None, None
        dn.moved_from, dn.moved_at, dn.route_note = old, timezone.now(), (reason or dn.rider_reason or "")[:200]
        dn.rider_result, dn.rider_reason, dn.rider_reported_at = "", "", None
        dn.save()
        order.trip = None
        order.save(update_fields=["trip"])
        if order.status == "dispatched":
            OrderService._set(order, "issued", "moved_to_another_day", {"from": old.number, "date": str(date)})
        if target is not None:
            TripService.assign_orders(target, [order], prefer=dn)
        else:
            target = TripService.create(warehouse=old.warehouse, date=date, driver=old.driver, vehicle=old.vehicle, rep=old.rep, delivery_rep=old.delivery_rep,
                                        helper=old.helper, route=old.route, orders=[order], prefer=dn, notes=f"Moved from {old.number}")
        old.stops_count = old.delivery_notes.count()
        old.save(update_fields=["stops_count", "updated_at"])
        TripService.refresh_status(old)
        from .routing import replan_quietly

        old.refresh_from_db()
        if old.status in ("planned", "loading", "out_for_delivery"):
            try:
                with transaction.atomic():
                    from .routing import plan_route

                    plan_route(old)
            except Exception:  # noqa: BLE001 — the move stands, planned or not
                logging.getLogger(__name__).exception("route for %s", old.pk)
        replan_quietly(target)
        AuditService.log("delivery.moved", dn, after={"from": old.number, "to": target.number, "date": str(date), "reason": reason})
        dn.refresh_from_db()
        return dn

    @staticmethod
    @transaction.atomic
    def reorder_stops(trip, ordered_note_ids):
        """This trip's stops in the given order, in their places in the delivery person's day — a hand-set order from now on."""
        from .routing import plan_day, trips_of_day

        rider, trips = trips_of_day(trip)
        day = sorted((n for t in trips for n in t.delivery_notes.exclude(status="cancelled")), key=lambda n: (n.sequence, n.created_at))
        mine = [str(n.pk) for n in day if n.trip_id == trip.pk]
        given = [str(i) for i in ordered_note_ids if str(i) in mine]
        given += [i for i in mine if i not in given]
        ids, it = [str(n.pk) for n in day], iter(given)
        ids = [next(it) if i in mine else i for i in ids]
        plan_day(trips, rider, None, order_ids=ids)
        trip.refresh_from_db()
        return trip

    @staticmethod
    @transaction.atomic
    def load(trip, loaded=None):
        """Loading step: confirm/adjust loaded quantities. loaded: [{line_id, qty_loaded, batch?}]"""
        if trip.status not in ("planned", "loading"):
            raise DomainError("Trip is not in loading state.")
        from apps.inventory.models import Batch

        for l in loaded or []:
            line = DeliveryNoteLine.objects.get(pk=l["line_id"], delivery_note__trip=trip)
            line.qty_loaded = Decimal(l["qty_loaded"])
            if l.get("batch"):
                line.batch = Batch.objects.filter(pk=l["batch"]).first()
            line.save()
        trip.status = "loading"
        trip.save(update_fields=["status", "updated_at"])
        return trip

    @staticmethod
    @transaction.atomic
    def start(trip, odometer_start=None, gps=None):
        """
        Trip start = the vehicle leaves with what the warehouse issued. It never takes stock of its own (owner, 5 Nov 2026).
        `gps` (lat, lng) is where the rider is: the route is planned from there (owner, 27 Nov 2026).
        """
        if trip.status not in ("planned", "loading"):
            raise DomainError("Trip already started.")
        if not trip.delivery_notes.exists():
            raise DomainError("Assign at least one order before starting the trip.")
        if trip.driver_id is None:
            raise DomainError("Assign a driver before starting the trip.")
        notes = list(trip.delivery_notes.select_related("order", "warehouse").prefetch_related("lines").exclude(status="cancelled").order_by("sequence"))
        unissued = [dn.order.number for dn in notes if not dn.stock_out_done]
        if unissued:
            raise DomainError(f"{', '.join(unissued)} not issued yet — issue the load form first.", code="not_issued")
        tenant = get_current_tenant()
        van = None
        if tenant.setting("two_step_dispatch") and trip.vehicle_id:
            from apps.inventory.models import Warehouse

            van = getattr(trip.vehicle, "van_warehouse", None)
            if van is None:
                van = Warehouse.objects.create(code=f"VAN-{trip.vehicle.reg_no}"[:20], name=f"Van {trip.vehicle.reg_no}", type="van", vehicle=trip.vehicle)
        value = Decimal("0")
        for dn in notes:
            value += DeliveryService._stock_out(dn, van) or Decimal("0")
            if dn.status in ("pending", "loaded"):
                dn.status = "dispatched"
                dn.save(update_fields=["status", "updated_at"])
            if dn.order.status == "issued":
                dn.order.status = "dispatched"
                dn.order.save(update_fields=["status", "updated_at"])
        trip.status = "out_for_delivery"
        trip.started_at = timezone.now()
        trip.odometer_start = odometer_start
        if gps:
            trip.start_lat, trip.start_lng = Decimal(str(round(gps[0], 7))), Decimal(str(round(gps[1], 7)))
        # what is on the vehicle, at cost. Start used to count only the stock it took itself, so issued goods read 0.
        trip.loaded_value = sum(((l.qty_loaded * l.unit_cost).quantize(Q4) for dn in notes for l in dn.lines.all()), Decimal("0"))
        trip.save(update_fields=["status", "started_at", "odometer_start", "loaded_value", "start_lat", "start_lng", "updated_at"])
        if van is not None:
            from apps.accounting.services import PostingService

            PostingService.post_trip_dispatch(trip, value)
        AuditService.log("status.started", trip, after={"status": "out_for_delivery", "loaded_value": str(trip.loaded_value), "stops": trip.stops_count})
        emit("trip.started", trip=trip)
        from .routing import plan_route

        try:
            with transaction.atomic():
                plan_route(trip, origin=gps)
        except Exception:  # noqa: BLE001 — a trip always starts, planned or not
            logging.getLogger(__name__).exception("route for %s", trip.pk)
        return trip

    @staticmethod
    def refresh_status(trip):
        """
        A trip starts with its first delivery and completes with its last (owner, 11 Nov 2026): TDN confirms each stop
        and never presses Start Trip, so its trips sat at Planned with every stop done. Start Trip stays for whoever
        presses it. With two-step dispatch the start moves the stock to the van, so there it is still pressed.
        """
        notes = list(trip.delivery_notes.exclude(status="cancelled").select_related("order").prefetch_related("lines"))
        if not notes:
            return
        done = [n for n in notes if n.status in ("delivered", "partially_delivered", "failed", "returned")]
        waiting = [n for n in notes if n.status in ("pending", "loaded", "dispatched")]
        # ... or with the first shop the delivery person reports Reached at (owner, 29 Nov 2026)
        reached = [n for n in waiting if n.arrived_at]
        if trip.status in ("planned", "loading") and (done or reached) and not get_current_tenant().setting("two_step_dispatch"):
            trip.status = "out_for_delivery"
            trip.started_at = min((n.delivered_at or n.arrived_at or timezone.now() for n in done + reached))
            trip.loaded_value = sum(((l.qty_loaded * l.unit_cost).quantize(Q4) for n in notes for l in n.lines.all()), Decimal("0"))
            trip.save(update_fields=["status", "started_at", "loaded_value", "updated_at"])
            for n in waiting:
                if n.status in ("pending", "loaded"):
                    n.status = "dispatched"
                    n.save(update_fields=["status", "updated_at"])
                if n.order.status == "issued":
                    n.order.status = "dispatched"
                    n.order.save(update_fields=["status", "updated_at"])
            AuditService.log("status.started", trip, after={"status": "out_for_delivery", "loaded_value": str(trip.loaded_value), "stops": trip.stops_count,
                                                            "by": "first delivery" if done else "first shop reached", "note": (done or reached)[0].number})
            emit("trip.started", trip=trip)
        if trip.status == "out_for_delivery" and not waiting:
            trip.status = "completed"
            trip.completed_at = max((n.delivered_at or timezone.now() for n in done), default=timezone.now())
            trip.save(update_fields=["status", "completed_at", "updated_at"])
            AuditService.log("status.completed", trip, after={"status": "completed", "by": "last delivery"})

    @staticmethod
    def reconciliation(trip):
        loaded = delivered = returned = damaged = Decimal("0")
        for l in DeliveryNoteLine.objects.filter(delivery_note__trip=trip):
            loaded += l.qty_loaded
            delivered += l.qty_delivered
            if l.return_condition == "damaged":
                damaged += l.qty_returned
            else:
                returned += l.qty_returned
        from apps.accounting.models import Payment

        receipts = Payment.objects.filter(trip=trip, status="posted", direction="in").aggregate(s=__import__("django.db.models", fromlist=["Sum"]).Sum("amount"))["s"] or Decimal("0")
        undelivered = loaded - delivered - returned - damaged
        return {"loaded": str(loaded), "delivered": str(delivered), "returned_good": str(returned), "returned_damaged": str(damaged), "unaccounted": str(undelivered), "cash_collected": str(trip.cash_collected), "receipts": str(receipts), "cash_mismatch": str(trip.cash_collected - receipts), "ok": undelivered == 0 and abs(trip.cash_collected - receipts) < Decimal("0.01")}

    @staticmethod
    def damage_reason():
        """Goods that come back damaged post to Damaged Goods, the account a credit note uses for them (owner, 6 Nov 2026).
        TDN's Transit damage reason posts to an account it has renamed Packing Material."""
        from apps.inventory.models import ReasonCode

        return (ReasonCode.objects.filter(category="damage", is_active=True).first() or ReasonCode.objects.filter(category="transit_damage").first()
                or ReasonCode.objects.first())

    @staticmethod
    def _expensed_by_returns(dn):
        from apps.sales.models import CreditNoteLine

        out = {}
        for l in CreditNoteLine.objects.filter(credit_note__invoice__delivery_note=dn, credit_note__status="posted", stock_back=False).exclude(restock=True, condition="good"):
            out[l.variant_id] = out.get(l.variant_id, Decimal("0")) + l.qty
        return out

    @staticmethod
    @transaction.atomic
    def close(trip, odometer_end=None, fuel_amount=None, expense_amount=None, override=False, damage_reason=None):
        """Close: returns go back to the warehouse, damaged via adjustment, cash reconciled (§6.3 points 6-7)."""
        if trip.status not in ("out_for_delivery", "completed"):
            raise DomainError("Trip must be out for delivery or completed to close.")
        pending = trip.delivery_notes.filter(status__in=["pending", "loaded", "dispatched"])
        if pending.exists():
            if not override:
                raise DomainError(f"{pending.count()} stop(s) not yet marked delivered/failed.", errors={"pending": [d.number for d in pending]})
            for dn in pending:
                DeliveryService.deliver(dn, failed=True, failure_reason="Not delivered (trip closed)")
        rec = TripService.reconciliation(trip)
        if not rec["ok"] and not override:
            raise DomainError("Trip does not reconcile.", errors={"reconciliation": rec})
        tenant = get_current_tenant()
        two_step = tenant.setting("two_step_dispatch") and trip.vehicle_id and getattr(trip.vehicle, "van_warehouse", None)
        source_wh = trip.vehicle.van_warehouse if two_step else None
        damaged_lines, returned_value, expensed = [], Decimal("0"), {}
        for l in DeliveryNoteLine.objects.filter(delivery_note__trip=trip).select_related("variant", "variant__product", "batch", "delivery_note"):
            if l.qty_returned <= 0 or l.return_settled:
                continue   # the stop settled these when it was saved
            if l.return_condition == "damaged":
                # a return already taken on them has expensed them; a second write-off would count one lost unit twice
                by_return = expensed.setdefault(l.delivery_note_id, TripService._expensed_by_returns(l.delivery_note))
                taken = min(l.qty_returned, by_return.get(l.variant_id, Decimal("0")))
                by_return[l.variant_id] = by_return.get(l.variant_id, Decimal("0")) - taken
                if l.qty_returned > taken:
                    damaged_lines.append({"variant": l.variant, "batch": l.batch, "qty": l.qty_returned - taken, "unit_cost": l.unit_cost, "note": f"{l.delivery_note.number} {l.return_reason}"})
                if source_wh is not None:
                    StockService.move(warehouse=source_wh, variant=l.variant, qty=-l.qty_returned, movement_type="transfer_out", batch=l.batch, unit_cost=l.unit_cost, reference=trip, note="Damaged in transit")
                continue
            if source_wh is not None:
                StockService.move(warehouse=source_wh, variant=l.variant, qty=-l.qty_returned, movement_type="transfer_out", batch=l.batch, unit_cost=l.unit_cost, reference=trip, note="Return to warehouse")
            StockService.move(warehouse=trip.warehouse, variant=l.variant, qty=l.qty_returned, movement_type="delivery_return", batch=l.batch, unit_cost=l.unit_cost, reference=trip, note=f"Returned from {l.delivery_note.number}")
            l.order_line.qty_dispatched -= l.qty_returned
            l.order_line.save(update_fields=["qty_dispatched"])
            returned_value += (l.qty_returned * l.unit_cost).quantize(Q4)
        if two_step:
            # whatever was delivered leaves the van (COGS already posted from in-transit account on invoice)
            for l in DeliveryNoteLine.objects.filter(delivery_note__trip=trip, qty_delivered__gt=0).select_related("variant", "batch"):
                StockService.move(warehouse=source_wh, variant=l.variant, qty=-l.qty_delivered, movement_type="sale_dispatch", batch=l.batch, unit_cost=l.unit_cost, reference=trip, note="Delivered")
            from apps.accounting.services import PostingService

            PostingService.post_trip_return(trip, returned_value)
        if damaged_lines:
            from apps.inventory.services import AdjustmentService

            reason = damage_reason or TripService.damage_reason()
            adj = AdjustmentService.create(warehouse=trip.warehouse, type="decrease", reason=reason, lines=damaged_lines, notes=f"Transit damage on trip {trip.number}", source=trip, skip_stock=True, auto_approve=True)
            rec["damage_adjustment"] = adj.number
        for dn in trip.delivery_notes.select_related("order"):
            from apps.sales.services import OrderService

            OrderService.refresh_delivery_status(dn.order)
            o = dn.order
            if o.status == "dispatched" and o.lines.filter(qty_dispatched__gt=0).count() == 0:
                # everything came back
                OrderService._set(o, "confirmed", "returned_to_warehouse")
                o.trip = None
                o.save(update_fields=["trip"])
        trip.status = "closed"
        trip.closed_at = timezone.now()
        trip.closed_by = get_current_user()
        trip.odometer_end = odometer_end
        trip.fuel_amount = fuel_amount or 0
        trip.expense_amount = expense_amount or 0
        trip.reconciliation = rec
        trip.save()
        if trip.vehicle_id:
            VehicleLog.objects.create(vehicle=trip.vehicle, trip=trip, date=trip.date, odometer_start=trip.odometer_start, odometer_end=odometer_end, fuel_amount=trip.fuel_amount, expense=trip.expense_amount)
        AuditService.log("status.closed", trip, after=rec)
        emit("trip.closed", trip=trip)
        return trip

    @staticmethod
    @transaction.atomic
    def cancel(trip, reason=""):
        if trip.status not in ("planned", "loading"):
            raise DomainError("Started trips cannot be cancelled; close them instead.")
        for dn in trip.delivery_notes.select_related("order"):
            dn.order.trip = None
            dn.order.save(update_fields=["trip"])
        TripService._let_go(trip.delivery_notes.all())
        trip.status = "cancelled"
        trip.notes = (trip.notes + f"\nCancelled: {reason}").strip()
        trip.save(update_fields=["status", "notes", "updated_at"])
        AuditService.log("status.cancelled", trip, after={"reason": reason})
        return trip
