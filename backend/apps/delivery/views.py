from decimal import Decimal

from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from apps.accounts.page_permissions import extra_perm, page_perms
from apps.core.exceptions import DomainError
from apps.core.permissions import IsTenantUser, has_tenant_perm, require_perm
from apps.core.viewsets import DocumentViewSet, ExportableMixin, TenantModelViewSet, warehouse_scope
from apps.sales.models import SalesOrder

from .models import DeliveryNote, DeliveryTrip, Driver, FuelRate, PickList, Vehicle, VehicleLog
from .serializers import DeliveryNoteSerializer, DeliveryTripListSerializer, DeliveryTripSerializer, DriverSerializer, FuelRateSerializer, PickListSerializer, VehicleLogSerializer, VehicleSerializer
from .services import DeliveryService, PickListService, TripService


def trip_for_delivery(request, dn):
    """The trip a delivery with none makes on the spot (owner, 11 Nov 2026), from the driver, vehicle and delivery person
    the request names. Making a trip is the trips page's right; whoever lacks it is told to put the order on one."""
    from apps.accounts.models import User

    if dn.trip_id or not request.tenant.setting("delivery_needs_trip"):
        return None
    d = request.data
    if (d.get("driver") or d.get("delivery_rep")) and not has_tenant_perm(request, "delivery.add_trip"):
        raise DomainError(f"You can record deliveries but not make trips: ask someone who can to put {dn.order.number} on a trip.", code="forbidden", status_code=403)
    driver, delivery_rep = crew_of(Driver.objects.filter(pk=d.get("driver") or None).first(),
                                   User.objects.filter(pk=d.get("delivery_rep") or None, memberships__tenant=request.tenant).first())
    return DeliveryService.trip_on_the_spot(dn, driver=driver, vehicle=Vehicle.objects.filter(pk=d.get("vehicle") or None).first(), delivery_rep=delivery_rep)


def crew_of(driver=None, delivery_rep=None):
    """(driver, delivery person) of a trip: the driver IS the delivery person (owner, 29 Nov 2026), so his app login is
    the trip's delivery person; an older caller naming only the delivery person gets the driver record of that login."""
    if delivery_rep is None and driver is not None and driver.user_id:
        delivery_rep = driver.user
    if driver is None and delivery_rep is not None:
        driver = Driver.objects.filter(user=delivery_rep, is_active=True).first()
    return driver, delivery_rep


def default_warehouse():
    """The warehouse a new trip leaves from when none is chosen: the company's default, else its only one."""
    from apps.inventory.models import Warehouse

    usable = Warehouse.objects.filter(is_active=True).exclude(type__in=("van", "quarantine"))
    return usable.filter(is_default=True).first() or (usable.first() if usable.count() == 1 else None)


def _money(value):
    """Group thousands. A driver reads this sheet on paper in a van, where 105120.9484 is easily misread."""
    return f"{Decimal(value or 0):,.2f}"


def _qty(value):
    """Quantities are stored with three decimals; a driver counting cartons wants "39", not "39.000"."""
    q = Decimal(value or 0)
    return f"{q.to_integral_value():f}" if q == q.to_integral_value() else f"{q.normalize():f}"


def _logo_url(tenant):
    from apps.core.documents import logo_url

    return logo_url(tenant)


def dispatch_sheet_context(trip, tenant):
    """
    Everything the dispatch sheet template prints, for a trip.

    Stops in delivery sequence with the customer, phone, address and what to drop, the order value and
    whether it is a cash or credit customer. The totals and the cash due are worked out here rather than in
    the template because the trip does not store them. Kept separate from the PDF response so the document's
    content can be asserted without going through the renderer.
    """
    stops, qty_total, line_count, orders_value, cash_due = [], Decimal("0"), 0, Decimal("0"), Decimal("0")
    for note in trip.delivery_notes.all():
        lines = list(note.lines.all())
        loaded = sum((line.qty_loaded for line in lines), Decimal("0"))
        credit_days = note.customer.credit_days or 0
        order_total = note.order.total or Decimal("0")
        # reverse one-to-one: an uninvoiced note raises AttributeError here, so getattr gives None
        invoice = getattr(note, "invoice", None)
        stops.append({
            "note": note,
            "lines": [{"variant": line.variant, "batch": line.batch, "loaded": _qty(line.qty_loaded),
                       # blank on a sheet that is still going out, so the driver can write the count in
                       "delivered": _qty(line.qty_delivered) if note.delivered_at else "",
                       "returned": _qty(line.qty_returned) if note.delivered_at else ""} for line in lines],
            "terms": "cash on delivery" if not credit_days else f"{credit_days}-day credit",
            "order_total": _money(order_total),
            # "" rather than "0.00" so the template can leave the line out for a credit stop
            "cash_collected": _money(note.cash_collected) if note.cash_collected else "",
            "invoice_number": invoice.number if invoice else "",
            "qty_loaded": _qty(loaded),
            "qty_delivered": _qty(sum((line.qty_delivered for line in lines), Decimal("0"))) if note.delivered_at else "",
            "qty_returned": _qty(sum((line.qty_returned for line in lines), Decimal("0"))) if note.delivered_at else "",
        })
        qty_total += loaded
        line_count += len(lines)
        orders_value += order_total
        if not credit_days:
            cash_due += order_total

    return {
        "trip": trip, "tenant": tenant, "logo_url": _logo_url(tenant),
        "stops": stops, "qty_total": _qty(qty_total), "line_count": line_count,
        "orders_value": _money(orders_value), "cash_due": _money(cash_due) if cash_due else "",
        "fuel_amount": _money(trip.fuel_amount), "expense_amount": _money(trip.expense_amount),
        "cash_collected": _money(trip.cash_collected),
    }


def _dispatch_sheet_pdf(request, trip):
    """The dispatch sheet as a PDF: the paper the driver carries out of the warehouse."""
    from django.template.loader import render_to_string
    from weasyprint import HTML

    html = render_to_string("delivery/dispatch_sheet.html", dispatch_sheet_context(trip, request.tenant))
    resp = HttpResponse(HTML(string=html).write_pdf(), content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{trip.number}.pdf"'
    return resp


def _driver_scope(request, qs, field="driver"):
    """
    Delivery staff see only the trips they are on — as its driver, its delivery person or its helper (owner, 27 Nov 2026:
    the Delivery Rider "will collect all the order he need to deliver only"; until then a delivery person with no driver
    record saw every trip). A rep sees the trips that carry them; office users see every trip.
    """
    m = getattr(request, "membership", None)
    if m is None or m.is_owner or m.has_perm("delivery.view_all_trips"):
        return qs
    at = field[: -len("driver")]   # "" on a trip, "trip__" on a delivery note
    drivers = list(Driver.objects.filter(user=request.user).values_list("id", flat=True))
    own = Q(**{f"{at}delivery_rep": request.user}) | Q(**{f"{at}helper": request.user})
    if drivers:
        return qs.filter(own | Q(**{f"{at}driver__in": drivers}))
    if m.supplier_rep_id:
        return qs.filter(**{f"{at}rep": m.supplier_rep_id})
    # the phone app's delivery mode: may confirm a delivery, may not change an order
    if (m.has_perm("delivery.complete_delivery") or m.has_perm("delivery.report_arrival")) and not m.has_perm("sales.change_sales_order"):
        return qs.filter(own)
    return qs


class VehicleViewSet(TenantModelViewSet):
    serializer_class = VehicleSerializer
    perm_map = page_perms("vehicles", {"logs": "delivery.view_vehicle"})
    search_fields = ["reg_no", "make_model"]
    filterset_fields = ["is_active", "owner_type", "type"]
    pagination_class = None

    def get_queryset(self):
        return Vehicle.objects.annotate(trips_count=Count("trips"))

    @action(detail=True, methods=["get"])
    def logs(self, request, pk=None):
        return Response(VehicleLogSerializer(VehicleLog.objects.filter(vehicle_id=pk).select_related("trip")[:200], many=True).data)


class FuelRateViewSet(TenantModelViewSet):
    """
    The price of a km in fuel, from a date (owner, 29 Nov 2026: "enter price per km and it take the latest price and keep
    record of old as well"). A new price is a new row from its own date; old ones are never edited, only listed (a wrong
    one may be deleted). Rights: the vehicles page.
    """
    serializer_class = FuelRateSerializer
    perm_map = page_perms("vehicles")
    pagination_class = None
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_queryset(self):
        return FuelRate.objects.select_related("vehicle", "created_by").order_by("-effective_from", "-created_at")

    def get_serializer_context(self):
        from .fuel import rate_for

        ctx = super().get_serializer_context()
        if self.action == "list":
            today = rate_for(None)
            mine = {rate_for(v) for v in Vehicle.objects.filter(fuel_rates__isnull=False).distinct()}
            ctx["in_use"] = {r.pk for r in ({today} | mine) if r is not None}
        return ctx

    def perform_create(self, serializer):
        from apps.core.audit import AuditService

        rate = serializer.save(created_by=self.request.user)
        AuditService.log("fuel_rate.added", rate, after={"price_per_km": str(rate.price_per_km), "from": str(rate.effective_from), "vehicle": rate.vehicle.reg_no if rate.vehicle_id else None})

    def perform_destroy(self, instance):
        from apps.core.audit import AuditService

        AuditService.log("fuel_rate.deleted", instance, before={"price_per_km": str(instance.price_per_km), "from": str(instance.effective_from)})
        instance.delete()


class DriverViewSet(TenantModelViewSet):
    serializer_class = DriverSerializer
    perm_map = page_perms("drivers")
    search_fields = ["name", "phone", "cnic", "license_no"]
    filterset_fields = ["is_active", "default_vehicle"]
    pagination_class = None

    def get_queryset(self):
        return Driver.objects.select_related("default_vehicle", "user").annotate(trips_count=Count("trips"))


class PickListViewSet(DocumentViewSet):
    serializer_class = PickListSerializer
    perm_map = page_perms("load_forms", {
        "picks": "delivery.change_load_form",
        "scans": "delivery.change_load_form",
        "send": "delivery.change_load_form",
        "cancel": "delivery.change_load_form",
        "lines": "delivery.change_load_form",
        "issue": extra_perm("load_forms", "issue"),
        "in_stock": extra_perm("load_forms", "issue"),
        "complete": "delivery.change_load_form",
        "create_dispatch": "delivery.add_trip",
        "pdf": "delivery.view_load_form",
        "preview": "delivery.add_load_form",
    })
    filterset_fields = ["status", "warehouse", "picker"]
    search_fields = ["number"]
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        return warehouse_scope(self.request, PickList.objects.select_related("warehouse", "picker").prefetch_related("orders", "lines__variant", "lines__batch", "lines__bin", "lines__order_line__order"))

    def perform_create(self, serializer):
        """Made only on Save or Send (owner, 12 Nov 2026): `lines` [{order_line, qty}] are the corrections made on the
        preview, `send: true` hands it to the warehouse in the same step."""
        d = serializer.validated_data
        rows = self.request.data.get("lines")
        quantities = {str(r.get("order_line")): r.get("qty") for r in rows} if isinstance(rows, list) else None
        pl = PickListService.create(warehouse=d["warehouse"], orders=list(d.get("orders", [])), notes=d.get("notes", ""), quantities=quantities)
        if self.request.data.get("send") in (True, "true", "1", 1):
            if not (self.request.membership.is_owner or self.request.membership.has_perm("delivery.change_load_form")):
                raise DomainError("You can save the load form, not send it.", status_code=403)
            pl = PickListService.send(pl)
        serializer.instance = pl

    @action(detail=False, methods=["get"])
    def preview(self, request):
        """What Create load form would put on the form for one order, nothing saved: per item the order's pending
        quantity, what to pick and from which batches, and what the warehouse holds free now."""
        from apps.inventory.models import Warehouse
        from apps.inventory.services import StockService
        from apps.sales.models import SalesOrder

        wh = Warehouse.objects.filter(pk=request.query_params.get("warehouse")).first()
        order = SalesOrder.objects.filter(pk=request.query_params.get("order")).select_related("customer").first()
        if wh is None or order is None:
            raise DomainError("Choose the warehouse and the order.", status_code=400)
        if order.status not in ("confirmed", "partially_delivered") or order.warehouse_id != wh.pk:
            raise DomainError("Select a confirmed order from this warehouse.")
        rows = {}
        for p in PickListService.plan(warehouse=wh, order=order):
            ol = p["order_line"]
            r = rows.setdefault(str(ol.pk), {"order_line": str(ol.pk), "variant": str(ol.variant_id), "variant_name": ol.variant.name, "sku": ol.variant.sku,
                                             "pending": str(p["pending"]), "qty": Decimal("0"), "batches": [],
                                             "available": str(StockService.available(ol.variant, wh))})
            r["qty"] += p["qty"]
            r["batches"].append({"batch_no": p["batch"].batch_no if p["batch"] else "", "expiry": p["batch"].expiry_date.isoformat() if p["batch"] and p["batch"].expiry_date else None, "qty": str(p["qty"])})
        for r in rows.values():
            r["qty"] = str(r["qty"])
        return Response({"order": str(order.pk), "order_number": order.number, "customer_name": order.customer.name, "lines": list(rows.values())})

    @action(detail=True, methods=["post"])
    def picks(self, request, pk=None):
        return Response(PickListSerializer(PickListService.record_picks(self.get_object(), request.data.get("picks", [])), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def scans(self, request, pk=None):
        return Response(PickListSerializer(PickListService.scans(self.get_object(), request.data.get("scans", [])), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def lines(self, request, pk=None):
        """Save corrections to a load form that has not gone to the warehouse yet: {lines: [{line_id, qty_to_pick}], notes?}."""
        pl = PickListService.update_lines(self.get_object(), request.data.get("lines") or [], request.data.get("notes"))
        return Response(PickListSerializer(pl, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        """Hand the load form over to the warehouse."""
        return Response(PickListSerializer(PickListService.send(self.get_object()), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Take back a load form nothing has left the warehouse on: {reason?}. Its orders are free for another one."""
        return Response(PickListSerializer(PickListService.cancel(self.get_object(), request.data.get("reason", "")), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def issue(self, request, pk=None):
        """Warehouse issue: record the quantities handed over, drop the stock and open the delivery note."""
        pl = PickListService.issue(self.get_object(), request.data.get("issues") or request.data.get("picks"), allow_short=request.data.get("allow_short", True))
        return Response(PickListSerializer(pl, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="in-stock")
    def in_stock(self, request, pk=None):
        """What each line can take out of the warehouse now, for the issue window. {"lines": {id: qty}} or {"lines": null}."""
        got = PickListService.in_stock(self.get_object())
        return Response({"lines": None if got is None else {str(k): format(v.normalize(), "f") for k, v in got.items()}})

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        return Response(PickListSerializer(PickListService.complete(self.get_object()), context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="create-dispatch")
    def create_dispatch(self, request, pk=None):
        """Loader form is packed → hand it over as a dispatch (trip) with driver, vehicle, sales rep and delivery rep."""
        from apps.accounts.models import User
        from apps.delivery.models import Driver, Vehicle
        from apps.partners.models import Route, SupplierRep

        pl = self.get_object()
        d = request.data
        # every trip names who delivers it (owner, 27 Oct 2026: "Delivery Person field mandatory") — the driver, whose
        # login is the trip's delivery person (owner, 29 Nov 2026)
        driver, delivery_rep = crew_of(Driver.objects.filter(pk=d.get("driver") or None).first(),
                                       User.objects.filter(pk=d.get("delivery_rep") or None, memberships__tenant=request.tenant).first())
        if driver is None and delivery_rep is None:
            raise DomainError("Choose the delivery person for this trip — it is required.", code="delivery_person_required", errors={"driver": ["Required."]})
        trip = TripService.from_picklist(
            pl,
            driver=driver,
            vehicle=Vehicle.objects.filter(pk=d.get("vehicle")).first(),
            rep=SupplierRep.objects.filter(pk=d.get("rep")).first(),
            delivery_rep=delivery_rep,
            loader=User.objects.filter(pk=d.get("loader"), memberships__tenant=request.tenant).first(),
            helper=User.objects.filter(pk=d.get("helper"), memberships__tenant=request.tenant).first(),
            route=Route.objects.filter(pk=d.get("route")).first(),
            date=d.get("date") or None,
            notes=d.get("notes", ""),
        )
        return Response(DeliveryTripSerializer(trip).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        from django.template.loader import render_to_string
        from weasyprint import HTML

        pl = self.get_object()
        html = render_to_string("delivery/picklist.html", {"pl": pl, "tenant": request.tenant})
        resp = HttpResponse(HTML(string=html).write_pdf(), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{pl.number}.pdf"'
        return resp


class TripViewSet(DocumentViewSet):
    perm_map = page_perms("trips", {
        "assign_orders": "delivery.change_trip",
        "remove_order": "delivery.change_trip",
        "reorder_stops": "delivery.change_trip",
        "load": "delivery.change_trip",
        "start": extra_perm("trips", "start"),
        "plan_route": [extra_perm("trips", "start"), "delivery.change_trip"],
        # the delivery person's day: every stop of his trips that day, in the order to drive them (owner, 29 Nov 2026)
        "day_route": "delivery.view_trip",
        "day_route_plan": [extra_perm("trips", "start"), "delivery.change_trip"],
        "day_route_reorder": "delivery.change_trip",
        "close": extra_perm("trips", "close"),
        "cancel": "delivery.delete_trip",
        "reconciliation": "delivery.view_trip",
        "dispatch_sheet": "delivery.view_trip",
        "trip_sheet": "delivery.view_trip",
        "stats": "delivery.view_trip",
    })
    filterset_fields = ["status", "warehouse", "driver", "vehicle", "rep", "date"]
    search_fields = ["number", "driver__name", "vehicle__reg_no", "delivery_notes__order__number", "delivery_notes__customer__name"]
    ordering_fields = ["date", "number", "created_at"]
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_serializer_class(self):
        return DeliveryTripListSerializer if self.action == "list" else DeliveryTripSerializer

    def get_queryset(self):
        qs = DeliveryTrip.objects.select_related("warehouse", "driver", "vehicle", "rep", "route", "closed_by")
        if self.action != "list":
            qs = qs.prefetch_related("delivery_notes__lines__variant", "delivery_notes__lines__batch", "delivery_notes__lines__order_line", "delivery_notes__order", "delivery_notes__customer", "delivery_notes__invoice")
        qs = _driver_scope(self.request, qs)
        qs = warehouse_scope(self.request, qs)
        p = self.request.query_params
        if p.get("date_from"):
            qs = qs.filter(date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(date__lte=p["date_to"])
        if p.get("active") == "1":
            qs = qs.filter(status__in=["planned", "loading", "out_for_delivery", "completed"])
        return qs.distinct()

    def perform_create(self, serializer):
        d = serializer.validated_data
        # the driver is the delivery person (owner, 29 Nov 2026: "change driver field to Delivery Person ... no need for
        # optional delivery person field as driver was the delivery person"): his app login is the trip's delivery person
        driver, delivery_rep = crew_of(d.get("driver"), d.get("delivery_rep"))
        if driver is None and delivery_rep is None:
            raise DomainError("Choose the delivery person for this trip — it is required.", code="delivery_person_required", errors={"driver": ["Required."]})
        warehouse = d.get("warehouse") or default_warehouse()
        if warehouse is None:
            raise DomainError("Choose the warehouse.", errors={"warehouse": ["Required."]})
        orders = list(SalesOrder.objects.filter(id__in=d.pop("order_ids", [])))
        serializer.instance = TripService.create(warehouse=warehouse, date=d.get("date"), driver=driver, vehicle=d.get("vehicle"), rep=d.get("rep"), delivery_rep=delivery_rep, loader=d.get("loader"), helper=d.get("helper"), route=d.get("route"), orders=orders, notes=d.get("notes", ""), picklist=d.get("picklist"))

    def perform_update(self, serializer):
        trip = serializer.instance
        if trip.status not in ("planned", "loading"):
            raise DomainError("Trip can only be edited before it starts.")
        # who drives and in what is its own switch — editing the dispatch does not imply crewing it
        crew = {"driver", "vehicle", "helper", "delivery_rep", "loader"}
        changed = {f for f in crew if f in serializer.validated_data and getattr(trip, f"{f}_id") != getattr(serializer.validated_data.get(f), "pk", None)}
        if changed and not has_tenant_perm(self.request, extra_perm("trips", "assign_driver")):
            raise DomainError("You can edit this dispatch, but not change its driver, vehicle or crew.", code="forbidden", status_code=403)
        v = serializer.validated_data
        if "driver" in v and "delivery_rep" not in v and v.get("driver") is not None and v["driver"].pk != trip.driver_id:
            # a new delivery person: his login follows, unless the trip named someone else on purpose
            old_login = trip.driver.user_id if trip.driver_id else None
            if trip.delivery_rep_id is None or trip.delivery_rep_id == old_login:
                v["delivery_rep"] = v["driver"].user
        if "driver" in v and v.get("driver") is None and not (v.get("delivery_rep") or trip.delivery_rep_id):
            raise DomainError("Choose the delivery person for this trip — it is required.", code="delivery_person_required", errors={"driver": ["Required."]})
        serializer.validated_data.pop("order_ids", None)
        if "warehouse" in v and v["warehouse"] is not None and v["warehouse"].pk != trip.warehouse_id and trip.delivery_notes.exists():
            raise DomainError("Take the orders off first: they belong to this warehouse.", errors={"warehouse": ["The orders on this trip belong to its warehouse."]})
        from .routing import day_trips, plan_day, plan_route, rider_user_id

        before = (rider_user_id(trip), trip.date)
        super().perform_update(serializer)
        trip = serializer.instance
        if (rider_user_id(trip), trip.date) != before:
            # another delivery person or another day: both days' routes are planned again (owner, 29 Nov 2026)
            from django.db import transaction

            try:
                with transaction.atomic():
                    plan_route(trip)
                    left = day_trips(*before) if before[0] else []
                    if left:
                        plan_day(left, before[0])
            except Exception:  # noqa: BLE001 — the edit stands, planned or not
                import logging

                logging.getLogger(__name__).exception("route after editing %s", trip.pk)

    @action(detail=True, methods=["post"], url_path="assign-orders")
    def assign_orders(self, request, pk=None):
        orders = list(SalesOrder.objects.filter(id__in=request.data.get("order_ids", [])))
        return Response(DeliveryTripSerializer(TripService.assign_orders(self.get_object(), orders), context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="remove-order")
    def remove_order(self, request, pk=None):
        return Response(DeliveryTripSerializer(TripService.remove_order(self.get_object(), SalesOrder.objects.get(pk=request.data["order_id"])), context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="reorder-stops")
    def reorder_stops(self, request, pk=None):
        return Response(DeliveryTripSerializer(TripService.reorder_stops(self.get_object(), request.data.get("note_ids", [])), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def load(self, request, pk=None):
        return Response(DeliveryTripSerializer(TripService.load(self.get_object(), request.data.get("loaded")), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    @require_perm("delivery.start_trip")
    def start(self, request, pk=None):
        """`gps: {lat, lng}` — where the rider is; the stops are put in the best order from there (owner, 27 Nov 2026)."""
        from .routing import gps_of

        trip = TripService.start(self.get_object(), request.data.get("odometer_start"), gps=gps_of(request.data))
        return Response(DeliveryTripSerializer(self.get_queryset().get(pk=trip.pk), context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="plan-route")
    def plan_route(self, request, pk=None):
        """The stops still to visit put in the best order again, from `gps` (the rider's position) or the last stop."""
        from django.db import transaction

        from .routing import gps_of, plan_route

        trip = self.get_object()
        if trip.status in ("closed", "cancelled"):
            raise DomainError("This trip is over.", code="trip_over")
        with transaction.atomic():
            plan_route(trip, origin=gps_of(request.data))
        return Response(DeliveryTripSerializer(self.get_queryset().get(pk=trip.pk), context={"request": request}).data)

    def _day(self, request, data):
        """(rider id, date, every rider of that day the caller may see) from `rider` / `date`; today and the caller by default."""
        from datetime import date as Date

        from .routing import rider_user_id

        raw = str(data.get("date") or "")[:10]
        try:
            day = Date.fromisoformat(raw) if raw else timezone.localdate()
        except ValueError:
            raise DomainError("The date reads YYYY-MM-DD.", errors={"date": ["YYYY-MM-DD"]})
        trips = _driver_scope(request, DeliveryTrip.objects.filter(date=day).exclude(status="cancelled").select_related("driver", "delivery_rep"))
        trips = warehouse_scope(request, trips)
        riders = {}
        for t in trips.prefetch_related("delivery_notes"):
            uid = rider_user_id(t)
            if not uid:
                continue
            r = riders.setdefault(str(uid), {"id": str(uid), "name": "", "trips": 0, "stops": 0, "left": 0})
            r["name"] = r["name"] or (t.driver.name if t.driver_id else "") or (t.delivery_rep.full_name if t.delivery_rep_id else "") or getattr(t.delivery_rep, "username", "")
            r["trips"] += 1
            notes = [n for n in t.delivery_notes.all() if n.status != "cancelled"]
            r["stops"] += len(notes)
            r["left"] += sum(1 for n in notes if n.status in ("pending", "loaded", "dispatched") and not n.arrived_at)
        asked = str(data.get("rider") or "")
        if asked and asked not in riders:
            raise DomainError("No trips for that delivery person on that day you can see.", code="not_found", status_code=404)
        rider = asked or (str(request.user.pk) if str(request.user.pk) in riders else next(iter(sorted(riders.values(), key=lambda r: r["name"])), {}).get("id"))
        return rider, day, sorted(riders.values(), key=lambda r: r["name"])

    def _day_payload(self, request, rider, day, riders):
        from .models import DeliveryNote, RiderRoute
        from .routing import day_trips, visited

        out = {"date": str(day), "rider": rider, "rider_name": next((r["name"] for r in riders if r["id"] == rider), ""), "riders": riders,
               "manual": False, "source": "", "planned_at": None, "planned_km": None, "planned_minutes": None, "polyline": "",
               "start_gps": None, "home_gps": None, "trips": [], "next_stop": None, "counts": {}, "stops": [],
               "problems": list(DeliveryService.PROBLEMS), "fuel_cost": None, "fuel_price_per_km": None}
        if not rider:
            return out
        trips = day_trips(rider, day)
        route = RiderRoute.objects.filter(rider_id=rider, date=day).first()
        if route is not None:
            out.update(manual=route.manual, source=route.source, planned_at=route.planned_at, planned_km=route.planned_km, planned_minutes=route.planned_minutes,
                       polyline=route.polyline, start_gps={"lat": float(route.start_lat), "lng": float(route.start_lng)} if route.start_lat is not None else None)
        w = trips[0].warehouse if trips else None
        out["home_gps"] = {"lat": float(w.gps_lat), "lng": float(w.gps_lng)} if w is not None and w.gps_lat is not None and w.gps_lng is not None else None
        out["trips"] = [{"id": str(t.pk), "number": t.number, "status": t.status, "status_label": t.get_status_display()} for t in trips]
        notes = list(DeliveryNote.objects.filter(trip__in=trips).exclude(status="cancelled")
                     .select_related("trip", "order", "order__location", "customer", "warehouse", "delivered_by", "moved_from")
                     .prefetch_related("lines__variant", "lines__batch", "lines__order_line", "return_credit_notes").order_by("sequence", "created_at"))
        rows = DeliveryNoteSerializer(notes, many=True, context={"request": request}).data
        nxt = next((n for n in notes if not visited(n)), None)
        counts = {"stops": len(notes), "delivered": 0, "not_delivered": 0, "said_delivered": 0, "problem": 0, "reached": 0, "later": 0, "waiting": 0}
        for n, row in zip(notes, rows):
            # the office's word first (saved stops), then the delivery person's (his report, waiting for the office)
            if n.status in ("delivered", "partially_delivered"):
                state = "delivered"
            elif n.status in ("failed", "returned"):
                state = "not_delivered"
            elif n.rider_result == "delivered":
                state = "said_delivered"
            elif n.rider_result == "problem":
                state = "problem"
            elif n.arrived_at:
                state = "reached"
            elif n is nxt:
                state = "next"
            elif n.later_at:
                state = "later"
            else:
                state = "waiting"
            counts[{"next": "waiting"}.get(state, state)] += 1
            row["state"] = state
            row["trip_status"] = n.trip.status if n.trip_id else ""
        out.update(stops=rows, counts=counts, next_stop=str(nxt.pk) if nxt else None)
        from .fuel import trip_fuel

        fuel = [trip_fuel(t) for t in trips]
        costs = [f["cost"] for f in fuel if f["cost"] is not None]
        out["fuel_cost"] = str(sum(costs)) if costs else None   # the day's km × the price of a km (owner, 29 Nov 2026)
        out["fuel_price_per_km"] = str(fuel[0]["rate"]) if fuel and fuel[0]["rate"] is not None else None
        return out

    @action(detail=False, methods=["get"], url_path="day-route")
    def day_route(self, request):
        """
        `?date=YYYY-MM-DD&rider=<user id>` — one delivery person's day: every stop on all his trips that day, in the order to
        drive them, with the next one marked (owner, 29 Nov 2026). The rider's phone leaves both out: today, himself.
        """
        rider, day, riders = self._day(request, request.query_params)
        return Response(self._day_payload(request, rider, day, riders))

    @action(detail=False, methods=["post"], url_path="day-route/plan")
    def day_route_plan(self, request):
        """`{date, rider, gps}` — the best order again, from `gps` (where he is) or his last stop. The office's hand-set order
        is dropped by the office pressing it; the rider pressing it only re-measures that order from where he is."""
        from django.db import transaction

        from .routing import day_trips, gps_of, plan_day

        rider, day, riders = self._day(request, request.data)
        trips = day_trips(rider, day) if rider else []
        if not trips:
            raise DomainError("No trips for that delivery person on that day.", code="not_found", status_code=404)
        office = has_tenant_perm(request, "delivery.change_trip")
        with transaction.atomic():
            plan_day(trips, rider, gps_of(request.data), auto=office, keep_order=not office)
        return Response(self._day_payload(request, rider, day, riders))

    @action(detail=False, methods=["post"], url_path="day-route/reorder")
    def day_route_reorder(self, request):
        """`{date, rider, note_ids: [...]}` — the office's own order of the stops still to visit (owner, 29 Nov 2026: "option to
        change it from web as well"). It stands until Best route is pressed; a stop added later is fitted in."""
        from django.db import transaction

        from .routing import day_trips, plan_day

        rider, day, riders = self._day(request, request.data)
        trips = day_trips(rider, day) if rider else []
        if not trips:
            raise DomainError("No trips for that delivery person on that day.", code="not_found", status_code=404)
        with transaction.atomic():
            plan_day(trips, rider, None, order_ids=[str(i) for i in request.data.get("note_ids") or []])
        return Response(self._day_payload(request, rider, day, riders))

    @action(detail=True, methods=["get"])
    def reconciliation(self, request, pk=None):
        return Response(TripService.reconciliation(self.get_object()))

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        # the office's step: returns back on the shelf, cash counted (owner, 27 Nov 2026 — a rider starts trips, never closes them)
        m = request.membership
        override = bool(request.data.get("override")) and (m.has_perm("inventory.approve_adjustment") or m.is_owner)
        from apps.inventory.models import ReasonCode

        reason = ReasonCode.objects.filter(pk=request.data.get("damage_reason")).first() if request.data.get("damage_reason") else None
        trip = TripService.close(self.get_object(), odometer_end=request.data.get("odometer_end"), fuel_amount=request.data.get("fuel_amount"), expense_amount=request.data.get("expense_amount"), override=override, damage_reason=reason)
        return Response(DeliveryTripSerializer(trip, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return Response(DeliveryTripSerializer(TripService.cancel(self.get_object(), request.data.get("reason", "")), context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="dispatch-sheet")
    def dispatch_sheet(self, request, pk=None):
        """The dispatch sheet the driver signs for and carries — printed and downloaded from the dispatch screen."""
        return _dispatch_sheet_pdf(request, self.get_object())

    @action(detail=True, methods=["get"], url_path="trip-sheet")
    def trip_sheet(self, request, pk=None):
        """Older name for the dispatch sheet, kept because the mobile app and docs/API.md both publish it."""
        return _dispatch_sheet_pdf(request, self.get_object())

    @action(detail=False, methods=["get"])
    def stats(self, request):
        qs = self.get_queryset()
        today = timezone.localdate()
        return Response({"today": qs.filter(date=today).count(), "out_for_delivery": qs.filter(status="out_for_delivery").count(), "planned": qs.filter(status__in=["planned", "loading"]).count(), "to_close": qs.filter(status="completed").count(), "cash_on_trips": str(qs.filter(status__in=["out_for_delivery", "completed"]).aggregate(s=__import__("django.db.models", fromlist=["Sum"]).Sum("cash_collected"))["s"] or 0)})


class DeliveryNoteViewSet(ExportableMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsTenantUser]
    serializer_class = DeliveryNoteSerializer
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    perm_map = page_perms("delivery_notes", {
        "deliver": extra_perm("delivery_notes", "complete"),
        # Reached is the delivery person's whole job on the phone (owner, 29 Nov 2026); whoever confirms deliveries may too
        "arrive": [extra_perm("delivery_notes", "arrive"), extra_perm("delivery_notes", "complete")],
        "report": [extra_perm("delivery_notes", "arrive"), extra_perm("delivery_notes", "complete")],
        "later": extra_perm("delivery_notes", "complete"),
        "move": "delivery.change_trip",
        "deliver_again": extra_perm("delivery_notes", "complete"),
        "return_preview": extra_perm("delivery_notes", "complete"),
        "undo_return": extra_perm("delivery_notes", "complete"),
        "cancel": extra_perm("delivery_notes", "cancel"),
        "pdf": "delivery.view_delivery_note",
    })
    filterset_fields = ["status", "trip", "order", "customer", "warehouse"]
    search_fields = ["number", "order__number", "customer__name"]
    ordering_fields = ["created_at", "sequence"]

    def get_queryset(self):
        qs = DeliveryNote.objects.select_related("trip", "order", "customer", "warehouse", "delivered_by").prefetch_related("lines__variant", "lines__batch", "lines__order_line", "return_credit_notes")
        qs = _driver_scope(self.request, qs, field="trip__driver")
        qs = warehouse_scope(self.request, qs)
        m = getattr(self.request, "membership", None)
        if m is not None and m.supplier_rep_id:
            qs = qs.filter(order__rep_id=m.supplier_rep_id)
        return qs.distinct()

    @action(detail=True, methods=["post"])
    def arrive(self, request, pk=None):
        """`{gps: {lat, lng}, at}` — the rider reached the shop. The first call wins; minutes at the shop run from it."""
        from django.utils.dateparse import parse_datetime

        from .routing import gps_of

        at = parse_datetime(str(request.data.get("at") or "")) if request.data.get("at") else None
        dn = DeliveryService.arrive(self.get_object(), gps=gps_of(request.data), at=at)
        return Response(DeliveryNoteSerializer(self.get_queryset().get(pk=dn.pk), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def report(self, request, pk=None):
        """`{result: "delivered"|"problem", reason, gps, at}` — the delivery person's word from the shop; the office confirms."""
        from django.utils.dateparse import parse_datetime

        from .routing import gps_of

        at = parse_datetime(str(request.data.get("at") or "")) if request.data.get("at") else None
        dn = DeliveryService.report(self.get_object(), str(request.data.get("result") or "").strip().lower(), reason=str(request.data.get("reason") or ""), gps=gps_of(request.data), at=at)
        return Response(DeliveryNoteSerializer(self.get_queryset().get(pk=dn.pk), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def later(self, request, pk=None):
        """`{reason}` — the shop was closed: come back to it after the other stops today (owner, 29 Nov 2026)."""
        dn = DeliveryService.visit_later(self.get_object(), reason=(request.data.get("reason") or "").strip())
        return Response(DeliveryNoteSerializer(self.get_queryset().get(pk=dn.pk), context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        """`{date, reason}` — deliver it on another day (tomorrow when no date): onto the same delivery person's trip that day."""
        dn = TripService.move_to_day(self.get_object(), date=request.data.get("date") or None, reason=(request.data.get("reason") or "").strip())
        return Response(DeliveryNoteSerializer(self.get_queryset().get(pk=dn.pk), context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="deliver-again")
    @require_perm("delivery.complete_delivery")
    def deliver_again(self, request, pk=None):
        """The stop failed but the customer still wants the goods: this same note and its invoice go out again."""
        dn = DeliveryService.deliver_again(self.get_object(), reason=request.data.get("reason", ""))
        dn = self.get_queryset().get(pk=dn.pk)   # its lines as they now stand, not the copy read before
        return Response(DeliveryNoteSerializer(dn, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="return-preview")
    @require_perm("delivery.complete_delivery")
    def return_preview(self, request, pk=None):
        """{delivered:[{line_id, qty_returned}]}: what saving the stop would credit. Nothing is saved."""
        return Response(DeliveryService.return_preview(self.get_object(), request.data.get("delivered") or []))

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Cancel a delivery note not yet on a trip (owner, 13 Nov 2026, Scenario 2): its issued stock goes back on the shelf.
        A posted bill: 409 credit_note_confirm says what happens; sent again with confirm_credit_note, its credit note is made."""
        dn = DeliveryService.cancel_note(self.get_object(), reason=(request.data.get("reason") or "").strip(),
                                         confirm_credit_note=str(request.data.get("confirm_credit_note", "")).lower() in ("1", "true", "yes"))
        dn = self.get_queryset().get(pk=dn.pk)
        return Response(DeliveryNoteSerializer(dn, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="undo-return")
    @require_perm("delivery.complete_delivery")
    def undo_return(self, request, pk=None):
        """A return saved on this stop by mistake: the customer kept the units after all."""
        dn = DeliveryService.undo_return(self.get_object(), reason=request.data.get("reason", ""))
        dn = self.get_queryset().get(pk=dn.pk)
        return Response(DeliveryNoteSerializer(dn, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    @require_perm("delivery.complete_delivery")
    def deliver(self, request, pk=None):
        """
        Multipart or JSON: {delivered:[{line_id, qty_delivered, qty_returned, return_reason, return_condition}], receiver_name, gps:{lat,lng},
        cash_collected, signature (file), photo (file), failed, failure_reason}
        """
        import json

        dn = self.get_object()
        data = request.data
        delivered = data.get("delivered")
        if isinstance(delivered, str):
            delivered = json.loads(delivered)
        gps = data.get("gps")
        if isinstance(gps, str):
            gps = json.loads(gps) if gps else None
        if gps is None and data.get("gps_lat"):
            gps = {"lat": data.get("gps_lat"), "lng": data.get("gps_lng")}
        from django.db import transaction

        from apps.accounting.services import PaymentService

        if str(data.get("failed", "")).lower() not in ("1", "true", "yes"):
            PaymentService.ask_money_account(data.get("money_account"), Decimal(str(data.get("cash_collected", 0) or 0)))
        with transaction.atomic():   # the trip made for it stands or falls with the delivery
            trip_for_delivery(request, dn)
            dn = DeliveryService.deliver(
                dn, delivered=delivered, receiver_name=data.get("receiver_name", ""), signature_file=request.FILES.get("signature"), photo_file=request.FILES.get("photo"), gps=gps,
                cash_collected=Decimal(str(data.get("cash_collected", 0) or 0)), delivered_at=data.get("delivered_at") or None, failure_reason=data.get("failure_reason", ""), failed=str(data.get("failed", "")).lower() in ("1", "true", "yes"), remarks=data.get("remarks", ""), money_account=data.get("money_account") or None, refused=str(data.get("refused", "")).lower() in ("1", "true", "yes"),
            )
        dn = self.get_queryset().get(pk=dn.pk)   # its lines and its credit note as they now stand, not the copy read before
        return Response(DeliveryNoteSerializer(dn, context={"request": request}).data)

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        from django.template.loader import render_to_string
        from weasyprint import HTML

        dn = self.get_object()
        html = render_to_string("delivery/challan.html", {"dn": dn, "tenant": request.tenant})
        resp = HttpResponse(HTML(string=html).write_pdf(), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{dn.number}.pdf"'
        return resp
