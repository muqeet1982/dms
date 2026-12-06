import pytest
from decimal import Decimal

from apps.core.tenancy import tenant_context


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock():
        from apps.accounts.services import ensure_permission_catalog
        from apps.platform.services import seed_platform_defaults

        ensure_permission_catalog()
        seed_platform_defaults()


@pytest.fixture(autouse=True)
def _reset_throttles():
    """DRF throttle counters live in the (in-memory, see settings_test) cache; the suite logs in far more than 20×/min from one IP."""
    from django.core.cache import cache

    cache.clear()
    yield


@pytest.fixture(autouse=True)
def _no_google_routes(settings):
    """No test may call Google: a trip start or a delivery plans a route, and the server's .env holds real keys."""
    settings.GOOGLE_ROUTES_API_KEY = ""
    settings.GOOGLE_MAPS_API_KEY = ""


@pytest.fixture
def admin_user(db):
    from apps.accounts.models import User

    u = User(username="admin-test", email="admin-test@x.pk", full_name="Admin", user_type="PLATFORM_ADMIN", is_superuser=True)
    u.set_password("pak1stan")
    u.save()
    return u


def make_tenant(slug, admin):
    from apps.platform.services import TenantService

    t = TenantService.create_tenant(legal_name=f"{slug} Ltd", display_name=slug.title(), slug=slug, owner_name=f"{slug} owner", owner_email=f"owner@{slug}.pk", owner_password="owner123", created_by=admin, send_invite=False)
    # the strict order (owner, 11 Nov 2026: no trip before the invoice is posted, no delivery without a trip) is on for
    # every company; the tests written before it deliver straight from the note, so it is off here and its own tests
    # (test_strict_dispatch_order.py) turn it on
    t.settings = {**(t.settings or {}), "trip_needs_posted_invoice": False, "delivery_needs_trip": False, "payment_mode_required": False}
    t.save(update_fields=["settings"])
    return t


@pytest.fixture
def tenant(db, admin_user):
    return make_tenant("alpha", admin_user)


@pytest.fixture
def tenant_b(db, admin_user):
    return make_tenant("beta", admin_user)


@pytest.fixture
def api(tenant):
    """Authenticated API client for the tenant owner."""
    from rest_framework.test import APIClient

    c = APIClient()
    r = c.post("/api/v1/auth/login", {"identifier": f"owner@{tenant.slug}.pk", "password": "owner123"}, format="json")
    assert r.status_code == 200, r.content
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    return c


def deliver_invoice(api, invoice_id):
    """Record an invoice's goods delivered: a return needs them at the customer, not still on the way (30 Oct 2026)."""
    dn = api.get(f"/api/v1/invoices/{invoice_id}").data["delivery_note"]
    r = api.post(f"/api/v1/delivery-notes/{dn}/deliver", {"receiver_name": "Shop"}, format="json")
    assert r.status_code == 200, r.content


def issue_order(api, order_id):
    """The warehouse issues the whole order on its load form: nothing is delivered or dispatched before this (5 Nov 2026)."""
    pl = api.post(f"/api/v1/sales-orders/{order_id}/load-form", {"send": True}, format="json")
    assert pl.status_code == 201, pl.content
    r = api.post(f"/api/v1/pick-lists/{pl.data['id']}/issue", {"issues": [{"line_id": l["id"], "qty_issued": l["qty_to_pick"]} for l in pl.data["lines"]]}, format="json")
    assert r.status_code == 200, r.content
    return pl.data


def issue_order_now(order):
    """The same inside a tenant context, for tests that call the services directly."""
    from apps.delivery.services import PickListService

    form = PickListService.create(warehouse=order.warehouse, orders=[order])
    PickListService.issue(form, issues=[{"line_id": l.id, "qty_issued": l.qty_to_pick} for l in form.lines.all()])
    order.refresh_from_db()
    return form


def seed_basic(tenant):
    """Warehouse, supplier, product with stock, customer — inside tenant context."""
    from apps.catalog.models import Barcode, UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.inventory.models import Warehouse
    from apps.inventory.services import StockService
    from apps.partners.models import Customer, Supplier

    with tenant_context(tenant, tenant.owner):
        wh = Warehouse.objects.create(code="MAIN", name="Main", type="main")
        sup = Supplier.objects.create(code="S-1", name="Maker")
        pc = UnitOfMeasure.objects.get(code="PC")
        p = ProductService.create_product(tenant, {"sku": "P-1", "name": "Colour 7.1", "supplier": sup, "base_uom": pc, "cost_price": Decimal("100"), "sale_price": Decimal("150")})
        v = p.variants.first()
        Barcode.objects.create(variant=v, code="1234567890123", type="EAN13", is_primary=True)
        StockService.move(warehouse=wh, variant=v, qty=Decimal("100"), movement_type="opening", unit_cost=Decimal("100"))
        cust = Customer.objects.create(code="C-1", name="Salon One", credit_limit=Decimal("100000"))
        return wh, sup, v, cust


def cash_id(api):
    """The tenant's Cash in Hand: a receipt always says where its money went — nothing goes there by itself (owner, 6 Dec 2026)."""
    r = api.get("/api/v1/accounting/cash-accounts")
    rows = r.data.get("results", r.data) if isinstance(r.data, dict) else r.data
    return str(rows[0]["id"])
