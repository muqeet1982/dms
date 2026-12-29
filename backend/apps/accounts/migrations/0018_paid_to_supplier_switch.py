"""
Paid To Supplier is a switch of its own (owner, 29 Dec 2026: a customer pays Keune straight for us; "yes" to "anyone who can
receive payments, with its own switch in roles"). Every role that can receive money gets it ticked; the owner can untick it.
"""
from django.db import migrations


def grant(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")
    GroupProfile = apps.get_model("accounts", "GroupProfile")
    ct = ContentType.objects.filter(app_label="core", model="module").first()   # apps.core.models.Module
    if ct is None:
        return
    switch, _ = Permission.objects.get_or_create(content_type=ct, codename="cash.paid_to_supplier", defaults={"name": "Paid to supplier — a customer paid our supplier (Keune) for us"})
    # receiving money: its own switch, or adding any payment (Add covers both directions), or the old whole-page code
    receive = Permission.objects.filter(content_type=ct, codename__in=["cash.receive_payment", "accounting.add_payment", "accounting.manage_payments"])
    for profile in GroupProfile.objects.filter(group__permissions__in=receive).distinct().select_related("group"):
        profile.group.permissions.add(switch)


def ungrant(apps, schema_editor):
    Permission = apps.get_model("auth", "Permission")
    Permission.objects.filter(codename="cash.paid_to_supplier").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0017_user_hidden_columns"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(grant, ungrant)]
