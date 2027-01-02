from django.http import HttpResponse
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.exceptions import DomainError
from apps.accounts.page_permissions import extra_perm
from apps.core.permissions import IsTenantUser, has_tenant_perm
from apps.core.plan_limits import PlanLimitService, effective_features
from apps.core.viewsets import TenantModelViewSet

from .exporters import plain_figures, to_csv, to_pdf, to_xlsx, without_columns
from .models import ReportSchedule, SavedReportFilter
from .registry import REPORTS, catalog, may_see

DATE_PARAMS = {"date_from", "date_to", "as_of", "date", "compare_from", "compare_to"}


# what a filter holding an id names in the printed heading
_NAMED = {"rep": ("partners", "SupplierRep"), "po": ("purchasing", "PurchaseOrder"), "customer": ("partners", "Customer"), "supplier": ("partners", "Supplier"), "warehouse": ("inventory", "Warehouse"),
          "variant": ("catalog", "ProductVariant"), "category": ("catalog", "Category"), "account": ("accounting", "Account"), "cost_centre": ("accounting", "CostCentre"),
          "stock_count": ("inventory", "StockCount")}


def named_params(spec, params):
    """The filters as the printed heading reads them: a name where the filter holds an id ("Rep: 01a14e44-…", 25 Nov 2026)."""
    from django.apps import apps
    from django.core.exceptions import ValidationError

    out = {k: str(v) for k, v in params.items()}
    for p in spec["params"]:
        if out.get(p["name"]) and p["type"] in _NAMED:
            names = []
            for one in out[p["name"]].split(","):   # several sale persons at once (2 Dec 2026)
                try:
                    row = apps.get_model(*_NAMED[p["type"]]).objects.filter(pk=one.strip()).first()
                except (ValueError, ValidationError):
                    row = None
                names.append((getattr(row, "name", "") or str(row)) if row is not None else one)
            out[p["name"]] = ", ".join(names)
    return out


class ReportCatalogView(APIView):
    permission_classes = [IsTenantUser]
    required_perm = "reports.view_report"  # the Reports page's View switch; each report still has its own

    def get(self, request):
        feats = effective_features(request.tenant)
        return Response([r for r in catalog() if may_see(request, r["permission"], r["key"]) and (not r.get("feature") or feats.get(r["feature"]))])


class ReportRunView(APIView):
    """GET /reports/{key}?params...&format=json|csv|xlsx|pdf"""

    permission_classes = [IsTenantUser]
    required_perm = "reports.view_report"

    def get(self, request, key):
        spec = REPORTS.get(key)
        if spec is None:
            raise DomainError(f"Unknown report {key}", status_code=404)
        if not may_see(request, spec["perm"], key):
            raise DomainError("You cannot view this report.", status_code=403)
        if spec.get("feature"):
            PlanLimitService.require_feature(request.tenant, spec["feature"])   # a plan without it does not run it
        from datetime import date

        params = {}
        for p in spec["params"]:
            v = request.query_params.get(p["name"])
            if v in (None, ""):
                if p.get("default") is not None:
                    # "today" for a date opens on the current day (the Daily sale report, 24 Nov 2026)
                    from django.utils import timezone

                    params[p["name"]] = timezone.localdate() if p["default"] == "today" else p["default"]
                continue
            if p["type"] == "date" or p["name"] in DATE_PARAMS:
                v = date.fromisoformat(v)
            elif p["type"] == "number":
                v = int(v)
            params[p["name"]] = v
        # customer type and sale person, several of each, on every customer / sales report (owner, 2 Dec 2026). A link or a
        # saved filter from before names the sale person `rep`: still honoured where the report had it
        names = {p["name"] for p in spec["params"]}
        if "sale_person" in names and "rep" not in names and not params.get("sale_person") and request.query_params.get("rep"):
            params["sale_person"] = request.query_params["rep"]
        from .scope import scoped

        with scoped(params.get("customer_type"), params.get("sale_person")):
            result = plain_figures(spec["query"](**params))
        fmt = request.query_params.get("format", "json")
        # a report about one thing names it in its heading (the daily sheet of one sale person, owner 8 Nov 2026)
        title = f"{spec['title']}: {result['title_suffix']}" if result.get("title_suffix") else spec["title"]
        if fmt == "json":
            return Response({"key": key, "params": {k: str(v) for k, v in params.items()}, **result, "title": title})
        if not has_tenant_perm(request, "reports.export_reports"):
            raise DomainError("You cannot export reports.", status_code=403)
        if fmt == "xlsx" and not effective_features(request.tenant).get("excel_export"):
            raise DomainError("Excel export is not enabled for your plan.", status_code=403)
        # the columns unticked for this file; the page itself always shows them all
        hide = [c for c in request.query_params.get("hide_columns", "").split(",") if c]
        if hide:
            result = without_columns(result, hide)
        if fmt == "csv":
            data, ct = to_csv(result, title), "text/csv"
        elif fmt == "xlsx":
            data, ct = to_xlsx(result, title), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif fmt == "pdf":
            data, ct = to_pdf(result, title, request.tenant, named_params(spec, params), {p["name"]: p["label"] for p in spec["params"] if p.get("label")}), "application/pdf"
        else:
            raise DomainError("format must be json, csv, xlsx or pdf", status_code=400)
        resp = HttpResponse(data, content_type=ct)
        resp["Content-Disposition"] = f'{"inline" if fmt == "pdf" else "attachment"}; filename="{key}.{fmt}"'
        return resp


class SavedFilterViewSet(TenantModelViewSet):
    pagination_class = None

    def get_serializer_class(self):
        from rest_framework import serializers

        class S(serializers.ModelSerializer):
            class Meta:
                model = SavedReportFilter
                fields = ["id", "report_key", "name", "params"]

        return S

    def get_queryset(self):
        return SavedReportFilter.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class ReportScheduleViewSet(TenantModelViewSet):
    pagination_class = None
    required_perm = extra_perm("reports", "export")

    def get_serializer_class(self):
        from rest_framework import serializers

        class S(serializers.ModelSerializer):
            class Meta:
                model = ReportSchedule
                fields = ["id", "report_key", "name", "params", "frequency", "format", "recipients", "is_active", "last_run_at"]
                read_only_fields = ["id", "last_run_at"]

        return S

    def get_queryset(self):
        return ReportSchedule.objects.all()

    def _may_send(self, serializer):
        # a schedule e-mails the report: only one this login may open itself (13 Dec 2026)
        key = serializer.validated_data.get("report_key", getattr(serializer.instance, "report_key", None))
        spec = REPORTS.get(key)
        if spec is None or not may_see(self.request, spec["perm"], key):
            raise DomainError("You cannot schedule this report.", status_code=403)

    def perform_create(self, serializer):
        from apps.core.plan_limits import PlanLimitService

        self._may_send(serializer)
        PlanLimitService.require_feature(self.request.tenant, "report_scheduling")
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._may_send(serializer)
        super().perform_update(serializer)


class TenantDashboardView(APIView):
    """Owner dashboard KPIs (§4 Dashboard)."""

    permission_classes = [IsTenantUser]

    def get(self, request):
        from decimal import Decimal

        from django.db.models import Count, Q, Sum
        from django.utils import timezone

        from apps.accounting.models import CashAccount, Payment
        from apps.accounting.services import ReportQueries
        from apps.delivery.models import DeliveryTrip
        from apps.inventory.models import InventoryAlert
        from apps.purchasing.models import PurchaseBill
        from apps.sales.models import RepCollection, SalesInvoice, SalesOrder, past_due_q

        today = timezone.localdate()
        month_start = today.replace(day=1)
        last_month_start = (month_start - timezone.timedelta(days=1)).replace(day=1)
        m = request.membership
        can = lambda p: m.is_owner or m.has_perm(p)  # noqa: E731
        data = {"date": today}
        if can("sales.view_sales_order"):
            orders = SalesOrder.objects.all()
            # today's orders, cancelled and refused ones left out, counted as the Sales Performance tile counts them (owner, 29 Dec 2026)
            orders_today = orders.filter(order_date=today).exclude(status__in=["cancelled", "rejected"])
            data["orders"] = {"today": orders_today.count(), "inbox": orders.filter(status__in=["submitted", "under_review", "on_hold", "on_hold_credit", "on_hold_stock"]).count(), "confirmed": orders.filter(status="confirmed").count(), "dispatched": orders.filter(status__in=["dispatched", "partially_delivered"]).count(), "by_status": dict(orders.filter(order_date__gte=month_start).values_list("status").annotate(c=Count("id")).values_list("status", "c"))}
            # the sales reports' Total Sale: posted bills, after discount, with or without the tax as they count it (owner,
            # 24 Dec 2026: "all profit and margin and report sale … should match in all report and also on dashboard")
            from apps.reports.operational import SOLD, invoice_sale

            inv = SalesInvoice.objects.filter(status__in=SOLD)
            sale = Sum(invoice_sale())
            this_m = inv.filter(date__gte=month_start).aggregate(s=sale)["s"] or Decimal("0")
            last_m = inv.filter(date__gte=last_month_start, date__lt=month_start).aggregate(s=sale)["s"] or Decimal("0")
            # which sales: the Total Sale is every bill, the Delivered Sale those whose goods reached the shop, the rest is
            # still Awaiting Delivery (owner, 25 Dec 2026: "make sure to mention ... same for dashboard as well")
            from apps.sales.models import AWAITING_DELIVERY

            waiting = inv.filter(date__gte=month_start, delivery_note__status__in=AWAITING_DELIVERY).aggregate(s=sale)["s"] or Decimal("0")
            # and what reached the shops this month, whatever the bill's date — Sales by Sale Person's Delivered Sales view
            # (owner, 26 Dec 2026: "Dashboard Delivered sale count does not match with sales by sale person delivered"; "do 1")
            from apps.reports.operational import _sale_day_q

            # a bill whose delivery note was cancelled never reached the shop (owner, 2 Jan 2027), as that view reads it
            came = inv.filter(_sale_day_q(month_start, None, prefix="")).exclude(delivery_note__status__in=(*AWAITING_DELIVERY, "cancelled"))
            earlier = came.filter(date__lt=month_start)
            months = {(d.year, d.month) for d in earlier.values_list("date", flat=True)}
            data["sales"] = {"month": str(this_m), "delivered": str(this_m - waiting), "awaiting_delivery": str(waiting), "last_month": str(last_m),
                             "delivered_in_month": str(came.aggregate(s=sale)["s"] or Decimal("0")), "month_name": f"{month_start:%B}",
                             "earlier_bills": earlier.count(), "earlier_month": f"{last_month_start:%B}" if months == {(last_month_start.year, last_month_start.month)} else "",
                             "change_pct": str(((this_m - last_m) / last_m * 100).quantize(Decimal("0.1")) if last_m else Decimal("0")), "today": str(inv.filter(date=today).aggregate(s=sale)["s"] or 0)}
            # the MD's sales performance this month (owner, 29 Dec 2026: "want this info on the dashboard"), every bill of the month
            # as Sales by Sale Person's All Sales view reads it, by quick sums instead of the report's 12 seconds:
            #   Gross Sales − Discounts Allowed (bill discount + settlement discount) − Sales Returns = Net Sales
            #   Cash Sales + Credit Sales = Total Sale, as the report's Cash and Credit columns
            from django.db.models import CharField
            from django.db.models.functions import Cast

            from apps.accounting.models import PaymentAllocation
            from apps.sales.models import CreditNote, CreditNoteLine, payment_mode_q

            month_end = (month_start + timezone.timedelta(days=32)).replace(day=1) - timezone.timedelta(days=1)
            bills = inv.filter(date__gte=month_start)
            got = bills.aggregate(n=Count("id"), s=sale, d=Sum("discount"))
            total, bill_discount, count = got["s"] or Decimal("0"), got["d"] or Decimal("0"), got["n"]
            credit_sale = bills.filter(payment_mode_q("credit")).aggregate(s=sale)["s"] or Decimal("0")
            returns = (CreditNote.objects.filter(status="posted", date__gte=month_start, date__lte=month_end, pk__in=CreditNoteLine.objects.values("credit_note_id"))
                       .aggregate(s=Sum(invoice_sale()))["s"] or Decimal("0"))
            sold_ids = SalesInvoice.objects.filter(status__in=SOLD).annotate(sid=Cast("id", CharField())).values("sid")
            settlement = (PaymentAllocation.objects.filter(settlement__gt=0, document_type="sales_invoice", payment__date__gte=month_start, payment__date__lte=month_end, document_id__in=sold_ids)
                          .exclude(payment__status="cancelled").aggregate(s=Sum("settlement"))["s"] or Decimal("0"))
            gross = total + bill_discount
            pct = lambda part, whole: str((part / whole * 100).quantize(Decimal("0.1")) if whole else Decimal("0"))  # noqa: E731
            data["performance"] = {"month_name": f"{month_start:%B}", "date_from": month_start, "date_to": month_end,
                                   "gross_sales": str(gross), "bill_discount": str(bill_discount), "settlement": str(settlement),
                                   "discounts": str(bill_discount + settlement), "discounts_pct": pct(bill_discount + settlement, gross),
                                   "returns": str(returns), "returns_pct": pct(returns, gross), "net_sales": str(total - returns - settlement),
                                   "total_sale": str(total), "cash_sale": str(total - credit_sale), "credit_sale": str(credit_sale),
                                   "cash_pct": pct(total - credit_sale, total), "credit_pct": pct(credit_sale, total),
                                   "invoices": count, "average": str((total / count).quantize(Decimal("0.01")) if count else Decimal("0")),
                                   "orders_today": data["orders"]["today"], "orders_today_value": str(orders_today.aggregate(s=Sum(invoice_sale()))["s"] or Decimal("0"))}
            data["sales_trend"] = [{"date": r["date"].isoformat(), "total": str(r["s"] or 0)} for r in inv.filter(date__gte=today - timezone.timedelta(days=29)).values("date").annotate(s=sale).order_by("date")]
        if can("delivery.view_all_trips"):
            data["trips"] = {"out": DeliveryTrip.objects.filter(status="out_for_delivery").count(), "planned": DeliveryTrip.objects.filter(status__in=["planned", "loading"], date__gte=today).count(), "to_close": DeliveryTrip.objects.filter(status="completed").count()}
        if can("inventory.view_stock"):
            alerts = InventoryAlert.objects.filter(resolved_at__isnull=True)
            data["inventory"] = {"low_stock": alerts.filter(type="low_stock").count(), "expiring": alerts.filter(type="expiring").count(), "expired": alerts.filter(type="expired").count(), "negative": alerts.filter(type="negative").count()}
            from apps.reports.operational import stock_position

            data["stock"] = stock_position(today)
        if can("cash.view_cash"):
            cash = sum((ReportQueries.account_balance(c.account) for c in CashAccount.objects.select_related("account")), Decimal("0"))
            from apps.accounting.models import BankAccount

            bank = sum((ReportQueries.account_balance(b.account) for b in BankAccount.objects.select_related("account")), Decimal("0"))
            month_in = Payment.objects.filter(direction="in", partner_type="customer", status="posted", date__gte=month_start, date__lte=today).aggregate(
                s=Sum("amount"), n=Count("id"), to_supplier=Sum("amount", filter=Q(method="to_supplier")))   # paid to Keune for us, shown under it (29 Dec 2026)
            # receivable = delivered bills only; bills whose goods are still on the way are Awaiting Delivery (owner, 30 Dec 2026)
            from apps.sales.models import awaiting_q

            open_bills = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"])
            rec = open_bills.exclude(awaiting_q()).aggregate(t=Sum("total"), p=Sum("paid_amount"), n=Count("id"))
            rec_wait = open_bills.filter(awaiting_q()).aggregate(t=Sum("total"), p=Sum("paid_amount"), n=Count("id"))
            pay = PurchaseBill.objects.filter(status__in=["posted", "partially_paid"]).aggregate(t=Sum("total"), p=Sum("paid_amount"))
            data["cash"] = {"in_hand": str(cash), "with_reps": str(RepCollection.objects.filter(status="held_by_rep").aggregate(s=Sum("amount"))["s"] or 0), "receivables": str((rec["t"] or 0) - (rec["p"] or 0)), "receivables_count": rec["n"], "receivables_awaiting": str((rec_wait["t"] or 0) - (rec_wait["p"] or 0)), "receivables_awaiting_count": rec_wait["n"], "receivables_overdue": str(sum((i.total - i.paid_amount for i in SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"]).filter(past_due_q(today))), Decimal("0"))), "payables": str((pay["t"] or 0) - (pay["p"] or 0)), "collected_today": str(Payment.objects.filter(direction="in", date=today, status="posted").exclude(method="to_supplier").aggregate(s=Sum("amount"))["s"] or 0),
                            # Sales Performance (owner, 29 Dec 2026): the month's customer receipts, and cash and bank together
                            "bank": str(bank), "cash_and_bank": str(cash + bank), "collected_month": str(month_in["s"] or 0), "receipts_month": month_in["n"], "paid_to_supplier_month": str(month_in["to_supplier"] or 0)}
        if can("sales.view_sales_order"):
            from apps.reports.operational import SOLD, invoice_sale

            top = SalesInvoice.objects.filter(date__gte=month_start, status__in=SOLD).values("customer__name").annotate(s=Sum(invoice_sale())).order_by("-s")[:5]
            data["top_customers"] = [{"name": r["customer__name"], "total": str(r["s"])} for r in top]
        if m.supplier_rep_id:
            rep = m.supplier_rep
            my_orders = SalesOrder.objects.filter(rep=rep)
            # `pending` is every OPEN status — anything not yet invoiced/delivered/cancelled, confirmed included.
            # `awaiting_office` is the narrower "stuck on someone else" number a rep can actually act on, and
            # the trip pair counts the rep's orders by where the goods are (same rule as delivery_state).
            undelivered = my_orders.exclude(status__in=["delivered", "invoiced", "returned", "cancelled", "rejected"])
            data["rep"] = {"orders_month": my_orders.filter(order_date__gte=month_start).count(), "order_value_month": str(my_orders.filter(order_date__gte=month_start).exclude(status__in=["cancelled", "rejected"]).aggregate(s=Sum("total"))["s"] or 0), "target": str(rep.monthly_target), "cash_held": str(RepCollection.objects.filter(rep=rep, status="held_by_rep").aggregate(s=Sum("amount"))["s"] or 0), "customers": rep.customers.count(), "pending": my_orders.filter(status__in=SalesOrder.OPEN_STATUSES).count(), "awaiting_office": my_orders.filter(status__in=["submitted", "under_review", "on_hold_credit", "on_hold_stock"]).count(), "on_trip": undelivered.filter(trip__status__in=["planned", "loading"]).count(), "out_for_delivery": undelivered.filter(trip__status="out_for_delivery").count()}
        return Response(data)
