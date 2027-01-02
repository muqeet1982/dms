"""
Owner, 2 Jan 2027: "Talha Aslam -2 Qty = why? ... why in -". TDN-DN-00924-2 (2 pcs, billed 7 Dec on TDN-INV-00924-2) was
cancelled on 2 Jan, and its credit note TDN-CN-00328 read January's Delivered Sales as 2 pieces returned, while the bill read
as December's Delivered Sale. The goods never reached the shop: Delivered Sales count neither; All Sales keep both.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .test_returns_at_delivery import out, w  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


def _row(delivery, date_from, date_to):
    from apps.reports import operational as ops

    rows = ops.sales_by_rep(date_from=date_from, date_to=date_to, delivery=delivery)["rows"]
    return rows[0] if rows else None


def test_a_cancelled_delivery_is_no_delivered_sale_and_no_return(api, w):  # noqa: F811
    from apps.delivery.models import DeliveryNote
    from apps.reports import operational as ops
    from apps.sales.models import SalesInvoice

    o, inv, _t, dn = out(api, w, invoice="post", trip=False, qty="2")
    billed_on = timezone.localdate() - timedelta(days=40)
    with tenant_context(w.tenant):
        SalesInvoice.objects.filter(pk=inv["id"]).update(date=billed_on)        # billed last month, never delivered
    r = api.post(f"/api/v1/delivery-notes/{dn['id']}/cancel", {"reason": "not sent", "confirm_credit_note": True}, format="json")
    assert r.status_code == 200, r.content
    today = timezone.localdate()
    with tenant_context(w.tenant):
        assert DeliveryNote.objects.get(pk=dn["id"]).status == "cancelled"
        now = _row(ops.DELIVERED_SALES, today, today)
        assert now is None or (D(now["qty"]) == 0 and D(now["returns"]) == 0), now
        then = _row(ops.DELIVERED_SALES, billed_on, billed_on)
        assert then is None or (D(then["delivered_sale"]) == 0 and D(then["qty"]) == 0), then
        every = _row(ops.ALL_SALES, today, today)
        assert D(every["returns"]) > 0 and D(every["qty"]) == -2, "All Sales keep the return, by its date"
        assert D(_row(ops.ALL_SALES, billed_on, billed_on)["total_sale"]) > 0, "and the bill, by its date"


def test_the_dashboard_does_not_count_it_as_delivered_this_month(api, w):  # noqa: F811
    _o, _inv, _t, dn = out(api, w, invoice="post", trip=False, qty="2")
    assert api.post(f"/api/v1/delivery-notes/{dn['id']}/cancel", {"reason": "not sent", "confirm_credit_note": True}, format="json").status_code == 200
    sales = api.get("/api/v1/dashboard").data["sales"]
    assert D(sales["delivered_in_month"]) == 0 and D(sales["month"]) > 0, sales
