"""
Work out km for trips that were never planned — the route planner came on 27 Nov 2026, so older trips have no km and so
no fuel cost (owner, 29 Nov 2026: "1 = yes"). Per delivery person per day: the best road route from the warehouse through
every pinned stop and back, written as planned km on the stops and trips. The stops' order is not changed.

    manage.py backfill_trip_km --tenant <slug> --from 2026-11-01 --to 2026-11-28            # dry run: shows what it would do
    manage.py backfill_trip_km --tenant <slug> --from 2026-11-01 --to 2026-11-28 --apply
"""
import time
from collections import defaultdict
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core.tenancy import tenant_context


class Command(BaseCommand):
    help = "Planned km for trips made before the route planner (keeps the stops' order)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--from", dest="date_from", required=True)
        parser.add_argument("--to", dest="date_to", required=True)
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, tenant, date_from, date_to, apply, **kw):
        from apps.delivery.models import DeliveryTrip
        from apps.delivery.routing import estimate_past_day, rider_user_id, warehouse_point
        from apps.platform.models import Tenant

        t = Tenant.objects.filter(slug=tenant).first()
        if t is None:
            raise CommandError(f"No company {tenant}")
        d1, d2 = date.fromisoformat(date_from), date.fromisoformat(date_to)
        if d2 >= date.today():
            raise CommandError("Only past days: today's trips are planned by the live planner.")
        with tenant_context(t):
            trips = list(DeliveryTrip.objects.filter(date__gte=d1, date__lte=d2, route_planned_at__isnull=True, planned_km__isnull=True)
                         .exclude(status="cancelled").select_related("warehouse", "driver").order_by("date", "created_at"))
            groups = defaultdict(list)
            for trip in trips:
                groups[(trip.date, rider_user_id(trip) or f"trip:{trip.pk}", trip.warehouse_id)].append(trip)
            self.stdout.write(f"{len(trips)} trips never planned, {len(groups)} delivery-person days, {'APPLYING' if apply else 'dry run'}")
            total, done = 0.0, 0
            for (day, _who, _wh), day_trips in sorted(groups.items(), key=lambda kv: str(kv[0][0])):
                home = warehouse_point(day_trips[0])
                if not apply:
                    pinned = sum(1 for tr in day_trips for n in tr.delivery_notes.exclude(status="cancelled").select_related("customer") if n.customer.gps_lat is not None)
                    self.stdout.write(f"  {day}: {len(day_trips)} trips, {pinned} pinned stops")
                    continue
                with transaction.atomic():
                    km, source = estimate_past_day(day_trips, home)
                if km is not None:
                    total, done = total + km, done + len(day_trips)
                    self.stdout.write(f"  {day}: {len(day_trips)} trips, {km:.1f} km ({source})")
                else:
                    self.stdout.write(f"  {day}: {len(day_trips)} trips, no pinned stops — left without km")
                time.sleep(0.2)
            if apply:
                self.stdout.write(f"done: {done} trips, {total:.1f} km")
