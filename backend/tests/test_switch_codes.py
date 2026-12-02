"""
A page switch's code is only that switch (owner, 2 Dec 2026: "in role's permission, also allowed on this page column added
post bills but not working"). Six switches — Post bills, Dispatch & receive transfers, Pay out, Hold / reject orders,
Confirm deliveries, Print barcodes — also served as old whole-page codes, so the role editor and the save took a ticked
"Post bills" without every Bills box for a half-unticked whole-page code and dropped it.
"""
import importlib

import pytest

pytestmark = pytest.mark.django_db


def test_no_switch_code_is_also_a_whole_page_code():
    from apps.accounts.page_permissions import PAGES, _perms_of, implied_by_legacy

    imp = implied_by_legacy()
    clash = [(p["key"], e["key"], c) for p in PAGES for e in p["extras"] for c in _perms_of(e) if c in imp]
    assert clash == [], clash


def test_post_bills_stays_ticked_with_only_view_bills(api, tenant):
    from apps.accounts.services import RoleService

    role = api.post("/api/v1/roles", {"name": "Bills clerk", "role_type": "internal", "permissions": ["purchasing.view_bill"]}, format="json")
    assert role.status_code == 201, role.content
    saved = api.patch(f"/api/v1/roles/{role.data['id']}", {"permissions": ["purchasing.view_bill", "purchasing.add_bill", "purchasing.change_bill", "purchasing.post_purchase_bill"]}, format="json")
    assert saved.status_code == 200, saved.content
    assert "purchasing.post_purchase_bill" in saved.data["permissions"], "Post bills stays after the save"
    from apps.accounts.models import GroupProfile
    from apps.accounts.page_permissions import expand, resolve_pages

    pages = resolve_pages(expand(GroupProfile.objects.get(pk=role.data["id"]).permission_codenames))
    assert pages["bills"]["extras"]["post"] and pages["bills"]["view"] and not pages["bills"]["delete"], "post on, delete still off"
    assert RoleService  # the service is what the API saved through


def test_ticking_one_switch_no_longer_gives_the_whole_page():
    from apps.accounts.page_permissions import expand, resolve_pages

    pages = resolve_pages(expand(["purchasing.post_purchase_bill", "inventory.transfer_stock", "cash.make_payment"]))
    assert pages["bills"]["extras"]["post"] and not pages["bills"]["delete"]
    assert pages["transfers"]["extras"]["dispatch"] and not pages["transfers"]["delete"]
    assert pages["payments"]["extras"]["pay"] and not pages["expenses"]["delete"]


def test_roles_that_leaned_on_the_old_meaning_keep_every_right():
    from django.apps import apps as global_apps
    from django.contrib.auth.models import Group, Permission
    from django.contrib.contenttypes.models import ContentType

    from apps.accounts.models import GroupProfile
    from apps.core.models import Module

    ct = ContentType.objects.get_for_model(Module)
    old = {c: Permission.objects.get_or_create(content_type=ct, codename=c, defaults={"name": c})[0]
           for c in ("purchasing.post_purchase_bill", "inventory.transfer_stock", "delivery.complete_delivery")}
    g = Group.objects.create(name="t:old-manager")
    g.permissions.add(*old.values())
    GroupProfile.objects.create(group=g, tenant=None, name="Old manager")
    importlib.import_module("apps.accounts.migrations.0015_switch_codes_only_switches").spell_out(global_apps, None)
    held = set(g.permissions.values_list("codename", flat=True))
    assert {"purchasing.view_bill", "purchasing.add_bill", "purchasing.change_bill", "purchasing.delete_bill",
            "inventory.view_transfer", "inventory.delete_transfer", "delivery.view_delivery_note"} <= held


def test_the_role_templates_still_open_the_same_pages():
    from apps.accounts.page_permissions import expand, resolve_pages
    from apps.accounts.permissions_catalog import DEFAULT_ROLES

    manager = resolve_pages(expand(DEFAULT_ROLES["Manager"]["perms"]))
    assert all(manager["bills"][a] for a in ("view", "add", "edit", "delete")) and manager["bills"]["extras"]["post"]
    assert all(manager["transfers"][a] for a in ("view", "add", "edit", "delete"))
    keeper = resolve_pages(expand(DEFAULT_ROLES["Warehouse Keeper"]["perms"]))
    assert keeper["labels"]["view"] and keeper["transfers"]["view"]
    assert resolve_pages(expand(DEFAULT_ROLES["Driver"]["perms"]))["delivery_notes"]["view"]
