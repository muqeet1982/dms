"""
Give a company the Management role (owner, 13 Dec 2026): every business page to look at and nothing to change, no
users, roles or settings, every report ticked one by one for the owner to untick.

A role already called Management is set up the same way only when nobody holds it (TDN had an unused full-access
one from 30 Oct); one that people hold is left alone, because its rights are the owner's own choice.

Dry run unless --commit.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import GroupProfile
from apps.accounts.services import MANAGEMENT_ABOUT, RoleService, management_role_perms
from apps.core.tenancy import tenant_context
from apps.platform.models import Tenant


class Command(BaseCommand):
    help = "Create (or set up an unused) Management role for a company (dry-run unless --commit)."

    def add_arguments(self, parser):
        parser.add_argument("tenant")
        parser.add_argument("--commit", action="store_true")

    def handle(self, *args, **o):
        tenant = Tenant.objects.filter(slug=o["tenant"]).first()
        if tenant is None:
            raise CommandError(f"No tenant {o['tenant']!r}")
        with tenant_context(tenant, None), transaction.atomic():
            perms = management_role_perms()
            role = GroupProfile.objects.filter(tenant=tenant, name="Management").first()
            if role is None:
                role = RoleService.create_role(tenant, "Management", perms, role_type="internal", description=MANAGEMENT_ABOUT)
                self.stdout.write(f"created Management with {len(perms)} switches")
            elif role.group.memberships.exists():
                self.stdout.write(f"Management is held by {role.group.memberships.count()} user(s): left as it is")
            else:
                RoleService.update_role(role, permissions=perms, description=MANAGEMENT_ABOUT, full_access=False)
                self.stdout.write(f"set up the unused Management role: full access off, {len(perms)} switches")
            if not o["commit"]:
                transaction.set_rollback(True)
                self.stdout.write("DRY RUN — rolled back. Add --commit to keep it.")
