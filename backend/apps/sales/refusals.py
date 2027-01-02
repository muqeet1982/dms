"""
Customer refusals (owner, 17 and 22 Dec 2026).

A refusal is always the customer's, never the office's:

* full: the order closed Rejected because the customer refused it, before or at delivery (`OrderService.customer_rejections`);
* part: the shop took only some of a delivery, a partially delivered note with goods sent back "Rejected by customer".
  An order counts once, however many of its notes were refused.

A cancel counts when the order was cancelled at the customer's request ("Customer cancelled ..."). It shows in the
warning and the report but never blocks.

Owner, 2 Jan 2027: "only block customer when last 2 full return. not on partial and should be 2 in row. if 1 reject and
next accepted and 3rd reject then no." A customer is blocked when their last 2 orders were refused in full, one after the
other: full refusals since the last delivery the shop accepted (in full or in part) and since the owner's last unblock.
Part refusals and cancels are shown, never counted. Only the owner can unblock (22 Dec 2026); after that two new full
refusals in a row block again. Orders made before the block are billed and delivered as normal: only a NEW order is refused.
"""
from collections import defaultdict

from django.db.models import F, Min
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.exceptions import DomainError

BLOCK_AT = 2
CUSTOMER_CANCELLED = "Customer cancelled"


def cancel_reason(reason=""):
    """The reason an order cancelled at the customer's request is saved with, so it can be counted."""
    reason = (reason or "").strip()
    if reason.startswith(CUSTOMER_CANCELLED):
        return reason
    return CUSTOMER_CANCELLED + (f": {reason}" if reason and reason != "Cancelled by rep" else "")


def _empty():
    # accepted: when the shop last took a delivery, whole or part — it breaks a row of full refusals
    return {"full": [], "part": [], "cancelled": [], "accepted": None}


def history(customer_ids=None):
    """customer id -> {"full": [...], "part": [...], "cancelled": [...], "accepted": datetime | None}, each {order_id, number,
    order_date, when}; `accepted` is the shop's last delivery taken, whole or part."""
    from django.db.models import Max

    from apps.delivery.models import DeliveryNote, DeliveryNoteLine

    from .models import SalesOrder
    from .services import OrderService

    out = defaultdict(_empty)
    full = OrderService.customer_rejections().annotate(when=Coalesce("refused_at", "updated_at"))
    part = (DeliveryNoteLine.objects.filter(qty_returned__gt=0, return_reason="rejected", delivery_note__status="partially_delivered")
            .exclude(delivery_note__order__status__in=("rejected", "cancelled")))
    cancelled = SalesOrder.objects.filter(status="cancelled", rejection_reason__startswith=CUSTOMER_CANCELLED)
    taken = DeliveryNote.objects.filter(status__in=("delivered", "partially_delivered"), delivered_at__isnull=False)
    if customer_ids is not None:
        ids = list(customer_ids)
        full, part, cancelled = full.filter(customer_id__in=ids), part.filter(delivery_note__customer_id__in=ids), cancelled.filter(customer_id__in=ids)
        taken = taken.filter(customer_id__in=ids)
    for r in taken.values("customer_id").annotate(last=Max("delivered_at")):
        out[r["customer_id"]]["accepted"] = r["last"]
    for r in full.values("id", "customer_id", "number", "order_date", "when"):
        out[r["customer_id"]]["full"].append({"order_id": r["id"], "number": r["number"], "order_date": r["order_date"], "when": r["when"]})
    for r in (part.values(order_id=F("delivery_note__order_id"), customer_id=F("delivery_note__customer_id"), number=F("delivery_note__order__number"),
                          order_date=F("delivery_note__order__order_date")).annotate(when=Min("delivery_note__delivered_at"))):
        out[r["customer_id"]]["part"].append({"order_id": r["order_id"], "number": r["number"], "order_date": r["order_date"], "when": r["when"]})
    for r in cancelled.values("id", "customer_id", "number", "order_date", "updated_at"):
        out[r["customer_id"]]["cancelled"].append({"order_id": r["id"], "number": r["number"], "order_date": r["order_date"], "when": r["updated_at"]})
    return out


def _plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def standing(customer, h=None):
    """
    Where a customer stands: counts, whether new orders are blocked, and one line to show when an order is started.
    `h` is the customer's entry from `history()` when the caller already has it.
    """
    h = h if h is not None else history([customer.pk]).get(customer.pk) or _empty()
    cleared = customer.refusals_cleared_at
    # the row of full refusals runs from the last delivery the shop took, or from the owner's unblock, whichever is later
    start = max((x for x in (cleared, h.get("accepted")) if x is not None), default=None)
    counting = sorted((e for e in h["full"] if e["when"] is not None and (start is None or e["when"] > start)), key=lambda e: e["when"])
    full, part, cancelled = len(h["full"]), len(h["part"]), len(h["cancelled"])
    blocked = len(counting) >= BLOCK_AT
    last = max(h["full"] + h["part"], key=lambda e: (e["order_date"], e["number"]), default=None)
    if blocked:
        message = (f"{customer.name} is blocked for new orders: the last {len(counting)} orders were refused in full, one after the other "
                   f"({', '.join(e['number'] for e in counting)}). Only the owner can unblock.")
    elif full or part or cancelled:
        bits = []
        if full or part:
            bits.append(f"refused {_plural(full + part, 'order')} before ({full} full, {part} part)")
        if cancelled:
            bits.append(f"cancelled {_plural(cancelled, 'order')}")
        message = f"{customer.name} " + " and ".join(bits) + "."
        if counting:
            message += f" The last order ({counting[-1]['number']}) was refused in full: one more full refusal in a row blocks new orders."
    else:
        message = ""
    return {"blocked": blocked, "full": full, "part": part, "cancelled": cancelled, "counting": len(counting), "block_at": BLOCK_AT,
            "cleared_at": cleared, "cleared_by": (customer.refusals_cleared_by.full_name if customer.refusals_cleared_by_id else ""),
            "last_order": last["number"] if last else "", "last_date": last["order_date"] if last else None, "message": message}


def blocked_ids(customers):
    """The ids, out of these customers, whose new orders are blocked."""
    customers = list(customers)
    h = history([c.pk for c in customers])
    return {c.pk for c in customers if standing(c, h.get(c.pk) or _empty())["blocked"]}


def check_new_order(customer):
    s = standing(customer)
    if s["blocked"]:
        raise DomainError(s["message"], code="customer_blocked", errors={"customer": [s["message"]]})


def unblock(customer, user):
    """The owner lets a customer order again: refusals before now stop counting."""
    from apps.core.audit import AuditService

    before = standing(customer)
    customer.refusals_cleared_at = timezone.now()
    customer.refusals_cleared_by = user
    customer.save(update_fields=["refusals_cleared_at", "refusals_cleared_by", "updated_at"])
    AuditService.log("customer.refusals_unblocked", customer, before={"blocked": before["blocked"], "refusals": before["full"] + before["part"]}, after={"blocked": False})
    return standing(customer)


def after_refusal(customer):
    """
    A refusal was just recorded: the phones pick the customer up again on their next sync, and when this one is the
    refusal that blocks, the owner hears it. Returns the customer's standing.
    """
    from apps.accounts.models import TenantMembership
    from apps.core.notifications import notify

    from apps.partners.models import Customer

    Customer.objects.filter(pk=customer.pk).update(updated_at=timezone.now())
    s = standing(customer)
    if s["blocked"] and s["counting"] == BLOCK_AT:
        for m in TenantMembership.objects.filter(tenant_id=customer.tenant_id, status="active", is_owner=True).select_related("user"):
            notify(m.user, "customer.order_blocked", f"{customer.name} is blocked for new orders", s["message"],
                   {"customer_id": str(customer.pk), "screen": "customer"}, tenant_id=customer.tenant_id)
    return s
