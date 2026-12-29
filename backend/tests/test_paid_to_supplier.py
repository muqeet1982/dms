"""
A customer pays our supplier (Keune) straight for us (owner, 29 Dec 2026: "for some customer pay directly to keune ... keune
payable account adjusted and also show in payments and invoice list status"; "yes" to: everyone who receives money, its
own switch, and the supplier's receipt number required). The bill is paid; no cash or bank moves; what we owe the supplier
goes down, on its oldest open bills; cancelling puts both back.
"""
from decimal import Decimal as D

import pytest
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

from .conftest import issue_order, seed_basic
from .test_supplier_bills import bill, in_step, paid

pytestmark = pytest.mark.django_db


@pytest.fixture
def w(api, tenant):
    from apps.sales.models import SalesInvoice
    from apps.sales.services import OrderService

    wh, sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        order = OrderService.create(customer=cust, warehouse=wh, source="staff", payment_mode="credit", lines=[{"variant": v, "qty": D("4"), "unit_price": None}])
        OrderService.confirm(order)
    issue_order(api, order.pk)
    assert api.post(f"/api/v1/sales-orders/{order.pk}/invoice", {"post": True}, format="json").status_code == 201
    keune = bill(tenant, sup, "1000")
    with tenant_context(tenant):
        inv = SalesInvoice.objects.get(order_id=order.pk)
    return {"sup": sup, "cust": cust, "inv": inv, "bill": keune}


def _balance(tenant, account, partner_type, partner_id):
    from django.db.models import Sum

    from apps.accounting.models import GL_LIVE, JournalLine

    with tenant_context(tenant):
        r = JournalLine.objects.filter(account=account, partner_type=partner_type, partner_id=str(partner_id), entry__status__in=GL_LIVE).aggregate(d=Sum("debit"), c=Sum("credit"))
        return (r["d"] or 0) - (r["c"] or 0)


def test_the_bill_is_paid_and_keunes_payable_goes_down(api, tenant, w):
    from apps.accounting.models import JournalLine, Payment
    from apps.accounting.services import PostingService, account_for
    from apps.accounting.vouchers import voucher_code

    inv, sup = w["inv"], w["sup"]
    got = api.get(f"/api/v1/invoices/{inv.pk}/paid-to-supplier").data
    assert got["supplier"] == str(sup.pk) and got["supplier_name"] == "Maker" and D(got["balance"]) == inv.total, "the supplier of the bill's goods"
    with tenant_context(tenant):
        ap, ar = account_for("ap"), PostingService.resolve_partner_account("in", "customer", str(w["cust"].pk))
    owed_before = _balance(tenant, ap, "supplier", sup.pk)

    no_number = api.post(f"/api/v1/invoices/{inv.pk}/paid-to-supplier", {"supplier": str(sup.pk), "amount": "200"}, format="json")
    assert no_number.status_code == 400 and no_number.data["type"] == "supplier_receipt_no", "the supplier's receipt number is a must"
    assert api.post(f"/api/v1/invoices/{inv.pk}/paid-to-supplier", {"supplier": str(sup.pk), "amount": str(inv.total + 1), "reference": "K-1"}, format="json").status_code == 400, "not above the bill"

    r = api.post(f"/api/v1/invoices/{inv.pk}/paid-to-supplier", {"supplier": str(sup.pk), "amount": str(inv.total), "reference": "K-778"}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["invoice"]["status"] == "paid" and D(r.data["invoice"]["balance"]) == 0
    assert r.data["invoice"]["paid_to_supplier"] == {"amount": str(inv.total.quantize(D("0.0001"))), "supplier": "Maker"}
    with tenant_context(tenant):
        pay = Payment.objects.get(number=r.data["payment"])
        lines = list(JournalLine.objects.filter(entry=pay.journal).select_related("account"))
        code = voucher_code(pay.journal, lines)
    assert (pay.method, pay.paid_to_id, pay.cash_account_id, pay.bank_account_id, pay.reference) == ("to_supplier", sup.pk, None, None, "K-778")
    assert {(l.account_id, l.debit, l.credit, l.partner_type) for l in lines} == {(ap.pk, inv.total, 0, "supplier"), (ar.pk, 0, inv.total, "customer")}, "no cash or bank: Keune's payable against the shop"
    assert code == "JV"
    assert _balance(tenant, ap, "supplier", sup.pk) - owed_before == inv.total, "what we owe Keune went down by it"
    assert paid(tenant, w["bill"]) == [inv.total], "on Keune's oldest open bill"
    in_step(tenant, sup)

    shown = api.get("/api/v1/accounting/payments", {"partner_type": "customer"}).data["results"][0]
    assert (shown["kind"], shown["paid_to_name"]) == ("paid_to_supplier", "Maker")
    theirs = api.get("/api/v1/accounting/payments", {"partner_type": "supplier", "method": "adjustment"}).data["results"][0]
    assert theirs["kind"] == "paid_by_customer" and theirs["reference"] == f"Paid by Salon One, {pay.number}", "on Keune's side: paid by the shop"
    listed = api.get("/api/v1/invoices", {"paid_to_supplier": "1"}).data["results"]
    assert [x["number"] for x in listed] == [inv.number] and listed[0]["paid_to_supplier"]["supplier"] == "Maker"
    edit = api.post(f"/api/v1/accounting/payments/{pay.pk}/edit", {"amount": "10", "money_account": ""}, format="json")
    assert edit.status_code >= 400, "cancel and enter it again"

    cancel = api.post(f"/api/v1/accounting/payments/{pay.pk}/cancel", {"reason": "wrong shop"}, format="json")
    assert cancel.status_code == 200, cancel.content
    with tenant_context(tenant):
        inv.refresh_from_db()
    assert inv.status in ("posted", "overdue") and inv.balance == inv.total, "the shop owes it again"
    assert paid(tenant, w["bill"]) == [0] and _balance(tenant, ap, "supplier", sup.pk) == owed_before, "and we owe Keune again"
    in_step(tenant, sup)


def test_receive_payment_offers_paid_to_supplier_with_its_own_switch(api, tenant, w):
    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService

    inv, sup = w["inv"], w["sup"]
    money_in = api.get("/api/v1/accounting/payments/money-accounts", {"direction": "in"}).data
    assert {"id": f"supplier:{sup.pk}", "label": "Paid To Maker"}.items() <= next(x for x in money_in if x["kind"] == "supplier").items()
    assert not [x for x in api.get("/api/v1/accounting/payments/money-accounts", {"direction": "out"}).data if x["kind"] == "supplier"], "receipts only"

    body = {"direction": "in", "partner_type": "customer", "partner_id": str(w["cust"].pk), "amount": "100", "method": "cash", "paid_to": str(sup.pk), "reference": "K-9",
            "auto_allocate": False, "allocations": [{"document_type": "sales_invoice", "document_id": str(inv.pk), "amount": "100"}]}
    r = api.post("/api/v1/accounting/payments", body, format="json")
    assert r.status_code == 201, r.content
    assert (r.data["method"], r.data["paid_to_name"], r.data["kind"]) == ("to_supplier", "Maker", "paid_to_supplier")
    assert paid(tenant, w["bill"]) == [D("100")]
    in_step(tenant, sup)

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, "Counter", ["accounting.view_payment", "cash.receive_payment", "sales.view_invoice", "customers.view_customer"])
        UserService.create_tenant_user(tenant, "Counter", email="counter@paidto.pk", password="Abcd-1234", roles=[role], warehouses=[])
        User.objects.filter(email="counter@paidto.pk").update(must_change_password=False)
    c = APIClient()
    login = c.post("/api/v1/auth/login", {"identifier": "counter@paidto.pk", "password": "Abcd-1234"}, format="json")
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    assert c.post("/api/v1/accounting/payments", {**body, "reference": "K-10"}, format="json").status_code == 403, "its own switch"
    assert c.post(f"/api/v1/invoices/{inv.pk}/paid-to-supplier", {"supplier": str(sup.pk), "amount": "50", "reference": "K-11"}, format="json").status_code == 403
    assert not [x for x in c.get("/api/v1/accounting/payments/money-accounts", {"direction": "in"}).data if x["kind"] == "supplier"]
