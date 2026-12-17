from rest_framework import serializers

from apps.accounts.models import GroupProfile

from .geofence import GeoFenceService, area_km2
from .models import Customer, GeoFence, GeoFenceEvent, GeoFenceRep, Route, Supplier, SupplierRep, Territory, VisitPlanEntry


class TerritorySerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source="parent.name", read_only=True, default="")
    customers_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Territory
        fields = ["id", "name", "parent", "parent_name", "customers_count"]


class RouteSerializer(serializers.ModelSerializer):
    territory_name = serializers.CharField(source="territory.name", read_only=True, default="")
    customers_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Route
        fields = ["id", "name", "territory", "territory_name", "day_of_week", "is_active", "customers_count"]


class SupplierRepSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    role_name = serializers.CharField(source="role.name", read_only=True, default="")
    has_login = serializers.SerializerMethodField()
    user_email = serializers.CharField(source="user.email", read_only=True, default="")
    create_login = serializers.BooleanField(write_only=True, required=False, default=False)
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    send_invite = serializers.BooleanField(write_only=True, required=False, default=True)

    class Meta:
        model = SupplierRep
        fields = ["id", "supplier", "supplier_name", "user", "user_email", "has_login", "code", "name", "phone", "email", "territory", "territories", "role", "role_name", "monthly_target", "is_active", "geofence_policy", "create_login", "password", "send_invite", "created_at"]
        read_only_fields = ["id", "user", "created_at"]
        extra_kwargs = {"supplier": {"required": False}, "code": {"required": False, "allow_blank": True}}

    def get_has_login(self, obj):
        return obj.user_id is not None

    def validate_role(self, role):
        if role is not None and role.role_type != "external":
            raise serializers.ValidationError("Rep roles must be external roles.")
        return role


class _UniqueEmailMixin:
    """
    One email per customer / per supplier inside a company. Two records on the same address make statements and
    reminders go to the wrong place, so a duplicate is refused by name (case and spacing are ignored).
    """

    def validate_email(self, value):
        email = (value or "").strip().lower()
        if not email:
            return ""
        model = self.Meta.model
        qs = model.objects.filter(email__iexact=email)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        clash = qs.first()
        if clash is not None:
            label = model._meta.verbose_name
            raise serializers.ValidationError(f"This email is already used by {label} {clash.code} — {clash.name}.")
        return email


class SupplierSerializer(_UniqueEmailMixin, serializers.ModelSerializer):
    reps_count = serializers.IntegerField(read_only=True, default=0)
    products_count = serializers.IntegerField(read_only=True, default=0)
    outstanding = serializers.SerializerMethodField()
    tax_class_override_name = serializers.CharField(source="tax_class_override.name", read_only=True, default="")

    class Meta:
        model = Supplier
        fields = ["id", "code", "name", "business_name", "ntn", "strn", "cnic", "filer_status", "contact_person", "phone", "alt_mobile", "landline", "email", "address", "city", "tax_no", "tax_numbers", "payment_terms_days", "tax_class_override", "tax_class_override_name", "withholding_tax", "account", "opening_balance", "opening_balance_date", "contacts", "is_active", "notes", "reps_count", "products_count", "outstanding", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]
        extra_kwargs = {"code": {"required": False, "allow_blank": True}}

    def get_outstanding(self, obj):
        if self.context.get("view") and getattr(self.context["view"], "action", "") == "list":
            return None
        from .services import SupplierService

        return str(SupplierService.outstanding(obj))


class CustomerSerializer(_UniqueEmailMixin, serializers.ModelSerializer):
    fbr_problems = serializers.SerializerMethodField()

    def get_fbr_problems(self, c):
        from apps.fbr.engine import party_fbr_problems

        return party_fbr_problems(c)

    territory_name = serializers.CharField(source="territory.name", read_only=True, default="")
    route_name = serializers.CharField(source="route.name", read_only=True, default="")
    price_list_name = serializers.CharField(source="price_list.name", read_only=True, default="")
    tax_class_override_name = serializers.CharField(source="tax_class_override.name", read_only=True, default="")
    outstanding = serializers.SerializerMethodField()
    rep_names = serializers.SerializerMethodField()
    # a pasted Google Maps link (short links included) or "lat, lng" — becomes the shop's pin
    map_url = serializers.CharField(write_only=True, required=False, allow_blank=True)
    # a multi-shop account's other places: read as `locations`, written whole via `locations_write`
    locations = serializers.SerializerMethodField()
    locations_write = serializers.ListField(child=serializers.DictField(), write_only=True, required=False)

    def get_locations(self, obj):
        return [{"id": str(l.id), "name": l.name, "address": l.address, "city": l.city,
                 "gps_lat": l.gps_lat, "gps_lng": l.gps_lng, "order_radius_m": l.order_radius_m,
                 "is_active": l.is_active} for l in obj.locations.all()]

    def _save_locations(self, customer, rows):
        from .maplink import parse_location
        from .models import CustomerLocation

        customer.locations.all().delete()
        for r in rows:
            name = str(r.get("name") or "").strip()
            if not name:
                continue
            lat, lng = r.get("gps_lat"), r.get("gps_lng")
            if (lat in (None, "") or lng in (None, "")) and r.get("map_url"):
                found = parse_location(r["map_url"])
                if found:
                    lat, lng = found
            CustomerLocation.objects.create(
                customer=customer, name=name[:120], address=str(r.get("address") or ""), city=str(r.get("city") or "")[:80],
                gps_lat=lat or None, gps_lng=lng or None,
                order_radius_m=int(r["order_radius_m"]) if str(r.get("order_radius_m") or "").strip().isdigit() else None,
                is_active=r.get("is_active", True) in (True, "true", 1, "1"),
            )

    @staticmethod
    def _advance_tax_with_tax_on(validated_data, was_on, rate_now):
        """Owner, 14 Nov 2026: a customer whose Tax invoice goes on is charged advance income tax at the company's rate
        (Settings → Rules, 0.5%) when it has none — on the switch going on only, so a 0 kept afterwards stays 0. Switched
        off, the rate goes back to 0 ("when off tax for customer then change to 0 again")."""
        from decimal import Decimal

        from apps.core.tenancy import get_current_tenant

        if was_on and validated_data.get("charge_tax") is False:
            validated_data["advance_income_tax_rate"] = Decimal("0")
            return
        if not validated_data.get("charge_tax") or was_on:
            return
        rate = validated_data.get("advance_income_tax_rate", rate_now)
        if rate is not None and Decimal(str(rate)) > 0:
            return
        pct = Decimal(str(get_current_tenant().setting("tax_customer_advance_tax_pct") or 0))
        if pct > 0:
            validated_data["advance_income_tax_rate"] = pct

    def create(self, validated_data):
        rows = validated_data.pop("locations_write", None)
        self._advance_tax_with_tax_on(validated_data, False, None)
        obj = super().create(validated_data)
        if rows is not None:
            self._save_locations(obj, rows)
        return obj

    def update(self, instance, validated_data):
        rows = validated_data.pop("locations_write", None)
        old_pct = getattr(instance, "default_discount_pct", None)
        old_adv = instance.advance_income_tax_rate
        self._advance_tax_with_tax_on(validated_data, instance.charge_tax, instance.advance_income_tax_rate)
        obj = super().update(instance, validated_data)
        if rows is not None:
            self._save_locations(obj, rows)
        # a new standing discount reaches the customer's documents that are not on the books yet (owner, 27 Oct 2026)
        if "default_discount_pct" in validated_data and old_pct is not None and obj.default_discount_pct != old_pct:
            from apps.sales.services import OrderService

            request = self.context.get("request")
            m = getattr(request, "membership", None)
            # re-posting a posted invoice is the reopen gate's call (owner, or the edit-posted right); without it
            # those invoices are only listed in the notification
            repost = bool(m and (m.is_owner or m.has_perm("sales.edit_posted_invoice")))
            OrderService.follow_customer_discount(obj, old_pct, obj.default_discount_pct, actor=getattr(request, "user", None), repost=repost)
        # a new advance income tax rate reaches the orders and draft invoices not on the books yet (owner, 31 Oct 2026)
        if obj.advance_income_tax_rate != old_adv:
            from apps.sales.services import OrderService

            OrderService.follow_customer_advance_tax(obj, actor=getattr(self.context.get("request"), "user", None))
        return obj

    def validate(self, attrs):
        attrs = super().validate(attrs) if hasattr(super(), "validate") else attrs
        # the owner's rule (20 Oct 2026): a new customer carries NTN or CNIC — one of the two, always
        if self.instance is None:
            ntn = (attrs.get("ntn") or "").strip()
            cnic = (attrs.get("cnic") or "").strip()
            if not ntn and not cnic:
                raise serializers.ValidationError({"ntn": "Give the customer's NTN or CNIC — one of the two is required."})
        link = attrs.pop("map_url", "")
        if link:
            from .maplink import parse_location

            found = parse_location(link)
            if found is None:
                raise serializers.ValidationError({"map_url": "Could not read a location from that — paste a Google Maps link or \"lat, lng\"."})
            attrs["gps_lat"], attrs["gps_lng"] = found
        return attrs

    class Meta:
        model = Customer
        fields = ["id", "code", "name", "business_name", "ntn", "strn", "cnic", "filer_status", "type", "contact_person", "phone", "alt_mobile", "landline", "email", "address", "city", "province", "fbr_registration_type", "fbr_reg_checked_at", "fbr_problems", "advance_income_tax_rate", "charge_tax", "available_credit", "gps_lat", "gps_lng", "map_url", "order_radius_m", "locations", "locations_write", "territory", "territory_name", "route", "route_name", "price_list", "price_list_name", "credit_limit", "credit_days", "tax_class_override", "tax_class_override_name", "tax_numbers", "default_discount_pct", "opening_balance_date", "account", "assigned_reps", "rep_names", "status", "is_blocked", "blocked_reason", "opening_balance", "contacts", "requested_by_rep", "added_inside_area", "added_distance_m", "pin_source", "pin_rep_distance_m", "min_shelf_life_days", "notes", "outstanding", "created_at", "updated_at"]
        read_only_fields = ["id", "requested_by_rep", "added_inside_area", "added_distance_m", "pin_source", "pin_rep_distance_m", "fbr_reg_checked_at", "created_at", "updated_at"]
        extra_kwargs = {"code": {"required": False, "allow_blank": True},
                        "order_radius_m": {"error_messages": {"invalid": "Order radius must be a whole number of metres (e.g. 50) — or leave it empty."}}}

    def to_internal_value(self, data):
        # an empty radius is "no radius of its own" (the company's default applies), not a mistake — a customer
        # with none came back from the form as "" and every save was refused (TDN, 29 Oct 2026); a decimal is rounded
        r = data.get("order_radius_m", None) if hasattr(data, "get") else None
        if (isinstance(r, str) and r.strip() == "") or isinstance(r, float):
            data = data.copy() if hasattr(data, "copy") else dict(data)
            data["order_radius_m"] = None if isinstance(r, str) else int(round(r))
        return super().to_internal_value(data)

    available_credit = serializers.SerializerMethodField()

    def get_available_credit(self, obj):
        from .services import CustomerService

        return str(CustomerService.credit(obj))

    def get_outstanding(self, obj):
        if hasattr(obj, "outstanding_amount"):
            return str(obj.outstanding_amount or 0)
        from .services import CustomerService

        return str(CustomerService.outstanding(obj))

    def get_rep_names(self, obj):
        return [r.name for r in obj.assigned_reps.all()]


class GeoFenceRepSerializer(serializers.ModelSerializer):
    rep_name = serializers.CharField(source="rep.name", read_only=True)
    rep_code = serializers.CharField(source="rep.code", read_only=True)
    supplier_name = serializers.CharField(source="rep.supplier.name", read_only=True)
    assigned_by_name = serializers.CharField(source="assigned_by.full_name", read_only=True, default="")

    class Meta:
        model = GeoFenceRep
        fields = ["id", "fence", "rep", "rep_name", "rep_code", "supplier_name", "paused_until", "assigned_by_name", "assigned_at"]
        read_only_fields = ["id", "assigned_by_name", "assigned_at"]


class GeoFenceSerializer(serializers.ModelSerializer):
    """A working area. `reps` is the list of rep ids covering it — assigning is a plain write to this field."""

    reps = serializers.PrimaryKeyRelatedField(many=True, queryset=SupplierRep.objects.all(), required=False)
    assignments = GeoFenceRepSerializer(many=True, read_only=True)
    area_km2 = serializers.SerializerMethodField()
    customers_count = serializers.SerializerMethodField()
    reps_count = serializers.IntegerField(source="reps.count", read_only=True)
    created_by_name = serializers.CharField(source="created_by.full_name", read_only=True, default="")
    placed = serializers.SerializerMethodField()
    visit_days = serializers.SerializerMethodField()

    class Meta:
        model = GeoFence
        fields = ["id", "name", "code", "type", "centre_lat", "centre_lng", "radius_m", "points", "source", "place_name",
                  "osm_ref", "colour", "min_lat", "max_lat", "min_lng", "max_lng", "reps", "assignments", "reps_count",
                  "area_km2", "customers_count", "is_active", "notes", "placed", "visit_days", "created_by_name", "created_at", "updated_at"]
        read_only_fields = ["id", "min_lat", "max_lat", "min_lng", "max_lng", "created_at", "updated_at"]

    def get_area_km2(self, obj):
        return area_km2(obj)

    def get_placed(self, obj):
        from .visit_plan import placed

        return placed(obj)

    def get_visit_days(self, obj):
        """When each booker goes there, from the visit plan."""
        rows = sorted(obj.visit_plan.all(), key=lambda e: (e.rep.name, e.week, e.day_of_week))
        return [{"rep": str(e.rep_id), "rep_name": e.rep.name, "week": e.get_week_display(), "day": e.get_day_of_week_display()} for e in rows]

    def get_customers_count(self, obj):
        # the list page asks for this on every row, so it is only counted when the view asks for it
        if self.context.get("with_counts") is False:
            return None
        return len(GeoFenceService.customers_in(obj))

    def validate(self, attrs):
        kind = attrs.get("type", getattr(self.instance, "type", "circle"))
        if kind == "circle":
            lat = attrs.get("centre_lat", getattr(self.instance, "centre_lat", None))
            radius = attrs.get("radius_m", getattr(self.instance, "radius_m", 0))
            if lat is None:
                raise serializers.ValidationError({"centre_lat": ["Drop a pin on the map first."]})
            if not radius:
                raise serializers.ValidationError({"radius_m": ["Set how far the area reaches."]})
        else:
            pts = attrs.get("points", getattr(self.instance, "points", []))
            if len([p for p in pts or [] if p]) < 3:
                raise serializers.ValidationError({"points": ["An area needs at least three corners."]})
        return attrs


class VisitPlanEntrySerializer(serializers.ModelSerializer):
    booker = serializers.CharField(source="rep.name", read_only=True)
    week_name = serializers.CharField(source="get_week_display", read_only=True)
    day = serializers.CharField(source="get_day_of_week_display", read_only=True)
    area = serializers.SerializerMethodField()
    customer_name = serializers.CharField(source="customer.name", read_only=True, default="")

    class Meta:
        model = VisitPlanEntry
        fields = ["id", "rep", "booker", "week", "week_name", "day_of_week", "day", "name", "area", "customer", "customer_name"]

    def get_area(self, obj):
        from .visit_plan import placed

        f = obj.fence
        return {"id": str(f.pk), "name": f.name, "placed": placed(f)} if f is not None and f.deleted_at is None else None


class GeoFenceEventSerializer(serializers.ModelSerializer):
    rep_name = serializers.CharField(source="rep.name", read_only=True, default="")
    fence_name = serializers.CharField(source="fence.name", read_only=True, default="")
    customer_name = serializers.CharField(source="customer.name", read_only=True, default="")

    class Meta:
        model = GeoFenceEvent
        fields = ["id", "rep", "rep_name", "action", "verdict", "blocked", "gps_lat", "gps_lng", "fence", "fence_name",
                  "distance_m", "customer", "customer_name", "document_type", "document_number", "occurred_at"]
