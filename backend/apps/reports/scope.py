"""
Customer type and sale person on every customer / sales report, several of each at once (owner, 2 Dec 2026: "add customer
type and sale person in all report and option to multiselect as well").

The report view sets the scope from the request (`customer_type`, `sale_person`, each a comma list) for the length of one
report; each report narrows its own documents with the Q that fits them, so "sale person" means the same everywhere — the
chain the invoice list's Sales person column follows (the invoice's rep, else its order's, else the order's trip's, else
the delivery's trip's), an order's rep else its trip's, a return by its invoice's.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from django.db.models import Q

_SCOPE = ContextVar("report_scope", default=None)

# what a report param may say (the screen sends the labels, an API caller may send the stored values)
TYPES = {"salon": "salon", "retailer": "retailer", "wholesaler": "wholesaler", "lmt": "lmt", "other": "other"}
SCOPE_PARAMS = [
    {"name": "customer_type", "type": "customer_type", "label": "Customer Type", "multi": True,
     "options": ["Salon", "Retailer", "Wholesaler", "LMT", "Other"]},
    {"name": "sale_person", "type": "rep", "label": "Sale Person", "multi": True},
]


def many(value):
    """A comma list (or a list) as clean strings."""
    if value in (None, ""):
        return []
    items = value if isinstance(value, (list, tuple, set)) else str(value).split(",")
    return [str(v).strip() for v in items if str(v).strip()]


@contextmanager
def scoped(customer_type=None, sale_person=None, supplier=None):
    """`supplier`: one company's products only, on the sales reports an external login reads for everyone (owner, 17 Dec 2026)."""
    types = [TYPES[t.lower()] for t in many(customer_type) if t.lower() in TYPES]
    reps = many(sale_person)
    token = _SCOPE.set({"types": types, "reps": reps, "supplier": supplier} if (types or reps or supplier) else None)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current():
    return _SCOPE.get() or {"types": [], "reps": [], "supplier": None}


def lines_q():
    """For the lines of an invoice or a credit note: the supplier's products."""
    s = current()["supplier"]
    return Q(variant__product__supplier_id=s) if s else Q()


def active():
    return _SCOPE.get() is not None


def _types_q(path):
    t = current()["types"]
    return Q(**{f"{path}type__in": t}) if t else Q()


def invoice_q(p=""):
    """For a SalesInvoice reached through `p` ("" for the invoice itself, "invoice__" from its lines)."""
    r = current()["reps"]
    q = _types_q(f"{p}customer__")
    if r:
        q &= (Q(**{f"{p}rep_id__in": r})
              | Q(**{f"{p}rep__isnull": True, f"{p}order__rep_id__in": r})
              | Q(**{f"{p}rep__isnull": True, f"{p}order__rep__isnull": True, f"{p}order__trip__rep_id__in": r})
              | Q(**{f"{p}rep__isnull": True, f"{p}order__rep__isnull": True, f"{p}order__trip__rep__isnull": True, f"{p}delivery_note__trip__rep_id__in": r}))
    return q


def order_q(p=""):
    """For a SalesOrder reached through `p`: its customer's type, its rep (else its trip's sales rep)."""
    r = current()["reps"]
    q = _types_q(f"{p}customer__")
    if r:
        q &= Q(**{f"{p}rep_id__in": r}) | Q(**{f"{p}rep__isnull": True, f"{p}trip__rep_id__in": r})
    return q


def credit_q(p=""):
    """For a CreditNote reached through `p`: its customer's type, and the sale person of the invoice it returns."""
    q = _types_q(f"{p}customer__")
    if current()["reps"]:
        q &= invoice_q(f"{p}invoice__")
    return q


def customer_q(p=""):
    """For a Customer reached through `p`: its type, and the sale persons assigned to it."""
    from apps.partners.models import Customer

    r = current()["reps"]
    q = _types_q(p)
    if r:
        q &= Q(**{f"{p}pk__in": Customer.assigned_reps.through.objects.filter(supplierrep_id__in=r).values("customer_id")})
    return q


def payment_q(p=""):
    """For a customer Payment reached through `p`: the customer's type, and the sale person of an invoice it paid."""
    from apps.accounting.models import PaymentAllocation
    from apps.partners.models import Customer
    from apps.sales.models import SalesInvoice

    s = current()
    q = Q()
    if s["types"]:
        q &= Q(**{f"{p}partner_type": "customer", f"{p}partner_id__in": [str(i) for i in Customer.objects.filter(type__in=s["types"]).values_list("pk", flat=True)]})
    if s["reps"]:
        invs = [str(i) for i in SalesInvoice.objects.filter(invoice_q()).values_list("pk", flat=True)]
        q &= Q(**{f"{p}pk__in": PaymentAllocation.objects.filter(document_type="sales_invoice", document_id__in=invs).values("payment_id")})
    return q


def collection_q(p=""):
    """For a RepCollection reached through `p`: its customer's type and the rep who collected it."""
    r = current()["reps"]
    q = _types_q(f"{p}customer__")
    if r:
        q &= Q(**{f"{p}rep_id__in": r})
    return q


def trip_q(p=""):
    """For a DeliveryTrip reached through `p`: one of its stops at a customer of the type, the sales rep on it."""
    from apps.delivery.models import DeliveryTrip

    s, q = current(), Q()
    if s["types"]:
        q &= Q(**{f"{p}pk__in": DeliveryTrip.objects.filter(delivery_notes__customer__type__in=s["types"]).values("pk")})
    if s["reps"]:
        q &= Q(**{f"{p}rep_id__in": s["reps"]})
    return q
