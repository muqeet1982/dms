from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import MONEY, QTY, DocumentModel, TenantModel


class Vehicle(TenantModel):
    OWNER = [("company", "Company"), ("rented", "Rented")]
    reg_no = models.CharField(max_length=30)
    make_model = models.CharField(max_length=80, blank=True)
    type = models.CharField(max_length=40, blank=True)  # van, pickup, bike, truck
    capacity_cartons = models.PositiveIntegerField(null=True, blank=True)
    owner_type = models.CharField(max_length=10, choices=OWNER, default="company")
    insurance_expiry = models.DateField(null=True, blank=True)
    fitness_expiry = models.DateField(null=True, blank=True)
    tracker_id = models.CharField(max_length=60, blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        unique_together = [("tenant", "reg_no")]
        ordering = ["reg_no"]

    def __str__(self):
        return self.reg_no


class Driver(TenantModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="driver_profiles")
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=30, blank=True)
    cnic = models.CharField(max_length=20, blank=True)
    license_no = models.CharField(max_length=40, blank=True)
    license_expiry = models.DateField(null=True, blank=True)
    default_vehicle = models.ForeignKey(Vehicle, null=True, blank=True, on_delete=models.SET_NULL, related_name="default_drivers")
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class PickList(DocumentModel):
    """
    The **load form**: what a confirmed order needs, handed to the warehouse to issue.
    open → sent (to the warehouse) → picking → issued / partially_issued.
    """

    STATUS = [
        ("open", "Pending"), ("sent", "Sent to warehouse"), ("picking", "Picking"),
        ("issued", "Issued"), ("partially_issued", "Partially issued"), ("picked", "Picked"), ("cancelled", "Cancelled"),
    ]
    warehouse = models.ForeignKey("inventory.Warehouse", on_delete=models.PROTECT, related_name="pick_lists")
    orders = models.ManyToManyField("sales.SalesOrder", related_name="pick_lists", blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default="open", db_index=True)
    picker = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    picked_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    issued_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number


class PickListLine(TenantModel):
    picklist = models.ForeignKey(PickList, on_delete=models.CASCADE, related_name="lines")
    order_line = models.ForeignKey("sales.SalesOrderLine", null=True, blank=True, on_delete=models.SET_NULL, related_name="pick_lines")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey("inventory.Batch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    bin = models.ForeignKey("inventory.Bin", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    qty_to_pick = models.DecimalField(**QTY)
    qty_picked = models.DecimalField(**QTY)
    scanned_at = models.DateTimeField(null=True, blank=True)


class DeliveryTrip(DocumentModel):
    STATUS = [("planned", "Planned"), ("loading", "Loading"), ("out_for_delivery", "Out for delivery"), ("completed", "Completed"), ("closed", "Closed"), ("cancelled", "Cancelled")]
    warehouse = models.ForeignKey("inventory.Warehouse", on_delete=models.PROTECT, related_name="trips")
    date = models.DateField(default=timezone.localdate, db_index=True)
    driver = models.ForeignKey(Driver, null=True, blank=True, on_delete=models.PROTECT, related_name="trips")
    vehicle = models.ForeignKey(Vehicle, null=True, blank=True, on_delete=models.PROTECT, related_name="trips")
    rep = models.ForeignKey("partners.SupplierRep", null=True, blank=True, on_delete=models.SET_NULL, related_name="trips", help_text="Sales rep travelling with the delivery")
    delivery_rep = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="delivery_trips", help_text="Delivery rep / supervisor responsible for this dispatch")
    loader = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="loaded_trips", help_text="Warehouse staff who loaded the vehicle")
    helper = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="helper_trips", help_text="Helper / delivery person riding with the driver")
    picklist = models.ForeignKey("delivery.PickList", null=True, blank=True, on_delete=models.SET_NULL, related_name="trips", help_text="Loader form this dispatch was packed from")
    route = models.ForeignKey("partners.Route", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=20, choices=STATUS, default="planned", db_index=True)
    stops_count = models.PositiveIntegerField(default=0)
    cash_collected = models.DecimalField(**MONEY)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    odometer_start = models.PositiveIntegerField(null=True, blank=True)
    odometer_end = models.PositiveIntegerField(null=True, blank=True)
    fuel_amount = models.DecimalField(**MONEY)
    expense_amount = models.DecimalField(**MONEY)
    loaded_value = models.DecimalField(**MONEY)
    reconciliation = models.JSONField(default=dict, blank=True)
    # the best order of the stops and what it costs to drive (owner, 27 Nov 2026: "our system will calculate the best route
    # for delivery ... calculate time and distance as well"). Planned from the rider's position when the trip starts.
    start_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    start_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    route_source = models.CharField(max_length=10, blank=True, help_text="google = road route; straight = estimated from straight lines")
    route_planned_at = models.DateTimeField(null=True, blank=True)
    route_polyline = models.TextField(blank=True)
    planned_km = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True, help_text="Start, every stop, back to the start")
    planned_minutes = models.PositiveIntegerField(null=True, blank=True)
    actual_km = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    actual_km_source = models.CharField(max_length=10, blank=True, help_text="gps = the phone's trail; stops = road distance through the stops in the order visited")

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number


class DeliveryNote(DocumentModel):
    STATUS = [
        ("pending", "Pending"), ("loaded", "Issued"), ("dispatched", "Out for delivery"), ("delivered", "Delivered"),
        ("partially_delivered", "Partially delivered"), ("failed", "Failed"), ("returned", "Returned"), ("cancelled", "Cancelled"),
    ]
    # goods that left the warehouse and stayed gone, so they can be billed. A failed or returned note goes out again on
    # its own invoice ("Deliver again"), or not at all
    BILLABLE = ("loaded", "dispatched", "partially_delivered", "delivered")
    trip = models.ForeignKey(DeliveryTrip, null=True, blank=True, on_delete=models.SET_NULL, related_name="delivery_notes")
    picklist = models.ForeignKey("delivery.PickList", null=True, blank=True, on_delete=models.SET_NULL, related_name="delivery_notes", help_text="Load form this stock was issued on")
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.PROTECT, related_name="delivery_notes")
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="delivery_notes")
    warehouse = models.ForeignKey("inventory.Warehouse", on_delete=models.PROTECT, related_name="+")
    sequence = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUS, default="pending", db_index=True)
    # the damaged units of this stop that no invoice billed: written off with this adjustment
    return_adjustment = models.ForeignKey("inventory.StockAdjustment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    delivered_at = models.DateTimeField(null=True, blank=True)
    delivered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    receiver_name = models.CharField(max_length=120, blank=True)
    signature_file = models.FileField(upload_to="pod/signatures/", null=True, blank=True)
    photo_file = models.FileField(upload_to="pod/photos/", null=True, blank=True)
    gps_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_accuracy_m = models.FloatField(null=True, blank=True)
    # the rider reached the shop (the phone within ~100 m of its pin, or the Arrived button); minutes at the shop run from here
    arrived_at = models.DateTimeField(null=True, blank=True)
    arrived_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    arrived_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    arrived_distance_m = models.FloatField(null=True, blank=True, help_text="How far from the shop's pin the phone said Arrived")
    # the leg into this stop: planned from the route, actual from the order the stops were really visited in
    planned_km = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    planned_minutes = models.PositiveIntegerField(null=True, blank=True)
    actual_km = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    failure_reason = models.CharField(max_length=200, blank=True)
    # what the delivery person reported from the shop (owner, 29 Nov 2026: "reached, report delivery or problem ... and start
    # next"): only a report — the office confirms the delivery itself, so stock and invoices never move on a phone tap
    RIDER_RESULTS = [("delivered", "Delivered"), ("problem", "Problem")]
    rider_result = models.CharField(max_length=10, choices=RIDER_RESULTS, blank=True)
    rider_reason = models.CharField(max_length=200, blank=True, help_text="The problem, in the delivery person's words")
    rider_reported_at = models.DateTimeField(null=True, blank=True)
    # the office sent this stop to the end of the delivery person's day — the shop was closed, come back to it (owner,
    # 29 Nov 2026: "if 3rd not available ... skip and do 4th and come back to 3rd")
    later_at = models.DateTimeField(null=True, blank=True)
    later_count = models.PositiveSmallIntegerField(default=0)
    # moved to another day's trip ("or change delivery for tomorrow"): the trip it left, when, and why
    moved_from = models.ForeignKey("delivery.DeliveryTrip", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    moved_at = models.DateTimeField(null=True, blank=True)
    route_note = models.CharField(max_length=200, blank=True, help_text="Why the stop was sent later or moved to another day")
    remarks = models.CharField(max_length=300, blank=True, help_text="What the customer or the driver said on delivery")
    cash_collected = models.DecimalField(**MONEY)
    collected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    stock_out_done = models.BooleanField(default=False)

    class Meta:
        ordering = ["trip", "sequence", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number

    @classmethod
    def awaiting_trip(cls):
        """Goods the warehouse has issued and no vehicle has yet: the only thing a trip can take."""
        return cls.objects.filter(stock_out_done=True, trip__isnull=True, status__in=("pending", "loaded"))


class RiderRoute(TenantModel):
    """
    One delivery person's day: every stop on all his trips that day, in the order to drive them (owner, 29 Nov 2026:
    "when assign 4 trip to a rider, it do auto calculation which stop 1st then 2nd and then 3rd or 4th ... option to change
    it from web as well"). The stops' `sequence` is their place in this day; `order` keeps the same list so a hand-set
    order survives a stop being added — the new one is fitted in where it adds the least driving.
    """
    rider = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    date = models.DateField(db_index=True)
    manual = models.BooleanField(default=False, help_text="The office set the order by hand; nothing re-sorts it until Best route")
    order = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=10, blank=True, help_text="google = road route; straight = estimated from straight lines")
    polyline = models.TextField(blank=True)
    planned_km = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    planned_minutes = models.PositiveIntegerField(null=True, blank=True)
    planned_at = models.DateTimeField(null=True, blank=True)
    start_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    start_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)

    class Meta:
        unique_together = [("tenant", "rider", "date")]
        ordering = ["-date"]


class DeliveryNoteLine(TenantModel):
    RETURN_REASONS = [("rejected", "Rejected by customer"), ("damaged", "Damaged"), ("shortage", "Shortage"), ("not_ordered", "Not ordered"), ("other", "Other")]
    delivery_note = models.ForeignKey(DeliveryNote, on_delete=models.CASCADE, related_name="lines")
    order_line = models.ForeignKey("sales.SalesOrderLine", on_delete=models.PROTECT, related_name="delivery_lines")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey("inventory.Batch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    qty_loaded = models.DecimalField(**QTY)
    qty_delivered = models.DecimalField(**QTY)
    qty_returned = models.DecimalField(**QTY)
    return_reason = models.CharField(max_length=20, choices=RETURN_REASONS, blank=True)
    return_condition = models.CharField(max_length=10, default="good")  # good | damaged
    # settled when the stop was saved (owner, 5 Nov 2026): the goods, the customer's credit and the order are done, so
    # nothing later (the trip's close, a return) counts them again
    return_settled = models.BooleanField(default=False)
    unit_cost = models.DecimalField(**MONEY)

    @property
    def return_result(self):
        """Where the units that came back went, in the words the screens and the Returns report use."""
        if self.qty_returned <= 0:
            return ""
        if self.return_condition == "damaged":
            return "Wastage"
        trip = self.delivery_note.trip
        return "Back To Stock" if self.return_settled or (trip is not None and trip.status == "closed") else "Not Back Yet"


def units_came_back(**line_filters):
    """Units per order line that came back from a stop that reached the customer: finished, not waiting to go out. Not a
    stop that failed outright, which may still go out again, nor a return taken later of goods the customer had kept."""
    rows = (DeliveryNoteLine.objects.filter(delivery_note__status__in=("delivered", "partially_delivered"), qty_returned__gt=0, **line_filters)
            .values("order_line_id").annotate(q=models.Sum("qty_returned")))
    return {r["order_line_id"]: r["q"] for r in rows}


class FuelRate(TenantModel):
    """
    What a km costs in fuel, from a date (owner, 29 Nov 2026: "enter price per km and it take the latest price and keep
    record of old as well"). A trip takes the latest price on or before its date — the vehicle's own when one is set for
    it, else the one for every vehicle — so a new price never rewrites an old trip, and the old prices stay listed.
    """
    price_per_km = models.DecimalField(max_digits=8, decimal_places=2)
    effective_from = models.DateField(db_index=True)
    vehicle = models.ForeignKey(Vehicle, null=True, blank=True, on_delete=models.CASCADE, related_name="fuel_rates", help_text="Blank = every vehicle")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-effective_from", "-created_at"]


class VehicleLog(TenantModel):
    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, related_name="logs")
    trip = models.ForeignKey(DeliveryTrip, null=True, blank=True, on_delete=models.SET_NULL, related_name="vehicle_logs")
    date = models.DateField(default=timezone.localdate)
    odometer_start = models.PositiveIntegerField(null=True, blank=True)
    odometer_end = models.PositiveIntegerField(null=True, blank=True)
    fuel_amount = models.DecimalField(**MONEY)
    expense = models.DecimalField(**MONEY)
    note = models.CharField(max_length=200, blank=True)
