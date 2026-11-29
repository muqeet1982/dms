"""
The best order for a trip's stops, and what driving it costs (owner, 27 Nov 2026: "our system will calculate the best route
for delivery ... calculate time and distance as well").

Planned from where the rider is when the trip starts (no warehouse has a pin), through every shop still to visit and back
to that start. Google's road route when the server's key has the Routes API — one call per trip, up to 25 shops; TDN's
biggest trip so far had 18. Otherwise, or whenever Google fails, the nearest shop goes next and crossed legs are swapped
out, with straight lines × 1.3 for road km and 25 km/h for city driving. A shop with no pin goes last, in the order it had
(owner, 27 Oct 2026: a shop without a pin is allowed).

Actual km: the phone's GPS trail between two stops when there is one (tracking on), else the distance through the stops in
the order they were really visited — by road from Google once the trip is done, straight lines × 1.3 until then. Nothing
here may ever stop a delivery: a failure is logged and the trip goes on unplanned.
"""
import json
import logging
import math
import urllib.error
import urllib.request
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

log = logging.getLogger(__name__)

ROAD_FACTOR = 1.3      # a road is about this much longer than the straight line, in a city
CITY_KMH = 25
GOOGLE_MAX = 25        # intermediate stops one Routes API call takes
GOOGLE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
OPEN = ("pending", "loaded", "dispatched")     # a stop still to visit
TRAIL_MIN_POINTS = 3
TRAIL_MAX_KMH = 150    # a jump faster than this is a bad fix, not a drive


def haversine_km(a, b):
    lat1, lng1, lat2, lng2 = map(math.radians, (float(a[0]), float(a[1]), float(b[0]), float(b[1])))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(min(1.0, h)))


def estimate(a, b):
    """(km, minutes) of a city drive from a to b, from the straight line."""
    km = haversine_km(a, b) * ROAD_FACTOR
    return km, km / CITY_KMH * 60


def encode_polyline(points):
    """Google's encoded polyline of [(lat, lng), …] — what a map draws the route from."""
    out, plat, plng = [], 0, 0
    for lat, lng in points:
        ilat, ilng = round(float(lat) * 1e5), round(float(lng) * 1e5)
        for v in (ilat - plat, ilng - plng):
            v = ~(v << 1) if v < 0 else (v << 1)
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plng = ilat, ilng
    return "".join(out)


def _pt(lat, lng):
    return (float(lat), float(lng)) if lat is not None and lng is not None else None


FAR_KM = 150   # a shop pin this far from its warehouse is a slip of the finger, not a shop


def pin_of(note):
    """
    The shop's pin, for routing. One further than FAR_KM from the warehouse is treated as no pin: TDN's LIAQUAT STORE
    read 63.0 for 74.3 (1,074 km off), and that one stop turned four days into 2,800 km and made Google refuse the route.
    """
    c = note.customer
    p = _pt(c.gps_lat, c.gps_lng)
    if p is None:
        return None
    w = getattr(note, "warehouse", None)
    home = _pt(getattr(w, "gps_lat", None), getattr(w, "gps_lng", None)) if w is not None else None
    return None if home and haversine_km(home, p) > FAR_KM else p


GOOD_FIX_M = 100   # a phone fix vaguer than this is no fix at all: the shop's pin stands in (mobile AI, 27 Nov 2026)


def point_of(note):
    """Where a visited stop really was: where the phone said Arrived, else where it delivered, else the shop's pin."""
    delivered = _pt(note.gps_lat, note.gps_lng) if note.gps_accuracy_m is None or note.gps_accuracy_m <= GOOD_FIX_M else None
    return _pt(note.arrived_lat, note.arrived_lng) or delivered or pin_of(note)


def _tour_km(origin, points, order, dest):
    path = [origin, *(points[i] for i in order), dest]
    return sum(haversine_km(path[k], path[k + 1]) for k in range(len(path) - 1))


def straight_order(origin, points, dest=None):
    """Indexes of `points`: the nearest next from `origin`, then any two legs that cross swapped (2-opt)."""
    dest = dest or origin
    left, order, at = list(range(len(points))), [], origin
    while left:
        j = min(left, key=lambda i: haversine_km(at, points[i]))
        order.append(j)
        left.remove(j)
        at = points[j]
    best = _tour_km(origin, points, order, dest)
    for _ in range(50):
        better = False
        for i in range(len(order) - 1):
            for k in range(i + 1, len(order)):
                cand = order[:i] + order[i:k + 1][::-1] + order[k + 1:]
                length = _tour_km(origin, points, cand, dest)
                if length < best - 1e-9:
                    order, best, better = cand, length, True
        if not better:
            break
    return order


def _seconds(value):
    try:
        return float(str(value or "0s").rstrip("s"))
    except ValueError:
        return 0.0


def google_route(origin, points, dest, optimize=True):
    """
    One Routes API call: {order, legs: [(km, minutes)…], polyline}, legs in visiting order and the last one back to `dest`.
    None when there is no key, too many stops, or Google says no — the caller estimates instead.
    """
    key = getattr(settings, "GOOGLE_ROUTES_API_KEY", "") or getattr(settings, "GOOGLE_MAPS_API_KEY", "")
    if not key or len(points) > GOOGLE_MAX:
        return None

    def ll(p):
        return {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}

    body = {"origin": ll(origin), "destination": ll(dest), "intermediates": [ll(p) for p in points], "travelMode": "DRIVE",
            "optimizeWaypointOrder": bool(optimize and len(points) > 1)}
    req = urllib.request.Request(GOOGLE_URL, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": "routes.optimizedIntermediateWaypointIndex,routes.legs.distanceMeters,routes.legs.duration,routes.polyline.encodedPolyline"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            route = json.loads(resp.read())["routes"][0]
    except urllib.error.HTTPError as e:
        log.warning("google route refused: %s %s", e.code, e.read()[:300])
        return None
    except Exception as e:  # noqa: BLE001 — a network hiccup must not stop a trip
        log.warning("google route failed: %s", e)
        return None
    order = route.get("optimizedIntermediateWaypointIndex") or list(range(len(points)))
    legs = [(l.get("distanceMeters", 0) / 1000, _seconds(l.get("duration")) / 60) for l in route.get("legs", [])]
    if sorted(order) != list(range(len(points))) or len(legs) != len(points) + 1:
        log.warning("google route came back with %s legs for %s stops", len(legs), len(points))
        return None
    return {"order": order, "legs": legs, "polyline": (route.get("polyline") or {}).get("encodedPolyline", "")}


def decode_polyline(s):
    """[(lat, lng), …] from Google's encoded polyline — to join the runs of a route longer than one Google call."""
    pts, i, lat, lng = [], 0, 0, 0
    try:
        while i < len(s):
            vals = []
            for _ in (0, 1):
                shift = result = 0
                while True:
                    b = ord(s[i]) - 63
                    i += 1
                    result |= (b & 0x1F) << shift
                    shift += 5
                    if b < 0x20:
                        break
                vals.append(~(result >> 1) if result & 1 else result >> 1)
            lat, lng = lat + vals[0], lng + vals[1]
            pts.append((lat / 1e5, lng / 1e5))
    except IndexError:
        return pts
    return pts


def visited(note):
    """
    Done with, as far as the route goes: the delivery person pressed Reached, or the stop was saved. He only reports Reached
    and drives on to the next shop; the office records what happened after his phone call (owner, 29 Nov 2026).
    """
    return note.status not in OPEN or note.arrived_at is not None


def visited_at(note):
    return note.arrived_at or note.delivered_at or note.created_at


def start_point(trip):
    return _pt(trip.start_lat, trip.start_lng)


def warehouse_point(trip):
    """The warehouse's pin: where a trip leaves from before the rider's phone says otherwise."""
    w = trip.warehouse
    return _pt(getattr(w, "gps_lat", None), getattr(w, "gps_lng", None)) if w else None


def home_point(trip):
    """Where the trip comes back to: the warehouse, else where the rider started."""
    return warehouse_point(trip) or start_point(trip)


def provisional(trip):
    """A plan with nothing real to start from — no rider position, no warehouse pin — only guesses the first shop."""
    return start_point(trip) is None and warehouse_point(trip) is None


def _ping_of(user_id, within=timedelta(hours=2)):
    from apps.partners.models import LocationPing

    if not user_id:
        return None
    p = LocationPing.objects.filter(user_id=user_id, at__gte=timezone.now() - within).order_by("-at").values_list("lat", "lng").first()
    return _pt(*p) if p else None


def rider_user_id(trip):
    return trip.delivery_rep_id or (trip.driver.user_id if trip.driver_id and trip.driver else None)


def _q2(v):
    return Decimal(str(round(v, 2))) if v is not None else None


def day_trips(rider_id, date):
    """Every trip of one delivery person on one day — what his phone drives as one route."""
    from django.db.models import Q

    from .models import DeliveryTrip

    return list(DeliveryTrip.objects.filter(date=date).exclude(status="cancelled")
                .filter(Q(delivery_rep_id=rider_id) | Q(delivery_rep__isnull=True, driver__user_id=rider_id))
                .select_related("warehouse", "driver").order_by("created_at"))


def trips_of_day(trip):
    """The trips planned together with this one: its delivery person's whole day, or the trip alone when nobody is named."""
    rider = rider_user_id(trip)
    trips = day_trips(rider, trip.date) if rider else []
    return (rider, trips) if any(t.pk == trip.pk for t in trips) else (None, [trip])


def _google_runs(origin, points, dest, optimize):
    """
    Google for any number of stops: one call takes 25, so a longer day goes in runs of 25 — roughly ordered first by the
    straight-line plan, each run ending at the shop the next one starts from. {order, legs, polyline} or None.
    """
    n = len(points)
    if n <= GOOGLE_MAX:
        return google_route(origin, points, dest, optimize=optimize)
    rough = straight_order(origin, points, dest) if optimize else list(range(n))
    order, legs, line, at, k = [], [], [], origin, 0
    while True:
        run = rough[k:k + GOOGLE_MAX]
        k += len(run)
        joint = rough[k] if k < n else None
        r = google_route(at, [points[i] for i in run], points[joint] if joint is not None else dest, optimize=optimize)
        if r is None:
            return None
        order += [run[j] for j in r["order"]]
        legs += r["legs"]
        part = decode_polyline(r["polyline"])
        line += part[1:] if line and part else part
        if joint is None:
            break
        order.append(joint)
        at, k = points[joint], k + 1
    return {"order": order, "legs": legs, "polyline": encode_polyline(line) if line else ""}


def best_order(origin, points, dest):
    """(order, legs, polyline, source): the shortest way through `points` — Google's road route, else straight lines."""
    if not points:
        return [], [], "", ""
    g = _google_runs(origin, points, dest, optimize=True)
    if g:
        return g["order"], g["legs"], g["polyline"], "google"
    order = straight_order(origin, points, dest)
    path = [origin, *(points[i] for i in order), dest]
    return order, [estimate(path[k], path[k + 1]) for k in range(len(path) - 1)], encode_polyline(path), "straight"


def measure(origin, points, dest):
    """(legs, polyline, source) of driving `points` in the order given — for an order the office set by hand."""
    if not points:
        return [], "", ""
    g = _google_runs(origin, points, dest, optimize=False)
    if g:
        return g["legs"], g["polyline"], "google"
    path = [origin, *points, dest]
    return [estimate(path[k], path[k + 1]) for k in range(len(path) - 1)], encode_polyline(path), "straight"


def fit_in(origin, kept, new, dest):
    """`kept` in its order, each of `new` put where it adds the least distance (a shop with no pin goes last)."""
    seq = list(kept)
    for n in new:
        p = pin_of(n)
        if p is None:
            seq.append(n)
            continue
        best_k, best_cost = len(seq), None
        for k in range(len(seq) + 1):
            a = next((pin_of(x) for x in reversed(seq[:k]) if pin_of(x)), None) or origin
            b = next((pin_of(x) for x in seq[k:] if pin_of(x)), None) or dest
            cost = haversine_km(a, p) + haversine_km(p, b) - haversine_km(a, b)
            if best_cost is None or cost < best_cost - 1e-9:
                best_k, best_cost = k, cost
        seq.insert(best_k, n)
    return seq


def plan_day(trips, rider_id=None, origin=None, *, auto=False, order_ids=None, keep_order=False):
    """
    Put every stop still to visit on `trips` (one delivery person's day) in the order to drive them, from `origin` (where
    he is), and keep each leg's km and minutes. Stops already reached or saved keep their place at the front.

    - the best order, unless the office set one by hand (`order_ids`, kept from then on: a stop added later is fitted in
      where it adds the least, nothing is re-sorted) — `auto` drops the hand-set order again;
    - a shop with no pin goes after the pinned ones, and a stop the office sent "later" goes after everything;
    - `keep_order`: measure the stored order from `origin` without re-sorting it (the rider re-planning from his
      position while the office's order stands).
    Returns the RiderRoute (None for a trip with nobody named on it).
    """
    from .models import RiderRoute

    route = None
    if rider_id:
        route, _ = RiderRoute.objects.get_or_create(rider_id=rider_id, date=trips[0].date)
    notes = [n for t in trips for n in t.delivery_notes.exclude(status="cancelled").select_related("customer", "trip", "warehouse")]
    done = sorted((n for n in notes if visited(n)), key=visited_at)
    todo = [n for n in notes if not visited(n)]
    started = sorted((t for t in trips if start_point(t)), key=lambda t: t.started_at or t.created_at)
    origin = (origin or (point_of(done[-1]) if done else None) or (start_point(started[0]) if started else None)
              or warehouse_point(trips[0]) or _ping_of(rider_id) or next((pin_of(n) for n in todo if pin_of(n)), None))
    dest = home_point(trips[0]) or (start_point(started[0]) if started else None) or origin

    reuse = None   # the best order's own legs, when they are the legs of the final order too
    if order_ids is not None:
        if route is not None:
            route.manual = True
        rank = {str(i): k for k, i in enumerate(order_ids)}
        ordered = sorted(todo, key=lambda n: rank.get(str(n.id), len(rank)))
    elif route is not None and (route.manual or keep_order) and not auto:
        rank = {str(i): k for k, i in enumerate(route.order or [])}
        kept = sorted((n for n in todo if str(n.id) in rank), key=lambda n: rank[str(n.id)])
        ordered = fit_in(origin, kept, [n for n in todo if str(n.id) not in rank], dest) if origin else kept + [n for n in todo if str(n.id) not in rank]
    else:
        if route is not None:
            route.manual = False
        free = [n for n in todo if pin_of(n) and n.later_at is None]
        unpinned = [n for n in todo if not pin_of(n) and n.later_at is None]
        later = sorted((n for n in todo if n.later_at is not None), key=lambda n: n.later_at)
        order, legs, polyline, source = best_order(origin, [pin_of(n) for n in free], dest) if origin else (list(range(len(free))), [], "", "")
        ordered = [free[i] for i in order] + unpinned + later
        if not any(pin_of(n) for n in later):
            reuse = (legs, polyline, source)

    path = [n for n in ordered if pin_of(n)]
    if not origin:
        legs, polyline, source = [], "", ""
    elif reuse is not None and len(reuse[0]) == len(path) + 1:
        legs, polyline, source = reuse
    else:
        legs, polyline, source = measure(origin, [pin_of(n) for n in path], dest)
    leg_of = {n.pk: legs[i] for i, n in enumerate(path)} if len(legs) == len(path) + 1 else {}

    seq = 1
    for n in done:
        n.sequence, seq = seq, seq + 1
        n.save(update_fields=["sequence", "updated_at"])
    for n in ordered:
        leg = leg_of.get(n.pk)
        n.sequence, n.planned_km, n.planned_minutes, seq = seq, _q2(leg[0]) if leg else None, round(leg[1]) if leg else None, seq + 1
        n.save(update_fields=["sequence", "planned_km", "planned_minutes", "updated_at"])
    back = legs[-1] if len(legs) == len(path) + 1 and legs else (0, 0)
    now = timezone.now()
    # the drive back to the warehouse belongs to the trip whose stop is driven last, so a day's trips add up to the day
    home_trip = path[-1].trip_id if path else None
    for t in trips:
        mine = [n for n in notes if n.trip_id == t.pk and n.planned_km is not None]
        alone = len(trips) == 1
        ends = alone or t.pk == home_trip
        t.planned_km = _q2(sum(float(n.planned_km) for n in mine) + (back[0] if ends else 0)) if mine else None
        t.planned_minutes = round(sum(n.planned_minutes or 0 for n in mine) + (back[1] if ends else 0)) if mine else None
        t.route_source = source if path else ""
        t.route_polyline = polyline if alone else ""   # a shared day draws its line on the day's route, not on each trip
        t.route_planned_at = now
        t.save(update_fields=["planned_km", "planned_minutes", "route_source", "route_polyline", "route_planned_at", "updated_at"])
    if route is not None:
        planned = [n for n in notes if n.planned_km is not None]
        route.order = [str(n.pk) for n in done + ordered]
        route.planned_km = _q2(sum(float(n.planned_km) for n in planned) + back[0]) if planned else None
        route.planned_minutes = round(sum(n.planned_minutes or 0 for n in planned) + back[1]) if planned else None
        route.source, route.polyline, route.planned_at = (source if path else ""), polyline, now
        route.start_lat, route.start_lng = (Decimal(str(round(origin[0], 7))), Decimal(str(round(origin[1], 7)))) if origin else (None, None)
        route.save()
    return route


def estimate_past_day(trips, home):
    """
    km and minutes for trips that were never planned (before 27 Nov 2026) — owner, 29 Nov 2026: "1 = yes" to working out
    November's older trips so the month has a fuel cost. The best road route from the warehouse through every pinned stop
    of the delivery person's day and back, as the planner would have drawn it; the stops' order is NOT changed. Writes
    planned_km / planned_minutes on the stops and the trips, and route_source. Returns (km, source).
    """
    notes = [n for t in trips for n in t.delivery_notes.exclude(status="cancelled").select_related("customer", "warehouse")]
    pinned = [n for n in notes if pin_of(n)]
    if not pinned or not home:
        return None, ""
    order, legs, _polyline, source = best_order(home, [pin_of(n) for n in pinned], home)
    path = [pinned[i] for i in order]
    for n, leg in zip(path, legs):
        n.planned_km, n.planned_minutes = _q2(leg[0]), round(leg[1])
        n.save(update_fields=["planned_km", "planned_minutes", "updated_at"])
    back, home_trip = legs[-1], path[-1].trip_id
    for t in trips:
        mine = [n for n in path if n.trip_id == t.pk]
        if not mine:
            continue
        ends = t.pk == home_trip
        t.planned_km = _q2(sum(float(n.planned_km) for n in mine) + (back[0] if ends else 0))
        t.planned_minutes = round(sum(n.planned_minutes for n in mine) + (back[1] if ends else 0))
        t.route_source = source
        t.save(update_fields=["planned_km", "planned_minutes", "route_source", "updated_at"])
    return sum(k for k, _ in legs), source


def plan_route(trip, origin=None, **kw):
    """The trip's stops — with every other trip its delivery person has that day — in the order to drive them."""
    rider, trips = trips_of_day(trip)
    plan_day(trips, rider, origin, **kw)
    trip.refresh_from_db()
    return trip


def trail_km(points):
    """km along a phone's fixes [(at, lat, lng, accuracy)…], dropping bad fixes and standing-still jitter."""
    km, last = 0.0, None
    for at, lat, lng, acc in points:
        if acc is not None and acc > 100:
            continue
        here = (float(lat), float(lng))
        if last is None:
            last = (at, here)
            continue
        step = haversine_km(last[1], here)
        hours = max((at - last[0]).total_seconds(), 1) / 3600
        if step / hours > TRAIL_MAX_KMH:
            continue
        if step >= 0.025:
            km += step
            last = (at, here)
    return km


def rode(trip):
    """
    Was this trip run from the phone — started with GPS, a shop Arrived at, or a stop saved with GPS? Only then do its times
    and km mean anything: TDN's office confirms stops on the web, often days later (21 Nov 2026 read 291 hours on the road).
    """
    return trip.start_lat is not None or any(n.arrived_at or n.gps_lat is not None for n in trip.delivery_notes.all())


def actuals(trip, road=False):
    """
    {legs: {note_id: km}, km, source} for the stops visited so far — reached or saved — in the order they were visited,
    across the delivery person's whole day: the GPS trail where the phone sent one, else straight lines (or Google's road
    through the same stops when `road`). The way back is added to the trip holding the day's last stop. Reads only;
    `refresh_actuals` keeps the figures.
    """
    from apps.partners.models import LocationPing

    rider, trips = trips_of_day(trip)
    all_notes = [n for t in trips for n in t.delivery_notes.all() if n.status != "cancelled"]
    notes = sorted((n for n in all_notes if visited(n) and (n.arrived_at or n.delivered_at)), key=lambda n: n.arrived_at or n.delivered_at)
    if not notes or not any(rode(t) for t in trips):
        return {"legs": {}, "km": None, "source": ""}
    user_id = rider or rider_user_id(trip)
    began = min((t.started_at for t in trips if t.started_at), default=None)
    end = max((t.completed_at for t in trips if t.completed_at), default=None) if all(t.completed_at for t in trips) else timezone.now()
    pings = list(LocationPing.objects.filter(user_id=user_id, at__gte=began - timedelta(minutes=5), at__lte=end + timedelta(minutes=5))
                 .order_by("at").values_list("at", "lat", "lng", "accuracy_m")) if user_id and began else []
    started = sorted((t for t in trips if start_point(t)), key=lambda t: t.started_at or t.created_at)
    start = (start_point(started[0]) if started else None) or warehouse_point(trips[0])
    prev_pt, prev_t, legs, sources = start, began, {}, set()
    for n in notes:
        pt, t = point_of(n), n.arrived_at or n.delivered_at
        seg = [p for p in pings if prev_t and prev_t <= p[0] <= t]
        if len(seg) >= TRAIL_MIN_POINTS:
            legs[n.id], src = trail_km(seg), "gps"
        elif prev_pt and pt:
            legs[n.id], src = estimate(prev_pt, pt)[0], "straight"
        else:
            legs[n.id], src = None, ""
        sources.add(src)
        prev_pt, prev_t = pt or prev_pt, t
    last = point_of(notes[-1])
    home = home_point(trips[0]) or start
    back = estimate(last, home)[0] if (home and last) else 0.0
    if road and "gps" not in sources:
        stops = [point_of(n) for n in notes]
        if all(stops):
            # from the start through every stop and back; with no start, from the first stop to the last
            route = _google_runs(start, stops, home or start, optimize=False) if start else _google_runs(stops[0], stops[1:-1], stops[-1], optimize=False)
            if route:
                ks = [k for k, _ in route["legs"]]
                for i, n in enumerate(notes):
                    legs[n.id] = (ks[i] if start else (ks[i - 1] if i else None))
                back = ks[-1] if start else 0.0
                sources = {"google"}
    mine = {n.id for n in all_notes if n.trip_id == trip.pk}
    known = [v for k, v in legs.items() if v is not None and k in mine]
    km = sum(known) + (back if notes[-1].trip_id == trip.pk else 0.0) if known else None
    source = "gps" if "gps" in sources else ("google" if "google" in sources else ("straight" if known else ""))
    return {"legs": {k: v for k, v in legs.items() if k in mine}, "km": km, "source": source}


def refresh_actuals(trip, road=False):
    out = actuals(trip, road=road)
    for n in trip.delivery_notes.all():
        if n.id in out["legs"]:
            v = _q2(out["legs"][n.id])
            if v != n.actual_km:
                n.actual_km = v
                n.save(update_fields=["actual_km", "updated_at"])
    trip.actual_km, trip.actual_km_source = _q2(out["km"]), out["source"]
    trip.save(update_fields=["actual_km", "actual_km_source", "updated_at"])
    return trip


def after_stop(trip, origin=None):
    """
    After a stop is reached or saved: the visited figures of the delivery person's day brought up to date, a day that
    started without a plan planned from here, and a finished day measured by road. Never raises — a delivery is never
    lost to a map.
    """
    from .models import DeliveryTrip

    if trip is None:
        return
    try:
        with transaction.atomic():
            trip = DeliveryTrip.objects.get(pk=trip.pk)
            _rider, trips = trips_of_day(trip)
            for t in trips:
                refresh_actuals(t)
            notes = [n for t in trips for n in t.delivery_notes.exclude(status="cancelled")]
            left = any(not visited(n) for n in notes)
            first_done = sum(1 for n in notes if visited(n)) == 1
            # planned when made but with nothing to start from: the first shop reached is the real start
            if left and (any(t.route_planned_at is None for t in trips) or (first_done and all(provisional(t) for t in trips))):
                plan_route(trip, origin=origin)
    except Exception:  # noqa: BLE001
        log.exception("trip figures for %s", trip.pk)
        return
    if trip.status == "completed":
        pk = trip.pk

        def measure_by_road():
            try:
                with transaction.atomic():
                    t = DeliveryTrip.objects.get(pk=pk)
                    _r, day = trips_of_day(t)
                    if all(x.status in ("completed", "closed") for x in day):
                        for x in day:
                            refresh_actuals(x, road=True)
            except Exception:  # noqa: BLE001
                log.exception("road km for %s", pk)

        transaction.on_commit(measure_by_road)


def replan_quietly(trip):
    """A trip not yet left, its stops changed: its delivery person's day planned again. Never stops the change itself."""
    if trip.status not in ("planned", "loading"):
        return
    try:
        with transaction.atomic():
            plan_route(trip)
    except Exception:  # noqa: BLE001
        log.exception("route for %s", trip.pk)


def gps_of(data):
    """
    (lat, lng) from a request body: `gps: {lat, lng, accuracy_m}` (JSON or a JSON string) or `gps_lat` / `gps_lng`. A fix
    vaguer than GOOD_FIX_M is treated as none.
    """
    gps = data.get("gps")
    if isinstance(gps, str):
        try:
            gps = json.loads(gps) if gps else None
        except ValueError:
            gps = None
    if not gps and data.get("gps_lat"):
        gps = {"lat": data.get("gps_lat"), "lng": data.get("gps_lng")}
    try:
        if not gps or gps.get("lat") in (None, ""):
            return None
        accuracy = gps.get("accuracy_m", gps.get("accuracy"))
        if accuracy not in (None, "") and float(accuracy) > GOOD_FIX_M:
            return None
        return (float(gps["lat"]), float(gps["lng"]))
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
