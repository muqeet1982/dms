"""
Report Reached becomes its own switch (owner, 29 Nov 2026: the delivery person "will only report that reached. he will not
do delivery ... he will inform over the phone to backend user and backend user will update"). Every role that could
confirm deliveries — and so press Arrived — keeps it, so nobody loses anything.
"""
from django.db import migrations


def split(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")
    GroupProfile = apps.get_model("accounts", "GroupProfile")
    ct = ContentType.objects.filter(app_label="core", model="module").first()   # apps.core.models.Module
    if ct is None:
        return
    arrive, _ = Permission.objects.get_or_create(content_type=ct, codename="delivery.report_arrival", defaults={"name": "Report Reached at a shop"})
    complete = Permission.objects.filter(content_type=ct, codename="delivery.complete_delivery").first()
    if complete is None:
        return
    for profile in GroupProfile.objects.filter(group__permissions=complete).select_related("group"):
        profile.group.permissions.add(arrive)


def unsplit(apps, schema_editor):
    Permission = apps.get_model("auth", "Permission")
    Permission.objects.filter(codename="delivery.report_arrival").delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0013_close_trip_switch"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(split, unsplit)]
