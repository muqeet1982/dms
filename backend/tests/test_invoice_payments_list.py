"""
Owner, 2 Jan 2027: "check this invoice TDN-INV-01428. Amount was showing twice. why?" Its receipt TDN-RCPT-01238 was
cancelled ("wrong entry") and TDN-RCPT-01429 entered again; the bill's Payments list still showed the cancelled one, so
3,870 read twice. A cancelled receipt pays nothing and is left off the list (the supplier bill's list already was).
"""
from decimal import Decimal as D

import pytest

from .conftest import cash_id
from .test_returns_at_delivery import out, w  # noqa: F401

pytestmark = pytest.mark.django_db


def _receive(api, w, inv):
    r = api.post("/api/v1/accounting/payments", {"cash_account": cash_id(api), "direction": "in", "partner_type": "customer", "partner_id": str(w.cust.id), "amount": inv["total"], "method": "cash",
                                                 "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": inv["total"]}]}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def test_a_cancelled_receipt_is_not_listed_on_the_bill(api, w):  # noqa: F811
    _o, inv, _t, _dn = out(api, w, trip=False)
    wrong = _receive(api, w, inv)
    assert api.post(f"/api/v1/accounting/payments/{wrong['id']}/cancel", {"reason": "wrong entry"}, format="json").status_code == 200
    right = _receive(api, w, inv)
    listed = api.get(f"/api/v1/invoices/{inv['id']}/payments").data["payments"]
    assert [p["number"] for p in listed] == [right["number"]]
    bill = api.get(f"/api/v1/invoices/{inv['id']}").data
    assert bill["status"] == "paid" and D(bill["paid_amount"]) == D(inv["total"])
