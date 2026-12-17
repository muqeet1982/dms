"""
The bookers' visit plan, from the workbook the office keeps (owner, 17 Dec 2026): Booker · Week · Day · Area / Location.

An upload is read and shown first; saved, it replaces the plan of the bookers in it. Every area in it becomes a working
area held by its booker. Where the area is on the map is worked out in this order:

1. the pins of the shops whose address names it: that is where the company really sells;
2. Google's place search, then OpenStreetMap's, which run after the save because they take a second or so each.

An area nobody can place stays in the list without a map until somebody puts it there.
"""
import json
import logging
import math
import re
import urllib.request
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from statistics import median

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

from apps.core.audit import AuditService
from apps.core.exceptions import DomainError

from .geofence import GeoFenceService, bbox, distance_m
from .models import Customer, GeoFence, GeoFenceRep, Route, SupplierRep, VisitPlanEntry

log = logging.getLogger(__name__)

HEADERS = {
    "booker": ("booker", "order booker", "sale person", "sales person", "salesman", "rep", "name"),
    "week": ("week", "weeks"),
    "day": ("day", "visit day"),
    "place": ("area / location", "area/location", "area", "areas", "location", "area name", "shop", "shops"),
}
DAYS = {name[:3].lower(): n for n, name in Route.DAYS}
SHOP_WORDS = {"store", "mart", "cosmetic", "trader", "collection", "carry", "son", "mega", "clinix", "shop", "supermarket"}
COLOURS = ["#F26522", "#1B84FF", "#03C95A", "#AB47BC", "#E70D0D", "#FFC107", "#0D9488", "#6F42C1"]
MAX_ROWS = 2000
# where the new-area screen starts its circle: one left there was never placed (Ghazi Road and Chunghi Bazar, 17 Dec 2026)
UNPLACED = ("31.5204000", "74.3587000")
MIN_RADIUS, MAX_RADIUS = 500, 2500
FAR = 40000   # metres from the company's shops: a place found beyond this is another place of the same name


# ── words ──────────────────────────────────────────────────────────────────────────────────────────────────────

def words(text):
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9]+", str(text or "").lower())]


def key(text):
    """"Shadbagh Complete" is Shadbagh: the whole of it."""
    return "".join(w for w in words(text) if w != "complete")


def same(a, b, least=0.95):
    """Two spellings of one name. Phase 5 is never Phase 6, so the numbers must agree."""
    a, b = key(a), key(b)
    return bool(a) and (a == b or (re.findall(r"\d+", a) == re.findall(r"\d+", b) and SequenceMatcher(None, a, b).ratio() >= least))


def says(text, name):
    """Does this address name the place? Whole words, in order: "Bazar" in "Ra Bazar" is not "RA Bazar" in "Shahdara Bazar"."""
    text, name = words(text), [w for w in words(name) if w != "complete"]
    return bool(name) and any(text[i:i + len(name)] == name for i in range(len(text) - len(name) + 1))


# ── reading ────────────────────────────────────────────────────────────────────────────────────────────────────

def _grids(file, filename):
    import csv
    import io

    if str(filename or "").lower().endswith((".xlsx", ".xlsm")):
        import openpyxl

        try:
            book = openpyxl.load_workbook(file, data_only=True, read_only=True)
        except Exception as e:
            raise DomainError("This file could not be opened. Save it as Excel (.xlsx) and upload it again.", status_code=400) from e
        return [[list(r) for r in ws.iter_rows(values_only=True)] for ws in book.worksheets]
    if not str(filename or "").lower().endswith(".csv"):
        raise DomainError("Upload an Excel (.xlsx) or CSV file.", status_code=400)
    return [[r for r in csv.reader(io.StringIO(file.read().decode("utf-8-sig", errors="replace")))]]


def _columns(row):
    found = {}
    for i, cell in enumerate(row):
        text = re.sub(r"\s+", " ", str(cell or "").strip().lower())
        for k, names in HEADERS.items():
            if k not in found and text in names:
                found[k] = i
    return found if len(found) == len(HEADERS) else None


def week_of(text):
    """Week 1 → 1, Week 2 → 2, "Week 1/2" or nothing → 0, every week. None when it says something else."""
    found = set(re.findall(r"\d+", str(text or "")))
    if found == {"1"} or found == {"2"}:
        return int(found.pop())
    return 0 if found in (set(), {"1", "2"}) else None


def read(file, filename):
    """(lines, problems): a line per place, several in one cell taken apart at the semicolons."""
    for grid in _grids(file, filename):
        at = next((i for i, r in enumerate(grid[:30]) if _columns(r)), None)
        if at is not None:
            break
    else:
        raise DomainError("The file needs these four columns: Booker, Week, Day, Area / Location.", status_code=400)
    col = _columns(grid[at])
    lines, problems, seen, last = [], [], set(), {}
    for n, raw in enumerate(grid[at + 1:], start=at + 2):
        cell = {k: re.sub(r"\s+", " ", str(raw[i]).strip()) if i < len(raw) and raw[i] is not None else "" for k, i in col.items()}
        if not any(cell.values()):
            continue
        for k in ("booker", "week", "day"):   # a booker, week or day written once for the rows under it
            cell[k] = cell[k] or last.get(k, "")
        last = cell
        week, day = week_of(cell["week"]), DAYS.get(cell["day"][:3].lower())
        if not cell["booker"] or not cell["place"] or day is None or week is None:
            wrong = "no booker" if not cell["booker"] else "no area" if not cell["place"] else f"day “{cell['day']}” not known" if day is None else f"week “{cell['week']}” not known"
            problems.append({"row": n, "error": wrong})
            continue
        for place in (p.strip()[:120] for p in re.split(r"[;\n]", cell["place"])):
            line = (cell["booker"].lower(), week, day, place.lower())
            if place and line not in seen:
                seen.add(line)
                lines.append({"booker": cell["booker"], "week": week, "day": day, "place": place})
    if not lines:
        raise DomainError("There are no rows to read in this file.", status_code=400)
    if len(lines) > MAX_ROWS:
        raise DomainError(f"The file has {len(lines)} places; {MAX_ROWS} is the most one upload takes.", status_code=400)
    return lines, problems


# ── matching ───────────────────────────────────────────────────────────────────────────────────────────────────

def guess_rep(name, reps):
    """The rep a booker's name means, when one stands clearly ahead: "Tariq" is Muhammad Tariq Javed."""
    mine = re.findall(r"[a-z]+", name.lower())
    if not mine:
        return None
    scored = []
    for r in reps:
        theirs = re.findall(r"[a-z]+", r.name.lower()) or [""]
        scored.append((sum(max(SequenceMatcher(None, w, t).ratio() for t in theirs) for w in mine) / len(mine), r))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.7 or (len(scored) > 1 and scored[0][0] - scored[1][0] < 0.1):
        return None
    return scored[0][1]


class Shops:
    """The company's customers, to find a shop by the name a workbook gives it."""

    def __init__(self):
        self.all = list(Customer.objects.prefetch_related("assigned_reps"))
        self.keys = [(key(c.name), c) for c in self.all]

    def find(self, name, rep=None):
        """The one shop meant, or None when there is none or more than one it could be."""
        k = key(name)
        if len(k) < 3:
            return None
        found = [c for x, c in self.keys if x == k] or [c for x, c in self.keys if same(c.name, name, 0.92)] \
            or [c for c in self.all if len(words(name)) > 1 and words(c.name)[:len(words(name))] == words(name)]
        own = [c for c in found if rep is not None and any(r.pk == rep.pk for r in c.assigned_reps.all())]
        found = own or found
        return found[0] if len(found) == 1 else None


def is_shops(places, shops):
    """Is this booker's round shops, not areas?"""
    named = sum(1 for p in places if SHOP_WORDS & set(words(p)) or shops.find(p))
    return named * 2 >= len(places)


def find_area(name, areas):
    return next((a for a in areas if key(a.name) == key(name)), None) or next((a for a in areas if same(a.name, name)), None)


def preview(file, filename):
    """What an upload would do, for the person to look at and correct. Nothing is saved."""
    lines, problems = read(file, filename)
    reps, shops, areas = list(SupplierRep.objects.filter(is_active=True)), Shops(), list(GeoFence.objects.all())
    bookers = []
    for name in dict.fromkeys(x["booker"] for x in lines):
        mine = [x for x in lines if x["booker"] == name]
        rep = guess_rep(name, reps)
        places = list(dict.fromkeys(x["place"] for x in mine))
        bookers.append({"name": name, "rep": str(rep.pk) if rep else None, "kind": "shops" if is_shops(places, shops) else "areas",
                        "places": len(places), "lines": len(mine)})
        for x in mine:
            area, shop = find_area(x["place"], areas), shops.find(x["place"], rep)
            x.update(area=area.name if area else "", shop=shop.name if shop else "")
    return {"bookers": bookers, "rows": lines, "problems": problems}


# ── saving ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _clean(rows):
    out = []
    for x in rows if isinstance(rows, list) else []:
        try:
            week, day = int(x["week"]), int(x["day"])
            booker, place = str(x["booker"]).strip(), str(x["place"]).strip()[:120]
        except (KeyError, TypeError, ValueError):
            raise DomainError("The plan could not be read. Upload the file again.", status_code=400) from None
        if week not in (0, 1, 2) or day not in range(7) or not booker or not place:
            raise DomainError("The plan could not be read. Upload the file again.", status_code=400)
        out.append({"booker": booker, "week": week, "day": day, "place": place})
    if not out or len(out) > MAX_ROWS:
        raise DomainError("There is nothing to save.", status_code=400)
    return out


@transaction.atomic
def save(rows, bookers, user=None):
    """Put the plan in for every booker given a rep. One left without a rep is left out of it."""
    rows = _clean(rows)
    chosen = {b["name"]: b for b in bookers if isinstance(b, dict) and b.get("rep") and b.get("name")} if isinstance(bookers, list) else {}
    # locked in one order, so two uploads at once follow each other
    reps = {str(r.pk): r for r in SupplierRep.objects.select_for_update().filter(pk__in=[b["rep"] for b in chosen.values()]).order_by("pk")}
    if any(b["rep"] not in reps for b in chosen.values()):
        raise DomainError("One of the sale persons was not found.", status_code=400)
    rows = [x for x in rows if x["booker"] in chosen]
    if not rows:
        raise DomainError("Choose the sale person for at least one booker.", status_code=400)
    shops, areas = Shops(), list(GeoFence.objects.all())
    centre = home(shops.all)
    before = defaultdict(set)   # the areas each rep holds because of the plan being replaced
    for rep_id, fence_id in VisitPlanEntry.objects.filter(rep__in=reps.values(), fence__isnull=False).values_list("rep_id", "fence_id"):
        before[rep_id].add(fence_id)
    VisitPlanEntry.objects.filter(rep__in=reps.values()).delete()
    colour = {k: COLOURS[i % len(COLOURS)] for i, k in enumerate(dict.fromkeys(chosen[x["booker"]]["rep"] for x in rows))}
    out, now, entries, used, called = Counter(), defaultdict(set), [], {}, defaultdict(set)
    for n, x in enumerate(rows):
        pick = chosen[x["booker"]]
        rep, area, shop = reps[pick["rep"]], None, None
        if pick.get("kind") == "shops":
            shop = shops.find(x["place"], rep)
            out["shops"] += 1
            out["shops_not_found"] += shop is None
        else:
            area = find_area(x["place"], areas)
            if area is None:
                area = _new_area(x["place"], colour[pick["rep"]], user)
                areas.append(area)
                out["created"] += 1
            now[rep.pk].add(area.pk)
            used[area.pk] = area
            called[area.pk].add(x["place"])
        entries.append(VisitPlanEntry(tenant_id=rep.tenant_id, rep=rep, week=x["week"], day_of_week=x["day"], name=x["place"], fence=area, customer=shop, sequence=n))
    VisitPlanEntry.objects.bulk_create(entries)
    for area in used.values():
        if not placed(area) and from_shops(area, shops.all, centre, called[area.pk]):
            area.save()
    for rep in reps.values():
        GeoFenceRep.objects.filter(rep=rep, fence_id__in=before[rep.pk] - now[rep.pk]).delete()
        for pk in now[rep.pk]:
            GeoFenceRep.objects.get_or_create(fence_id=pk, rep=rep, defaults={"assigned_by": user})
    out["areas"], out["to_place"] = len(used), sum(1 for a in used.values() if not placed(a))
    for rep in reps.values():
        AuditService.log("visit_plan.uploaded", rep, after={"places": sum(1 for e in entries if e.rep_id == rep.pk)}, actor=user)
    return {"bookers": len(reps), "places": len(entries), **{k: int(out[k]) for k in ("areas", "created", "to_place", "shops", "shops_not_found")}}


def _new_area(name, colour, user):
    """A new working area, or the deleted one of that name brought back: its name is still taken."""
    from apps.core.tenancy import get_current_tenant_id

    area = GeoFence.all_objects.filter(tenant_id=get_current_tenant_id(), name=name, deleted_at__isnull=False).first() or GeoFence(name=name)
    if not area._state.adding:
        GeoFenceRep.objects.filter(fence=area).delete()   # who held it before it was deleted does not come back with it
    area.deleted_at, area.is_active, area.colour, area.source, area.created_by = None, True, colour, "import", user
    if area._state.adding:
        area.type, area.radius_m = "circle", 1000
    area.save()
    return area


# ── where it is ────────────────────────────────────────────────────────────────────────────────────────────────

def placed(area):
    if bbox(area) is None:
        return False
    return not (area.type == "circle" and area.source == "manual" and (f"{area.centre_lat:.7f}", f"{area.centre_lng:.7f}") == UNPLACED)


def pin_of(c):
    return (float(c.gps_lat), float(c.gps_lng)) if c.gps_lat is not None and c.gps_lng is not None else None


def home(customers):
    """The middle of where the company sells, or None before any shop is pinned."""
    pins = [p for p in map(pin_of, customers) if p]
    return (median(p[0] for p in pins), median(p[1] for p in pins)) if pins else None


def _put(area, centre, radius, label, sure=True):
    area.type, area.points = "circle", []
    area.centre_lat, area.centre_lng = round(centre[0], 7), round(centre[1], 7)
    area.radius_m = int(min(max(radius, MIN_RADIUS), MAX_RADIUS))
    area.source, area.place_name = "import" if sure else "guess", label[:300]
    GeoFenceService.normalise(area)


def from_shops(area, customers, centre, also=()):
    """Put the area where its shops are: three pinned shops whose address names it (or the file's spelling of it, `also`),
    the strays among them left out."""
    names = {area.name, *also}
    pins = [p for p in (pin_of(c) for c in customers if any(says(c.address, n) for n in names)) if p and (centre is None or distance_m(p, centre) < FAR)]
    if len(pins) < 3:
        return False
    middle = (median(p[0] for p in pins), median(p[1] for p in pins))
    reach = sorted(distance_m(p, middle) for p in pins)
    if reach[len(reach) // 2] > MAX_RADIUS:
        return False   # shops spread over the city do not say where the place is
    radius = reach[math.ceil(len(reach) * 0.8) - 1] * 1.2
    _put(area, middle, radius, f"Around {len(pins)} shops", sure=radius <= MAX_RADIUS)
    return True


def fits(name, found, label, is_area):
    """Is what the search found the place asked for? True, False to leave it, or None when a person should look."""
    if SequenceMatcher(None, key(name), key(found)).ratio() >= 0.85:
        return True
    there = words(label)
    named = all(any(w == t or SequenceMatcher(None, w, t).ratio() >= 0.8 for t in there) for w in words(name))
    # a salon for "Hair Village" is nobody's area; Mustafabad for Dharampura may well be it
    return True if named and is_area else None if named or is_area else False


def _google(query, centre):
    """(lat, lng), reach, name, address, is it an area: from Google's place search, with the server's own key."""
    api_key = getattr(settings, "GOOGLE_ROUTES_API_KEY", "")
    if not api_key:
        return None
    stored = f"visit-plan-place:{re.sub(r'[^a-z0-9]+', '-', query.lower())}"
    hit = cache.get(stored)
    if hit is None:
        body = {"textQuery": query, "pageSize": 1, "languageCode": "en"}
        if centre:
            body["locationBias"] = {"circle": {"center": {"latitude": centre[0], "longitude": centre[1]}, "radius": 30000.0}}
        req = urllib.request.Request("https://places.googleapis.com/v1/places:searchText", data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location,places.viewport,places.types"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            hit = (json.loads(resp.read()).get("places") or [{}])[0]
        cache.set(stored, hit, 30 * 24 * 3600)
    if not hit.get("location"):
        return None
    at = (hit["location"]["latitude"], hit["location"]["longitude"])
    high = (hit.get("viewport") or {}).get("high")
    reach = distance_m(at, (high["latitude"], high["longitude"])) if high else 0
    return at, reach, (hit.get("displayName") or {}).get("text") or "", hit.get("formattedAddress") or "", "political" in (hit.get("types") or [])


def _osm(query, _centre):
    from .places import search_places

    hit = next(iter(search_places(query)), None)
    return hit and ((hit["lat"], hit["lng"]), hit["radius_m"] or 1500, hit["name"], hit["label"],
                    hit["kind"] in ("suburb", "neighbourhood", "quarter", "village", "town", "city_district"))


def look_up(area, centre, city):
    """Place one area by its name. False when nobody knows it near the company's shops."""
    name = re.sub(r"\s*\bcomplete\b", "", area.name, flags=re.I).strip()
    query = ", ".join(x for x in (name, city, "Pakistan") if x)
    for search in (_google, _osm):
        try:
            hit = search(query, centre)
        except Exception as e:   # no connection, or the key refused: the next search, or a person
            log.warning("place search failed for an area: %s", type(e).__name__)
            continue
        if not hit or (centre is not None and distance_m(hit[0], centre) >= FAR):
            continue
        at, reach, found, address, is_area = hit
        fit = fits(name, found, f"{found} {address}", is_area)
        if fit is not False:
            _put(area, at, max(reach, 800), address if address.startswith(found) else f"{found}, {address}", sure=fit is True)
            return True
    return False


def place_areas(pause=1.0):
    """Look up every area of the plan that still has no place. Returns (placed, left)."""
    import time

    customers = list(Customer.objects.all())
    centre = home(customers)
    cities = Counter(c.city.strip() for c in customers if c.city.strip())
    city = cities.most_common(1)[0][0] if cities else ""
    done = left = 0
    for area in GeoFence.objects.filter(visit_plan__isnull=False).distinct():
        if placed(area):
            continue
        if not look_up(area, centre, city):
            left += 1
            continue
        # somebody may have put it on the map by hand while this was looking
        with transaction.atomic():
            fresh = GeoFence.objects.select_for_update().filter(pk=area.pk).first()
            if fresh is not None and not placed(fresh):
                _put(fresh, (float(area.centre_lat), float(area.centre_lng)), area.radius_m, area.place_name, sure=area.source == "import")
                fresh.save()
                done += 1
        time.sleep(pause)
    return done, left
