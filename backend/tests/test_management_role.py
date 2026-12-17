"""
Owner, 13 Dec 2026: "i also need management role where i will select what report and feature upper management should
be able to see. and also in mobile app ... make sure what role and permissions are assign are also working and not able
to see what not assign. same for mobile app as well."

- a role can be limited to reports chosen one by one: the web catalogue, a report run, its files, its schedules, /me,
  and the phone (its list and the company reports) all open exactly those, and nothing else;
- a role that chose nothing works as before (the Reports switches decide);
- the Management template looks at every business page and changes nothing, with no users, roles or settings.
"""
import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db
GIVEN = {"sales_by_rep", "trial_balance"}


def _login(tenant, codes, email, *, full=False):
    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, f"Probe {email}", codes, role_type="internal", full_access=full)
        UserService.create_tenant_user(tenant, email.split("@")[0], email=email, password="Probe-9981-x", roles=[role], warehouses=[])
    User.objects.filter(email=email).update(must_change_password=False)
    c = APIClient()
    r = c.post("/api/v1/auth/login", {"identifier": email, "password": "Probe-9981-x", "client": "app"}, format="json")
    assert r.status_code == 200, r.content
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    return c, role


def _chosen(*keys):
    from apps.accounts.page_permissions import ONLY_CHOSEN_REPORTS, report_codename

    return ["reports.view_report", "reports.export_reports", ONLY_CHOSEN_REPORTS, *[report_codename(k) for k in keys]]


def test_a_role_limited_to_chosen_reports_opens_those_and_nothing_else(tenant):
    c, _ = _login(tenant, _chosen(*GIVEN), "boss@probe.pk")

    assert {r["key"] for r in c.get("/api/v1/reports").data} == GIVEN, "the All reports page lists only these"
    assert set(c.get("/api/v1/me").data["reports"]) == GIVEN, "the web menu and the phone read this"
    assert c.get("/api/v1/reports/sales_by_rep").status_code == 200
    assert c.get("/api/v1/reports/trial_balance").status_code == 200, "chosen: opens without the Financial switch"
    for key in ("daily_sales", "balance_sheet", "stock_ledger", "ar_ageing"):
        assert c.get(f"/api/v1/reports/{key}").status_code == 403, key
        assert c.get(f"/api/v1/reports/{key}", {"format": "csv"}).status_code == 403, f"{key} as a file"
    assert c.get("/api/v1/reports/sales_by_rep", {"format": "csv"}).status_code == 200, "its own reports still download"
    sched = c.post("/api/v1/reports/schedules", {"report_key": "daily_sales", "name": "x", "frequency": "daily", "format": "pdf", "recipients": ["a@b.pk"]}, format="json")
    assert sched.status_code == 403 and "cannot schedule" in str(sched.data), "nor e-mailed to itself"


def test_the_phone_shows_a_management_login_exactly_its_reports(tenant):
    c, _ = _login(tenant, _chosen(*GIVEN), "phone-boss@probe.pk")

    me = c.get("/ext/v1/me").data
    assert set(me["reports"]) == GIVEN and me["office"] is True
    assert me["pages"]["reports"]["view"] and not me["pages"]["users"]["view"] and not me["pages"]["sales_orders"]["view"]
    listed = c.get("/ext/v1/reports").data
    assert {r["key"] for r in listed["company"]} == GIVEN and listed["as"] == ["staff"]
    one = c.get("/ext/v1/company-reports/sales_by_rep")
    assert one.status_code == 200 and one.data["columns"] and "rows" in one.data, one.content
    assert any(f["name"] == "sale_person" for f in [x for x in listed["company"] if x["key"] == "sales_by_rep"][0]["filters"]), "an office login filters by sale person"
    for key in ("daily_sales", "balance_sheet"):
        assert c.get(f"/ext/v1/company-reports/{key}").status_code == 403, key
    assert c.get("/ext/v1/company-reports/no_such_report").status_code == 404
    # the field reports (My Sales …) follow the same choice: sales_by_rep is given, daily_sales is not
    mine = {r["key"] for r in listed["results"]}
    assert "my_sales" in mine and "daily_sales" not in mine


def test_a_role_that_chose_nothing_works_as_before(tenant):
    c, _ = _login(tenant, ["reports.view_report"], "clerk@probe.pk")
    keys = {r["key"] for r in c.get("/api/v1/reports").data}
    assert {"daily_sales", "sales_by_rep", "stock_ledger"} <= keys and "trial_balance" not in keys, "the Financial switch still decides"
    assert c.get("/api/v1/reports/trial_balance").status_code == 403
    assert "trial_balance" not in c.get("/api/v1/me").data["reports"]


def test_no_reports_page_means_no_reports_anywhere(tenant):
    c, _ = _login(tenant, ["sales.view_sales_order"], "nobody@probe.pk")
    assert c.get("/api/v1/me").data["reports"] == []
    assert c.get("/api/v1/reports").status_code == 403
    assert c.get("/ext/v1/reports").data["company"] == []


def test_the_owner_opens_every_report(api, tenant):
    from apps.reports.registry import REPORTS

    reports = set(api.get("/api/v1/me").data["reports"])
    assert {"trial_balance", "daily_sales", "stock_ledger", "sales_by_rep"} <= reports
    assert len(reports) >= len(REPORTS) - 5, "only reports behind a plan feature may be missing"


def test_a_field_rep_gets_no_company_reports(tenant):
    c, _ = _login(tenant, ["external.view_own_orders", "external.view_prices"], "rep@probe.pk")
    me = c.get("/ext/v1/me").data
    assert me["office"] is False and me["reports"] == []
    assert c.get("/ext/v1/reports").data["company"] == []
    assert c.get("/ext/v1/company-reports/sales_by_rep").status_code == 403


def test_the_role_editor_saves_a_report_choice(api, tenant):
    from apps.accounts.page_permissions import ONLY_CHOSEN_REPORTS, report_codename

    listing = api.get("/api/v1/permission-reports").data
    assert listing["only_chosen"] == ONLY_CHOSEN_REPORTS
    tb = [r for a in listing["areas"] for r in a["reports"] if r["key"] == "trial_balance"][0]
    assert tb["financial"] and tb["codename"] == report_codename("trial_balance")
    r = api.post("/api/v1/roles", {"name": "Board", "role_type": "internal", "permissions": _chosen("daily_sales")}, format="json")
    assert r.status_code == 201, r.content
    assert set(api.get(f"/api/v1/roles/{r.data['id']}").data["permissions"]) >= {ONLY_CHOSEN_REPORTS, report_codename("daily_sales")}


def test_the_management_role_looks_at_everything_and_changes_nothing(tenant):
    from apps.accounts.models import GroupProfile, User
    from apps.accounts.services import UserService

    call_command("setup_management_role", tenant.slug, "--commit")
    with tenant_context(tenant, tenant.owner):
        role = GroupProfile.objects.get(tenant=tenant, name="Management")
        assert not role.full_access and not role.is_system
        UserService.create_tenant_user(tenant, "Director", email="director@probe.pk", password="Probe-9981-x", roles=[role], warehouses=[])
    User.objects.filter(email="director@probe.pk").update(must_change_password=False)
    c = APIClient()
    tok = c.post("/api/v1/auth/login", {"identifier": "director@probe.pk", "password": "Probe-9981-x"}, format="json").data["access"]
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}", HTTP_X_TENANT_ID=str(tenant.id))

    pages = c.get("/api/v1/me").data["pages"]
    for key in ("sales_orders", "invoices", "customers", "stock", "purchase_orders", "trips", "payments", "reports"):
        assert pages[key]["view"] and not (pages[key].get("add") or pages[key].get("edit") or pages[key].get("delete")), key
    for key in ("users", "roles", "settings_company", "settings_taxes", "periods", "opening_balances"):
        assert not pages[key]["view"], key
    assert pages["trips"]["extras"]["view_all"] and pages["customers"]["extras"]["ledger"] and pages["tracking"]["extras"]["live"]
    assert not pages["trips"]["extras"]["start"] and not pages["payments"]["extras"]["receive"]
    assert {"orders", "sales", "trips", "inventory", "cash"} <= set(c.get("/api/v1/dashboard").data), "the whole dashboard"
    # the server refuses, not just the menu
    assert c.get("/api/v1/sales-orders").status_code == 200 and c.get("/api/v1/customers").status_code == 200
    assert c.post("/api/v1/sales-orders", {}, format="json").status_code == 403
    assert c.post("/api/v1/customers", {"name": "X"}, format="json").status_code == 403
    assert c.get("/api/v1/users").status_code == 403 and c.get("/api/v1/roles").status_code == 403
    # every report to begin with, the owner unticks what management should not see
    assert "trial_balance" in c.get("/api/v1/me").data["reports"]
    # the phone: looks at orders, shops and stock; takes no order and no money
    for url in ("/ext/v1/orders", "/ext/v1/customers", "/ext/v1/stock"):
        assert c.get(url).status_code == 200, url
    assert c.post("/ext/v1/orders", {}, format="json").status_code == 403
    assert c.post("/ext/v1/collections", {}, format="json").status_code == 403

    # unticking takes it away everywhere
    from apps.accounts.page_permissions import report_codename
    from apps.accounts.services import RoleService

    with tenant_context(tenant, tenant.owner):
        RoleService.update_role(role, permissions=[p for p in role.permission_codenames if p != report_codename("trial_balance")])
    tok = c.post("/api/v1/auth/login", {"identifier": "director@probe.pk", "password": "Probe-9981-x"}, format="json").data["access"]
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}", HTTP_X_TENANT_ID=str(tenant.id))
    assert "trial_balance" not in c.get("/api/v1/me").data["reports"]
    assert c.get("/api/v1/reports/trial_balance").status_code == 403
    assert c.get("/ext/v1/company-reports/trial_balance").status_code == 403
    assert c.get("/ext/v1/company-reports/balance_sheet").status_code == 200


def test_setup_leaves_a_management_role_people_hold_alone(tenant):
    from apps.accounts.models import GroupProfile
    from apps.accounts.services import RoleService, UserService

    with tenant_context(tenant, tenant.owner):
        mine = GroupProfile.objects.filter(tenant=tenant, name="Management").first() or RoleService.create_role(tenant, "Management", [], role_type="internal")
        RoleService.update_role(mine, permissions=["sales.view_sales_order"])
        UserService.create_tenant_user(tenant, "GM", email="gm@probe.pk", password="Probe-9981-x", roles=[mine], warehouses=[])
    call_command("setup_management_role", tenant.slug, "--commit")
    with tenant_context(tenant, tenant.owner):
        assert set(GroupProfile.objects.get(pk=mine.pk).permission_codenames) == {"sales.view_sales_order"}


def test_one_office_users_own_reports_stand_over_the_role(api, tenant):
    """Owner, 17 Dec 2026: "option to set what report to show to what role and user"."""
    from apps.accounts.models import TenantMembership

    c, role = _login(tenant, _chosen("daily_sales", "ar_ageing"), "one@probe.pk")
    m = TenantMembership.objects.get(tenant=tenant, user__email="one@probe.pk")
    own = ["reports.only_chosen_reports", *[f"reports.open_{k}" for k in GIVEN]]
    look = api.post("/api/v1/users/preview-access", {"roles": [str(role.group.profile.id) if hasattr(role, "group") else str(role.id)], "report_choice": own}, format="json").data
    assert set(look["role_reports"]) == {"reports.open_daily_sales", "reports.open_ar_ageing"} and set(own) <= set(look["permissions"])
    assert api.patch(f"/api/v1/users/{m.id}", {"report_choice": own}, format="json").status_code == 200
    r = c.post("/api/v1/auth/login", {"identifier": "one@probe.pk", "password": "Probe-9981-x", "client": "app"}, format="json")
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    assert {x["key"] for x in c.get("/api/v1/reports").data} == GIVEN == set(c.get("/api/v1/me").data["reports"])
    assert c.get("/api/v1/reports/trial_balance").status_code == 200 and c.get("/api/v1/reports/daily_sales").status_code == 403
    assert c.patch(f"/api/v1/users/{m.id}", {"report_choice": None}, format="json").status_code == 403, "nobody widens their own"


def test_who_opens_reports_can_pick_a_warehouse_but_not_change_one(tenant):
    c, _ = _login(tenant, _chosen(*GIVEN), "wh@probe.pk")
    r = c.get("/api/v1/settings/warehouses")
    assert r.status_code == 200, "the Warehouse filter of a report, web and phone"
    assert c.post("/api/v1/settings/warehouses", {"name": "X", "code": "X"}, format="json").status_code == 403
    assert "settings_warehouses" not in c.get("/api/v1/me").data["pages"] or not c.get("/api/v1/me").data["pages"]["settings_warehouses"].get("view")
