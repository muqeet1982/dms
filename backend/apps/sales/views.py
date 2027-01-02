from decimal import Decimal

from django.db.models import Count, F, Prefetch, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounts.page_permissions import extra_perm, page_perms
from apps.core.audit import AuditService
from apps.core.documents import render_doc
from apps.core.exceptions import DomainError
from apps.core.permissions import IsTenantUser, require_perm
from apps.core.viewsets import DocumentViewSet, ExportableMixin, TenantModelViewSet, warehouse_scope

from .models import CompanyClaim, CreditNote, CreditNoteApplication, DiscountContribution, RepCollection, RepSettlement, SalesInvoice, SalesOrder, SalonDiscountBracket, past_due_q
from .serializers import CompanyClaimSerializer, CreditNoteSerializer, DiscountContributionSerializer, SalonDiscountBracketSerializer, SalesInvoiceEditSerializer, RepCollectionSerializer, RepSettlementSerializer, SalesInvoiceSerializer, SalesOrderListSerializer, SalesOrderSerializer
from .services import CompanyClaimService, CreditNoteService, InvoiceService, OrderService, RepCollectionService



def _rep_scope(request, qs, field="rep"):
    m = getattr(request, "membership", None)
    if m is not None and m.supplier_rep_id:
        return qs.filter(**{field: m.supplier_rep_id})
    return qs


def with_location_check(qs):
    """Where each order was taken, as the location check recorded it (owner, 27 Oct 2026: "when order is not created
    from location then mention it") — one subquery, so a list stays a single query. Read by the serializers'
    `location_check`; shared by the office and the rep app's order lists."""
    from django.db.models import CharField, OuterRef, Subquery
    from django.db.models.functions import Cast

    from apps.partners.models import GeoFenceEvent

    ev = GeoFenceEvent.objects.filter(action="order", document_id=Cast(OuterRef("pk"), output_field=CharField())).order_by("-occurred_at")
    return qs.annotate(loc_verdict=Subquery(ev.values("verdict")[:1]), loc_distance=Subquery(ev.values("distance_m")[:1]))


# advance income tax 236G/236H in every sales export (owner, 31 Oct 2026)
ADVANCE_LABELS = {"advance_tax_rate": "Advance Tax %", "advance_tax_total": "Advance Income Tax"}


class SalesOrderViewSet(DocumentViewSet):
    export_fields = ["number", "order_date", "customer_code", "customer_name", "rep_name", "warehouse_name",
                     "status", "lines_count", "subtotal", "discount", "gst_pct", "tax1_total", "advance_tax_rate", "advance_tax_total", "total", "requested_delivery_date", "external_ref"]
    export_labels = {"gst_pct": "GST %", "tax1_total": "GST", **ADVANCE_LABELS}   # owner, 27 Oct 2026: "GST (N%) … excel"
    perm_map = page_perms(
        "sales_orders",
        {
            "inbox": "sales.view_order_inbox", "inbox_export": "sales.view_order_inbox",
            "stats": "sales.view_sales_order",
            "submit": "sales.add_sales_order",
            "review": extra_perm("sales_inbox", "confirm"),
            "confirm": extra_perm("sales_orders", "confirm"),
            "hold": extra_perm("sales_orders", "confirm"), "resume": extra_perm("sales_orders", "confirm"),
            "reject": extra_perm("sales_orders", "hold"),
            "cancel": "sales.delete_sales_order", "close_balance": "sales.view_sales_order", "overlaps": "sales.view_sales_order",
            "allocate": extra_perm("sales_orders", "confirm"),
            "availability": "sales.view_sales_order",
            "mark_delivered": extra_perm("delivery_notes", "complete"),
            "workflow": "sales.view_sales_order",
            "load_form": "delivery.add_load_form",
            "invoice": "sales.add_invoice",
            "pdf": "sales.view_sales_order",
        },
        also={
            "list": ["external.view_own_orders"],
            "retrieve": ["external.view_own_orders"],
            "create": ["external.submit_order"],
            "cancel": ["external.cancel_own_order"],
            "stats": ["external.view_own_orders"],
        },
    )
    filterset_fields = ["status", "customer", "rep", "supplier", "source", "warehouse", "trip", "order_date", "payment_mode"]
    search_fields = ["number", "customer__name", "customer__code", "external_ref", "rep__name", "notes"]
    ordering_fields = ["order_date", "number", "total", "created_at", "status"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_serializer_class(self):
        return SalesOrderListSerializer if self.action == "list" else SalesOrderSerializer

    def get_queryset(self):
        qs = SalesOrder.objects.select_related("customer", "location", "rep", "supplier", "warehouse", "trip", "trip__driver", "trip__vehicle", "confirmed_by", "created_by")
        qs = with_location_check(qs)
        if self.action != "list":
            qs = qs.prefetch_related("lines__variant__product__base_uom", "lines__packaging", "lines__tax1_type", "lines__tax2_type", "invoices", "delivery_notes__trip")
        qs = _rep_scope(self.request, qs)
        qs = warehouse_scope(self.request, qs)
        p = self.request.query_params
        if p.get("date_from"):
            qs = qs.filter(order_date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(order_date__lte=p["date_to"])
        if p.get("open") == "1":
            qs = qs.filter(status__in=SalesOrder.OPEN_STATUSES)
        if p.get("no_load_form") == "1":   # what Load forms → New offers: not an order a live load form already carries
            from apps.delivery.models import PickListLine

            from .models import SalesOrderLine

            # the same rule as PickListService.forms_holding: an issued form does not hold a partly delivered order's balance
            balance_free = Q(order_line__order__status="partially_delivered", picklist__status__in=("issued", "partially_issued"))
            qs = qs.exclude(pk__in=PickListLine.objects.exclude(picklist__status="cancelled").exclude(order_line=None).exclude(balance_free).values("order_line__order_id"))
            has_balance = SalesOrderLine.objects.filter(qty_ordered__gt=F("qty_dispatched") - F("free_qty")).values("order_id")
            qs = qs.exclude(Q(status="partially_delivered") & ~Q(pk__in=has_balance))
        if p.get("status__in"):
            qs = qs.filter(status__in=[s.strip() for s in p["status__in"].split(",") if s.strip()])
        if p.get("uninvoiced") == "1":
            # the New Invoice picker: an order appears while it has issued goods nobody billed, WHATEVER stage it reads — an
            # order already on a trip when the warehouse issues it goes straight to Dispatched and never reads Issued
            # (TDN-SO-00133, 5 Nov 2026). Once every delivery is invoiced it drops out, so nothing is billed twice.
            from apps.delivery.models import DeliveryNote

            qs = qs.filter(delivery_notes__stock_out_done=True, delivery_notes__invoice__isnull=True,
                           delivery_notes__status__in=DeliveryNote.BILLABLE).exclude(status__in=["cancelled", "rejected"]).distinct()
        if p.get("ready_for_trip") == "1":   # what New Trip and Add Orders offer: exactly what TripService.assign_orders accepts
            from apps.delivery.models import DeliveryNote
            from apps.delivery.services import DeliveryService, TripService

            waiting = DeliveryNote.awaiting_trip()
            if self.request.tenant.setting("trip_needs_posted_invoice"):
                waiting = DeliveryService.invoiced_notes(waiting)
            qs = qs.filter(trip__isnull=True, status__in=TripService.DISPATCHABLE, pk__in=waiting.values("order_id"))
        if p.get("updated_after"):
            qs = qs.filter(updated_at__gt=p["updated_after"])
        return qs

    def _lines(self, lines):
        return [{"variant": l["variant"], "packaging": l.get("packaging"), "qty": l.get("qty") or 0, "unit_price": l.get("unit_price"), "discount_pct": l.get("discount_pct", 0), "product_discount_pct": l.get("product_discount_pct"), "price_per_packaging": l.get("price_per_packaging", False)} for l in lines]

    def perform_create(self, serializer):
        d = serializer.validated_data
        m = self.request.membership
        rep = m.supplier_rep if m.supplier_rep_id else d.get("rep")
        source = "rep_app" if m.supplier_rep_id else d.get("source", "staff")
        can_override = m.has_perm("sales.override_price") or m.is_owner
        if m.supplier_rep_id and not d["customer"].assigned_reps.filter(pk=rep.pk).exists():
            raise DomainError("Customer is not assigned to you.", status_code=403)
        OrderService.require_payment_mode(d.get("payment_mode"))
        serializer.instance = OrderService.create(
            customer=d["customer"], lines=self._lines(d["lines"]), source=source, rep=rep, supplier=d.get("supplier"), warehouse=d.get("warehouse"), order_date=d.get("order_date"), requested_delivery_date=d.get("requested_delivery_date"),
            notes=d.get("notes", ""), external_ref=d.get("external_ref", ""), price_list=d.get("price_list"), allow_override=can_override, apply_customer_discount=d.get("apply_customer_discount", True), discount_pct=d.get("discount_pct"), charge_tax=d.get("charge_tax"), auto_confirm=bool(self.request.data.get("confirm")) and m.has_perm("sales.confirm_sales_order"),
            payment_mode=d.get("payment_mode") or None,
        )

    def perform_update(self, serializer):
        order = serializer.instance
        m = self.request.membership
        if not order.is_editable:
            raise DomainError(f"Order in status {order.status} cannot be edited.")
        # the owner's rule (21 Oct 2026): past confirmation, changing an order is the owner's — and an edit
        # of issued/dispatched work pulls the goods back and cancels the paperwork before it applies
        if order.status in ("confirmed", "issued", "dispatched") and not (m.is_owner or m.has_perm("sales.edit_confirmed_order")):
            raise DomainError("Only the owner can change an order after it is confirmed.", status_code=403)
        d = serializer.validated_data
        lines = d.pop("lines", None)
        can_override = m.has_perm("sales.override_price") or m.is_owner
        if "discount_pct" in str(self.request.data) and not (m.has_perm("sales.override_discount") or m.is_owner):
            pass
        super().perform_update(serializer)
        if lines is not None:
            OrderService.update_lines(order, self._lines(lines), allow_override=can_override)
        else:
            OrderService.recompute(order, allow_override=can_override)

    # -------------------------------------------------------------- inbox
    @action(detail=False, methods=["get"])
    def inbox(self, request):
        qs = self.filter_queryset(self.get_queryset().filter(status__in=["submitted", "under_review", "on_hold", "on_hold_credit", "on_hold_stock"]).order_by("created_at"))
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(SalesOrderListSerializer(page, many=True).data)

    @action(detail=False, methods=["get"], url_path="inbox/export")
    def inbox_export(self, request):
        """The inbox as a file, like every list (owner, 27 Nov 2026)."""
        return self.export_file(request, self.filter_queryset(self.get_queryset().filter(status__in=["submitted", "under_review", "on_hold", "on_hold_credit", "on_hold_stock"]).order_by("created_at")))

    @action(detail=False, methods=["get"])
    def stats(self, request):
        qs = self.get_queryset()
        today = timezone.localdate()
        counts = dict(qs.values_list("status").annotate(c=Count("id")).values_list("status", "c"))
        return Response({"by_status": counts, "today": qs.filter(order_date=today).count(), "today_value": str(qs.filter(order_date=today).exclude(status__in=["cancelled", "rejected"]).aggregate(s=Sum("total"))["s"] or 0), "inbox": sum(counts.get(s, 0) for s in ("submitted", "under_review", "on_hold_credit", "on_hold_stock")), "dispatched": counts.get("dispatched", 0) + counts.get("partially_delivered", 0)})

    # ------------------------------------------------------------ actions
    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.submit(self.get_object())).data)

    @action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.review(self.get_object())).data)

    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        m = request.membership
        override = bool(request.data.get("override_credit")) and (m.has_perm("sales.approve_credit_hold") or m.is_owner)
        return Response(SalesOrderSerializer(OrderService.confirm(self.get_object(), override_credit=override, allow_partial=bool(request.data.get("allow_partial")))).data)

    @action(detail=True, methods=["post"])
    def hold(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.hold(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.resume(self.get_object())).data)

    @action(detail=True, methods=["post"], url_path="advance-tax-by-customer")
    def advance_tax_by_customer(self, request, pk=None):
        """The customer pays this bill's advance income tax to FBR himself (owner, 26 Dec 2026): off what he owes us and
        off what we owe FBR, with his CPR No. as the proof."""
        from .advance_tax import AdvanceTaxService

        inv = AdvanceTaxService.customer_pays(self.get_object(), reference=request.data.get("reference", ""), actor=request.user)
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="advance-tax-back")
    def advance_tax_back(self, request, pk=None):
        """Undo it: the customer owes the tax to us again, and we owe it to FBR."""
        from .advance_tax import AdvanceTaxService

        inv = AdvanceTaxService.undo(self.get_object(), reason=request.data.get("reason", ""), actor=request.user)
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.reject(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        m = request.membership
        by_rep = bool(m.supplier_rep_id)
        order = self.get_object()
        if not by_rep and not (m.has_perm("sales.cancel_sales_order") or m.is_owner):
            raise DomainError("You cannot cancel orders.", status_code=403)
        if by_rep and not m.has_perm("external.cancel_own_order"):
            raise DomainError("Your role cannot cancel orders.", status_code=403)
        # the owner's rule (21 Oct 2026): once the office has said yes, cancelling is the owner's call —
        # unless they hand out the "Cancel after confirmation" switch in the role matrix
        if not by_rep and order.status in ("confirmed", "on_hold_credit", "on_hold_stock", "issued", "dispatched") \
                and not (m.is_owner or m.has_perm("sales.cancel_confirmed_order")):
            raise DomainError("Only the owner can cancel an order after it is confirmed.", status_code=403)
        by_customer = request.data.get("by_customer") in (True, "true", "1", 1)
        return Response(SalesOrderSerializer(OrderService.cancel(order, request.data.get("reason", ""), by_rep=by_rep, by_customer=by_customer)).data)

    @action(detail=True, methods=["post"], url_path="close-balance")
    def close_balance(self, request, pk=None):
        """Close what is left of a partly delivered order — part of a confirmed order called off, so the same rights as
        cancelling one after confirmation."""
        m = request.membership
        if not (m.is_owner or (m.has_perm("sales.cancel_sales_order") and m.has_perm("sales.cancel_confirmed_order"))):
            raise DomainError("Only the owner can close an order's balance.", status_code=403)
        return Response(SalesOrderSerializer(OrderService.close_balance(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=False, methods=["get"])
    def overlaps(self, request):
        """The customer's other orders with the same items — a warning before Confirm, Save & confirm, or a balance's
        load form. `order` reads customer and items from that order (its balance, when partly delivered); otherwise
        `customer` and `variants` (comma separated)."""
        p = request.query_params
        if p.get("order"):
            o = self.get_queryset().get(pk=p["order"])
            customer, exclude = o.customer_id, o.pk
            # a partly delivered order asks about its balance: the items it has still to issue
            variants = [l.variant_id for l in o.lines.all() if o.status != "partially_delivered" or l.qty_ordered + l.free_qty - l.qty_dispatched - l.qty_closed > 0]
        else:
            customer, exclude = p.get("customer"), p.get("exclude")
            variants = [x for x in (p.get("variants") or "").split(",") if x]
        if not customer or not variants:
            return Response([])
        return Response(OrderService.overlaps(customer_id=customer, variant_ids=variants, exclude=exclude))

    @action(detail=True, methods=["post"], url_path="customer-rejected")
    def customer_rejected(self, request, pk=None):
        """The customer refused the goods, nothing paid (owner, 30 Oct 2026): goods back once, invoice off the books,
        order Rejected — no return, no payment. Whoever may cancel this order may record it."""
        m = request.membership
        order = self.get_object()
        if not (m.has_perm("sales.cancel_sales_order") or m.is_owner):
            raise DomainError("You cannot cancel orders.", status_code=403)
        if order.status in ("confirmed", "on_hold_credit", "on_hold_stock", "issued", "dispatched") and not (m.is_owner or m.has_perm("sales.cancel_confirmed_order")):
            raise DomainError("Only the owner can cancel an order after it is confirmed.", status_code=403)
        return Response(SalesOrderSerializer(OrderService.customer_rejected(order, request.data.get("reason", ""))).data)

    @action(detail=True, methods=["post"])
    def allocate(self, request, pk=None):
        return Response(SalesOrderSerializer(OrderService.allocate(self.get_object(), request.data.get("allocations", []))).data)

    @action(detail=True, methods=["get"])
    def availability(self, request, pk=None):
        ok, rows = OrderService.availability(self.get_object())
        return Response({"ok": ok, "rows": rows})

    @action(detail=True, methods=["post"], url_path="mark-delivered")
    def mark_delivered(self, request, pk=None):
        from django.db import transaction

        from apps.delivery.models import DeliveryNote

        order = self.get_object()
        with transaction.atomic():
            dn = DeliveryNote.objects.filter(order=order, stock_out_done=True, status__in=("pending", "loaded", "dispatched")).order_by("created_at").first()
            # an order is delivered from a trip: it goes on one first (owner, 14 Nov 2026: "should not show marked delivered
            # until sale order enter into trip") — no longer a trip made on the spot from the order
            if request.tenant.setting("delivery_needs_trip") and (dn is None or not dn.trip_id):
                raise DomainError(f"{order.number} is on no trip — add it to a trip first, then mark it delivered.", code="trip_required")
            from apps.accounting.services import PaymentService

            cash = Decimal(str(request.data.get("cash_collected", 0) or 0))
            PaymentService.ask_money_account(request.data.get("money_account"), cash)
            order = OrderService.mark_delivered(order, receiver_name=request.data.get("receiver_name", ""), cash_collected=cash, delivered_at=request.data.get("delivered_at"), money_account=request.data.get("money_account"))
        order.refresh_from_db()
        return Response(SalesOrderSerializer(order).data)

    @action(detail=True, methods=["get"])
    def workflow(self, request, pk=None):
        """Sales order → load form → warehouse issue → invoice → dispatch → delivery, as it stands right now."""
        from .workflow import order_workflow

        return Response({"steps": order_workflow(self.get_object())})

    @action(detail=True, methods=["post"], url_path="load-form")
    def load_form(self, request, pk=None):
        """Raise the load form for this order — SAVED, not sent (owner, 27 Oct 2026: "i need to create load form and
        save it not auto created"): it opens for review and correction, and goes to the warehouse only when someone
        presses Send. `send: true` still hands it over in the same call, for callers that ask for it."""
        from apps.delivery.serializers import PickListSerializer
        from apps.delivery.services import DeliveryService, PickListService

        order = self.get_object()
        if order.status not in ("confirmed", "partially_delivered"):
            raise DomainError("Confirm the order before sending it to the warehouse.")
        if order.warehouse_id is None:
            raise DomainError("Set the warehouse on the order first.")
        DeliveryService.refuse_second_delivery(order)
        pl = PickListService.create(warehouse=order.warehouse, orders=[order], notes=request.data.get("notes", ""))
        if request.data.get("send", False) in (True, "true", "1", 1):
            PickListService.send(pl)
        return Response(PickListSerializer(pl, context={"request": request}).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def invoice(self, request, pk=None):
        """Invoice what the warehouse issued (before the vehicle leaves). One invoice per delivery note."""
        from apps.delivery.models import DeliveryNote

        from .serializers import SalesInvoiceSerializer

        order = self.get_object()
        if order.status in ("cancelled", "rejected"):
            raise DomainError(f"{order.number} is {order.get_status_display().lower()} — there is nothing to invoice.")
        notes = [n for n in DeliveryNote.objects.filter(order=order, stock_out_done=True, status__in=DeliveryNote.BILLABLE) if getattr(n, "invoice", None) is None]
        if not notes:
            raise DomainError("Nothing to invoice yet — the warehouse has to issue the stock first.")
        # `post: false` leaves them draft, which is the only state in which the figures can still be corrected
        should_post = request.data.get("post", True) not in (False, "false", "0", 0)
        pct = request.data.get("discount_pct")
        apply_tax = request.data.get("apply_tax")
        # the create page's switch wins when present (even unticked); absent, the ORDER's own switch decides
        charge = None if apply_tax is None else apply_tax in (True, "true", "1", 1)
        tax_type = None
        if charge and request.data.get("tax_type"):
            from apps.catalog.models import TaxType

            tax_type = TaxType.objects.filter(pk=request.data["tax_type"]).first()
        invoices = [InvoiceService.from_delivery_note(n, basis="loaded", post=False, charge_tax=charge, tax_type=tax_type) for n in notes]
        for inv in invoices:
            # the % was shown on the create page, seeded from the order — apply a change before posting
            if pct is not None and Decimal(str(pct)) != inv.discount_pct:
                InvoiceService.set_discount(inv, action="apply" if Decimal(str(pct)) > 0 else "remove", percent=pct)
            # a % or a tax choice made on the create page is the order's too (owner, 27 Oct 2026)
            tax_changed = charge is not None and bool(inv.force_tax_type_id) != order.charge_tax
            if inv.discount_pct != OrderService.effective_discount_pct(order) or tax_changed:
                InvoiceService.sync_order(inv, tax=tax_changed)
                order.refresh_from_db()
            if should_post:
                InvoiceService.post(inv)
        return Response(SalesInvoiceSerializer(invoices, many=True).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        from apps.sales.documents import order_pdf

        return order_pdf(request, self.get_object())


    def perform_destroy(self, instance):
        """
        Delete only an order that never went anywhere — draft, submitted, under review or rejected, and with no
        delivery note, invoice or trip behind it. A confirmed order has reserved stock and a processed one has a
        ledger entry; those are **cancelled** (which reverses them and keeps the record), never deleted.
        """
        if instance.status not in ("draft", "submitted", "under_review", "rejected"):
            raise DomainError(f"{instance.number} is {instance.get_status_display().lower()} and cannot be deleted — cancel it instead.",
                              code="not_deletable", status_code=400)
        if instance.delivery_notes.exists() or instance.invoices.exists() or instance.trip_id:
            raise DomainError(f"{instance.number} has deliveries or invoices and cannot be deleted — cancel it instead.",
                              code="not_deletable", status_code=400)
        AuditService.log("order.deleted", instance, before={"number": instance.number, "status": instance.status}, tenant_id=self.request.tenant.id)
        instance.delete()


class SalesInvoiceViewSet(ExportableMixin, mixins.UpdateModelMixin, viewsets.ReadOnlyModelViewSet):
    export_fields = ["number", "date", "due_date", "customer_code", "customer_name", "order_number", "rep_name",
                     "subtotal", "discount", "gst_pct", "tax1_total", "tax2_total", "advance_tax_rate", "advance_tax_total", "total", "paid_amount", "balance", "status"]
    export_labels = {"gst_pct": "GST %", "tax1_total": "GST", **ADVANCE_LABELS}   # owner, 27 Oct 2026: "GST (N%) … excel"
    """
    Invoices are read, printed and corrected in the narrow sense — see `SalesInvoiceEditSerializer` for why the
    amounts are not among the things a PATCH may change.
    """

    permission_classes = [IsTenantUser]
    serializer_class = SalesInvoiceSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    perm_map = page_perms("invoices", {
        "cancel": "sales.delete_invoice",
        "reject": "sales.delete_invoice",
        "post_to_ledger": "sales.add_invoice",
        "post": "sales.add_invoice",  # belt and braces: any POST reaching this viewset needs the same right
        "discount": extra_perm("invoices", "discount"),
        "tax": extra_perm("invoices", "discount"),  # the tax switch rides on the same right as the discount one
        "reopen": "sales.view_invoice",  # the real gate is inside: owner, or the matrix's edit-posted switch
        "fbr_validate": extra_perm("invoices", "fbr_file"),
        "fbr_submit": extra_perm("invoices", "fbr_file"),
        "fbr_post": extra_perm("invoices", "fbr_file"),
        "fbr_data": "sales.view_invoice",
        "payments": "sales.view_invoice",
        "stats": "sales.view_invoice",
        "pdf": "sales.view_invoice",
        "settle_remaining": "cash.receive_payment",
        "payment_mode": "sales.view_invoice",  # the real gate is inside: the owner alone
        "paid_to_supplier": extra_perm("payments", "paid_to_supplier"),
        "advance_tax_by_customer": "cash.receive_payment",
        "advance_tax_back": "cash.receive_payment",
    })
    filterset_fields = ["status", "customer", "order", "rep", "date"]
    search_fields = ["number", "customer__name", "customer__code", "order__number"]
    ordering_fields = ["date", "due_date", "number", "total", "created_at"]

    def get_serializer_class(self):
        return SalesInvoiceEditSerializer if self.action == "partial_update" else SalesInvoiceSerializer

    def perform_update(self, serializer):
        inv = serializer.instance
        if inv.status == "cancelled":
            raise DomainError("A cancelled invoice cannot be edited.", code="cancelled", status_code=400)
        d = serializer.validated_data
        if inv.status == "draft":
            # before the ledger has it, the figures are still the office's to correct
            InvoiceService.update_draft(inv, date=d.get("date"), due_date=d.get("due_date"),
                                        notes=d.get("notes"), lines=d.get("lines"))
            return
        before = {"due_date": str(inv.due_date), "notes": inv.notes}
        serializer.save()
        AuditService.log("invoice.edited", inv, before=before,
                         after={"due_date": str(inv.due_date), "notes": inv.notes})

    # NOT named `post`: DRF looks a handler up by the request method, so an action called `post` is also what a
    # bare POST to the detail URL would reach. The URL is still .../post.
    @action(detail=True, methods=["post"], url_path="post")
    def post_to_ledger(self, request, pk=None):
        """Send a draft invoice to the ledger. After this its figures are fixed and a credit note is the way back."""
        inv = self.get_object()
        InvoiceService.post(inv)
        inv.refresh_from_db()
        return Response(SalesInvoiceSerializer(inv).data)

    def update(self, request, *args, **kwargs):
        """
        A full replace would quietly blank the fields it does not carry, so only PATCH is accepted.

        The answer is the whole invoice as it now stands, not the handful of fields that were sent: a corrected
        price changes the tax and the total too, and the screen should not have to ask again to find that out.
        """
        if not kwargs.get("partial"):
            raise DomainError("Send the fields you are changing (PATCH).", status_code=405)
        super().update(request, *args, **kwargs)
        return Response(SalesInvoiceSerializer(self.get_object()).data)

    def get_queryset(self):
        qs = SalesInvoice.objects.select_related("customer", "order", "delivery_note", "rep", "journal", "tax1_type", "tax2_type").prefetch_related(
            "lines__variant", "lines__batch", Prefetch("credit_applications", queryset=CreditNoteApplication.objects.select_related("credit_note")))
        qs = qs.annotate(live_returns=Count("credit_notes", filter=~Q(credit_notes__status="cancelled"), distinct=True))
        # what the customer paid our supplier straight for the bill, and to whom (owner, 29 Dec 2026)
        from django.db.models import CharField, OuterRef, Subquery
        from django.db.models.functions import Cast

        from apps.accounting.models import PaymentAllocation

        to_supplier = PaymentAllocation.objects.filter(document_type="sales_invoice", document_id=Cast(OuterRef("pk"), CharField()), payment__method="to_supplier", payment__status="posted")
        qs = qs.annotate(paid_to_amount=Subquery(to_supplier.values("document_type").annotate(s=Sum("amount")).values("s")[:1]),
                         paid_to_name=Subquery(to_supplier.values("payment__paid_to__name")[:1]))
        qs = _rep_scope(self.request, qs)
        p = self.request.query_params
        if p.get("paid_to_supplier") == "1":
            qs = qs.filter(paid_to_amount__gt=0)
        if p.get("date_from"):
            qs = qs.filter(date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(date__lte=p["date_to"])
        # Invoices and Tax invoices are separate pages (owner, 1 Nov 2026): tax=1 the tax invoices, tax=0 the rest
        if p.get("tax") == "1":
            qs = qs.filter(force_tax_type__isnull=False)
        elif p.get("tax") == "0":
            qs = qs.filter(force_tax_type__isnull=True)
        if p.get("open") == "1":
            qs = qs.filter(status__in=["posted", "partially_paid", "overdue"])
        # delivered=1 the bills whose goods reached the shop (the dashboard's Receivables), delivered=0 those still on the way
        if p.get("delivered") in ("0", "1"):
            from apps.sales.models import awaiting_q

            qs = qs.exclude(awaiting_q()) if p["delivered"] == "1" else qs.filter(awaiting_q())
        if p.get("returnable") == "1":
            # a credit note can be raised against any real invoice, PAID included — goods come back after
            # payment all the time; only drafts and cancelled ones are no basis for a return
            qs = qs.filter(status__in=["posted", "partially_paid", "paid", "overdue"])
        if p.get("overdue") == "1":
            qs = qs.filter(status__in=["posted", "partially_paid", "overdue"]).filter(past_due_q(timezone.localdate()))   # goods delivered (owner, 6 Dec 2026)
        if p.get("customer_type"):
            # retailer / salon / wholesaler / LMT / other — several may be asked for at once (owner, 27 Oct 2026)
            qs = qs.filter(customer__type__in=p["customer_type"].split(","))
        if p.get("sale_person"):
            # the sales person the list shows (owner, 2 Dec 2026): the invoice's rep, else its order's, else the order's
            # trip's, else the delivery's trip's — the same chain as SalesInvoiceSerializer.get_sales_person
            r = p["sale_person"]
            qs = qs.filter(Q(rep_id=r) | Q(rep__isnull=True, order__rep_id=r) | Q(rep__isnull=True, order__rep__isnull=True, order__trip__rep_id=r)
                           | Q(rep__isnull=True, order__rep__isnull=True, order__trip__rep__isnull=True, delivery_note__trip__rep_id=r))
        if p.get("payment_mode") in ("cash", "credit"):
            # the Payment column's rule (SalesInvoice.payment_mode): the owner's choice on the invoice, else the order's, else the shop's credit days
            from apps.sales.models import payment_mode_q

            qs = qs.filter(payment_mode_q(p["payment_mode"]))
        return qs

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return Response(SalesInvoiceSerializer(InvoiceService.cancel(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=True, methods=["get", "post"], url_path="paid-to-supplier")
    def paid_to_supplier(self, request, pk=None):
        """
        The customer paid our supplier (Keune) straight for this bill (owner, 29 Dec 2026: "for some customer pay directly to
        keune ... keune payable account adjusted"). GET: the supplier of the bill's goods and what is left to pay. POST
        {supplier, amount, date, reference}: a receipt that pays the bill and takes as much off what we owe the supplier,
        on its oldest open bills (PaymentService.record, paid_to). The supplier's receipt number is required.
        """
        from datetime import date as day

        from apps.accounting.services import PaymentService
        from apps.partners.models import Supplier

        inv = self.get_object()
        if request.method == "GET":
            row = (inv.lines.exclude(variant__product__supplier__isnull=True).values("variant__product__supplier", "variant__product__supplier__name")
                   .annotate(n=Count("id")).order_by("-n").first())
            return Response({"supplier": str(row["variant__product__supplier"]) if row else None, "supplier_name": row["variant__product__supplier__name"] if row else "",
                             "balance": str(inv.balance)})
        if inv.status not in ("posted", "partially_paid", "overdue"):
            raise DomainError(f"{inv.number} is {inv.get_status_display().lower()} — only an open invoice can be paid.", code="not_open")
        d = request.data
        supplier = Supplier.objects.filter(pk=d.get("supplier")).first() if d.get("supplier") else None
        if supplier is None:
            raise DomainError("Pick the supplier the customer paid.", code="supplier", status_code=400)
        try:
            amount = Decimal(str(d.get("amount") or inv.balance))
            on = day.fromisoformat(str(d["date"])) if d.get("date") else None
        except (ArithmeticError, ValueError, TypeError):
            raise DomainError("Check the amount and the date.", code="bad_value", status_code=400) from None
        if amount > inv.balance + Decimal("0.005"):
            raise DomainError(f"More than what is left on {inv.number} ({inv.balance:,.2f}).", code="over_balance", status_code=400)
        pay = PaymentService.record(direction="in", partner_type="customer", partner_id=str(inv.customer_id), amount=amount, method="to_supplier", paid_to=supplier,
                                    date_=on, reference=(d.get("reference") or "").strip(), notes=d.get("notes") or "",
                                    allocations=[{"document_type": "sales_invoice", "document_id": str(inv.pk), "amount": amount}], auto_allocate=False)
        return Response({"payment": pay.number, "payment_id": str(pay.pk), "invoice": SalesInvoiceSerializer(self.get_object(), context=self.get_serializer_context()).data})

    @action(detail=True, methods=["post"], url_path="payment-mode")
    def payment_mode(self, request, pk=None):
        """The owner changes the bill's Cash or Credit (owner, 29 Dec 2026: "owner can edit the invoice's payment methord as well")."""
        m = request.membership
        if not (m and m.is_owner):
            raise DomainError("Only the owner can change Cash or Credit on an invoice.", code="owner_only", status_code=403)
        inv = InvoiceService.set_payment_mode(self.get_object(), request.data.get("payment_mode"))
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="settle-remaining")
    def settle_remaining(self, request, pk=None):
        """Close an invoice paid a few rupees short with a settlement discount (owner, 27 Nov 2026)."""
        from apps.accounting.services import PaymentService

        m = request.membership
        inv = PaymentService.settle_remaining(self.get_object(), over_limit_allowed=bool(m and (m.is_owner or m.has_perm("cash.settlement_over_limit"))), reason=request.data.get("reason", ""))
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="advance-tax-by-customer")
    def advance_tax_by_customer(self, request, pk=None):
        """The customer pays this bill's advance income tax to FBR himself (owner, 26 Dec 2026): off what he owes us and
        off what we owe FBR, with his CPR No. as the proof."""
        from .advance_tax import AdvanceTaxService

        inv = AdvanceTaxService.customer_pays(self.get_object(), reference=request.data.get("reference", ""), actor=request.user)
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="advance-tax-back")
    def advance_tax_back(self, request, pk=None):
        """Undo it: the customer owes the tax to us again, and we owe it to FBR."""
        from .advance_tax import AdvanceTaxService

        inv = AdvanceTaxService.undo(self.get_object(), reason=request.data.get("reason", ""), actor=request.user)
        return Response(SalesInvoiceSerializer(inv, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        """The customer refused this invoice's goods, nothing paid (owner, 30 Oct 2026, Case A): its order closes as
        Rejected — goods back once, the invoice's entries off the books. No return, no payment."""
        inv = self.get_object()
        reason = request.data.get("reason", "")
        filing = getattr(inv, "fbr_filing", None)
        if filing is not None and filing.status == "submitted":
            raise DomainError(f"{inv.number} is filed with FBR and cannot be reversed — record a return (credit note).", code="fbr_submitted")
        # reversing the sale cancels its order — the order's own Cancel rights apply (review, 30 Oct 2026)
        m = request.membership
        o = inv.order
        if o is not None and o.status not in ("cancelled", "rejected"):
            if not (m.is_owner or m.has_perm("sales.cancel_sales_order")):
                raise DomainError("You cannot cancel orders.", status_code=403)
            if o.status in ("confirmed", "on_hold_credit", "on_hold_stock", "issued", "dispatched") and not (m.is_owner or m.has_perm("sales.cancel_confirmed_order")):
                raise DomainError("Only the owner can cancel an order after it is confirmed.", status_code=403)
        if inv.status != "draft":
            CreditNoteService.unapply_foreign(inv)   # kept credit it took goes back to its returns
            inv.refresh_from_db()
        if inv.paid_amount > 0:
            raise DomainError(f"{inv.number} has money or a return against it — record a return (credit note) instead.", code="invoice_settled")
        if inv.order_id and inv.order.status not in ("cancelled", "rejected"):
            OrderService.customer_rejected(inv.order, reason)
        else:
            if inv.status != "draft":
                InvoiceService.reopen(inv, reason=f"rejected by the customer: {reason}")
                inv.refresh_from_db()
            InvoiceService.cancel(inv, reason=f"Customer rejected: {reason}")
        return Response(SalesInvoiceSerializer(SalesInvoice.objects.get(pk=inv.pk)).data)

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        from apps.sales.documents import invoice_pdf

        return invoice_pdf(request, self.get_object())

    @action(detail=True, methods=["post"])
    def discount(self, request, pk=None):
        """POST { action: "remove" | "apply", percent? } — only on a draft invoice."""
        inv = self.get_object()
        InvoiceService.set_discount(inv, action=request.data.get("action", "remove"), percent=request.data.get("percent"), actor=request.user)
        InvoiceService.sync_order(inv)   # the order follows its invoice (owner, 27 Oct 2026)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        """Posted → draft by reversing everything it booked — the owner's call, or a role holding the switch."""
        m = self.request.membership
        if not (m.is_owner or m.has_perm("sales.edit_posted_invoice")):
            raise DomainError("Only the owner can reopen a posted invoice for editing.", status_code=403)
        inv = InvoiceService.reopen(self.get_object(), reason=request.data.get("reason", ""), actor=request.user)
        return Response(self.get_serializer(inv).data)

    @action(detail=True, methods=["post"], url_path="fbr-validate")
    def fbr_validate(self, request, pk=None):
        """Dry-run this invoice against FBR — free, catches classification errors, issues no number."""
        from apps.fbr import services as fbr

        inv = self.get_object()
        if inv.status == "draft":
            raise DomainError("Post the invoice first — FBR files final invoices, not drafts.")
        filing = fbr.validate(inv, actor=request.user)
        return Response({"status": filing.status, "code": filing.validate_code, "sandbox": filing.sandbox})

    @action(detail=True, methods=["post"], url_path="fbr-submit")
    def fbr_submit(self, request, pk=None):
        """Post this invoice to FBR for real; the 28-character number lands on the printed copy."""
        from apps.fbr import services as fbr

        filing = fbr.submit(self.get_object(), actor=request.user)
        return Response({"status": filing.status, "fbr_invoice_number": filing.fbr_invoice_number,
                         "sandbox": filing.sandbox})

    @action(detail=True, methods=["get"], url_path="fbr-data")
    def fbr_data(self, request, pk=None):
        """The tax invoice as FBR sees it: the JSON sent (or that would be), and FBR's replies after filing."""
        from apps.fbr import services as fbr

        inv = self.get_object()
        if inv.force_tax_type_id is None:
            raise DomainError("Only a tax invoice goes to FBR — switch the tax on first.", code="not_tax_invoice")
        return Response(fbr.filing_view(inv))

    @action(detail=True, methods=["post"], url_path="fbr-post")
    def fbr_post(self, request, pk=None):
        """ONE button for a posted tax invoice (owner, 27 Oct 2026: "after submit also give button to post to fbr"):
        validate, and only if FBR passes it, post it for real — the guide's validate-before-post rule, in one click."""
        from apps.fbr import services as fbr

        inv = self.get_object()
        if inv.status in ("draft", "cancelled"):
            raise DomainError("Post the invoice to the ledger first — FBR files final invoices, not drafts.")
        if inv.force_tax_type_id is None:
            raise DomainError("Only a tax invoice goes to FBR — switch the tax on first.", code="not_tax_invoice")
        filing = getattr(inv, "fbr_filing", None)
        if filing is None or filing.status != "submitted":
            fbr.validate(inv, actor=request.user)
            filing = fbr.submit(inv, actor=request.user)
        return Response({"status": filing.status, "fbr_invoice_number": filing.fbr_invoice_number, "sandbox": filing.sandbox})

    @action(detail=True, methods=["post"])
    def tax(self, request, pk=None):
        """POST { apply: true|false, tax_type? } — the invoice's tax switch. A draft switches in place; a
        POSTED, unpaid invoice is reopened and switched in this ONE request (review + re-post by the user) —
        two separate calls could strand it reopened off the books when the switch refuses (audit, 26 Oct 2026).
        ATOMIC_REQUESTS rolls the reopen back with the refusal, so a failure leaves the invoice exactly posted."""
        from apps.catalog.models import TaxType

        inv = self.get_object()
        if inv.status in ("posted", "overdue") and not inv.paid_amount:
            m = request.membership
            if not (m.is_owner or m.has_perm("sales.edit_posted_invoice")):
                raise DomainError("Changing tax on a posted invoice needs the edit-posted right.", status_code=403)
            InvoiceService.reopen(inv, reason="tax switch", actor=request.user)
            inv.refresh_from_db()
        tt = TaxType.objects.filter(pk=request.data["tax_type"]).first() if request.data.get("tax_type") else None
        InvoiceService.set_tax(inv, apply=request.data.get("apply") in (True, "true", "1", 1), tax_type=tt,
                               actor=request.user)
        InvoiceService.sync_order(inv, tax=True)   # the order follows its invoice (owner, 27 Oct 2026)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["get"])
    def payments(self, request, pk=None):
        from apps.accounting.models import PaymentAllocation
        from apps.accounting.serializers import PaymentSerializer

        # a cancelled receipt pays nothing: listed, it read as the bill paid twice (owner, 2 Jan 2027: TDN-INV-01428 showed
        # 3,870 from TDN-RCPT-01238, cancelled 24 Dec, beside the 3,870 of TDN-RCPT-01429)
        pays = [a.payment for a in PaymentAllocation.objects.filter(document_type="sales_invoice", document_id=str(pk)).exclude(payment__status="cancelled").select_related("payment")]
        cols = RepCollection.objects.filter(allocations__contains=[{"invoice": str(pk)}])
        return Response({"payments": PaymentSerializer(pays, many=True).data, "rep_collections": RepCollectionSerializer(cols, many=True).data})

    @action(detail=False, methods=["get"])
    def stats(self, request):
        """
        The cards above the list (owner, 10 Nov 2026: "count is not correct"): the invoices the table shows, with its
        search and every filter, so a customer, a status or a date range picked there changes the cards too. Sales are
        what is on the books: a draft is not a sale yet. With a date range the sales card is that period's, else this
        month's.
        """
        from apps.reports.operational import invoice_sale

        qs = SalesInvoice.objects.filter(pk__in=self.filter_queryset(self.get_queryset()).order_by().values("pk"))
        today = timezone.localdate()
        open_qs = qs.filter(status__in=["posted", "partially_paid", "overdue"])
        agg = open_qs.aggregate(t=Sum("total"), p=Sum("paid_amount"))
        ov = open_qs.filter(past_due_q(today)).aggregate(t=Sum("total"), p=Sum("paid_amount"))
        period = bool(request.query_params.get("date_from") or request.query_params.get("date_to"))
        sales = qs.exclude(status__in=["draft", "cancelled"])
        if not period:
            sales = sales.filter(date__gte=today.replace(day=1))
        return Response({"open_count": open_qs.count(), "outstanding": str((agg["t"] or 0) - (agg["p"] or 0)), "overdue": str((ov["t"] or 0) - (ov["p"] or 0)),
                         "overdue_count": open_qs.filter(past_due_q(today)).count(),
                         # the sales reports' and the dashboard's figure: no 236G advance income tax, which is FBR's (25 Dec 2026)
                         "month_sales": str(sales.aggregate(s=Sum(invoice_sale()))["s"] or 0), "period": period})


class CreditNoteViewSet(DocumentViewSet):
    export_fields = ["number", "date", "customer_name", "invoice_number", "reason", "subtotal", "gst_pct", "tax1_total", "advance_tax_rate", "advance_tax_total", "total", "status"]
    export_labels = {"gst_pct": "GST %", "tax1_total": "GST", **ADVANCE_LABELS}   # owner, 27 Oct 2026: "GST (N%) … excel"
    serializer_class = CreditNoteSerializer
    # destroy needs either switch here; perform_destroy then holds a draft to the page's Delete, a posted return to its own
    perm_map = page_perms("credit_notes", {"post": "sales.add_credit_note", "apply": "sales.add_credit_note", "refund": "sales.add_credit_note",
                                           "destroy": ["sales.delete_credit_note", "sales.delete_posted_credit_note"], "pdf": "sales.view_credit_note"})
    filterset_fields = ["status", "customer", "invoice"]
    search_fields = ["number", "customer__name", "reason"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    queryset = CreditNote.objects.select_related("customer", "invoice", "warehouse", "journal").prefetch_related("lines__variant")

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        """The return as a document (owner, 26 Nov 2026: Daily sale report downloads a PDF of every row)."""
        from apps.sales.documents import credit_note_pdf

        return credit_note_pdf(request, self.get_object())

    def perform_update(self, serializer):
        """A return keeps its customer, invoice and lines (review, 30 Oct 2026): a posted one changes only its words;
        a draft also its date and warehouse — a different return is a new one (delete the draft, record it again)."""
        cn = serializer.instance
        d = serializer.validated_data
        allowed = {"reason", "notes"} if cn.status != "draft" else {"reason", "notes", "date", "warehouse", "applied_to_invoice"}
        refused = sorted(k for k in d if k not in allowed and (k != "lines" or cn.status != "draft" or d[k] is not None))
        if refused:
            raise DomainError(f"{cn.number}'s {', '.join(refused)} cannot change — " + ("only its reason and notes once posted." if cn.status != "draft" else "delete the draft and record the return again."), code="locked")
        serializer.save()

    def perform_destroy(self, instance):
        """A DRAFT return is thrown away (the page's Delete) — it moved no stock and booked nothing. A POSTED one is deleted
        with everything it did, behind its own switch, the owner's unless granted (owner, 12 Nov 2026)."""
        m = self.request.membership
        if instance.status == "draft":
            if not (m.is_owner or m.has_perm("sales.delete_credit_note")):
                raise DomainError("You cannot delete credit notes.", status_code=403)
            AuditService.log("credit_note.deleted", instance, before={"number": instance.number, "total": str(instance.total)})
            instance.delete()
            return
        if not (m.is_owner or m.has_perm("sales.delete_posted_credit_note")):
            raise DomainError("Deleting a posted credit note is the owner's, unless the role is given it.", status_code=403)
        CreditNoteService.delete_posted(instance, reason=self.request.query_params.get("reason") or self.request.data.get("reason", ""), actor=self.request.user)

    def perform_create(self, serializer):
        d = serializer.validated_data
        serializer.instance = CreditNoteService.create(customer=d["customer"], lines=[dict(l) for l in d["lines"]], invoice=d.get("invoice"), warehouse=d.get("warehouse"), date=d.get("date"), reason=d.get("reason", ""), notes=d.get("notes", ""), applied_to_invoice=d.get("applied_to_invoice", True))
        if self.request.data.get("post"):
            CreditNoteService.post(serializer.instance)
            self._settle(serializer.instance, self.request.data.get("settlement") or {})

    def _settle(self, cn, settlement):
        """What to do with the customer's credit, chosen on the return form (owner, 30 Oct 2026: "give multiple
        options for customer amount return"): keep it for their next invoice (the default), apply it to open
        invoices now, and/or refund part or all of it in cash, by bank transfer or by cheque."""
        cn.refresh_from_db()
        if cn.available_credit <= 0:
            return
        choice = settlement.get("choice") or ("refund" if settlement.get("refund") else "apply" if settlement.get("apply") else "keep")
        if choice == "apply":
            rows = []
            for a in settlement.get("apply") or []:
                inv = SalesInvoice.objects.filter(pk=a.get("invoice"), customer_id=cn.customer_id).first()
                if inv is None:
                    continue
                cn.refresh_from_db()
                # a blank amount takes as much of the credit as the invoice still owes
                want = Decimal(str(a.get("amount"))) if a.get("amount") not in (None, "") else min(cn.available_credit, inv.balance)
                rows.append({"invoice": str(inv.pk), "amount": str(want)})
                CreditNoteService.apply(cn, rows[-1:])
        elif choice == "refund":
            refund = dict(settlement.get("refund") or {})
            # a blank amount refunds all of the credit
            if refund.get("amount") in (None, ""):
                refund["amount"] = str(cn.available_credit)
            if Decimal(str(refund["amount"])) > 0:
                self._refund(cn, refund)

    def _refund(self, cn, d):
        from apps.accounting.models import BankAccount, CashAccount

        m = self.request.membership
        if not (m.is_owner or m.has_perm("cash.make_payment")):
            raise DomainError("Refunding pays money out — it needs the Payments → Pay right.", status_code=403)
        return CreditNoteService.refund(
            cn, amount=d.get("amount"), method=d.get("method") or "cash",
            cash_account=CashAccount.objects.filter(pk=d.get("cash_account")).first() if d.get("cash_account") else None,
            bank_account=BankAccount.objects.filter(pk=d.get("bank_account")).first() if d.get("bank_account") else None,
            cheque_no=d.get("cheque_no") or "", cheque_date=d.get("cheque_date") or None, reference=d.get("reference") or "",
            date=d.get("date") or None, actor=self.request.user)

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        cn = CreditNoteService.post(self.get_object())
        self._settle(cn, request.data.get("settlement") or {})
        return Response(CreditNoteSerializer(CreditNote.objects.get(pk=cn.pk)).data)

    @action(detail=True, methods=["post"])
    def apply(self, request, pk=None):
        """`POST /credit-notes/{id}/apply {allocations: [{invoice, amount}]}` — the credit settles open invoices."""
        cn = CreditNoteService.apply(self.get_object(), request.data.get("allocations") or [])
        return Response(CreditNoteSerializer(CreditNote.objects.get(pk=cn.pk)).data)

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        """`POST /credit-notes/{id}/refund {amount, method: cash|bank_transfer|cheque, cash_account | bank_account,
        cheque_no?, cheque_date?, reference?, date?}` — pay the credit back to the customer."""
        cn = self.get_object()
        self._refund(cn, request.data)
        return Response(CreditNoteSerializer(CreditNote.objects.get(pk=cn.pk)).data)


class RepCollectionViewSet(DocumentViewSet):
    export_fields = ["number", "date", "rep_name", "customer_name", "amount", "method", "reference", "status", "settlement_number"]
    serializer_class = RepCollectionSerializer
    perm_map = page_perms(
        "rep_collections",
        {"unsettled": extra_perm("rep_collections", "settle")},
        also={
            "list": ["external.view_own_collections"],
            "retrieve": ["external.view_own_collections"],
            "create": ["external.record_collection"],
        },
    )
    filterset_fields = ["status", "rep", "customer", "method", "settlement"]
    search_fields = ["number", "customer__name", "rep__name", "reference"]
    ordering_fields = ["date", "amount", "created_at"]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        return _rep_scope(self.request, RepCollection.objects.select_related("rep", "customer", "settlement", "recorded_by", "journal"))

    def create(self, request, *args, **kwargs):
        """Cash is collected at the shop, so a rep with a working area has to be standing in it."""
        from apps.partners.geofence import GeoFenceService
        from apps.partners.models import Customer, SupplierRep

        m = request.membership
        rep = m.supplier_rep if m.supplier_rep_id else SupplierRep.objects.filter(pk=request.data.get("rep")).first()
        customer = Customer.objects.filter(pk=request.data.get("customer")).first()
        blocked = GeoFenceService.guard(rep=rep, gps=request.data.get("gps"), action="collection", customer=customer)
        return blocked or super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        d = serializer.validated_data
        m = self.request.membership
        rep = m.supplier_rep if m.supplier_rep_id else d.get("rep")
        if rep is None:
            raise DomainError("rep is required.")
        serializer.instance = RepCollectionService.record(rep=rep, customer=d["customer"], amount=d["amount"], date=d.get("date"), method=d.get("method", "cash"), reference=d.get("reference", ""), allocations=d.get("allocations") or None, notes=d.get("notes", ""), gps=d.get("gps"))

    @action(detail=False, methods=["get"])
    def unsettled(self, request):
        qs = self.get_queryset().filter(status="held_by_rep")
        if request.query_params.get("rep"):
            qs = qs.filter(rep_id=request.query_params["rep"])
        by_rep = qs.values("rep_id", "rep__name").annotate(total=Sum("amount"), n=Count("id"))
        return Response({"by_rep": [{"rep_id": str(r["rep_id"]), "rep": r["rep__name"], "total": str(r["total"]), "count": r["n"]} for r in by_rep], "collections": RepCollectionSerializer(qs, many=True).data})


class RepSettlementViewSet(DocumentViewSet):
    export_fields = ["number", "date", "rep_name", "amount", "received_by_name", "journal_number", "collection_numbers"]
    serializer_class = RepSettlementSerializer
    perm_map = page_perms("rep_settlements")
    filterset_fields = ["rep"]
    search_fields = ["number", "rep__name"]
    http_method_names = ["get", "post", "head", "options"]
    queryset = RepSettlement.objects.select_related("rep", "received_by", "journal").prefetch_related("collections__customer")

    def perform_create(self, serializer):
        d = serializer.validated_data
        if not d.get("cash_account") and not d.get("bank_account"):   # never Cash in Hand by itself (owner, 6 Dec 2026)
            raise DomainError("Pick where the money went — a cash or bank account.", code="money_account")
        serializer.instance = RepCollectionService.settle(rep=d["rep"], collections=list(d["collections"]), cash_account=d.get("cash_account"), bank_account=d.get("bank_account"), date=d.get("date"), notes=d.get("notes", ""))


class DiscountContributionViewSet(TenantModelViewSet):
    """The co-funded discount table (Settings): add/edit/delete/list the total % → distributor/company split."""
    serializer_class = DiscountContributionSerializer
    # the % list behind every discount dropdown (customer, order, invoice) is readable by whoever fills one in —
    # not only by Settings (TDN supervisor, 29 Oct 2026: the customer form's Discount dropdown was empty). Totals
    # only: who funds each % stays on the Settings page (owner, 29 Oct 2026).
    perm_map = page_perms("settings_discount_contributions", {"rates": [
        "settings.view_discount_contribution", "customers.add_customer", "customers.change_customer",
        "sales.add_sales_order", "sales.change_sales_order", "sales.add_invoice", "sales.change_invoice"]})
    pagination_class = None
    queryset = DiscountContribution.objects.all()

    @action(detail=False, methods=["get"])
    def rates(self, request):
        """
        `GET /api/v1/settings/discount-contributions/rates` — the active total %s, nothing else. A salon bracket's
        "up to" % is offered too (owner, 8 Nov 2026), so a salon discount is picked without inventing a split for it
        in the discount table.
        """
        rows = {r.total_pct.normalize(): {"id": str(r.id), "total_pct": str(r.total_pct)} for r in self.get_queryset().filter(is_active=True)}
        for b in SalonDiscountBracket.objects.filter(is_active=True):
            rows.setdefault(b.up_to_pct.normalize(), {"id": str(b.id), "total_pct": str(b.up_to_pct)})
        return Response([rows[k] for k in sorted(rows)])


class SalonDiscountBracketViewSet(TenantModelViewSet):
    """Salon discount sharing (Settings): the distributor's fixed % below the T.P, and the discount %s offered for salons."""
    serializer_class = SalonDiscountBracketSerializer
    perm_map = page_perms("settings_discount_contributions", {"share": "settings.view_discount_contribution"})
    pagination_class = None
    queryset = SalonDiscountBracket.objects.all()

    @action(detail=False, methods=["get", "post"])
    def share(self, request):
        """
        `GET|POST /api/v1/settings/salon-discount-sharing/share {distributor_pct}` — what the distributor bears of a
        salon line sold below the T.P, in % of the R.P (owner, 14 Nov 2026: 3); the company bears the rest. Changing it
        needs the page's Edit, and reaches invoices posted from then on.
        """
        from apps.core.permissions import has_tenant_perm
        from apps.core.tenancy import get_current_tenant

        tenant = get_current_tenant()
        if request.method == "POST":
            if not has_tenant_perm(request, "settings.change_discount_contribution"):
                raise DomainError("You may not change who bears a salon's discount.", status_code=403, code="forbidden")
            try:
                value = Decimal(str(request.data.get("distributor_pct")))
            except Exception:
                value = Decimal("-1")
            if not Decimal("0") <= value <= Decimal("100"):
                raise DomainError("The distributor's share must be from 0 to 100% of the R.P.", status_code=400, code="bad_share")
            tenant.settings = {**(tenant.settings or {}), "salon_distributor_pct": float(value)}
            tenant.save(update_fields=["settings"])
        return Response({"distributor_pct": f"{Decimal(str(tenant.setting('salon_distributor_pct') or 0)).normalize():f}"})


class CompanyClaimViewSet(DocumentViewSet):
    """The manufacturer's share of invoice discounts, raised automatically on posting. Read-only + settle/cancel."""
    serializer_class = CompanyClaimSerializer
    # cancelling a claim is its Delete switch (it was open to anyone in the company, 7 Dec 2026)
    perm_map = page_perms("company_claims", {"settle": "sales.settle_company_claim", "net_off": "sales.settle_company_claim", "cancel": "sales.delete_company_claim"})
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ["status", "supplier", "invoice"]
    search_fields = ["number", "supplier__name", "invoice__number"]

    def get_queryset(self):
        return CompanyClaim.objects.select_related("supplier", "invoice", "invoice__customer", "journal").prefetch_related("lines__variant")

    @action(detail=True, methods=["post"])
    def settle(self, request, pk=None):
        d = request.data
        if not d.get("cash_account") and not d.get("bank_account"):   # never Cash in Hand by itself (owner, 6 Dec 2026)
            raise DomainError("Pick where the money went — a cash or bank account.", code="money_account")
        CompanyClaimService.settle_receipt(
            self.get_object(), amount=d.get("amount"), method=d.get("method", "bank_transfer"),
            cash_account=d.get("cash_account") or None, bank_account=d.get("bank_account") or None,
            date=d.get("date") or None, reference=d.get("reference", ""),
        )
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post"], url_path="net-off")
    def net_off(self, request, pk=None):
        CompanyClaimService.net_off(self.get_object(), amount=request.data.get("amount"), date=request.data.get("date") or None, notes=request.data.get("notes", ""))
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        CompanyClaimService.cancel(self.get_object(), reason=request.data.get("reason", ""))
        return Response(self.get_serializer(self.get_object()).data)
