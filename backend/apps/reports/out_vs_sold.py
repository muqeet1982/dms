"""
Why a product's Out on the Stock ledger is not what Sales by product says it sold (owner, 16 Dec 2026: Cream Bleach 50 G,
October — Out 776, sold 633, "why. find issue and fix it"). Both are right and count different things: the ledger counts
every piece that left the warehouse, on the day it left; Sales by product counts the pieces billed, on the bill's date, less
the returns on the credit note's date. An order cancelled after it was issued went out and was never sold.

`explain` ties them order by order: Out − Sold of each, and where those pieces are. For one order, over its whole life,
everything that went out was billed, came back, was returned and thrown away, or is still to be billed, so

    Out − Sold in the dates  =  came back in the dates
                              + came back on other dates (less what credit notes of other dates already took off the sale)
                              + billed on other dates (less what left on other dates)
                              + returned but not put back (broken, expired)
                              + what is left: free pieces, not billed yet — or nothing that explains it, which is worth a look

The sold side follows Sales by product's own rules (_inv_lines, _net_of_returns), so its total is that report's Qty.
"""
import re
from collections import defaultdict
from datetime import date as _date
from decimal import Decimal

from django.utils import timezone

Z = Decimal("0")
BILLED = ["posted", "partially_paid", "paid", "overdue", "returned"]
CUSTOMER_MOVES = {"sale_dispatch", "issue_cancelled", "delivery_return", "sales_return", "return_cancelled"}
BACK_WORD = {"issue_cancelled": "cancelled", "delivery_return": "refused at delivery", "sales_return": "returned", "return_cancelled": "cancelled"}


def _as_date(v):
    return v if v is None or isinstance(v, _date) else _date.fromisoformat(str(v)[:10])


def _n(q):
    q = Decimal(q).normalize()
    return f"{q:,f}"


def _days(events):
    """{date: qty} as "14 Nov", or the first and how many more."""
    days = sorted(events)
    said = f"{days[0].day} {days[0]:%b}"
    return said if len(days) == 1 else f"{said} and {len(days) - 1} more {'day' if len(days) == 2 else 'days'}"


def _order_of_moves(moves):
    """{movement id: (order id or None, order number)} — through its delivery note or credit note; the trip's own movements, and
    those of a deleted note, say the order or the note in words."""
    from apps.delivery.models import DeliveryNote
    from apps.sales.models import CreditNote, SalesOrder

    ids = defaultdict(set)
    for m in moves:
        ids[m["reference_type"]].add(m["reference_id"])
    by_note = {str(pk): (oid, num) for pk, oid, num in DeliveryNote.objects.filter(pk__in=ids["DeliveryNote"]).values_list("pk", "order_id", "order__number")}
    by_credit = {str(pk): (oid, num) for pk, oid, num in CreditNote.objects.filter(pk__in=ids["CreditNote"], invoice__order__isnull=False)
                 .values_list("pk", "invoice__order_id", "invoice__order__number")}
    out, words, notes = {}, {}, {}
    for m in moves:
        got = by_note.get(m["reference_id"]) if m["reference_type"] == "DeliveryNote" else by_credit.get(m["reference_id"]) if m["reference_type"] == "CreditNote" else None
        if got:
            out[m["id"]] = got
        elif f := re.search(r"Order (\S+?)(?=[:\s]|$)", m["note"] or ""):
            words[m["id"]] = f.group(1)
        elif f := re.search(r"Returned from (\S+)", m["note"] or ""):
            notes[m["id"]] = f.group(1)
        else:
            out[m["id"]] = (None, m["reference_number"] or "No Order")
    orders = {num: pk for pk, num in SalesOrder.objects.filter(number__in=set(words.values())).values_list("pk", "number")}
    named = {n: (oid, num) for n, oid, num in DeliveryNote.objects.filter(number__in=set(notes.values())).values_list("number", "order_id", "order__number")}
    out.update({mid: (orders.get(num), num) for mid, num in words.items()})
    out.update({mid: named.get(num, (None, num)) for mid, num in notes.items()})
    return out


def explain(variant, date_from=None, date_to=None):
    """One product's Out, Sold and the difference, order by order with the reason; every number in pieces."""
    from apps.inventory.models import StockMovement
    from apps.sales.models import CreditNoteLine, SalesInvoiceLine, SalesOrder

    lo, hi = _as_date(date_from or None), _as_date(date_to or None)
    inside = lambda d: (lo is None or d >= lo) and (hi is None or d <= hi)
    new = lambda: {"out": Z, "out_x": defaultdict(lambda: Z), "in": defaultdict(lambda: Z), "in_x": defaultdict(lambda: Z), "word": "", "inv": Z,
                   "inv_x": defaultdict(lambda: Z), "cn": Z, "cn_x_back": Z, "thrown": Z, "free": Z, "invoices": {}, "bills_x": set(), "dates": set(), "number": "", "id": None}
    per, other = defaultdict(new), defaultdict(lambda: Z)

    moves = list(StockMovement.objects.filter(variant_id=variant).order_by("occurred_at").values(
        "id", "movement_type", "qty", "occurred_at", "reference_type", "reference_id", "reference_number", "note"))
    names = dict(StockMovement.TYPES)
    ours = [m for m in moves if m["movement_type"] in CUSTOMER_MOVES]
    for m in moves:
        if m["movement_type"] not in CUSTOMER_MOVES and m["qty"] < 0 and inside(timezone.localdate(m["occurred_at"])):
            other[names.get(m["movement_type"], m["movement_type"])] -= m["qty"]
    order_of = _order_of_moves(ours)
    for m in ours:
        oid, number = order_of[m["id"]]
        o = per[str(oid) if oid else number]
        o["id"], o["number"] = oid, number
        day = timezone.localdate(m["occurred_at"])
        if m["qty"] < 0:
            if inside(day):
                o["out"] -= m["qty"]
                o["dates"].add(day)
            else:
                o["out_x"][day] -= m["qty"]
        else:
            o["in" if inside(day) else "in_x"][day] += m["qty"]
            o["word"] = BACK_WORD.get(m["movement_type"], "returned")

    for l in SalesInvoiceLine.objects.filter(variant_id=variant, invoice__status__in=BILLED).values(
            "qty", "free_qty", "invoice_id", "invoice__number", "invoice__date", "invoice__order_id", "invoice__order__number"):
        o = per[str(l["invoice__order_id"]) if l["invoice__order_id"] else l["invoice__number"]]
        o["id"], o["number"] = l["invoice__order_id"], l["invoice__order__number"] or l["invoice__number"]
        o["free"] += l["free_qty"]
        o["invoices"][l["invoice_id"]] = l["invoice__number"]
        if inside(l["invoice__date"]):
            o["inv"] += l["qty"]
        else:
            o["inv_x"][l["invoice__date"]] += l["qty"]
            o["bills_x"].add(l["invoice__number"])
    for l in CreditNoteLine.objects.filter(variant_id=variant, credit_note__status="posted").values(
            "qty", "restock", "condition", "stock_back", "credit_note__date", "credit_note__number", "credit_note__invoice__order_id",
            "credit_note__invoice__number", "credit_note__invoice__order__number"):
        o = per[str(l["credit_note__invoice__order_id"] or l["credit_note__invoice__number"] or l["credit_note__number"])]
        o["id"] = l["credit_note__invoice__order_id"]
        o["number"] = l["credit_note__invoice__order__number"] or l["credit_note__invoice__number"] or l["credit_note__number"]
        # the rule CreditNoteService.post follows: only good stock goes back on the shelf
        back = l["stock_back"] or (l["restock"] and l["condition"] == "good")
        if inside(l["credit_note__date"]):
            o["cn"] += l["qty"]
            o["thrown"] += Z if back else l["qty"]
        elif back:
            o["cn_x_back"] += l["qty"]

    out = sum((o["out"] for o in per.values()), Z) + sum(other.values(), Z)
    sold = sum((o["inv"] - o["cn"] for o in per.values()), Z)
    reasons = defaultdict(lambda: Z)
    rows = [{"order_id": None, "order": name, "customer": "", "date": None, "qty_out": str(q), "sold": "0", "difference": str(q), "invoices": [],
             "why": [f"{_n(q)} {name.lower()}, not a sale"], "check": False} for name, q in other.items()]
    for name, q in other.items():
        reasons[f"{name.title()}, Not A Sale"] += q
    who = {str(pk): name for pk, name in SalesOrder.objects.filter(pk__in=[o["id"] for o in per.values() if o["id"]]).values_list("pk", "customer__name")}
    for o in per.values():
        diff = o["out"] - (o["inv"] - o["cn"])
        if diff == 0:
            continue
        why, parts = [], []
        back, back_x = sum(o["in"].values(), Z), sum(o["in_x"].values(), Z) - o["cn_x_back"]
        billed_x = sum(o["inv_x"].values(), Z) - sum(o["out_x"].values(), Z)
        left = diff - back - back_x - billed_x - o["thrown"]
        free = min(left, o["free"]) if left > 0 else Z
        left -= free
        if back:
            parts.append(("Back In Stock", back))
            why.append(f"{_n(back)} {o['word']}, back in stock on {_days(o['in'])}")
        if back_x > 0:
            parts.append(("Back In Stock On Another Date", back_x))
            why.append(f"{_n(back_x)} {o['word'] or 'returned'}, back in stock on {_days(o['in_x'])}" if o["in_x"] else f"{_n(back_x)} back in stock on another date")
        elif back_x < 0:
            parts.append(("Credit Note On Another Date", back_x))
            why.append(f"{_n(-back_x)} on a credit note of another date")
        if billed_x > 0:
            parts.append(("Billed On Another Date", billed_x))
            why.append(f"{_n(billed_x)} billed on {_days(o['inv_x'])} ({', '.join(sorted(o['bills_x']))})")
        elif billed_x < 0:
            parts.append(("Left The Warehouse On Another Date", billed_x))
            why.append(f"{_n(-billed_x)} left the warehouse on {_days(o['out_x'])}")
        if o["thrown"]:
            parts.append(("Returned Damaged, Not Put Back", o["thrown"]))
            why.append(f"{_n(o['thrown'])} returned damaged or expired, not put back in stock")
        if free:
            parts.append(("Free Pieces", free))
            why.append(f"{_n(free)} free")
        check = False
        if left:
            if left > 0 and not o["invoices"]:
                parts.append(("Not Billed Yet", left))
                why.append(f"{_n(left)} not billed yet")
            else:
                check = True
                parts.append(("Please Check", left))
                why.append(f"{_n(left)} more out than billed and returned: please check" if left > 0 else f"{_n(-left)} more billed than went out: please check")
        for name, q in parts:
            reasons[name] += q
        rows.append({"order_id": str(o["id"]) if o["id"] else None, "order": o["number"], "customer": who.get(str(o["id"]), ""), "date": min(o["dates"]).isoformat() if o["dates"] else None,
                     "qty_out": str(o["out"]), "sold": str(o["inv"] - o["cn"]), "difference": str(diff),
                     "invoices": [{"id": str(k), "number": v} for k, v in o["invoices"].items()], "why": why, "check": check})
    rows.sort(key=lambda r: (-abs(Decimal(r["difference"])), r["order"]))
    return {"qty_out": str(out), "sold": str(sold), "difference": str(out - sold), "rows": rows,
            "reasons": [{"reason": k, "qty": str(v)} for k, v in sorted(reasons.items(), key=lambda kv: -abs(kv[1])) if v]}
