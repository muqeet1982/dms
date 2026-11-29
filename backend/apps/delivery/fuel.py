"""
A trip's km, time and fuel cost (owner, 29 Nov 2026: "report of the km and time and how much fuel cost for the trip and
time for the trip ... may be enter price per km and it take the latest price and keep record of old as well").

Fuel cost = km × the price of a km on the trip's date: the latest FuelRate on or before that date for the trip's vehicle,
else the latest one for every vehicle. A new price starts from its own date, so it never rewrites an older trip, and
every old price stays on the list.

Km, first found: the odometer (end − start, when both were entered) — the vehicle's own count; the km measured through
the stops (the phone's GPS, or the road through the stops); else the planned km.
"""
from decimal import Decimal

from django.utils import timezone

Q2 = Decimal("0.01")


def rate_for(vehicle=None, on=None):
    """The FuelRate in force on `on` (today by default) for this vehicle — its own, else the one for every vehicle — or None."""
    from .models import FuelRate

    on = on or timezone.localdate()
    rates = FuelRate.objects.filter(effective_from__lte=on).order_by("-effective_from", "-created_at")
    own = rates.filter(vehicle=vehicle).first() if vehicle is not None else None
    return own or rates.filter(vehicle__isnull=True).first()


def trip_km(trip):
    """(km, where it came from): odometer, the km measured through the stops, else the planned km."""
    if trip.odometer_start is not None and trip.odometer_end is not None and trip.odometer_end > trip.odometer_start:
        return Decimal(trip.odometer_end - trip.odometer_start), "odometer"
    if trip.actual_km is not None:
        return Decimal(trip.actual_km), {"gps": "gps", "google": "road", "straight": "straight line"}.get(trip.actual_km_source, "measured")
    if trip.planned_km is not None:
        return Decimal(trip.planned_km), "planned"
    return None, ""


def trip_minutes(trip):
    """Start to the last stop, for a trip run from the phone (routing.rode) — a trip confirmed on the web days later has none."""
    from .routing import rode

    if trip.started_at and trip.completed_at and trip.completed_at >= trip.started_at and rode(trip):
        return round((trip.completed_at - trip.started_at).total_seconds() / 60)
    return None


def trip_fuel(trip, cache=None):
    """{km, km_source, rate, rate_from, cost}: the trip's km × the price of a km on its date. `cache`: a dict kept across a
    list, so a page of trips looks each price up once."""
    km, source = trip_km(trip)
    key = (trip.vehicle_id, trip.date)
    if cache is not None and key in cache:
        r = cache[key]
    else:
        r = rate_for(trip.vehicle if trip.vehicle_id else None, trip.date)
        if cache is not None:
            cache[key] = r
    rate = r.price_per_km if r is not None else None
    cost = (km * rate).quantize(Q2) if km is not None and rate is not None else None
    return {"km": km.quantize(Q2) if km is not None else None, "km_source": source, "rate": rate,
            "rate_from": r.effective_from if r is not None else None, "cost": cost}
