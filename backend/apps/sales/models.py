from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import MONEY, QTY, DocumentModel, TenantModel
from apps.purchasing.models import TaxLineMixin


class OtherTaxLineMixin(models.Model):
    """The guide's four per-line taxes beside GST (INVOICE_TAX_FLOW_GUIDE §4), each a % of the line's taxable
    value, from the product's FBR card. FED, Extra and Further are inside line_total; WHT is not — the buyer
    withholds it, so it comes off the document's total instead (and is filed as salesTaxWithheldAtSource)."""
    fed_amount = models.DecimalField(**MONEY)
    extra_tax_amount = models.DecimalField(**MONEY)
    further_tax_amount = models.DecimalField(**MONEY)
    wht_amount = models.DecimalField(**MONEY)

    class Meta:
        abstract = True


class OtherTaxTotalsMixin(models.Model):
    """Header sums of OtherTaxLineMixin, and the advance income tax on top: Grand Total = net + GST + FED + Extra +
    Further; total = Grand Total + advance income tax − WHT, what the buyer pays."""
    fed_total = models.DecimalField(**MONEY)
    extra_tax_total = models.DecimalField(**MONEY)
    further_tax_total = models.DecimalField(**MONEY)
    wht_total = models.DecimalField(**MONEY)
    # Advance income tax, section 236G/236H (owner, 31 Oct 2026: "advance income tax on grand total"): the customer's
    # own rate on the Grand Total, added after it. Income tax the seller collects and deposits — never in the FBR
    # sales-tax filing, which carries only the line figures. The rate is the one the document was charged at.
    advance_tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    advance_tax_total = models.DecimalField(**MONEY)

    class Meta:
        abstract = True


class SalesOrder(OtherTaxTotalsMixin, DocumentModel):
    SOURCES = [("rep_app", "Rep app"), ("api", "API"), ("staff", "Staff"), ("portal", "Portal")]
    STATUS = [
        ("draft", "Draft"), ("submitted", "Submitted"), ("under_review", "Under review"), ("on_hold", "On hold"), ("confirmed", "Confirmed"), ("on_hold_credit", "On hold (credit)"), ("on_hold_stock", "On hold (stock)"),
        ("issued", "Issued from warehouse"), ("dispatched", "Dispatched"), ("partially_delivered", "Partially delivered"), ("delivered", "Delivered"), ("invoiced", "Invoiced"), ("returned", "Returned"), ("cancelled", "Cancelled"), ("rejected", "Rejected"),
    ]
    OPEN_STATUSES = ["submitted", "under_review", "on_hold", "confirmed", "on_hold_credit", "on_hold_stock", "issued", "dispatched", "partially_delivered"]
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="orders")
    # which of the customer's shops this order was taken at (multi-shop accounts); null = the customer's own pin
    location = models.ForeignKey("partners.CustomerLocation", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    supplier = models.ForeignKey("partners.Supplier", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders", help_text="Manufacturer whose rep raised the order")
    rep = models.ForeignKey("partners.SupplierRep", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    source = models.CharField(max_length=10, choices=SOURCES, default="staff")
    warehouse = models.ForeignKey("inventory.Warehouse", null=True, blank=True, on_delete=models.PROTECT, related_name="orders")
    order_date = models.DateField(default=timezone.localdate, db_index=True)
    requested_delivery_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default="submitted", db_index=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    trip = models.ForeignKey("delivery.DeliveryTrip", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    price_list = models.ForeignKey("catalog.PriceList", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    currency = models.CharField(max_length=3, default="PKR")
    PAYMENT_MODES = [("cash", "Cash"), ("credit", "Credit")]
    # cash or credit sale — chosen when the order is taken, defaulted from the customer's terms (credit_days 0 = cash)
    payment_mode = models.CharField(max_length=6, choices=PAYMENT_MODES, blank=True, default="")
    apply_customer_discount = models.BooleanField(default=True, help_text="Apply the customer's standing discount to lines that have none; switch off for a one-off order")
    # a tax invoice asked for up front (owner, 26 Oct 2026): when this order is billed — by a person or
    # automatically at delivery confirmation — the invoice charges FBR sales tax per product
    charge_tax = models.BooleanField(default=False)
    # the order's own discount %: seeded from the customer, changeable per order; null = legacy order (customer rule)
    discount_pct = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    subtotal = models.DecimalField(**MONEY)
    discount = models.DecimalField(**MONEY)
    scheme_discount = models.DecimalField(**MONEY)
    tax1_total = models.DecimalField(**MONEY)
    tax2_total = models.DecimalField(**MONEY)
    total = models.DecimalField(**MONEY)
    external_ref = models.CharField(max_length=80, blank=True, db_index=True)
    # where the rep was standing when the order was taken — the audit trail behind "I was at the shop"
    gps_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_accuracy_m = models.FloatField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=300, blank=True)
    refused_at = models.DateTimeField(null=True, blank=True)   # when the customer refused it (apps/sales/refusals.py)
    hold_reason = models.CharField(max_length=300, blank=True)
    # where a manual Hold took the order from, so Resume puts it back (owner, 12 Nov 2026)
    held_from = models.CharField(max_length=20, blank=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    confirmed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    price_flags = models.JSONField(default=list, blank=True)  # differences between caller prices and price list
    cost_centre = models.ForeignKey("accounting.CostCentre", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-order_date", "-created_at"]
        unique_together = [("tenant", "number")]
        indexes = [models.Index(fields=["tenant", "status"]), models.Index(fields=["tenant", "supplier", "external_ref"])]

    def __str__(self):
        return self.number

    @property
    def is_editable(self):
        # anything before delivery is editable (owner's rule: mistakes get fixed, not cancelled). Past
        # confirmation it is the owner's call, and editing issued/dispatched work pulls the goods back first
        # so every downstream document is reborn from the edited lines.
        return self.status in ("draft", "submitted", "under_review", "on_hold", "on_hold_credit", "on_hold_stock", "confirmed", "issued", "dispatched")


class SalesOrderLine(OtherTaxLineMixin, TaxLineMixin, TenantModel):
    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="lines")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="order_lines")
    packaging = models.ForeignKey("catalog.Packaging", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    qty_ordered = models.DecimalField(**QTY)  # base units
    qty_allocated = models.DecimalField(**QTY)
    qty_dispatched = models.DecimalField(**QTY)
    qty_delivered = models.DecimalField(**QTY)
    qty_returned = models.DecimalField(**QTY)
    free_qty = models.DecimalField(**QTY)
    # a partly delivered order's balance the office closed: never sent, and nothing left to send (owner, 12 Nov 2026)
    qty_closed = models.DecimalField(**QTY)
    unit_price = models.DecimalField(**MONEY)  # per base unit
    requested_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    discount_pct = models.DecimalField(max_digits=7, decimal_places=3, default=Decimal("0"))
    product_discount_pct = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))
    discount_amount = models.DecimalField(**MONEY)
    scheme_discount = models.DecimalField(**MONEY)
    line_total = models.DecimalField(**MONEY)
    scheme_names = models.JSONField(default=list, blank=True)
    sequence = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sequence", "id"]

    @property
    def qty_pending(self):
        return max(self.qty_ordered - self.qty_delivered - self.qty_closed, Decimal("0"))


class StockReservation(TenantModel):
    order_line = models.ForeignKey(SalesOrderLine, on_delete=models.CASCADE, related_name="reservations")
    warehouse = models.ForeignKey("inventory.Warehouse", on_delete=models.CASCADE, related_name="+")
    batch = models.ForeignKey("inventory.Batch", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    qty = models.DecimalField(**QTY)
    expires_at = models.DateTimeField(null=True, blank=True)
    released = models.BooleanField(default=False)


# a delivery note in one of these has not reached the customer: its invoice's due date has not started to run
AWAITING_DELIVERY = ("pending", "loaded", "dispatched", "failed")


def past_due_q(today, prefix=""):
    """Invoices past their due date whose goods were delivered — overdue (owner, 6 Dec 2026). `prefix` reaches the
    invoice from another model, e.g. "invoice__"."""
    return models.Q(**{f"{prefix}due_date__lt": today}) & ~models.Q(**{f"{prefix}delivery_note__status__in": AWAITING_DELIVERY})


def awaiting_q(prefix=""):
    """
    Invoices whose goods are not with the customer yet (AWAITING_DELIVERY). What they owe is not a receivable yet: the
    receivables, Pending payments and every "pending" count delivered bills only and show these as Awaiting Delivery
    (owner, 30 Dec 2026: "receivable ... should be showing receivable of those order which are delivered"). An invoice
    with no delivery note counts as delivered.
    """
    return models.Q(**{f"{prefix}delivery_note__status__in": AWAITING_DELIVERY})


def payment_mode_q(mode, prefix=""):
    """Invoices that read `mode` ("cash" or "credit"), the rule of SalesInvoice.payment_mode as a database filter: the owner's
    choice on the invoice, else its order's, else the shop's credit days."""
    from django.db.models import Q

    unsaid = Q(**{f"{prefix}payment_mode_set": ""}) & (Q(**{f"{prefix}order__isnull": True}) | Q(**{f"{prefix}order__payment_mode": ""}))
    shop = Q(**{f"{prefix}customer__credit_days__gt": 0})
    said = Q(**{f"{prefix}payment_mode_set": mode}) | (Q(**{f"{prefix}payment_mode_set": ""}) & Q(**{f"{prefix}order__payment_mode": mode}))
    return said | (unsaid & (shop if mode == "credit" else ~shop))


class SalesInvoice(OtherTaxTotalsMixin, DocumentModel):
    # "returned": settled by returns (credit notes) alone, no money received — never "paid" (owner, 30 Oct 2026)
    STATUS = [("draft", "Draft"), ("posted", "Posted"), ("partially_paid", "Partially paid"), ("paid", "Paid"), ("overdue", "Overdue"), ("returned", "Returned"), ("cancelled", "Cancelled")]
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="invoices")
    order = models.ForeignKey(SalesOrder, null=True, blank=True, on_delete=models.SET_NULL, related_name="invoices")
    delivery_note = models.OneToOneField("delivery.DeliveryNote", null=True, blank=True, on_delete=models.SET_NULL, related_name="invoice")
    # Cash or Credit as the owner set it on the invoice itself, beating its order's (owner, 29 Dec 2026: "owner can edit the
    # invoice's payment methord as well"); blank = as its order was taken
    payment_mode_set = models.CharField(max_length=6, choices=SalesOrder.PAYMENT_MODES, blank=True, default="")
    rep = models.ForeignKey("partners.SupplierRep", null=True, blank=True, on_delete=models.SET_NULL, related_name="invoices")
    date = models.DateField(default=timezone.localdate, db_index=True)
    due_date = models.DateField(null=True, blank=True)
    subtotal = models.DecimalField(**MONEY)
    discount = models.DecimalField(**MONEY)
    # The co-funded total discount percent chosen for this invoice (defaults from the customer). When it matches
    # a DiscountContribution row, the manufacturer's share is recovered as a CompanyClaim (see sales.services).
    discount_pct = models.DecimalField(max_digits=7, decimal_places=3, default=Decimal("0"))
    tax1_type = models.ForeignKey("catalog.TaxType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    tax1_total = models.DecimalField(**MONEY)
    tax2_type = models.ForeignKey("catalog.TaxType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    tax2_total = models.DecimalField(**MONEY)
    # the invoice's tax switch (owner, 24 Oct 2026): set = charge THIS tax on every line regardless of the
    # products' tax classes; null = follow the classes as always. Only a draft can flip it. The rate is the
    # type's dated rate unless the owner typed their own on this invoice.
    force_tax_type = models.ForeignKey("catalog.TaxType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    force_tax_rate = models.DecimalField(max_digits=7, decimal_places=3, null=True, blank=True)
    total = models.DecimalField(**MONEY)
    paid_amount = models.DecimalField(**MONEY)
    # the part of paid_amount that came from returns (credit notes), not money: paid_amount stays the settled
    # total so every balance (total - paid) keeps working; cash_paid = paid_amount - credited_amount
    credited_amount = models.DecimalField(**MONEY)
    # let go by a receipt that closed it a few rupees short: Settlement Discount, not money (owner, 27 Nov 2026)
    settled_amount = models.DecimalField(**MONEY)
    # the advance income tax the customer pays to FBR himself, so not to us (owner, 26 Dec 2026: "some time customer pay
    # advance income tax and some time it does not and hold and pay by himself"): part of paid_amount, not money, and off
    # what we owe FBR. Its proof is the customer's CPR number (section 161(1B) spares the collector a tax the buyer paid).
    advance_tax_by_customer = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"), db_default=Decimal("0"))
    advance_tax_by_customer_ref = models.CharField(max_length=100, blank=True, default="", db_default="")
    advance_tax_by_customer_journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=20, choices=STATUS, default="draft", db_index=True)
    journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cost_centre = models.ForeignKey("accounting.CostCentre", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    from_transit = models.BooleanField(default=False)

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number

    @property
    def balance(self):
        return self.total - self.paid_amount

    @property
    def awaiting_delivery(self):
        """Its goods are not with the customer yet — issued, on a trip, or a stop put off (owner, 6 Dec 2026: "over due
        will be start after item are delivered"). Such an invoice is never overdue; no delivery note counts as delivered."""
        dn = self.delivery_note if self.delivery_note_id else None
        return dn is not None and dn.status in AWAITING_DELIVERY

    @property
    def cash_paid(self):
        """Money actually received — the settled amount less what returns, a settlement discount and the advance income
        tax the customer pays FBR himself settled."""
        return self.paid_amount - self.credited_amount - (self.settled_amount or 0) - (self.advance_tax_by_customer or 0)

    @property
    def payment_mode(self):
        """
        "cash" or "credit", as its order was taken (owner, 3 Dec 2026: "same like sale order"); no order, or an older order
        that never said, goes by the shop's credit days — the rule a new order defaults to and the sales reports use.
        """
        mode = self.payment_mode_set or (self.order.payment_mode if self.order_id else "")
        return mode or ("credit" if (self.customer.credit_days or 0) else "cash")


class SalesInvoiceLine(OtherTaxLineMixin, TaxLineMixin, TenantModel):
    # a typed per-line tax % (owner, 24 Oct 2026): beats the product's GST Rate and the invoice's rate while
    # the invoice's tax switch is on; null = inherit. Survives recompute, unlike tax1_rate which it feeds.
    tax_pct_override = models.DecimalField(max_digits=7, decimal_places=3, null=True, blank=True)
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="lines")
    order_line = models.ForeignKey(SalesOrderLine, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey("inventory.Batch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    description = models.CharField(max_length=200, blank=True)
    qty = models.DecimalField(**QTY)
    free_qty = models.DecimalField(**QTY)
    unit_price = models.DecimalField(**MONEY)
    unit_cost = models.DecimalField(**MONEY)
    discount_amount = models.DecimalField(**MONEY)
    # the trade price as sold, tax INCLUDED on a tax invoice (owner, 1 Nov 2026: "tax is included in TP … TP divided
    # by 125 multiplied by 100 is TP without tax" — at each item's own rate), and the discount on it. unit_price and
    # discount_amount are then what is charged before tax, worked back from these. Empty on lines raised before:
    # those add the tax on top, as they were posted.
    tp = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    tp_discount = models.DecimalField(**MONEY)
    # the product's own standing discount carried from the order line — shown and adjustable on a draft
    product_discount_pct = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))
    line_total = models.DecimalField(**MONEY)
    sequence = models.PositiveSmallIntegerField(default=0)
    # who bears this line's discount, written when the invoice posts (owner, 8 Nov 2026: "store the discount breakdown
    # against the sale"): the company's (manufacturer's) share; the distributor bears discount_amount less it. The rule
    # says why: the discount table (non-salon; a salon's only on 25-26 Nov 2026), a salon sold at or above the T.P, below it, or an older bracket.
    RULES = [("", "None"), ("table", "Discount table"), ("above_tp", "At or above T.P"), ("below_tp", "Salon below T.P"),
             ("bracket", "Salon bracket"), ("no_bracket", "No bracket set")]   # bracket / no_bracket: lines posted before 14 Nov 2026
    company_discount = models.DecimalField(**MONEY)
    discount_rule = models.CharField(max_length=12, choices=RULES, blank=True, default="")
    share_pct = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))

    class Meta:
        ordering = ["sequence", "id"]


class CreditNote(OtherTaxTotalsMixin, DocumentModel):
    STATUS = [("draft", "Draft"), ("posted", "Posted"), ("cancelled", "Cancelled")]
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="credit_notes")
    invoice = models.ForeignKey(SalesInvoice, null=True, blank=True, on_delete=models.SET_NULL, related_name="credit_notes")
    # posted by saving a stop with goods returned at the door (owner, 5 Nov 2026)
    delivery_note = models.ForeignKey("delivery.DeliveryNote", null=True, blank=True, on_delete=models.SET_NULL, related_name="return_credit_notes")
    warehouse = models.ForeignKey("inventory.Warehouse", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    date = models.DateField(default=timezone.localdate)
    reason = models.CharField(max_length=200, blank=True)
    subtotal = models.DecimalField(**MONEY)
    tax1_type = models.ForeignKey("catalog.TaxType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    tax1_total = models.DecimalField(**MONEY)
    tax2_type = models.ForeignKey("catalog.TaxType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    tax2_total = models.DecimalField(**MONEY)
    total = models.DecimalField(**MONEY)
    status = models.CharField(max_length=10, choices=STATUS, default="draft", db_index=True)
    journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    applied_to_invoice = models.BooleanField(default=True)
    # the invoice's discount on the returned goods, mirrored so the return credits what was actually charged
    discount = models.DecimalField(**MONEY)
    # where the credit went: onto invoices (its own first, then others) or refunded; the rest is customer credit
    applied_amount = models.DecimalField(**MONEY)
    refunded_amount = models.DecimalField(**MONEY)

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number

    @property
    def available_credit(self):
        """What is left to use or refund — a posted return's credit not yet applied to an invoice or paid out."""
        if self.status != "posted":
            return self.total * 0
        return max(self.total - self.applied_amount - self.refunded_amount, self.total * 0)


class CreditNoteLine(OtherTaxLineMixin, TaxLineMixin, TenantModel):
    CONDITIONS = [("good", "Good"), ("damaged", "Damaged"), ("expired", "Expired")]
    credit_note = models.ForeignKey(CreditNote, on_delete=models.CASCADE, related_name="lines")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey("inventory.Batch", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    qty = models.DecimalField(**QTY)
    unit_price = models.DecimalField(**MONEY)
    unit_cost = models.DecimalField(**MONEY)
    reason = models.CharField(max_length=120, blank=True)
    restock = models.BooleanField(default=True)
    condition = models.CharField(max_length=10, choices=CONDITIONS, default="good")
    discount_amount = models.DecimalField(**MONEY)
    # the goods came back without this return — refused at the door (the trip brought them home) or the order was
    # cancelled: posting moves no stock (it is already there) but still puts the cost back into Stock in Hand
    stock_back = models.BooleanField(default=False)
    line_total = models.DecimalField(**MONEY)


class CreditNoteApplication(TenantModel):
    """A return's credit settling an invoice — its own invoice when posted, any open one of the customer's later."""

    credit_note = models.ForeignKey(CreditNote, on_delete=models.CASCADE, related_name="applications")
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="credit_applications")
    amount = models.DecimalField(**MONEY)
    date = models.DateField(default=timezone.localdate)

    class Meta:
        ordering = ["date", "created_at"]


class RepCollection(DocumentModel):
    STATUS = [("held_by_rep", "Held by rep"), ("settled", "Settled"), ("cancelled", "Cancelled")]
    METHODS = [("cash", "Cash"), ("cheque", "Cheque"), ("online", "Online")]
    rep = models.ForeignKey("partners.SupplierRep", on_delete=models.PROTECT, related_name="collections")
    customer = models.ForeignKey("partners.Customer", on_delete=models.PROTECT, related_name="rep_collections")
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(**MONEY)
    method = models.CharField(max_length=10, choices=METHODS, default="cash")
    reference = models.CharField(max_length=100, blank=True)
    allocations = models.JSONField(default=list, blank=True)  # [{invoice, number, amount}]
    status = models.CharField(max_length=15, choices=STATUS, default="held_by_rep", db_index=True)
    journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    settlement = models.ForeignKey("RepSettlement", null=True, blank=True, on_delete=models.SET_NULL, related_name="collections")
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    gps_lat = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_lng = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_accuracy_m = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number


class RepSettlement(DocumentModel):
    rep = models.ForeignKey("partners.SupplierRep", on_delete=models.PROTECT, related_name="settlements")
    date = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(**MONEY)
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cash_account = models.ForeignKey("accounting.CashAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    bank_account = models.ForeignKey("accounting.BankAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number")]

    def __str__(self):
        return self.number


class DiscountContribution(TenantModel):
    """
    One row of the co-funded-discount table: a total invoice discount split into the share the distributor
    gives and the share the manufacturer (company) funds, e.g. total 5% = distributor 3% + company 2%.
    distributor_pct + company_pct must equal total_pct.
    """
    total_pct = models.DecimalField(max_digits=6, decimal_places=3)
    distributor_pct = models.DecimalField(max_digits=6, decimal_places=3)
    company_pct = models.DecimalField(max_digits=6, decimal_places=3)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["total_pct"]
        unique_together = [("tenant", "total_pct")]

    def __str__(self):
        return f"{self.total_pct}% = {self.distributor_pct}% + {self.company_pct}%"


class SalonDiscountBracket(TenantModel):
    """
    A discount % offered for salons (`up_to_pct`), on top of the discount table's: the discount dropdown lists both.
    Until 14 Nov 2026 each row was a sharing bracket ("discount up to X%: company bears Y%"); the owner's rule since is
    one fixed distributor share below the T.P (tenant setting `salon_distributor_pct`, see InvoiceService.discount_split),
    so `company_pct` is no longer read — kept for the rows and lines made before.
    """
    up_to_pct = models.DecimalField(max_digits=6, decimal_places=3)
    company_pct = models.DecimalField(max_digits=6, decimal_places=3)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["up_to_pct"]
        unique_together = [("tenant", "up_to_pct")]

    def __str__(self):
        return f"up to {self.up_to_pct}%: company {self.company_pct}%"


class CompanyClaim(DocumentModel):
    """
    The manufacturer's share of the discount on one invoice, for one manufacturer (supplier). One invoice can
    raise several claims — one per manufacturer whose products it carried. Settled either by a receipt from the
    company or by netting against what the distributor owes that company on purchases (see sales.services).
    """
    STATUS = [("posted", "Open"), ("partially_paid", "Partially recovered"), ("paid", "Recovered"), ("written_off", "Written off"), ("cancelled", "Cancelled")]
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.PROTECT, related_name="company_claims")
    supplier = models.ForeignKey("partners.Supplier", on_delete=models.PROTECT, related_name="company_claims")
    date = models.DateField(default=timezone.localdate, db_index=True)
    discount_pct = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))
    company_pct = models.DecimalField(max_digits=6, decimal_places=3, default=Decimal("0"))
    total = models.DecimalField(**MONEY)
    paid_amount = models.DecimalField(**MONEY)
    status = models.CharField(max_length=20, choices=STATUS, default="posted", db_index=True)
    journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-date", "-created_at"]
        unique_together = [("tenant", "number"), ("tenant", "invoice", "supplier")]

    def __str__(self):
        return self.number

    @property
    def balance(self):
        return self.total - self.paid_amount


class CompanyClaimLine(TenantModel):
    claim = models.ForeignKey(CompanyClaim, on_delete=models.CASCADE, related_name="lines")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, related_name="+")
    qty = models.DecimalField(**QTY)
    base_amount = models.DecimalField(**MONEY)
    company_amount = models.DecimalField(**MONEY)
