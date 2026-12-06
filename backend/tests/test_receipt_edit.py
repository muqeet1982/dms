"""
Owner, 6 Dec 2026: "Payment receipt edit option just for Owner Account or whoever has permission in role." A posted
receipt is put right in place: its invoices get back what it paid, its journal is reversed on its own date and it is
entered again — same number, the change in its history.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

from .conftest import cash_id, deliver_invoice, issue_order, seed_basic

pytestmark = pytest.mark.django_db


def _bill(api, wh, v, cust, qty):
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": "cash",
                                          "lines": [{"variant": str(v.id), "qty": qty}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    deliver_invoice(api, inv["id"])
    return inv


def _receipt(api, cust, inv, amount, **extra):
    r = api.post("/api/v1/accounting/payments", {"direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": amount, "method": "cash",
                                                 "cash_account": cash_id(api), "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": amount}], **extra}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def _inv(api, inv):
    return api.get(f"/api/v1/invoices/{inv['id']}").data


def _gl(tenant, account):
    from django.db.models import Sum

    from apps.accounting.models import GL_LIVE, JournalLine

    with tenant_context(tenant):
        t = JournalLine.objects.filter(account=account, entry__status__in=GL_LIVE).aggregate(d=Sum("debit"), c=Sum("credit"))
        return (t["d"] or 0) - (t["c"] or 0)


def _bank(tenant):
    from apps.accounting.models import Account, BankAccount

    with tenant_context(tenant, tenant.owner):
        acct = Account.objects.filter(type="asset", is_group=False).exclude(code="1-01-001-0001").first()
        return BankAccount.objects.create(name="Bank of Punjab", bank="BOP", branch="Gulberg", account_no="1", account=acct)


def test_the_owner_puts_a_wrong_amount_right(api, tenant):
    from apps.accounting.models import CashAccount, JournalEntry
    from apps.core.models import AuditLog

    wh, _s, v, cust = seed_basic(tenant)
    inv = _bill(api, wh, v, cust, "2")                                   # 300
    pay = _receipt(api, cust, inv, "300")
    assert _inv(api, inv)["status"] == "paid"
    with tenant_context(tenant):
        cash_gl = CashAccount.objects.get(pk=cash_id(api)).account
    before_cash = _gl(tenant, cash_gl)

    r = api.post(f"/api/v1/accounting/payments/{pay['id']}/edit", {"amount": "200", "money_account": "cash:" + cash_id(api), "date": pay["date"],
                                                                   "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "200"}]}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["number"] == pay["number"] and D(r.data["amount"]) == 200 and r.data["status"] == "posted"
    i = _inv(api, inv)
    assert (i["status"], D(i["paid_amount"])) == ("partially_paid", 200)
    assert _gl(tenant, cash_gl) == before_cash - 100, "the books hold 200, not 300"
    with tenant_context(tenant):
        old = JournalEntry.objects.get(pk=pay["journal"])
        assert old.status == "reversed" and old.reversed_by_entry.date == old.date, "reversed on the receipt's own date"
        assert str(r.data["journal"]) != str(pay["journal"])
        log = AuditLog.objects.filter(action="payment.edited").get()
        assert log.before["amount"] == "300.0000" and log.after["amount"] == "200.0000"


def test_cash_to_bank_and_to_another_invoice(api, tenant):
    from apps.accounting.models import CashAccount

    wh, _s, v, cust = seed_basic(tenant)
    a = _bill(api, wh, v, cust, "2")                                     # 300
    b = _bill(api, wh, v, cust, "1")                                     # 150
    pay = _receipt(api, cust, a, "150")
    bank = _bank(tenant)
    with tenant_context(tenant):
        cash_gl = CashAccount.objects.get(pk=cash_id(api)).account
    before_cash, before_bank = _gl(tenant, cash_gl), _gl(tenant, bank.account)

    later = (timezone.localdate() - timedelta(days=1)).isoformat()
    r = api.post(f"/api/v1/accounting/payments/{pay['id']}/edit", {"amount": "150", "money_account": f"bank:{bank.pk}", "method": "bank_transfer", "date": later, "reference": "BOP 77",
                                                                   "allocations": [{"document_type": "sales_invoice", "document_id": b["id"], "amount": "150"}]}, format="json")
    assert r.status_code == 200, r.content
    assert (r.data["method"], str(r.data["bank_account"]), r.data["cash_account"], r.data["date"], r.data["reference"]) == ("bank_transfer", str(bank.pk), None, later, "BOP 77")
    assert (_inv(api, a)["status"], _inv(api, b)["status"]) == ("posted", "paid")
    assert _gl(tenant, cash_gl) == before_cash - 150 and _gl(tenant, bank.account) == before_bank + 150


def test_its_own_invoices_show_as_open_while_editing(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    inv = _bill(api, wh, v, cust, "2")
    pay = _receipt(api, cust, inv, "300")
    plain = api.get("/api/v1/accounting/payments/open-documents", {"partner_type": "customer", "partner_id": str(cust.id)}).data
    assert inv["id"] not in [d["document_id"] for d in plain], "paid off"
    editing = api.get("/api/v1/accounting/payments/open-documents", {"partner_type": "customer", "partner_id": str(cust.id), "payment": pay["id"]}).data
    assert [D(d["balance"]) for d in editing if d["document_id"] == inv["id"]] == [D("300")]


def test_only_the_owner_or_a_role_given_the_switch(api, tenant):
    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService

    wh, _s, v, cust = seed_basic(tenant)
    inv = _bill(api, wh, v, cust, "2")
    pay = _receipt(api, cust, inv, "300")
    body = {"amount": "250", "money_account": "cash:" + cash_id(api), "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "250"}]}

    def client(email, perms):
        with tenant_context(tenant, tenant.owner):
            role = RoleService.create_role(tenant, email.split("@")[0], perms)
            UserService.create_tenant_user(tenant, email.split("@")[0], email=email, password="Abcd-1234", roles=[role], warehouses=[])
            User.objects.filter(email=email).update(must_change_password=False)
        c = APIClient()
        login = c.post("/api/v1/auth/login", {"identifier": email, "password": "Abcd-1234"}, format="json")
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
        return c

    clerk = client("clerk@probe.pk", ["accounting.view_payment", "accounting.add_payment", "accounting.change_payment", "accounting.delete_payment"])
    assert clerk.post(f"/api/v1/accounting/payments/{pay['id']}/edit", body, format="json").status_code == 403
    me = clerk.get("/api/v1/me").data
    assert not me["pages"]["payments"]["extras"]["edit_receipt"]
    boss = client("accounts@probe.pk", ["accounting.view_payment", "cash.edit_receipt"])
    r = boss.post(f"/api/v1/accounting/payments/{pay['id']}/edit", body, format="json")
    assert r.status_code == 200 and D(r.data["amount"]) == 250, r.content


def test_what_cannot_be_edited(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    inv = _bill(api, wh, v, cust, "2")
    cheque = api.post("/api/v1/accounting/payments", {"direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": "100", "method": "cheque",
                                                      "bank_account": str(_bank(tenant).pk), "cheque_no": "123", "cheque_date": timezone.localdate().isoformat(),
                                                      "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "100"}]}, format="json")
    assert cheque.status_code == 201, cheque.content
    r = api.post(f"/api/v1/accounting/payments/{cheque.data['id']}/edit", {"amount": "90", "money_account": "cash:" + cash_id(api)}, format="json")
    assert r.status_code == 422 and r.data["type"] == "cheque"

    pay = _receipt(api, cust, inv, "50")
    assert api.post(f"/api/v1/accounting/payments/{pay['id']}/cancel", {"reason": "x"}, format="json").status_code == 200
    r = api.post(f"/api/v1/accounting/payments/{pay['id']}/edit", {"amount": "40", "money_account": "cash:" + cash_id(api)}, format="json")
    assert r.status_code == 422 and r.data["type"] == "not_posted"

    pay = _receipt(api, cust, inv, "50")
    r = api.post(f"/api/v1/accounting/payments/{pay['id']}/edit", {"amount": "50", "money_account": "cash:" + cash_id(api),
                                                                   "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "80"}]}, format="json")
    assert r.status_code == 422 and r.data["type"] == "over_allocated", r.content
    assert D(api.get(f"/api/v1/accounting/payments/{pay['id']}").data["amount"]) == 50, "nothing changed"


def test_cash_taken_at_a_stop_follows_the_edit(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": "cash",
                                          "lines": [{"variant": str(v.id), "qty": "2"}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    dn = api.get(f"/api/v1/invoices/{inv['id']}").data["delivery_note"]
    assert api.post(f"/api/v1/delivery-notes/{dn}/deliver", {"receiver_name": "Shop", "cash_collected": "300", "money_account": "cash:" + cash_id(api)}, format="json").status_code == 200
    pay = api.get("/api/v1/accounting/payments", {"partner_id": str(cust.id)}).data["results"][0]
    r = api.post(f"/api/v1/accounting/payments/{pay['id']}/edit", {"amount": "250", "money_account": "cash:" + cash_id(api),
                                                                   "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "250"}]}, format="json")
    assert r.status_code == 200, r.content
    assert D(api.get(f"/api/v1/delivery-notes/{dn}").data["cash_collected"]) == 250
