from rest_framework import serializers

from .models import DeliveryNote, DeliveryNoteLine, DeliveryTrip, Driver, FuelRate, PickList, PickListLine, Vehicle, VehicleLog


class VehicleSerializer(serializers.ModelSerializer):
    trips_count = serializers.IntegerField(read_only=True, default=0)
    fuel_rate = serializers.SerializerMethodField()

    class Meta:
        model = Vehicle
        fields = ["id", "reg_no", "make_model", "type", "capacity_cartons", "owner_type", "insurance_expiry", "fitness_expiry", "tracker_id", "fuel_rate", "is_active", "notes", "trips_count", "created_at"]

    def get_fuel_rate(self, obj):
        """What a km of this vehicle costs in fuel today (its own price, else the one for every vehicle)."""
        from .fuel import rate_for

        r = rate_for(obj)
        return str(r.price_per_km) if r is not None else None


class FuelRateSerializer(serializers.ModelSerializer):
    vehicle_reg = serializers.CharField(source="vehicle.reg_no", read_only=True, default="")
    created_by_name = serializers.CharField(source="created_by.full_name", read_only=True, default="")
    in_use = serializers.SerializerMethodField()

    def get_in_use(self, obj):
        """The price trips of today take — the newest one in force for its vehicle (or for every vehicle)."""
        return obj.pk in (self.context.get("in_use") or ())

    def validate_price_per_km(self, value):
        if value is None or value <= 0:
            raise serializers.ValidationError("Enter the price of a km, more than 0.")
        return value

    class Meta:
        model = FuelRate
        fields = ["id", "price_per_km", "effective_from", "vehicle", "vehicle_reg", "note", "created_by_name", "in_use", "created_at"]
        read_only_fields = ["id", "created_at"]


class DriverSerializer(serializers.ModelSerializer):
    default_vehicle_reg = serializers.CharField(source="default_vehicle.reg_no", read_only=True, default="")
    user_email = serializers.CharField(source="user.email", read_only=True, default="")
    trips_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Driver
        fields = ["id", "user", "user_email", "name", "phone", "cnic", "license_no", "license_expiry", "default_vehicle", "default_vehicle_reg", "is_active", "notes", "trips_count", "created_at"]


class VehicleLogSerializer(serializers.ModelSerializer):
    trip_number = serializers.CharField(source="trip.number", read_only=True, default="")

    class Meta:
        model = VehicleLog
        fields = ["id", "vehicle", "trip", "trip_number", "date", "odometer_start", "odometer_end", "fuel_amount", "expense", "note"]


class PickListLineSerializer(serializers.ModelSerializer):
    variant_name = serializers.CharField(source="variant.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    batch_no = serializers.CharField(source="batch.batch_no", read_only=True, default="")
    bin_code = serializers.CharField(source="bin.code", read_only=True, default="")
    order_number = serializers.CharField(source="order_line.order.number", read_only=True, default="")

    class Meta:
        model = PickListLine
        fields = ["id", "order_line", "order_number", "variant", "variant_name", "variant_sku", "batch", "batch_no", "bin", "bin_code", "qty_to_pick", "qty_picked", "scanned_at"]


class PickListSerializer(serializers.ModelSerializer):
    lines = PickListLineSerializer(many=True, read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    picker_name = serializers.CharField(source="picker.full_name", read_only=True, default="")
    sent_by_name = serializers.CharField(source="sent_by.full_name", read_only=True, default="")
    issued_by_name = serializers.CharField(source="issued_by.full_name", read_only=True, default="")
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    delivery_note_numbers = serializers.SerializerMethodField()
    order_numbers = serializers.SerializerMethodField()
    customer_names = serializers.SerializerMethodField()
    def get_customer_names(self, obj):
        seen = []
        for o in obj.orders.all():
            if o.customer_id and o.customer.name not in seen:
                seen.append(o.customer.name)
        return seen

    class Meta:
        model = PickList
        fields = ["id", "number", "warehouse", "warehouse_name", "orders", "order_numbers", "customer_names", "status", "status_label", "picker", "picker_name", "picked_at", "sent_at", "sent_by", "sent_by_name", "issued_at", "issued_by", "issued_by_name", "delivery_note_numbers", "notes", "lines", "created_at"]
        read_only_fields = ["id", "number", "status", "picker", "picked_at", "sent_at", "sent_by", "issued_at", "issued_by", "created_at"]

    def get_order_numbers(self, obj):
        return [o.number for o in obj.orders.all()]

    def get_delivery_note_numbers(self, obj):
        return [{"id": str(d.id), "number": d.number} for d in obj.delivery_notes.all() if d.status != "cancelled"]


class DeliveryNoteLineSerializer(serializers.ModelSerializer):
    variant_name = serializers.CharField(source="variant.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    batch_no = serializers.CharField(source="batch.batch_no", read_only=True, default="")
    unit_price = serializers.DecimalField(source="order_line.unit_price", max_digits=18, decimal_places=4, read_only=True)
    return_result = serializers.CharField(read_only=True)
    return_reason_label = serializers.CharField(source="get_return_reason_display", read_only=True)

    class Meta:
        model = DeliveryNoteLine
        fields = ["return_result", "return_reason_label", "return_settled", "id", "order_line", "variant", "variant_name", "variant_sku", "batch", "batch_no", "qty_loaded", "qty_delivered", "qty_returned", "return_reason", "return_condition", "unit_cost", "unit_price"]


class DeliveryNoteSerializer(serializers.ModelSerializer):
    lines = DeliveryNoteLineSerializer(many=True, read_only=True)
    order_number = serializers.CharField(source="order.number", read_only=True)
    order_total = serializers.DecimalField(source="order.total", max_digits=18, decimal_places=4, read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_phone = serializers.CharField(source="customer.phone", read_only=True)
    customer_address = serializers.SerializerMethodField()

    def get_customer_address(self, obj):
        # a multi-shop account's goods go to the SHOP the order was taken at, not the head office
        loc = obj.order.location if obj.order_id else None
        if loc is not None:
            return f"{loc.name} — {loc.address}" if loc.address else loc.name
        return obj.customer.address
    customer_gps = serializers.SerializerMethodField()
    gps = serializers.SerializerMethodField()   # where the driver was when the stop was signed for
    trip_number = serializers.CharField(source="trip.number", read_only=True, default="")
    moved_from_number = serializers.CharField(source="moved_from.number", read_only=True, default="")
    picklist_number = serializers.CharField(source="picklist.number", read_only=True, default="")
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    invoice_number = serializers.CharField(source="invoice.number", read_only=True, default="")
    invoice_id = serializers.UUIDField(source="invoice.id", read_only=True, default=None)
    # a delivery can bill a DRAFT for the office to review (27 Oct 2026) — the driver app words its message by this
    invoice_status = serializers.CharField(source="invoice.status", read_only=True, default="")
    invoice_total = serializers.DecimalField(source="invoice.total", max_digits=18, decimal_places=4, read_only=True, default=None)
    delivered_by_name = serializers.CharField(source="delivered_by.full_name", read_only=True, default="")
    signature_url = serializers.SerializerMethodField()
    photo_url = serializers.SerializerMethodField()
    credit_note = serializers.SerializerMethodField()
    can_undo_return = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    minutes_at_stop = serializers.SerializerMethodField()

    def get_minutes_at_stop(self, obj):
        """From Arrived to the stop saved (owner, 27 Nov 2026: "calculate time")."""
        if obj.arrived_at and obj.delivered_at and obj.delivered_at >= obj.arrived_at:
            return round((obj.delivered_at - obj.arrived_at).total_seconds() / 60)
        return None

    def get_credit_note(self, obj):
        """The credit note this stop posted for what came back."""
        cn = next((c for c in obj.return_credit_notes.all() if c.status == "posted"), None)
        return {"id": str(cn.id), "number": cn.number, "total": str(cn.total)} if cn is not None else None

    def get_can_cancel(self, obj):
        """Scenario 2 (owner, 13 Nov 2026): a note not yet on a trip, with nothing delivered."""
        return obj.status in ("pending", "loaded") and (obj.trip_id is None or obj.trip.status == "cancelled")

    def get_can_undo_return(self, obj):
        return obj.status in ("partially_delivered", "returned") and any(l.return_settled and l.qty_returned > 0 for l in obj.lines.all())

    class Meta:
        model = DeliveryNote
        fields = ["credit_note", "can_undo_return", "can_cancel", "id", "number", "trip", "trip_number", "order", "picklist", "picklist_number", "status_label", "remarks", "order_number", "order_total", "customer", "customer_name", "customer_phone", "customer_address", "customer_gps", "warehouse", "sequence", "status", "delivered_at", "delivered_by_name", "receiver_name", "signature_url", "photo_url", "gps_lat", "gps_lng", "gps_accuracy_m", "gps", "arrived_at", "arrived_distance_m", "minutes_at_stop", "planned_km", "planned_minutes", "actual_km", "rider_result", "rider_reason", "rider_reported_at", "later_at", "later_count", "route_note", "moved_from", "moved_from_number", "moved_at", "failure_reason", "cash_collected", "collected_by", "stock_out_done", "invoice_id", "invoice_number", "invoice_status", "invoice_total", "notes", "lines", "created_at"]
        read_only_fields = fields

    def get_gps(self, obj):
        return {"lat": float(obj.gps_lat), "lng": float(obj.gps_lng)} if obj.gps_lat is not None else None

    def get_customer_gps(self, obj):
        return obj.customer.gps

    def _url(self, f):
        if not f:
            return None
        request = self.context.get("request")
        return request.build_absolute_uri(f.url) if request else f.url

    def get_signature_url(self, obj):
        return self._url(obj.signature_file)

    def get_photo_url(self, obj):
        return self._url(obj.photo_file)


def _trip_minutes(trip, detail=False):
    """Trip start to its last stop (owner, 27 Nov 2026) — for a trip run from the phone only (routing.rode)."""
    from .routing import rode

    ran = rode(trip) if detail else trip.start_lat is not None
    if ran and trip.started_at and trip.completed_at and trip.completed_at >= trip.started_at:
        return round((trip.completed_at - trip.started_at).total_seconds() / 60)
    return None


class DeliveryTripSerializer(serializers.ModelSerializer):
    delivery_notes = DeliveryNoteSerializer(many=True, read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    driver_name = serializers.CharField(source="driver.name", read_only=True, default="")
    driver_phone = serializers.CharField(source="driver.phone", read_only=True, default="")
    vehicle_reg = serializers.CharField(source="vehicle.reg_no", read_only=True, default="")
    rep_name = serializers.CharField(source="rep.name", read_only=True, default="")
    delivery_rep_name = serializers.CharField(source="delivery_rep.full_name", read_only=True, default="")
    loader_name = serializers.CharField(source="loader.full_name", read_only=True, default="")
    helper_name = serializers.CharField(source="helper.full_name", read_only=True, default="")
    picklist_number = serializers.CharField(source="picklist.number", read_only=True, default="")
    route_name = serializers.CharField(source="route.name", read_only=True, default="")
    order_ids = serializers.ListField(child=serializers.UUIDField(), write_only=True, required=False)
    orders_value = serializers.SerializerMethodField()
    closed_by_name = serializers.CharField(source="closed_by.full_name", read_only=True, default="")
    customer_names = serializers.SerializerMethodField()

    start_gps = serializers.SerializerMethodField()
    total_minutes = serializers.SerializerMethodField()

    def get_start_gps(self, obj):
        return {"lat": float(obj.start_lat), "lng": float(obj.start_lng)} if obj.start_lat is not None else None

    warehouse_gps = serializers.SerializerMethodField()

    def get_warehouse_gps(self, obj):
        w = obj.warehouse
        return {"lat": float(w.gps_lat), "lng": float(w.gps_lng)} if w and w.gps_lat is not None and w.gps_lng is not None else None

    def get_total_minutes(self, obj):
        return _trip_minutes(obj, detail=True)

    fuel = serializers.SerializerMethodField()

    def get_fuel(self, obj):
        """{km, km_source, rate, rate_source, cost} — the trip's fuel cost (owner, 29 Nov 2026)."""
        from .fuel import trip_fuel

        f = trip_fuel(obj)
        return {k: (str(v) if v is not None and not isinstance(v, str) else v) for k, v in f.items()}

    def get_customer_names(self, obj):
        seen = []
        for dn in obj.delivery_notes.all():
            if dn.customer_id and dn.customer.name not in seen:
                seen.append(dn.customer.name)
        return seen

    class Meta:
        model = DeliveryTrip
        fields = ["id", "number", "version", "warehouse", "warehouse_name", "date", "driver", "driver_name", "driver_phone", "vehicle", "vehicle_reg", "rep", "rep_name", "delivery_rep", "delivery_rep_name", "loader", "loader_name", "helper", "helper_name", "picklist", "picklist_number", "route", "route_name", "customer_names", "status", "stops_count", "cash_collected", "started_at", "completed_at", "closed_at", "closed_by_name", "odometer_start", "odometer_end", "fuel_amount", "expense_amount", "loaded_value", "reconciliation", "notes", "start_gps", "warehouse_gps", "route_source", "route_planned_at", "route_polyline", "planned_km", "planned_minutes", "actual_km", "actual_km_source", "total_minutes", "fuel", "delivery_notes", "order_ids", "orders_value", "created_at"]
        read_only_fields = ["id", "number", "version", "status", "stops_count", "cash_collected", "started_at", "completed_at", "closed_at", "odometer_start", "odometer_end", "fuel_amount", "expense_amount", "loaded_value", "reconciliation", "created_at"]
        extra_kwargs = {"warehouse": {"required": False}}   # the company's default warehouse (owner, 29 Nov 2026)

    def get_orders_value(self, obj):
        return str(sum((d.order.total for d in obj.delivery_notes.all()), 0))


class DeliveryTripListSerializer(serializers.ModelSerializer):
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    driver_name = serializers.CharField(source="driver.name", read_only=True, default="")
    vehicle_reg = serializers.CharField(source="vehicle.reg_no", read_only=True, default="")
    rep_name = serializers.CharField(source="rep.name", read_only=True, default="")
    delivered_count = serializers.SerializerMethodField()
    total_minutes = serializers.SerializerMethodField()

    def get_total_minutes(self, obj):
        return _trip_minutes(obj)

    fuel_cost = serializers.SerializerMethodField()

    def get_fuel_cost(self, obj):
        from .fuel import trip_fuel

        c = trip_fuel(obj, self.context.setdefault("_fuel_rates", {}))["cost"]
        return str(c) if c is not None else None

    class Meta:
        model = DeliveryTrip
        fields = ["id", "number", "warehouse", "warehouse_name", "date", "driver", "driver_name", "vehicle", "vehicle_reg", "rep", "rep_name", "status", "stops_count", "delivered_count", "cash_collected", "loaded_value", "started_at", "closed_at", "planned_km", "actual_km", "total_minutes", "fuel_cost", "created_at"]

    def get_delivered_count(self, obj):
        return obj.delivery_notes.filter(status__in=["delivered", "partially_delivered"]).count()
