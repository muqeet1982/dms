from decimal import Decimal

from rest_framework import serializers

from .models import GoodsReceipt, GoodsReceiptLine, LandedCost, PurchaseBill, PurchaseOrder, PurchaseOrderLine, PurchaseReturn, PurchaseReturnLine


class POLineSerializer(serializers.ModelSerializer):
    """A line as the buying screens need it: codes, the box size, where it is normally put away."""

    variant_name = serializers.CharField(source="variant.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    packaging_name = serializers.CharField(source="packaging.name", read_only=True, default="")
    qty_pending = serializers.DecimalField(max_digits=18, decimal_places=3, read_only=True)
    qty = serializers.DecimalField(max_digits=18, decimal_places=3, write_only=True, required=False)
    price_per_packaging = serializers.BooleanField(write_only=True, required=False, default=False)
    tax1_name = serializers.CharField(source="tax1_type.name", read_only=True, default="")
    tax2_name = serializers.CharField(source="tax2_type.name", read_only=True, default="")
    unit_size = serializers.CharField(source="variant.product.unit_size", read_only=True, default="")
    packing = serializers.IntegerField(source="variant.product.packing", read_only=True, default=1)
    item_code = serializers.CharField(source="variant.product.item_code", read_only=True, default="")
    upc = serializers.CharField(source="variant.product.upc", read_only=True, default="")
    default_bin = serializers.PrimaryKeyRelatedField(source="variant.product.location", read_only=True)
    default_bin_name = serializers.SerializerMethodField()

    def get_default_bin_name(self, obj):
        bin_ = obj.variant.product.location
        return f"{bin_.warehouse.code} / {bin_.code}" if bin_ else ""

    class Meta:
        model = PurchaseOrderLine
        fields = ["id", "variant", "variant_name", "variant_sku", "item_code", "upc", "unit_size", "packing", "default_bin", "default_bin_name", "closed", "closed_reason", "packaging", "packaging_name", "qty", "qty_ordered", "qty_received", "qty_pending", "unit_price", "price_per_packaging", "discount_pct", "tax1_type", "tax1_name", "tax1_rate", "tax1_amount", "tax2_type", "tax2_name", "tax2_rate", "tax2_amount", "line_total", "sequence"]
        read_only_fields = ["id", "qty_ordered", "qty_received", "tax1_type", "tax1_rate", "tax1_amount", "tax2_type", "tax2_rate", "tax2_amount", "line_total", "sequence"]


class PurchaseOrderSerializer(serializers.ModelSerializer):
    lines = POLineSerializer(many=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    grns_count = serializers.SerializerMethodField()
    created_by_name = serializers.CharField(source="created_by.full_name", read_only=True, default="")
    approved_by_name = serializers.CharField(source="approved_by.full_name", read_only=True, default="")

    def get_grns_count(self, obj):
        """How many receipts this order carries. A cancelled one was undone — counting it reads as a duplicate on the order page."""
        return obj.grns.exclude(status="cancelled").count()

    class Meta:
        model = PurchaseOrder
        fields = ["id", "number", "version", "supplier", "supplier_name", "warehouse", "warehouse_name", "date", "expected_date", "status", "currency", "subtotal", "discount", "tax1_total", "tax2_total", "freight", "total", "supplier_ref", "reference", "notes", "lines", "grns_count", "created_by_name", "approved_by", "approved_by_name", "approved_at", "created_at", "updated_at"]
        read_only_fields = ["id", "number", "version", "status", "currency", "subtotal", "discount", "tax1_total", "tax2_total", "total", "approved_by", "approved_at", "created_at", "updated_at"]


class POListSerializer(serializers.ModelSerializer):
    """
    The list and the order pickers. A purchase order can carry hundreds of lines, so the list leaves them out and
    sends the counts instead: how many lines, how many receipts, and how many units are still due.
    """

    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    created_by_name = serializers.CharField(source="created_by.full_name", read_only=True, default="")
    approved_by_name = serializers.CharField(source="approved_by.full_name", read_only=True, default="")
    lines_count = serializers.IntegerField(read_only=True)
    grns_count = serializers.IntegerField(read_only=True)
    units_due = serializers.DecimalField(max_digits=18, decimal_places=3, read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = ["id", "number", "version", "supplier", "supplier_name", "warehouse", "warehouse_name", "date", "expected_date", "status", "currency", "subtotal", "discount", "tax1_total", "tax2_total", "freight", "total", "supplier_ref", "reference", "notes", "lines_count", "grns_count", "units_due", "created_by_name", "approved_by", "approved_by_name", "approved_at", "created_at", "updated_at"]


class _GoneLine(str):
    """An order line id the order no longer has: the order was saved again while this receipt was being keyed."""


class _OrderLineField(serializers.PrimaryKeyRelatedField):
    """An order line by its id — or, when that id is gone, kept for the receipt to find the line again by its item."""

    def to_internal_value(self, data):
        if data in (None, ""):
            return None
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            return _GoneLine(str(data))


class GRNLineSerializer(serializers.ModelSerializer):
    variant_name = serializers.CharField(source="variant.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    packaging_name = serializers.CharField(source="packaging.name", read_only=True, default="")
    is_batch_tracked = serializers.BooleanField(source="variant.product.is_batch_tracked", read_only=True)
    is_expiry_tracked = serializers.BooleanField(source="variant.product.is_expiry_tracked", read_only=True)
    price_per_packaging = serializers.BooleanField(write_only=True, required=False, default=False)
    packing = serializers.IntegerField(source="variant.product.packing", read_only=True, default=1)
    item_code = serializers.CharField(source="variant.product.item_code", read_only=True, default="")
    bin_name = serializers.SerializerMethodField()
    # "the rest is not coming" — closes the order line this receipt came from
    close_line = serializers.BooleanField(write_only=True, required=False, default=False)
    po_line = _OrderLineField(queryset=PurchaseOrderLine.objects.all(), required=False, allow_null=True)

    def get_bin_name(self, obj):
        return f"{obj.bin.warehouse.code} / {obj.bin.code}" if obj.bin_id else ""

    class Meta:
        model = GoodsReceiptLine
        fields = ["id", "po_line", "variant", "variant_name", "variant_sku", "item_code", "packing", "packaging", "packaging_name", "qty_accepted", "qty_damaged", "qty_short", "reject_reason", "note", "close_line", "batch_no", "mfg_date", "expiry_date", "batch", "bin", "bin_name", "unit_cost", "price_per_packaging", "landed_cost_share", "is_batch_tracked", "is_expiry_tracked", "sequence"]
        read_only_fields = ["id", "batch", "landed_cost_share", "sequence"]
        extra_kwargs = {"unit_cost": {"required": False}}


class LandedCostSerializer(serializers.ModelSerializer):
    class Meta:
        model = LandedCost
        fields = ["id", "type", "description", "amount", "allocation", "vendor"]
        read_only_fields = ["id"]


class GoodsReceiptSerializer(serializers.ModelSerializer):
    lines = GRNLineSerializer(many=True)
    landed_costs = LandedCostSerializer(many=True, required=False)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    po_number = serializers.CharField(source="po.number", read_only=True, default="")
    received_by_name = serializers.CharField(source="received_by.full_name", read_only=True, default="")
    journal_number = serializers.CharField(source="journal.number", read_only=True, default="")
    reused = serializers.SerializerMethodField()
    bills = serializers.SerializerMethodField()
    line_items = serializers.SerializerMethodField()
    total_qty = serializers.SerializerMethodField()
    returns = serializers.SerializerMethodField()
    returned_by_item = serializers.SerializerMethodField()

    def get_returns(self, obj):
        """The purchase returns and claims linked to this receipt."""
        return [{"id": str(r.pk), "number": r.number, "date": r.date, "status": r.status, "total": str(r.total), "is_debit_note_only": r.is_debit_note_only}
                for r in obj.returns.all() if r.status != "cancelled"]

    def get_returned_by_item(self, obj):
        """{variant id: pieces} already sent back or claimed against this receipt."""
        out = {}
        for r in obj.returns.all():
            if r.status == "cancelled":
                continue
            for l in r.lines.all():
                out[str(l.variant_id)] = str(Decimal(out.get(str(l.variant_id), "0")) + l.qty)
        return out

    def get_line_items(self, obj):
        """How many items the receipt has (owner, 2 Jan 2027: 3 items of 5 each = 3), one item on two batch lines once."""
        return len({l.variant_id for l in obj.lines.all()})

    def get_total_qty(self, obj):
        """Pieces received into stock (3 items of 5 each = 15), as the receipt's own "received N units"."""
        return str(sum((l.qty_accepted for l in obj.lines.all()), Decimal("0")))

    def get_reused(self, obj):
        """True when this receipt was already open against the order and was filled in, rather than a second one being created."""
        return bool(getattr(obj, "reused", False))

    def get_bills(self, obj):
        """
        The supplier bills this receipt is on — it knew it was `billed` but not by what.

        Without this the screen fetched a hundred of the supplier's bills and matched on their receipt numbers
        to draw one link. A billed receipt also cannot be edited, and "which bill?" is the first thing anyone
        asks when an edit is refused.
        """
        return [{"id": str(b.pk), "number": b.number, "status": b.status, "date": b.bill_date, "total": str(b.total)}
                for b in obj.bills.all()]

    def validate(self, attrs):
        """
        A line whose order line is gone (TDN-PO-00014, 28 Nov 2026: the order saved again while the receipt was open)
        takes the order's line for the same item now — packing first — so the keyed receipt saves instead of being
        refused line by line. Only when the order no longer has the item at all is it refused.
        """
        attrs = super().validate(attrs)
        po = attrs.get("po") or (self.instance.po if self.instance is not None else None)
        taken = set()
        for l in attrs.get("lines") or []:
            if not isinstance(l.get("po_line"), _GoneLine):
                continue
            rows = list(po.lines.filter(variant=l["variant"]).order_by("sequence", "created_at")) if po is not None else []
            packaging = l.get("packaging")
            pick = (next((r for r in rows if r.pk not in taken and r.packaging_id == (packaging.pk if packaging else None)), None)
                    or next((r for r in rows if r.pk not in taken), None) or (rows[0] if rows else None))
            if pick is None:
                raise serializers.ValidationError({"lines": [f"{l['variant'].name} is no longer on {po.number if po else 'the order'} — reload the page."]})
            taken.add(pick.pk)
            l["po_line"] = pick
        return attrs

    class Meta:
        model = GoodsReceipt
        fields = ["id", "number", "version", "po", "po_number", "supplier", "supplier_name", "warehouse", "warehouse_name", "date", "status", "supplier_challan_no", "supplier_invoice_no", "received_by", "received_by_name", "posted_at", "journal", "journal_number", "total_value", "line_items", "total_qty", "returns", "returned_by_item", "billed", "reused", "notes", "lines", "landed_costs", "created_at", "updated_at", "bills"]
        read_only_fields = ["id", "number", "version", "status", "received_by", "posted_at", "journal", "total_value", "billed", "created_at", "updated_at"]
        # goods are received against a purchase order, which says who they came from
        extra_kwargs = {"supplier": {"required": False}}


class PurchaseBillSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    grn_numbers = serializers.SerializerMethodField()
    balance = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)
    journal_number = serializers.CharField(source="journal.number", read_only=True, default="")
    tax1_name = serializers.CharField(source="tax1_type.name", read_only=True, default="")
    tax2_name = serializers.CharField(source="tax2_type.name", read_only=True, default="")

    class Meta:
        model = PurchaseBill
        fields = ["id", "number", "version", "supplier", "supplier_name", "grns", "grn_numbers", "bill_date", "due_date", "supplier_invoice_no", "subtotal", "discount", "tax1_type", "tax1_name", "tax1_total", "tax2_type", "tax2_name", "tax2_total", "freight", "total", "paid_amount", "balance", "status", "journal", "journal_number", "lines", "notes", "created_at", "updated_at"]
        read_only_fields = ["id", "number", "version", "subtotal", "total", "paid_amount", "status", "journal", "lines", "created_at", "updated_at"]
        extra_kwargs = {"grns": {"required": False}}

    def validate_grns(self, value):
        # a bill's receipts are set when it is made: changing them on a draft left the subtotal stale and the new
        # receipts never marked billed, so they could be billed again (13 Dec 2026)
        if self.instance is not None and {g.pk for g in value} != set(self.instance.grns.values_list("pk", flat=True)):
            raise serializers.ValidationError("A bill's goods receipts cannot be changed. Cancel this bill and make a new one.")
        return value

    def get_grn_numbers(self, obj):
        return [g.number for g in obj.grns.all()]


class PurchaseReturnLineSerializer(serializers.ModelSerializer):
    reason_name = serializers.CharField(source="reason_code.name", read_only=True, default="")
    variant_name = serializers.CharField(source="variant.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    batch_no = serializers.CharField(source="batch.batch_no", read_only=True, default="")

    class Meta:
        model = PurchaseReturnLine
        fields = ["id", "variant", "variant_name", "variant_sku", "batch", "batch_no", "qty", "unit_cost", "reason_code", "reason_name", "reason"]
        read_only_fields = ["id"]
        extra_kwargs = {"unit_cost": {"required": False, "allow_null": True}}   # none: the GRN's cost, else the average


class PurchaseReturnSerializer(serializers.ModelSerializer):
    reason_name = serializers.CharField(source="reason_code.name", read_only=True, default="")
    lines = PurchaseReturnLineSerializer(many=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    grn_number = serializers.CharField(source="grn.number", read_only=True, default="")
    journal_number = serializers.CharField(source="journal.number", read_only=True, default="")

    class Meta:
        model = PurchaseReturn
        fields = ["id", "number", "version", "supplier", "supplier_name", "warehouse", "warehouse_name", "grn", "grn_number", "date", "reason_code", "reason_name", "reason", "status", "total", "journal", "journal_number", "is_debit_note_only", "notes", "lines", "created_at"]
        read_only_fields = ["id", "number", "version", "status", "total", "journal", "created_at"]
