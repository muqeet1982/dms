"""
Owner, 16 Dec 2026, Cream Bleach 50 G in October: the Stock ledger's Out said 776 and Sales by product 633 — "why. find
issue and fix it". Both were right: the ledger counts every piece that left, cancelled and returned orders too, on the day it
left; Sales by product counts what was billed, on the bill's date, less returns. With one product picked the ledger now says
both and opens every order behind the difference. The ledger also stopped at 5,000 movements, and its totals with it.
"""
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .conftest import deliver_invoice, issue_order, seed_basic

pytestmark = pytest.mark.django_db

OCT, NOV = date(2026, 10, 14), date(2026, 11, 2)
IN_OCT = {"date_from": "2026-10-01", "date_to": "2026-10-31"}


@pytest.fixture
def shop(api, tenant):
    from apps.inventory.models import StockMovement
    from apps.sales.models import CreditNote, SalesInvoice

    wh, _s, v, cust = seed_basic(tenant)
    at = lambda d: timezone.make_aware(timezone.datetime(d.year, d.month, d.day, 12))

    class Shop:
        variant, warehouse = v, wh

        def order(self, qty, left=OCT, billed=None, delivered=False):
            o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": "cash",
                                                  "lines": [{"variant": str(v.id), "qty": str(qty)}]}, format="json").data
            issue_order(api, o["id"])
            self.moved(o, "sale_dispatch", left)
            if billed:
                r = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json")
                assert r.status_code in (200, 201), r.content
                o["invoice"] = r.data[0]
                if delivered:
                    deliver_invoice(api, o["invoice"]["id"])
                with tenant_context(tenant, None):
                    SalesInvoice.objects.filter(pk=o["invoice"]["id"]).update(date=billed)
            return o

        def moved(self, o, kind, day):
            with tenant_context(tenant, None):
                got = StockMovement.all_objects.filter(tenant_id=tenant.pk, movement_type=kind, reference_id__in=[str(x) for x in self.ids(o)])
                assert got.update(occurred_at=at(day)), kind

        def ids(self, o):
            from apps.delivery.models import DeliveryNote

            return [*DeliveryNote.objects.filter(order_id=o["id"]).values_list("pk", flat=True), *CreditNote.objects.filter(invoice__order_id=o["id"]).values_list("pk", flat=True)]

        def cancel(self, o, day):
            r = api.post(f"/api/v1/sales-orders/{o['id']}/cancel", {"reason": "customer asked"}, format="json")
            assert r.status_code == 200, r.content
            self.moved(o, "issue_cancelled", day)

        def give_back(self, o, qty, day, condition="good"):
            r = api.post("/api/v1/credit-notes", {"customer": str(cust.id), "invoice": o["invoice"]["id"], "warehouse": str(wh.id), "reason": "returned", "post": True,
                                                  "lines": [{"variant": str(v.id), "qty": str(qty), "restock": condition == "good", "condition": condition}]}, format="json")
            assert r.status_code == 201, r.content
            with tenant_context(tenant, None):
                CreditNote.objects.filter(pk=r.data["id"]).update(date=day)
            if condition == "good":
                self.moved(o, "sales_return", day)

    return Shop()


def _ledger(api, shop, **params):
    return api.get("/api/v1/reports/stock_ledger", {"variant": str(shop.variant.id), **params}).data


def _sold(api, shop, **params):
    return sum((D(r["qty"]) for r in api.get("/api/v1/reports/sales_by_product", {"product": str(shop.variant.id), **params}).data["rows"]), D(0))


def test_out_ties_to_sold_order_by_order(api, shop):
    shop.order(10, billed=OCT)                                                   # sold: nothing to explain
    gone = shop.order(8)
    shop.cancel(gone, date(2026, 10, 20))                                        # out and back in October
    late = shop.order(6)
    shop.cancel(late, date(2026, 11, 14))                                        # put back in November
    next_month = shop.order(3, billed=NOV)                                       # left in October, billed in November
    broken = shop.order(5, billed=OCT, delivered=True)
    shop.give_back(broken, 1, OCT, condition="damaged")                          # off the sale, never back on the shelf
    waiting = shop.order(2)                                                      # issued, no invoice yet

    data = _ledger(api, shop, **IN_OCT)
    t, tie = data["totals"], data["out_vs_sold"]
    assert (D(t["qty_out"]), D(t["qty_sold"]), D(t["out_not_sold"])) == (34, 14, 20)
    assert D(tie["qty_out"]) == D(t["qty_out"]) and D(t["qty_sold"]) == _sold(api, shop, **IN_OCT), "Sold is Sales by product's own figure"
    assert {r["reason"]: D(r["qty"]) for r in tie["reasons"]} == {"Back In Stock": 8, "Back In Stock On Another Date": 6, "Billed On Another Date": 3,
                                                                    "Returned Damaged, Not Put Back": 1, "Not Billed Yet": 2}
    rows = {r["order"]: r for r in tie["rows"]}
    assert set(rows) == {o["number"] for o in (gone, late, next_month, broken, waiting)}, "an order sold as it left is not listed"
    assert rows[gone["number"]]["why"] == ["8 cancelled, back in stock on 20 Oct"]
    assert rows[late["number"]]["why"] == ["6 cancelled, back in stock on 14 Nov"]
    assert rows[next_month["number"]]["why"] == [f"3 billed on 2 Nov ({next_month['invoice']['number']})"]
    assert rows[broken["number"]]["why"] == ["1 returned damaged or expired, not put back in stock"]
    assert rows[waiting["number"]]["why"] == ["2 not billed yet"]
    assert not any(r["check"] for r in tie["rows"]) and rows[gone["number"]]["customer"]


def test_november_takes_the_pieces_that_left_in_october_off_again(api, shop):
    o = shop.order(3, billed=NOV)
    back = shop.order(6, billed=OCT, delivered=True)
    shop.give_back(back, 2, NOV)                                                 # credit note and goods both in November
    nov = _ledger(api, shop, date_from="2026-11-01", date_to="2026-11-30")
    assert (D(nov["totals"]["qty_out"]), D(nov["totals"]["qty_sold"]), D(nov["totals"]["out_not_sold"])) == (0, 1, -1)
    why = {r["order"]: r["why"] for r in nov["out_vs_sold"]["rows"]}
    assert why[o["number"]] == ["3 left the warehouse on 14 Oct"]
    october = _ledger(api, shop, **IN_OCT)["out_vs_sold"]
    assert [r["order"] for r in october["rows"]] == [o["number"]], "a return of November is not October's difference"
    every = _ledger(api, shop)
    assert D(every["totals"]["out_not_sold"]) == 2 and every["out_vs_sold"]["rows"][0]["why"] == ["2 returned, back in stock on 2 Nov"]


def test_pieces_out_for_another_reason_and_pieces_nothing_explains(api, shop, tenant):
    from apps.inventory.models import StockMovement
    from apps.inventory.services import StockService
    from apps.sales.models import SalesInvoiceLine

    o = shop.order(4, billed=OCT)
    with tenant_context(tenant, None):
        StockService.move(warehouse=shop.warehouse, variant=shop.variant, qty=D("-3"), movement_type="wastage")
        SalesInvoiceLine.objects.filter(invoice_id=o["invoice"]["id"]).update(qty=D("3"))
        assert StockMovement.objects.filter(movement_type="wastage").count() == 1
    tie = _ledger(api, shop)["out_vs_sold"]
    assert {r["reason"]: D(r["qty"]) for r in tie["reasons"]} == {"Wastage, Not A Sale": 3, "Please Check": 1}
    assert [r["order"] for r in tie["rows"] if r["check"]] == [o["number"]]


def test_only_for_one_product_in_every_warehouse_and_type(api, shop):
    shop.order(4, billed=OCT)
    assert "out_vs_sold" in _ledger(api, shop)
    for params in ({"warehouse": str(shop.warehouse.id)}, {"type": "Sale dispatch"}):
        data = _ledger(api, shop, **params)
        assert "out_vs_sold" not in data and "qty_sold" not in data["totals"]
    assert "out_vs_sold" not in api.get("/api/v1/reports/stock_ledger").data
    csv = api.get("/api/v1/reports/stock_ledger", {"variant": str(shop.variant.id), "format": "csv"}).content.decode("utf-8-sig")
    assert "Sold (Sales By Product),4" in csv and '"Out, Not Sold",0' in csv and "Qty Out,4" in csv


def test_the_ledger_lists_and_totals_every_movement(api, shop, tenant):
    from apps.inventory.models import StockMovement

    with tenant_context(tenant, None):
        start = StockMovement.objects.count()
        now = timezone.now()
        StockMovement.objects.bulk_create([StockMovement(tenant=tenant, warehouse=shop.warehouse, variant=shop.variant, qty=D("1"), movement_type="adjustment",
                                                         unit_cost=D("1"), occurred_at=now + timedelta(seconds=i)) for i in range(5005)])
    data = api.get("/api/v1/reports/stock_ledger").data
    t = {k: D(v) for k, v in data["totals"].items()}
    assert len(data["rows"]) == start + 5005 and t["opening"] + t["qty_in"] - t["qty_out"] == t["closing"]
