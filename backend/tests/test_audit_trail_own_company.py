"""The Audit trail of journals shows this company's journals only: the audit log is not a tenant table (7 Dec 2026)."""
import pytest

from apps.core.models import AuditLog

pytestmark = pytest.mark.django_db


def test_another_companys_journal_history_stays_out(api, tenant, tenant_b):
    AuditLog.objects.create(tenant=tenant_b, action="journal.posted", model="JournalEntry", object_repr="OTHER-JV-1")
    AuditLog.objects.create(tenant=tenant, action="journal.posted", model="JournalEntry", object_repr="MINE-JV-1")
    rows = api.get("/api/v1/reports/audit_trail").data["rows"]
    seen = [r["object"] for r in rows]
    assert "MINE-JV-1" in seen and "OTHER-JV-1" not in seen
