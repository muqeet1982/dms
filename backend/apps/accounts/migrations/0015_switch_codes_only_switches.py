"""
Six page switches shared their code with an old whole-page code (2 Dec 2026: the owner ticked "Post bills" on TDN's
Accountant and it would not stay — the role editor and narrow() both took it for a half-unticked whole-page code and
dropped it). Each code is now only its switch. Every role that held one keeps exactly what it could do: the page
switches the old meaning brought are given outright here.
"""
from django.db import migrations

WAS_COARSE = {
    "purchasing.post_purchase_bill": ["purchasing.view_bill", "purchasing.add_bill", "purchasing.change_bill", "purchasing.delete_bill"],
    "inventory.transfer_stock": ["inventory.view_transfer", "inventory.add_transfer", "inventory.change_transfer", "inventory.delete_transfer"],
    "cash.make_payment": ["accounting.view_expense", "accounting.add_expense", "accounting.change_expense", "accounting.delete_expense"],
    "sales.cancel_sales_order": ["sales.delete_sales_order"],
    "delivery.complete_delivery": ["delivery.view_delivery_note"],
    "catalog.print_barcode": ["catalog.view_label"],
}


def spell_out(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")
    GroupProfile = apps.get_model("accounts", "GroupProfile")
    ct = ContentType.objects.filter(app_label="core", model="module").first()   # apps.core.models.Module
    if ct is None:
        return
    for old, grants in WAS_COARSE.items():
        source = Permission.objects.filter(content_type=ct, codename=old).first()
        if source is None:
            continue
        perms = [Permission.objects.get_or_create(content_type=ct, codename=g, defaults={"name": g})[0] for g in grants]
        for profile in GroupProfile.objects.filter(group__permissions=source).select_related("group"):
            profile.group.permissions.add(*perms)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0014_report_arrival_switch"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(spell_out, migrations.RunPython.noop)]
