"""
Owner, 6 Dec 2026: "order is out for delivery and invoice showing over due. over due will be start after item are
delivered." A bill posted before its trip is never overdue while the goods are on the road; its days to pay count from
the delivery day. And: "do not do auto cash in hand. always ask when receive payment."
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .conftest import cash_id, issue_order, seed_basic

pytestmark = pytest.mark.django_db


def _billed(api, wh, v, cust, mode="cash", qty="2"):
    """Ordered, issued and billed — the goods not delivered yet (the owner's process: invoice, then trip)."""
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": mode,
                                          "lines": [{"variant": str(v.id), "qty": qty}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    assert inv["status"] == "posted"
    return o, inv


def _age(tenant, inv_id, days):
    """As if billed `days` ago, due that same day (a Cash sale)."""
    from apps.sales.models import SalesInvoice

    with tenant_context(tenant):
        back = timezone.localdate() - timedelta(days=days)
        SalesInvoice.objects.filter(pk=inv_id).update(date=back, due_date=back)


def _inv(tenant, inv_id):
    from apps.sales.models import SalesInvoice

    with tenant_context(tenant):
        return SalesInvoice.objects.select_related("delivery_note").get(pk=inv_id)


def test_a_bill_on_the_road_is_not_overdue(api, tenant):
    from apps.partners.services import CustomerService
    from apps.reports.operational import overdue_list, pending_payments
    from apps.sales.services import InvoiceService

    wh, _s, v, cust = seed_basic(tenant)
    o, inv = _billed(api, wh, v, cust)
    _age(tenant, inv["id"], 3)
    i = _inv(tenant, inv["id"])
    assert i.delivery_note.status == "loaded" and i.awaiting_delivery
    with tenant_context(tenant, tenant.owner):
        assert InvoiceService.settle_status(i) == "posted"
        InvoiceService.mark_overdue()
        assert _inv(tenant, inv["id"]).status == "posted", "goods not delivered: never overdue"
        assert CustomerService.overdue(cust) == 0
        cust.credit_days = 15
        cust.save(update_fields=["credit_days"])
        assert CustomerService.credit_check(cust) == (True, ""), "an undelivered bill never blocks the next order"
        assert inv["number"] not in [r["invoice"] for r in overdue_list()["rows"]]
        # not a receivable yet either: it is listed as Awaiting Delivery, not in All pending (owner, 30 Dec 2026)
        rows = {r["invoice"]: r for r in pending_payments(due_within="Awaiting Delivery")["rows"]}
        assert rows[inv["number"]]["when"] == "Not delivered yet"
        assert inv["number"] not in [r["invoice"] for r in pending_payments(due_within="All pending")["rows"]]
        assert inv["number"] not in [r["invoice"] for r in pending_payments(due_within="Overdue")["rows"]]
    assert api.get("/api/v1/invoices", {"overdue": "1"}).data["count"] == 0
    assert api.get("/api/v1/invoices/stats").data["overdue_count"] == 0


def test_an_overdue_bill_still_on_the_road_goes_back_to_posted(api, tenant):
    """The 17 TDN bills marked Overdue before this change are put right by the daily check."""
    from apps.sales.models import SalesInvoice
    from apps.sales.services import InvoiceService

    wh, _s, v, cust = seed_basic(tenant)
    _o, inv = _billed(api, wh, v, cust)
    _age(tenant, inv["id"], 3)
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(pk=inv["id"]).update(status="overdue")
        InvoiceService.mark_overdue()
    assert _inv(tenant, inv["id"]).status == "posted"


def test_the_days_to_pay_start_at_delivery(api, tenant):
    from apps.delivery.models import DeliveryNote
    from apps.delivery.services import DeliveryService
    from apps.sales.models import SalesInvoice
    from apps.sales.services import InvoiceService

    wh, _s, v, cust = seed_basic(tenant)
    o, inv = _billed(api, wh, v, cust, mode="credit")          # a Credit sale, 0 credit days: the company's 30
    _age(tenant, inv["id"], 40)
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(pk=inv["id"]).update(status="overdue")
        dn = DeliveryNote.objects.get(order_id=o["id"])
        DeliveryService.deliver(dn, receiver_name="Shop")
    i = _inv(tenant, inv["id"])
    assert i.due_date == timezone.localdate() + timedelta(days=30), "30 days from the delivery day, not from the bill"
    assert i.status == "posted"
    with tenant_context(tenant, tenant.owner):
        InvoiceService.mark_overdue()
        assert _inv(tenant, inv["id"]).status == "posted"
        # delivered and the days run out: overdue as before
        SalesInvoice.objects.filter(pk=inv["id"]).update(due_date=timezone.localdate() - timedelta(days=1))
        InvoiceService.mark_overdue()
        assert _inv(tenant, inv["id"]).status == "overdue"


def test_a_cash_bill_is_due_on_the_delivery_day(api, tenant):
    from apps.delivery.models import DeliveryNote
    from apps.delivery.services import DeliveryService

    wh, _s, v, cust = seed_basic(tenant)
    o, inv = _billed(api, wh, v, cust)
    _age(tenant, inv["id"], 5)
    with tenant_context(tenant, tenant.owner):
        DeliveryService.deliver(DeliveryNote.objects.get(order_id=o["id"]), receiver_name="Shop")
    i = _inv(tenant, inv["id"])
    assert i.due_date == timezone.localdate() and i.status == "posted"


def test_a_due_date_is_never_moved_earlier(api, tenant):
    from apps.delivery.models import DeliveryNote
    from apps.delivery.services import DeliveryService
    from apps.sales.models import SalesInvoice

    wh, _s, v, cust = seed_basic(tenant)
    o, inv = _billed(api, wh, v, cust)
    later = timezone.localdate() + timedelta(days=60)
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(pk=inv["id"]).update(due_date=later)
        DeliveryService.deliver(DeliveryNote.objects.get(order_id=o["id"]), receiver_name="Shop")
    assert _inv(tenant, inv["id"]).due_date == later


def test_a_receipt_must_say_cash_or_bank(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    _o, inv = _billed(api, wh, v, cust)
    body = {"direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": "100", "method": "cash",
            "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "100"}]}
    r = api.post("/api/v1/accounting/payments", body, format="json")
    assert r.status_code == 422 and r.data["type"] == "money_account", r.content
    assert "cash or bank" in r.data["detail"]
    r = api.post("/api/v1/accounting/payments", {**body, "cash_account": cash_id(api)}, format="json")
    assert r.status_code == 201, r.content
    out = api.post("/api/v1/accounting/payments", {"direction": "out", "partner_type": "customer", "partner_id": str(cust.id), "amount": "10", "method": "cash"}, format="json")
    assert out.status_code == 422 and out.data["type"] == "money_account"


def test_cash_collected_at_delivery_must_say_where_it_went(api, tenant):
    from apps.accounting.models import Payment

    wh, _s, v, cust = seed_basic(tenant)
    o, inv = _billed(api, wh, v, cust)
    dn = api.get("/api/v1/delivery-notes", {"order": o["id"]}).data
    dn = dn.get("results", dn)[0]
    r = api.post(f"/api/v1/delivery-notes/{dn['id']}/deliver", {"receiver_name": "Shop", "cash_collected": "100"}, format="json")
    assert r.status_code == 422 and r.data["type"] == "money_account", r.content
    assert api.get(f"/api/v1/delivery-notes/{dn['id']}").data["status"] == "loaded", "nothing saved"
    r = api.post(f"/api/v1/delivery-notes/{dn['id']}/deliver", {"receiver_name": "Shop", "cash_collected": "100", "money_account": "cash:" + cash_id(api)}, format="json")
    assert r.status_code == 200, r.content
    with tenant_context(tenant):
        pay = Payment.objects.get(delivery_note_id=dn["id"])
        assert str(pay.cash_account_id) == cash_id(api) and pay.amount == D("100")


def test_mark_delivered_with_cash_asks_too(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    o, _inv = _billed(api, wh, v, cust)
    r = api.post(f"/api/v1/sales-orders/{o['id']}/mark-delivered", {"receiver_name": "Shop", "cash_collected": "50"}, format="json")
    assert r.status_code == 422 and r.data["type"] == "money_account", r.content
    r = api.post(f"/api/v1/sales-orders/{o['id']}/mark-delivered", {"receiver_name": "Shop", "cash_collected": "0"}, format="json")
    assert r.status_code == 200, "no cash, nothing to ask"
