import { DateInput } from "@/components/ui/DateInput";
import { DiscountPctSelect, PaymentMode } from "@/features/sales/OrdersPages";
import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { exTaxUnit, labelCase, lineWithinTp, date, datetime, fbrLineTax, fbrRateLabel, gstPct, gstPctOfLabels, LineTax, money, otherTaxLabel, qty } from "@/lib/format";
import { PlainFooterRows, TaxFooterRows } from "@/components/documents/TaxFooter";
import { useAction, useDoc, useOptions, useWarehouses } from "@/lib/hooks";
import { pageRights, usePage, usePerms } from "@/lib/perms";
import { useAuth } from "@/lib/auth";
import { toast } from "@/lib/toast";
import { Alert, Field, InfoItem, PageHeader, ShortText, Spinner, StatCard, StatusBadge, SaveError, Tabs } from "@/components/ui/Bits";
import { Column } from "@/components/ui/DataTable";
import { EntitySelect } from "@/components/ui/EntitySelect";
import { ListPage } from "@/components/ui/ListPage";
import { ConfirmDialog, Modal } from "@/components/ui/Modal";
import { DocTabs } from "@/components/documents/DocTabs";
import { EditLine, LinesEditor } from "@/components/documents/LinesEditor";
import { CreditChoice, CreditOptions, creditBody, emptyCreditChoice } from "@/components/documents/CreditOptions";

/** An invoice's discount as a %: its own Discount %, else the discount over the subtotal (a product's own discount), to one decimal. */
function discountPctOf(i: any): number {
  const pct = Number(i.discount_pct) || 0;
  if (pct > 0) return Math.round(pct * 100) / 100;
  const sub = Number(i.subtotal) || 0, disc = Number(i.discount) || 0;
  return sub > 0 && disc > 0 ? Math.round((disc / sub) * 1000) / 10 : 0;
}

/** Invoices and Tax invoices are separate pages, each its own series — INV and STI (owner, 1 Nov 2026). */
export function InvoicesPage({ tax = false }: { tax?: boolean }) {
  // the cards count what the table shows: its search and filters ride along (owner, 10 Nov 2026: "count is not correct")
  const [sp] = useSearchParams();
  const shown = Object.fromEntries([...sp.entries()].filter(([k]) => !["page", "page_size", "ordering"].includes(k)));
  const stats = useQuery({ queryKey: ["invoice-stats", tax, shown], queryFn: () => api.get("/api/v1/invoices/stats", { ...shown, tax: tax ? 1 : 0 }), placeholderData: (prev: any) => prev });
  const cols: Column<any>[] = [
    { key: "number", header: "Invoice #", sortKey: "number", render: (i) => <span className="fw-semibold text-dark">{i.number}</span> },
    { key: "date", header: "Date", sortKey: "date", fields: ["date", "due_date"], render: (i) => <>{date(i.date)}{i.due_date && i.due_date !== i.date && <div className="text-muted fs-11">due {date(i.due_date)}</div>}</> },
    // the discount as a pill beside the name (owner, 26 Nov 2026, "10% off"): the invoice's %, else what a product's own discount came to
    { key: "customer_name", header: "Customer", render: (i) => <>{i.customer_name}{discountPctOf(i) > 0 && <span className="badge bg-success-light text-success fs-11 ms-2">{discountPctOf(i)}% off</span>}<div className="text-muted fs-11">{i.customer_code}</div></> },
    { key: "order_number", header: "Order / DN", render: (i) => <>{i.order_number}<div className="text-muted fs-11">{i.delivery_note_number}</div></> },
    { key: "sales_person", header: "Sales person", fields: ["rep_name"], render: (i: any) => i.sales_person || i.rep_name || <span className="text-muted">—</span> },
    { key: "payment_mode", header: "Payment", render: (i: any) => <PaymentMode mode={i.payment_mode} /> },
    { key: "total", header: "Total", num: true, sortKey: "total", render: (i) => money(i.total) },
    // a return is not a payment (owner, 30 Oct 2026): Paid is money received; what returns settled shows under it
    { key: "paid_amount", header: "Paid", num: true, render: (i) => <>{money(i.cash_paid ?? i.paid_amount)}{Number(i.credited_amount) > 0 && <div className="fs-11 text-warning">returned {money(i.credited_amount)}</div>}{Number(i.settled_amount) > 0 && <div className="fs-11 text-info">settlement discount {money(i.settled_amount)}</div>}{Number(i.advance_tax_by_customer) > 0 && <div className="fs-11 text-secondary">tax paid to FBR by customer {money(i.advance_tax_by_customer)}</div>}{i.paid_to_supplier && <div className="fs-11 text-success">paid to {i.paid_to_supplier.supplier} {money(i.paid_to_supplier.amount)}</div>}</> },
    { key: "balance", header: "Balance", num: true, render: (i) => <span className={Number(i.balance) > 0 ? "fw-semibold text-danger" : "text-success"}>{money(i.balance)}</span> },
    ...(tax ? [{ key: "gst_pct", header: "FBR", render: (i: any) => i.gst_pct ? <>{i.gst_pct}{i.fbr?.status === "submitted" && <div className="fs-11 text-success">filed</div>}</> : <span className="text-muted">—</span> }] : []),
    { key: "status", header: "Status", render: (i) => <StatusBadge status={i.status} /> },
  ];
  return (
    <ListPage key={tax ? "tax" : "plain"} title={tax ? "Tax invoices" : "Sales invoices"} page="invoices" endpoint="/api/v1/invoices" extraQuery={{ tax: tax ? 1 : 0 }} columns={cols} rowLink={(i) => `/app/sales/invoices/${i.id}`} createTo="/app/sales/invoices/new" createLabel="New invoice" defaultOrdering="-date" searchPlaceholder="Search invoice, customer, order…"
      filters={[{ name: "period", label: "Date", type: "period" }, { name: "status", label: "Status", type: "select", options: ["draft", "posted", "partially_paid", "paid", "overdue", "cancelled"].map((s) => ({ value: s, label: s === "draft" ? "draft — to review & post" : s.replace(/_/g, " ") })) }, { name: "customer", label: "Customer", type: "entity", endpoint: "/api/v1/customers", mapOption: (c) => ({ id: c.id, label: c.name, sub: c.code }) }, { name: "sale_person", label: "Sales person", type: "entity", endpoint: "/api/v1/supplier-reps", query: { is_active: true, sale_persons: 1 }, mapOption: (r: any) => ({ id: r.id, label: r.name, sub: r.code }) }, { name: "customer_type", label: "Customer type", type: "select", options: [["retailer", "Retailer"], ["salon", "Salon"], ["wholesaler", "Wholesaler"], ["lmt", "LMT"], ["other", "Other"]].map(([value, label]) => ({ value, label })) }, { name: "payment_mode", label: "Payment", type: "select", options: [{ value: "cash", label: "Cash" }, { value: "credit", label: "Credit" }] }, { name: "open", label: "Open only", type: "toggle" }, { name: "delivered", label: "Delivery", type: "select", options: [{ value: "1", label: "Delivered" }, { value: "0", label: "Awaiting Delivery" }] }, { name: "overdue", label: "Overdue only", type: "toggle" }, { name: "paid_to_supplier", label: "Paid To Supplier", type: "toggle" }]}
      stats={stats.data && <div className="row g-3 mb-3"><div className="col-6 col-md-3"><StatCard label="Open invoices" value={stats.data.open_count} icon="ti-file-invoice" color="primary" /></div><div className="col-6 col-md-3"><StatCard label="Outstanding" value={money(stats.data.outstanding, 0)} icon="ti-receipt" color="warning" /></div><div className="col-6 col-md-3"><StatCard label="Overdue" value={money(stats.data.overdue, 0)} icon="ti-alert-circle" color="danger" sub={`${stats.data.overdue_count ?? 0} invoice${stats.data.overdue_count === 1 ? "" : "s"}`} /></div><div className="col-6 col-md-3"><StatCard label={stats.data.period ? "Sales in period" : "Sales this month"} value={money(stats.data.month_sales, 0)} icon="ti-chart-line" color="success" /></div></div>} />
  );
}

export function InvoiceDetailPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const { can, isOwner } = usePerms();
  const page = usePage("invoices");
  const creditNotes = usePage("credit_notes");
  const q = useDoc("/api/v1/invoices", id);
  const pays = useQuery({ queryKey: ["invoice-payments", id], queryFn: () => api.get(`/api/v1/invoices/${id}/payments`), enabled: Boolean(id) });
  const { run, busy } = useAction("/api/v1/invoices", id);
  // opened from a report's View (Daily sale report, Pending payments): to look at, not to act on (owner, 24 Nov 2026) —
  // no Receive payment, Credit note / return, Reopen, Tax on/off, discount, FBR or post; Print and PDF stay
  const [viewSp] = useSearchParams();
  const viewOnly = viewSp.get("view") === "1";
  const [reopen, setReopen] = useState(false);
  const [fbrView, setFbrView] = useState(false);
  // the customer pays the bill's advance income tax to FBR himself (owner, 26 Dec 2026), with his CPR No.
  const [advAsk, setAdvAsk] = useState<"" | "pays" | "back">("");
  const [cpr, setCpr] = useState("");
  const contribs = useQuery({ queryKey: ["discount-rates"], queryFn: () => api.get("/api/v1/settings/discount-contributions/rates"), enabled: Boolean(id) });
  // What a posted invoice still allows: when it falls due, and what is written on it. The amounts belong to the
  // ledger — the dialog says so, because "Edit" that silently refuses to edit the figures is worse than no Edit.
  const [saving, setSaving] = useState(false);
  const [taxPct, setTaxPct] = useState("");
  const qc = useQueryClient();
  if (q.isLoading) return <Spinner />;
  const inv = q.data;
  if (!inv) return null;
  const open = ["posted", "partially_paid", "overdue"].includes(inv.status);
  const orderCancelled = inv.order_status === "cancelled";
  // credit brought from another return goes back to it, so only money received or a return of these goods stops a reversal
  const reversible = Number(inv.cash_paid ?? inv.paid_amount) === 0 && !Number(inv.returns_count);
  return (
    <>
      <PageHeader title={inv.number} badge={<><StatusBadge status={inv.status} />{inv.delivery_status && <span className="badge bg-purple-light text-purple ms-1"><i className="ti ti-truck me-1" />{inv.delivery_status}</span>}</>} crumbs={[inv.force_tax_type ? { label: "Tax invoices", to: "/app/sales/tax-invoices" } : { label: "Invoices", to: "/app/sales/invoices" }, { label: inv.number }]}
        actions={<>
          {!viewOnly && <>
          {inv.status === "draft" && page.can("discount") && <div className="btn-group">
            <select className="form-select form-select-sm" style={{ width: 150 }} value={String(Number(inv.discount_pct || 0))} onChange={(e) => run("discount", { action: e.target.value === "0" ? "remove" : "apply", percent: e.target.value }, { success: "Discount updated" })} title="Co-funded total discount">
              <option value="0">No discount</option>
              {(contribs.data || []).map((r: any) => <option key={r.id} value={String(Number(r.total_pct))}>{Number(r.total_pct)}%</option>)}
            </select>
          </div>}
          {open && pageRights("payments").extras.receive && <Link to={`/app/accounting/payments/new?direction=in&partner_type=customer&partner_id=${inv.customer}&invoice=${inv.id}&amount=${inv.balance}`} className="btn btn-success"><i className="ti ti-cash me-1" />Receive payment</Link>}
          {open && pageRights("payments").extras.paid_to_supplier && <PaidToSupplier inv={inv} />}
          {["posted", "partially_paid", "overdue", "paid", "returned"].includes(inv.status) && creditNotes.add && <Link to={`/app/sales/credit-notes/new?invoice=${inv.id}`} className="btn btn-outline-warning"><i className="ti ti-arrow-back-up me-1" />Credit note / return</Link>}
          {["posted", "overdue", "returned"].includes(inv.status) && reversible && (isOwner || can("sales.edit_posted_invoice")) && <button className="btn btn-outline-warning" disabled={!!busy} onClick={() => setReopen(true)}><i className="ti ti-lock-open me-1" />Reopen to edit</button>}
          {/* a posted, unpaid invoice can still become a tax invoice (owner, 26 Oct 2026): ONE atomic call
              reopens it and flips the switch — a refusal rolls the reopen back too, so nothing strands.
              Both rights are shown-for because the server demands edit_posted (reopen) + discount (tax) */}
          {["posted", "overdue"].includes(inv.status) && Number(inv.paid_amount) === 0 && (isOwner || can("sales.edit_posted_invoice")) && page.can("discount") && inv.fbr?.status !== "submitted" && (
            <button className={inv.force_tax_type ? "btn btn-outline-warning" : "btn btn-outline-success"} disabled={!!busy || saving}
              title={inv.force_tax_type ? "Reopens this invoice, removes the tax, and leaves it for you to review and re-post" : "Reopens this invoice, charges each item at its FBR rate, and leaves it for you to review and re-post"}
              onClick={async () => {
                setSaving(true);
                try {
                  await api.post(`/api/v1/invoices/${id}/tax`, { apply: !inv.force_tax_type }, true);
                  toast.success(inv.force_tax_type ? "Tax removed — review, then press Post to ledger" : "Tax on — review the figures, then press Post to ledger");
                } catch (e: any) { toast.error(e.message); } finally { setSaving(false); qc.invalidateQueries(); }
              }}><i className="ti ti-percentage me-1" />{inv.force_tax_type ? "Tax off" : "Tax on"}</button>)}
          {/* FBR is one button at a time (owner, 8 Nov 2026): Validate with FBR; once FBR passes it, Post to FBR (the
              server checks it again before filing); once filed, FBR invoice & JSON. FBR's number and QR then print on it */}
          {["posted", "overdue", "partially_paid", "paid"].includes(inv.status) && inv.force_tax_type && page.can("fbr_file") && inv.fbr?.status !== "submitted" && (inv.fbr?.status === "validated"
            ? <button className="btn btn-info" disabled={!!busy || !inv.fbr_setup?.configured}
                onClick={() => run("fbr-post", {}, { success: inv.fbr_setup?.sandbox ? "Filed with FBR's SANDBOX — a test filing, not a legal one" : "Filed with FBR — number issued" })}>
                <i className="ti ti-send me-1" />Post to FBR{inv.fbr_setup?.sandbox ? " (sandbox)" : ""}</button>
            : <button className="btn btn-outline-info" disabled={!!busy || !inv.fbr_setup?.configured}
                title={inv.fbr_setup?.configured ? undefined : "Set up FBR first under Settings → FBR e-invoicing"}
                onClick={() => run("fbr-validate", {}, { success: "FBR passed it — ready to post" })}><i className="ti ti-building-bank me-1" />Validate with FBR</button>)}
          {inv.status === "draft" && !orderCancelled && page.can("discount") && (inv.force_tax_type
            ? <button className="btn btn-outline-warning" disabled={!!busy} onClick={() => run("tax", { apply: false }, { success: "Tax removed" })}><i className="ti ti-percentage me-1" />Tax off</button>
            : <button className="btn btn-outline-success" disabled={!!busy} title="Each item at its FBR rate from its HS classification — unclassified items carry no tax" onClick={() => run("tax", { apply: true }, { success: "Tax on — recalculated on every line" })}><i className="ti ti-percentage me-1" />Tax on</button>)}
          {/* paid a few rupees short: close it, the rest to Settlement Discount (owner, 27 Nov 2026) */}
          {["partially_paid", "overdue", "posted"].includes(inv.status) && Number(inv.cash_paid) > 0 && Number(inv.balance) > 0 && Number(inv.balance) <= Number(inv.settlement_limit || 0) && pageRights("payments").extras.receive && <button className="btn btn-outline-info" disabled={!!busy} onClick={() => { if (window.confirm(`Close ${inv.number}? ${money(inv.balance)} goes to Settlement Discount.`)) run("settle-remaining", {}, { success: `${inv.number} closed — ${money(inv.balance)} settlement discount` }); }}><i className="ti ti-circle-check me-1" />Close Invoice — {money(inv.balance)} Settlement Discount</button>}
          {["partially_paid", "overdue", "posted"].includes(inv.status) && Number(inv.advance_tax_left) > 0 && !Number(inv.advance_tax_by_customer) && Number(inv.balance) >= Number(inv.advance_tax_left) - 0.005 && pageRights("payments").extras.receive && <button className="btn btn-outline-secondary" disabled={!!busy} onClick={() => { setCpr(""); setAdvAsk("pays"); }}><i className="ti ti-building-bank me-1" />{labelCase("customer pays tax to FBR")}</button>}
          {Number(inv.advance_tax_by_customer) > 0 && pageRights("payments").extras.receive && <button className="btn btn-outline-secondary" disabled={!!busy} onClick={() => setAdvAsk("back")}><i className="ti ti-arrow-back-up me-1" />{labelCase("tax back on bill")}</button>}
          {inv.status === "draft" && page.add && !orderCancelled && <button className="btn btn-success" disabled={!!busy} onClick={() => run("post", {}, { success: `${inv.number} posted` })}><i className="ti ti-check me-1" />Post to ledger</button>}
          {/* a draft left on a cancelled order is cancelled, never posted (TDN-INV-00091, 26 Nov 2026) */}
          {inv.status === "draft" && orderCancelled && page.add && <button className="btn btn-outline-danger" disabled={!!busy} onClick={() => { if (window.confirm(`Cancel ${inv.number}? Its order ${inv.order_number} is cancelled; the invoice was never on the books.`)) run("cancel", { reason: `Order ${inv.order_number} cancelled` }, { success: `${inv.number} cancelled` }); }}><i className="ti ti-x me-1" />Cancel invoice</button>}
          </>}
          {inv.force_tax_type && inv.fbr?.status === "submitted" && <button className="btn btn-outline-info" onClick={() => setFbrView(true)}><i className="ti ti-file-code me-1" />FBR invoice & JSON</button>}
          <button className="btn btn-outline-secondary" onClick={() => api.printDoc(`/api/v1/invoices/${inv.id}/pdf`)}><i className="ti ti-printer me-1" />Print</button>
          <button className="btn btn-outline-secondary" onClick={() => api.download(`/api/v1/invoices/${inv.id}/pdf`)}><i className="ti ti-file-type-pdf me-1" />PDF</button>
        </>} />
      {inv.status === "draft" && orderCancelled && <Alert kind="danger"><strong>Order {inv.order_number} is cancelled.</strong> This draft is not on the books.</Alert>}
      {inv.status === "draft" && !orderCancelled && <Alert kind="warning"><strong>Draft — not on the books yet.</strong> Review it{page.can("discount") ? <>, switch the tax on or off</> : null}, then <strong>Post to ledger</strong>. The customer owes nothing on it until it is posted.</Alert>}
      {["posted", "overdue", "partially_paid", "paid"].includes(inv.status) && inv.force_tax_type && !inv.fbr && <Alert kind="info"><strong>Tax invoice — not filed with FBR yet.</strong> {inv.fbr_setup?.configured ? <>Press <strong>{inv.fbr?.status === "validated" ? "Post to FBR" : "Validate with FBR"}</strong>{inv.fbr_setup.sandbox ? " (FBR is set to its sandbox — a test filing)" : ""}; FBR's number and QR then print on the invoice.</> : <>Set up FBR under Settings → FBR e-invoicing to file it.</>}</Alert>}
      {inv.fbr && <Alert kind={inv.fbr.status === "submitted" ? "success" : inv.fbr.status === "failed" ? "danger" : "info"}>
        <i className="ti ti-building-bank me-1" />FBR: <strong>{inv.fbr.status}</strong>{inv.fbr.sandbox ? " (SANDBOX — not a legal filing)" : ""}{inv.fbr.fbr_invoice_number ? <> · № <span className="font-monospace">{inv.fbr.fbr_invoice_number}</span></> : null}{Number(inv.advance_tax_total) > 0 && <> · filed {money(Number(inv.total) - Number(inv.advance_tax_total))}, advance income tax {money(inv.advance_tax_total)} is not part of FBR's sales-tax filing</>}{inv.fbr.error ? <> — {inv.fbr.error}</> : null}
      </Alert>}
      <div className="row g-3 mb-3">
        <div className="col-sm-6 col-xl-3"><div className="card mb-0" style={{ borderTop: "3px solid #F26522" }}><div className="card-body py-3 text-center"><div className="fw-bold text-primary fs-18">{money(inv.total)}</div><div className="text-muted fs-12">Invoice total</div></div></div></div>
        <div className="col-sm-6 col-xl-3"><div className="card mb-0" style={{ borderTop: "3px solid #03C95A" }}><div className="card-body py-3 text-center"><div className="fw-bold text-success fs-18">{money(inv.cash_paid ?? inv.paid_amount)}</div><div className="text-muted fs-12">Paid{Number(inv.credited_amount) > 0 && <> · <span className="text-warning">returned {money(inv.credited_amount)}</span></>}{Number(inv.settled_amount) > 0 && <> · <span className="text-info">settlement discount {money(inv.settled_amount)}</span></>}{Number(inv.advance_tax_by_customer) > 0 && <> · <span className="text-secondary">advance income tax {money(inv.advance_tax_by_customer)} paid to FBR by customer{inv.advance_tax_by_customer_ref ? `, CPR ${inv.advance_tax_by_customer_ref}` : ""}</span></>}{inv.paid_to_supplier && <> · <span className="text-success">paid to {inv.paid_to_supplier.supplier} {money(inv.paid_to_supplier.amount)}</span></>}</div></div></div></div>
        <div className="col-sm-6 col-xl-3"><div className="card mb-0" style={{ borderTop: "3px solid #E70D0D" }}><div className="card-body py-3 text-center"><div className="fw-bold text-danger fs-18">{money(inv.balance)}</div><div className="text-muted fs-12">{inv.due_date && inv.due_date !== inv.date ? <>Balance due {date(inv.due_date)}</> : "Balance due"}</div></div></div></div>
        <div className="col-sm-6 col-xl-3"><div className="card mb-0" style={{ borderTop: "3px solid #1B84FF" }}><div className="card-body py-3 text-center"><div className="fw-bold fs-16"><Link to={`/app/customers/${inv.customer}`}>{inv.customer_name}</Link></div><div className="text-muted fs-12">{inv.customer_code}</div></div></div></div>
      </div>
      {inv.credit_applications?.length > 0 && <div className="card mb-3"><div className="card-body py-2 fs-13">
        <i className="ti ti-arrow-back-up me-1 text-warning" />Settled by returns: {inv.credit_applications.map((a: any, k: number) => <span key={k} className="me-3"><Link to={`/app/sales/credit-notes/${a.credit_note}`}>{a.number}</Link> {money(a.amount)} <span className="text-muted">({date(a.date)})</span></span>)}
      </div></div>}
      <div className="card mb-3"><div className="card-body">
        <div className="row g-3 mb-3"><InfoItem label="Order">{inv.order_number ? <Link to={`/app/sales/orders/${inv.order}`}>{inv.order_number}</Link> : "—"}</InfoItem><InfoItem label="Delivery note">{inv.delivery_note_number ? <Link to={`/app/delivery/notes/${inv.delivery_note}`}>{inv.delivery_note_number}</Link> : "—"}</InfoItem><InfoItem label="Load form / dispatch">{inv.picklist_number ? <Link to={`/app/delivery/pick-lists/${inv.picklist}`}>{inv.picklist_number}</Link> : "—"}{inv.trip_number ? <div className="fs-12"><Link to={`/app/delivery/trips/${inv.trip}`}>{inv.trip_number}</Link></div> : null}</InfoItem><InfoItem label="Rep">{inv.rep_name || "—"}</InfoItem><InfoItem label="Payment"><InvoicePaymentMode inv={inv} /></InfoItem><InfoItem label="Journal">{inv.journal_number ? <Link to={`/app/accounting/journals/${inv.journal}`}>{inv.journal_number}</Link> : "—"}</InfoItem>{inv.force_tax_type && <InfoItem label="Tax" col="col-md-2"><span className="badge bg-success-light text-success"><i className="ti ti-percentage me-1" />Tax invoice — FBR rates</span></InfoItem>}</div>
        {(() => {
          const taxed = Boolean(inv.force_tax_type) || Number(inv.tax1_total) > 0 || Number(inv.tax2_total) > 0;
          if (taxed) {
            /* the tax-invoice face (owner's layout, 26 Oct 2026): Disc is the line's WHOLE discount,
               Taxable = Qty × Price − Disc is what the GST was computed on and filed with FBR, Total =
               Taxable + GST. A 3rd Schedule line's GST can read higher than Taxable × rate — the law
               taxes those on the printed retail price. */
            const taxTotal = (Number(inv.tax1_total) || 0) + (Number(inv.tax2_total) || 0);
            const discTotal = inv.lines.reduce((a: number, l: any) => a + (Number(l.discount_amount) || 0), 0);
            const taxableSum = Number(inv.subtotal) - Number(inv.discount);
            const otherOf = (l: any) => (Number(l.fed_amount) || 0) + (Number(l.extra_tax_amount) || 0) + (Number(l.further_tax_amount) || 0);
            const showOther = inv.lines.some((l: any) => otherOf(l) > 0);
            const span = showOther ? 8 : 7;
            return <table className="table table-sm fs-12 mb-0"><thead className="table-light"><tr><th>#</th><th>Item</th><th className="num">Qty</th><th className="num">Price</th><th className="num">Disc</th><th className="num">Taxable</th><th className="num">GST</th>{showOther && <th className="num" title="FED + Extra Tax + Further Tax">Other Tax</th>}<th className="num">Line Total</th></tr></thead>
              <tbody>{inv.lines.map((l: any, i: number) => { const taxAmt = (Number(l.tax1_amount) || 0) + (Number(l.tax2_amount) || 0); const disc = Number(l.discount_amount) || 0; return <tr key={l.id}><td>{i + 1}</td><td>{l.description}<div className="text-muted fs-11">{l.variant_sku}{(l as any).hs_code ? ` · HS ${(l as any).hs_code}` : ""}</div></td><td className="num">{qty(l.qty)}</td><td className="num">{money(l.unit_price)}{l.tp != null && Number(l.tp) !== Number(l.unit_price) && <div className="text-muted fs-11">TP {money(l.tp)}</div>}</td><td className="num">{disc > 0.004 ? money(disc) : "—"}</td><td className="num">{money(Number(l.line_total) - taxAmt - otherOf(l))}</td><td className="num">{taxAmt ? <>{money(taxAmt)}<div className="text-muted fs-11">{l.tax_pct_override == null && (l as any).fbr_rate ? fbrRateLabel((l as any).fbr_rate) : `${Number(l.tax1_rate)}%`}</div></> : "—"}</td>{showOther && <td className="num">{otherOf(l) ? <>{money(otherOf(l))}<div className="text-muted fs-11">{otherTaxLabel({ fed: l.product_fed_rate, extra: l.product_extra_tax_rate, further: l.product_further_tax_rate })}</div></> : "—"}</td>}<td className="num fw-medium">{money(l.line_total)}</td></tr>; })}</tbody>
              <tfoot>
                <TaxFooterRows span={span} sub={taxableSum + discTotal} discount={discTotal} discountPct={inv.discount_pct} net={taxableSum} gst={taxTotal} gstPct={gstPct(inv.lines.map((l: any) => l.tax1_rate))}
                  fed={Number(inv.fed_total)} extra={Number(inv.extra_tax_total)} further={Number(inv.further_tax_total)} wht={Number(inv.wht_total)}
                  advance={Number(inv.advance_tax_total || 0)} advanceRate={inv.advance_tax_rate} />
                {Number(inv.company_claims_total) > 0 && <tr className="text-success"><td colSpan={span} className="text-end">Claimed from manufacturers</td><td className="num"><Link to="/app/sales/company-claims">{money(inv.company_claims_total)}</Link></td></tr>}
              </tfoot></table>;
          }
          /* no tax (owner, 27 Oct 2026: "when no tax then show discount on total"): each line is Qty × Price, and
             every discount — the product's own and the customer's % alike — is taken once, on the total */
          const grossOf = (l: any) => Number(l.qty) * Number(l.unit_price);
          const sub = inv.lines.reduce((a: number, l: any) => a + grossOf(l), 0);
          return <table className="table table-sm fs-12 mb-0"><thead className="table-light"><tr><th>#</th><th>Item</th><th className="num">Qty</th><th className="num">Price</th><th className="num">Amount</th></tr></thead>
            <tbody>{inv.lines.map((l: any, i: number) => <tr key={l.id}><td>{i + 1}</td><td>{l.description}<div className="text-muted fs-11">{l.variant_sku}</div></td><td className="num">{qty(l.qty)}</td><td className="num">{money(l.unit_price)}</td><td className="num fw-medium">{money(grossOf(l))}</td></tr>)}</tbody>
            <tfoot>
              <PlainFooterRows span={4} sub={sub} discount={Number(inv.discount)} discountPct={inv.discount_pct} payable={Number(inv.total)} advance={Number(inv.advance_tax_total || 0)} advanceRate={inv.advance_tax_rate} />
              {Number(inv.company_claims_total) > 0 && <tr className="text-success"><td colSpan={4} className="text-end">Claimed from manufacturers</td><td className="num"><Link to="/app/sales/company-claims">{money(inv.company_claims_total)}</Link></td></tr>}
            </tfoot></table>;
        })()}
      </div></div>
      <DocTabs model="SalesInvoice" id={inv.id} showMovements extra={[{ key: "payments", label: "Payments", render: () => (
        <div>{!pays.data?.payments?.length && !pays.data?.rep_collections?.length && <p className="text-muted fs-13">No payments yet</p>}
          {pays.data?.payments?.length > 0 && <table className="table table-sm fs-12"><thead className="table-light"><tr><th>Receipt</th><th>Date</th><th>Method</th><th>By</th><th className="num">Amount</th></tr></thead><tbody>{pays.data.payments.map((p: any) => <tr key={p.id}><td><Link to={`/app/accounting/payments/${p.id}`}>{p.number}</Link></td><td>{date(p.date)}</td><td>{p.method}{p.cheque_no ? ` ${p.cheque_no} (${p.cheque_status})` : ""}</td><td>{p.collected_by_name}</td><td className="num">{money(p.allocations.find((a: any) => a.document_id === inv.id)?.amount || p.amount)}</td></tr>)}</tbody></table>}
          {pays.data?.rep_collections?.length > 0 && <><h6 className="fs-13 mt-3">Rep collections</h6><table className="table table-sm fs-12"><thead className="table-light"><tr><th>Collection</th><th>Date</th><th>Rep</th><th>Status</th><th className="num">Amount</th></tr></thead><tbody>{pays.data.rep_collections.map((c: any) => <tr key={c.id}><td>{c.number}</td><td>{date(c.date)}</td><td>{c.rep_name}</td><td><StatusBadge status={c.status} /></td><td className="num">{money(c.allocations.find((a: any) => a.invoice === inv.id)?.amount || c.amount)}</td></tr>)}</tbody></table></>}
        </div>) }]} />
      {fbrView && <FbrDataModal invoiceId={inv.id} number={inv.number} onClose={() => setFbrView(false)} />}
      <Modal open={advAsk === "pays"} size="sm" title={labelCase("customer pays tax to FBR")} onClose={() => setAdvAsk("")}
        footer={<><button className="btn btn-light" onClick={() => setAdvAsk("")}>Cancel</button><button className="btn btn-primary" disabled={!!busy} onClick={async () => { await run("advance-tax-by-customer", { reference: cpr }, { success: `${inv.number}: ${money(inv.advance_tax_left)} advance income tax paid to FBR by ${inv.customer_name}` }); setAdvAsk(""); }}>{labelCase("confirm")}</button></>}>
        <p className="mb-2">{inv.customer_name} pays the {money(inv.advance_tax_left)} advance income tax of {inv.number} to FBR himself. It comes off what {inv.customer_name} owes you, and off what you pay FBR.</p>
        <Field label={labelCase("CPR no.")}><input className="form-control" maxLength={100} value={cpr} onChange={(e) => setCpr(e.target.value)} /></Field>
      </Modal>
      <ConfirmDialog open={advAsk === "back"} title={labelCase("tax back on bill")} confirmText={labelCase("confirm")} message={`${inv.customer_name} owes the ${money(inv.advance_tax_by_customer)} advance income tax of ${inv.number} to you again, and you pay it to FBR.`} onClose={() => setAdvAsk("")} onConfirm={async () => { await run("advance-tax-back", {}, { success: `${inv.number}: advance income tax back on the bill` }); setAdvAsk(""); }} />
      <ConfirmDialog open={reopen} title="Reopen to edit" withReason confirmText="Reopen invoice" message="Everything this invoice booked — its posting, COGS, manufacturer claims and their net-offs — is reversed and it returns to Draft. Edit the figures, then Post to ledger again and the books are rebuilt from the corrected invoice. Receipts must be removed before reopening." onClose={() => setReopen(false)} onConfirm={async (r) => { await run("reopen", { reason: r }, { success: "Back to draft — edit and post again" }); setReopen(false); nav(`/app/sales/invoices/${inv.id}/edit`); }} />
    </>
  );
}


/** What the edit page starts from: each line as the invoice holds it, in the price as quoted (TP) where it has one. */
function editState(inv: any) {
  const within = (useAuth.getState().me as any)?.tenant?.settings?.tp_includes_tax !== false;
  return {
    due_date: inv.due_date || "", notes: inv.notes || "", date: inv.date || "",
    lines: (inv.lines || []).map((l: any) => ({
      id: l.id, key: l.id, description: l.description, qty: String(Number(l.qty)), qty_was: Number(l.qty),
      disc_was: Number(l.tp != null && !inv.force_tax_type ? l.tp_discount : l.discount_amount), within: within && l.tp != null,
      unit_price: String(l.tp != null ? l.tp : l.unit_price), discount_amount: String(Math.round(Number(l.tp != null && !inv.force_tax_type ? l.tp_discount : l.discount_amount) * 100) / 100),
      tax_pct: l.tax_pct_override == null ? "" : String(Number(l.tax_pct_override)), fbr_rate: l.fbr_rate || "",
      others: { fed: l.product_fed_rate, extra: l.product_extra_tax_rate, further: l.product_further_tax_rate, wht: l.product_wht_rate },
    })),
  };
}

/**
 * Edit an invoice on a page of its own (owner, 8 Nov 2026: "make this page full not modal"). The price, the product's own
 * discount % and the tax % come from the product, so they are shown, not edited (owner, 8 Nov 2026). A draft changes its
 * date, quantities, discount and items; the delivery note, stock and order follow on Save, and delivered goods keep their
 * quantities (a return is a credit note). A posted invoice changes only its due date and notes.
 */
export function InvoiceEditPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const qc = useQueryClient();
  const q = useDoc("/api/v1/invoices", id);
  const [edit, setEdit] = useState<any>(null);
  const [saving, setSaving] = useState(false);
  const inv = q.data;
  useEffect(() => { if (inv && !edit) setEdit(editState(inv)); }, [inv]);
  if (q.isLoading || !inv || !edit) return <Spinner />;
  const draft = inv.status === "draft";
  const back = `/app/sales/invoices/${inv.id}`;
  const save = async () => {
    setSaving(true);
    try {
      const body: any = { due_date: edit.due_date || null, notes: edit.notes };
      if (draft) {
        body.date = edit.date || undefined;
        body.lines = edit.lines.filter((l: any) => !(l.isNew && l.removed)).map((l: any) => l.isNew
          ? { variant: l.variant, qty: l.qty }
          : l.removed ? { id: l.id, remove: true }
          : { id: l.id, qty: l.qty, discount_amount: l.discount_amount });
      }
      await api.patch(`/api/v1/invoices/${inv.id}`, body);
      toast.success("Invoice updated");
      qc.invalidateQueries({ queryKey: ["doc", "/api/v1/invoices", inv.id] });
      qc.invalidateQueries({ queryKey: ["list", "/api/v1/invoices"] });
      nav(back);
    } catch (e: any) {
      toast.error(e.message);
    } finally {
      setSaving(false);
    }
  };
  /* live figures, mirroring update_draft: Taxable = qty × rate − discount; on a tax invoice GST is the FBR engine's (or the
     line's own GST Rate), Line Total = Taxable + GST. PREVIEW — the server recomputes on Save. */
  const taxed = Boolean(inv.force_tax_type);
  const delivered = /^(delivered|partially delivered|returned)$/i.test(inv.delivery_status || "");
  const fig = edit.lines.map((l: any) => {
    if (l.removed) return { gross: 0, disc: 0, taxable: 0, gst: null, total: 0 };
    const gross = Math.round(Number(l.qty) * Number(l.unit_price || 0) * 10000) / 10000;
    const disc = Math.max(0, l.isNew ? gross * Number(inv.discount_pct || 0) / 100 : Number(l.discount_amount || 0));
    const taxable = gross - disc;
    if (taxed && l.within) {
      // the discount here is off the price without tax (owner, 5 Nov 2026), as the server reads what is typed
      const tp = Number(l.unit_price || 0), args = { rate: l.fbr_rate, overridePct: l.tax_pct, others: l.others }, unit = exTaxUnit(tp, args);
      const w = lineWithinTp({ ...args, tp, qty: Number(l.qty), discTp: l.isNew ? disc : unit ? (disc * tp) / unit : 0 });
      return { gross: w.gross, disc: w.disc, taxable: w.taxable, gst: w.gst, total: w.taxable + (w.gst?.amount || 0) + (w.gst?.other || 0) };
    }
    const gst = taxed ? fbrLineTax({ rate: l.fbr_rate, taxable, qty: Number(l.qty), overridePct: l.tax_pct, others: l.others }) : null;
    return { gross, disc, taxable, gst, total: taxable + (gst?.amount || 0) + (gst?.other || 0) };
  });
  const sum = (f: (x: any) => number) => fig.reduce((a: number, x: any) => a + f(x), 0);
  const gross = sum((x) => x.gross), disc = sum((x) => x.disc), net = sum((x) => x.taxable), tax = sum((x) => x.gst?.amount || 0);
  const showOther = taxed && sum((x) => x.gst?.other || 0) > 0;
  const span = taxed ? 6 + (showOther ? 1 : 0) : 4;
  const set = (i: number, patch: any) => { const ls = [...edit.lines]; ls[i] = { ...ls[i], ...patch }; setEdit({ ...edit, lines: ls }); };
  // a changed quantity carries its discount along (the discount itself is not typed here, owner 14 Nov 2026)
  const setQty = (i: number, v: string) => { const l = edit.lines[i]; set(i, { qty: v, ...(!l.isNew && !l.disc_typed && l.qty_was ? { discount_amount: String(Math.round(l.disc_was * Number(v || 0) / l.qty_was * 100) / 100) } : {}) }); };
  const addItem = async (v: any) => {
    let price = v.sale_price;
    try { price = (await api.get(`/api/v1/variants/${v.id}/price`, { customer: inv.customer })).unit_price; } catch { /* list price */ }
    // functional: the price fetch is async, and whatever was typed meanwhile must survive
    setEdit((cur: any) => cur && { ...cur, lines: [...cur.lines, { key: `new-${Date.now()}`, isNew: true, variant: v.id, description: v.name, qty: "1", unit_price: String(price ?? ""), discount_amount: "0", tax_pct: "",
      fbr_rate: v.tax_rate || "", others: { fed: v.fbr_fed_rate, extra: v.fbr_extra_tax_rate, further: v.fbr_further_tax_rate, wht: v.fbr_wht_rate } }] });
  };
  return (
    <>
      <PageHeader title={`Edit ${inv.number}`} badge={<StatusBadge status={inv.status} />} crumbs={[{ label: "Invoices", to: "/app/sales/invoices" }, { label: inv.number, to: back }, { label: "Edit" }]} />
      <div className="card mb-3"><div className="card-body"><div className="row">
        {draft && <Field label="Invoice date" col="col-md-3"><DateInput className="form-control" value={edit.date} onChange={(e) => setEdit({ ...edit, date: e.target.value })} /></Field>}
        <Field label="Due date" col="col-md-3"><DateInput className="form-control" value={edit.due_date} onChange={(e) => setEdit({ ...edit, due_date: e.target.value })} /></Field>
        <Field label="Notes on the invoice" col={draft ? "col-md-6" : "col-md-9"}><textarea className="form-control" rows={2} value={edit.notes} onChange={(e) => setEdit({ ...edit, notes: e.target.value })} /></Field>
      </div></div></div>
      {draft && <div className="card mb-3"><div className="card-header"><strong>Lines</strong></div><div className="card-body">
        <div className="table-responsive"><table className="table table-sm align-middle mb-1">
          <thead className="table-light"><tr><th>Item</th><th className="num" style={{ width: 100 }}>Qty</th><th className="num" style={{ width: 120 }}>Rate</th><th className="num" style={{ width: 140 }}>Discount</th>{taxed && <th className="num" style={{ width: 120 }}>Taxable</th>}{taxed && <th className="num" style={{ width: 110 }}>GST</th>}{showOther && <th className="num" style={{ width: 110 }}>Other Tax</th>}<th className="num" style={{ width: 130 }}>{taxed ? "Line Total" : "Amount"}</th><th style={{ width: 40 }} /></tr></thead>
          <tbody>{edit.lines.map((l: any, i: number) => (
            l.removed ? null : <tr key={l.key}>
              <td>{l.description}</td>
              <td><input type="number" step="any" min="0" className="form-control form-control-sm text-end" value={l.qty} disabled={delivered && !l.isNew} onChange={(e) => setQty(i, e.target.value)} /></td>
              <td className="num">{money(l.unit_price)}</td>
              {/* the discount comes from the order and the customer, not typed here (owner, 14 Nov 2026); a changed qty carries its share */}
              <td className="num">{money(fig[i].disc)}</td>
              {taxed && <td className="num">{money(fig[i].taxable)}</td>}
              {taxed && <td className="num">{fig[i].gst?.label ? <>{money(fig[i].gst.amount)}<div className="text-muted fs-11">{fig[i].gst.label}</div></> : <span className="text-warning">—</span>}</td>}
              {showOther && <td className="num">{fig[i].gst?.other ? <>{money(fig[i].gst.other)}<div className="text-muted fs-11">{otherTaxLabel(l.others || {})}</div></> : "—"}</td>}
              <td className="num fw-medium">{money(taxed ? fig[i].total : fig[i].gross)}</td>
              <td>{!(delivered && !l.isNew) && <button type="button" className="btn btn-sm btn-outline-danger" title="Take this item off" onClick={() => set(i, { removed: true })}><i className="ti ti-x" /></button>}</td>
            </tr>))}</tbody>
          <tfoot>{taxed ? <TaxFooterRows span={span} trail={1} sub={gross} discount={disc} discountPct={inv.discount_pct} net={net} gst={tax} gstPct={gstPctOfLabels(fig.map((x: any) => x.gst?.label))}
              fed={sum((x) => x.gst?.fed || 0)} extra={sum((x) => x.gst?.extra || 0)} further={sum((x) => x.gst?.further || 0)} wht={sum((x) => x.gst?.wht || 0)} advanceRate={inv.customer_advance_tax_rate} /> : <PlainFooterRows span={span} trail={1} sub={gross} discount={disc} discountPct={inv.discount_pct} />}</tfoot>
        </table></div>
        {!delivered && <div style={{ maxWidth: 420 }}><EntitySelect endpoint="/api/v1/variants" query={{ is_active: true }} value={null} size="sm" placeholder="Add an item…" onChange={() => {}} onSelectRaw={addItem} mapOption={(v: any) => ({ id: v.id, label: v.name, sub: v.sku })} /></div>}
      </div></div>}
      <div className="d-flex justify-content-end gap-2 mb-4">
        <Link to={back} className="btn btn-light">Cancel</Link>
        <button className="btn btn-primary" disabled={saving} onClick={save}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </>
  );
}

/** New invoice = invoice an order that has issued/delivered goods not yet invoiced — that is where invoices
 * come from in this flow. The button appears for anyone whose role holds the Invoices "Add" switch. */
/**
 * One order line as the invoice will bill it — mirrors InvoiceService.from_delivery_note(basis="loaded"): the
 * ISSUED qty, free goods taken out pro rata, the order line's discount + scheme scaled by the same ratio, and a
 * changed Discount % re-applied the way set_discount does (gross × (% + the product's own %)). With the tax
 * switch on, GST is the FBR engine's (fbrLineTax). PREVIEW only — the server computes the real invoice.
 */
function billedLine(l: any, applyTax: boolean, newPct: number | null, within = false) {
  const r4 = (n: number) => Math.round(n * 10000) / 10000;
  const issued = Number(l.qty_dispatched) || Number(l.qty_delivered) || 0;
  const ordered = (Number(l.qty_ordered) || 0) + (Number(l.free_qty) || 0);
  const ratio = ordered ? issued / ordered : 0;
  const free = Math.min((Number(l.free_qty) || 0) * ratio, issued);
  const paid = issued - free;
  const gross = r4(paid * (Number(l.unit_price) || 0));
  const disc = newPct === null
    ? r4(((Number(l.discount_amount) || 0) + (Number(l.scheme_discount) || 0)) * ratio)
    : r4(gross * (newPct + (Number(l.product_discount_pct) || 0)) / 100);
  const taxable = gross - disc;
  const others = { fed: l.product_fed_rate, extra: l.product_extra_tax_rate, further: l.product_further_tax_rate, wht: l.product_wht_rate };
  if (applyTax && within) {
    // the TP includes the tax: the price before tax is worked back from it, as the saved invoice will (owner, 1 Nov 2026)
    const w = lineWithinTp({ rate: l.product_fbr_rate, others, tp: Number(l.unit_price) || 0, qty: paid, discTp: disc });
    return { issued, unit: w.unit, gross: w.gross, disc: w.disc, taxable: w.taxable, gst: w.gst, others, total: w.taxable + (w.gst?.amount || 0) + (w.gst?.other || 0) };
  }
  const gst = applyTax ? fbrLineTax({ rate: l.product_fbr_rate, taxable, qty: paid, others }) : null;
  return { issued, unit: Number(l.unit_price) || 0, gross, disc, taxable, gst, others, total: taxable + (gst?.amount || 0) + (gst?.other || 0) };
}

export function InvoiceCreatePage() {
  const nav = useNavigate();
  const [sp] = useSearchParams();
  const page = usePage("invoices");
  const [order, setOrder] = useState<string | null>(sp.get("order"));
  const [busy, setBusy] = useState(false);
  const [applyTax, setApplyTax] = useState(false);
  const [taxPct, setTaxPct] = useState("");
  const [discOverride, setDiscOverride] = useState<string>("");
  const detail = useDoc("/api/v1/sales-orders", order || undefined);
  // the order may have asked for a tax invoice when it was taken — seed the switch from it (still changeable here)
  useEffect(() => { if (detail.data) setApplyTax(Boolean(detail.data.charge_tax)); }, [detail.data?.id]);
  const uninvoiced = (detail.data?.delivery_notes || []).filter((d: any) => !d.invoiced);
  // the % the invoice will carry: the order's own (seeded from the customer) unless changed right here
  const effDisc = discOverride !== "" ? discOverride : detail.data?.discount_pct != null ? String(Number(detail.data.discount_pct)) : "";
  const create = async (post: boolean) => {
    setBusy(true);
    try {
      // apply_tax is sent BOTH ways: absent means "follow the order's own flag", so unticking the
      // seeded switch must say false out loud or a flagged order gets taxed anyway (audit, 26 Oct 2026)
      const r = await api.post(`/api/v1/sales-orders/${order}/invoice`, { ...(effDisc === "" ? {} : { discount_pct: effDisc }), apply_tax: applyTax, post }, true);
      const made = Array.isArray(r) ? r : [r];
      const what = made.length > 1 ? `${made.length} invoices` : made[0]?.number || "Invoice";
      toast.success(post ? `${what} posted to the ledger` : `${what} saved as draft — review, then post`);
      nav(made[0] ? `/app/sales/invoices/${made[0].id}` : "/app/sales/invoices");
    } catch (e: any) { toast.error(e.message); } finally { setBusy(false); }
  };
  return (
    <>
      <PageHeader title="New invoice" crumbs={[{ label: "Invoices", to: "/app/sales/invoices" }, { label: "New" }]} />
      <div className="card mb-3"><div className="card-body">
        <div className="row">
          <Field label="Sales order *" col="col-md-5"><EntitySelect endpoint="/api/v1/sales-orders" query={{ uninvoiced: 1 }} value={order} onChange={(v) => { setOrder(v); setDiscOverride(""); setApplyTax(false); }} mapOption={(o: any) => ({ id: o.id, label: o.number, sub: `${o.customer_name} · ${money(o.total)} · ${o.status.replace(/_/g, " ")}` })} placeholder="search order…" /></Field>
          {order && page.can("discount") && <Field label="Discount %" col="col-md-3"><DiscountPctSelect value={effDisc} onChange={setDiscOverride} /></Field>}
          {order && page.can("discount") && <Field label="Tax" col="col-md-3"><div className="form-check form-switch mt-2"><input className="form-check-input" type="checkbox" id="chg-tax" checked={applyTax} onChange={(e) => setApplyTax(e.target.checked)} /><label className="form-check-label fs-13" htmlFor="chg-tax">Charge tax — each item at its FBR rate (from its HS classification); unclassified items carry none</label></div></Field>}
        </div>
        {order && detail.data && (
          uninvoiced.length
            ? <>
                <div className="fs-13 mb-2">Billing <strong>{detail.data.customer_name}</strong> for {uninvoiced.length} delivery note(s): {uninvoiced.map((d: any) => d.number).join(", ")}{applyTax && <span className="badge bg-success-light text-success ms-2"><i className="ti ti-percentage me-1" />Tax invoice — FBR rates</span>}</div>
                {(() => {
                  // the invoice carries the order's % unless it is changed here, and only a change re-prices the discount
                  const orderPct = detail.data.discount_pct != null ? Number(detail.data.discount_pct) : null;
                  const newPct = discOverride !== "" && Number(discOverride) !== orderPct ? Number(discOverride) : null;
                  const within = (useAuth.getState().me as any)?.tenant?.settings?.tp_includes_tax !== false;
                  const rows = (detail.data.lines || []).map((l: any) => ({ l, b: billedLine(l, applyTax, newPct, within) })).filter((r: any) => r.b.issued > 0);
                  const sum = (f: (b: any) => number) => rows.reduce((a: number, r: any) => a + f(r.b), 0);
                  const gross = sum((b) => b.gross), disc = sum((b) => b.disc), net = sum((b) => b.taxable), tax = sum((b) => b.gst?.amount || 0);
                  const showOther = applyTax && sum((b) => b.gst?.other || 0) > 0;
                  const span = applyTax ? 8 + (showOther ? 1 : 0) : 5;
                  /* the tax-invoice face, as on the order and the printed invoice (owner, 26 Oct 2026): Disc is the
                     line's whole discount, Taxable = what the GST is computed on, Total = Taxable + GST */
                  return <table className="table table-sm fs-12 mb-0">
                    <thead className="table-light"><tr><th>#</th><th>Item</th><th className="num">Ordered</th><th className="num">Issued</th><th className="num">Rate</th>{applyTax && <><th className="num">Disc</th><th className="num">Taxable</th><th className="num">GST</th></>}{showOther && <th className="num" title="FED + Extra Tax + Further Tax">Other Tax</th>}<th className="num">{applyTax ? "Line Total" : "Amount"}</th></tr></thead>
                    <tbody>{rows.map(({ l, b }: any, i: number) => <tr key={l.id}>
                      <td>{i + 1}</td>
                      <td>{l.variant_name}<div className="text-muted fs-11">{l.variant_sku}{applyTax && l.hs_code ? ` · HS ${l.hs_code}` : ""}</div></td>
                      <td className="num">{qty(l.qty_ordered)}</td><td className="num">{qty(b.issued)}</td><td className="num">{money(b.unit)}</td>
                      {applyTax && <><td className="num">{b.disc > 0.004 ? money(b.disc) : "—"}</td><td className="num">{money(b.taxable)}</td><td className="num">{b.gst?.label ? <>{money(b.gst.amount)}<div className="text-muted fs-11">{b.gst.label}</div></> : <span className="text-warning" title="No FBR rate — this item carries no GST; classify it on the product's FBR card (HS code → rate)">—</span>}</td></>}
                      {showOther && <td className="num">{b.gst?.other ? <>{money(b.gst.other)}<div className="text-muted fs-11">{otherTaxLabel(b.others)}</div></> : "—"}</td>}
                      <td className="num fw-medium">{money(applyTax ? b.total : b.gross)}</td>
                    </tr>)}</tbody>
                    <tfoot>
                      {applyTax ? <TaxFooterRows span={span} sub={gross} discount={disc} discountPct={effDisc} net={net} gst={tax} gstPct={gstPctOfLabels(rows.map((r: any) => r.b.gst?.label))}
                          fed={sum((b) => b.gst?.fed || 0)} extra={sum((b) => b.gst?.extra || 0)} further={sum((b) => b.gst?.further || 0)} wht={sum((b) => b.gst?.wht || 0)} advanceRate={detail.data.customer_advance_tax_rate} /> : <PlainFooterRows span={span} sub={gross} discount={disc} discountPct={effDisc} />}
                    </tfoot></table>;
                })()}
              </>
            : <div className="fs-13 text-warning">Every delivery on this order is already invoiced — it will not be offered again.</div>
        )}
      </div></div>
      {/* owner, 14 Nov 2026: this page already shows every figure, so its main button posts the invoice to the ledger;
          Save as draft stays for an invoice to be edited line by line first (the 27 Oct draft step) */}
      <div className="d-flex gap-2 justify-content-end">
        <button className="btn btn-primary" disabled={!order || busy || (detail.data && !uninvoiced.length)} onClick={() => create(true)}><i className="ti ti-check me-1" />Create &amp; post</button>
        <button className="btn btn-outline-primary" disabled={!order || busy || (detail.data && !uninvoiced.length)} onClick={() => create(false)}><i className="ti ti-device-floppy me-1" />Save as draft</button>
        <button className="btn btn-light" onClick={() => nav(-1)}>Cancel</button>
      </div>
    </>
  );
}

export function CreditNotesPage() {
  const { can } = usePerms();
  const cols: Column<any>[] = [
    { key: "number", header: "Credit note #", render: (c) => <span className="fw-semibold text-dark">{c.number}</span> },
    { key: "date", header: "Date", render: (c) => date(c.date) }, { key: "customer_name", header: "Customer" }, { key: "invoice_number", header: "Invoice" }, { key: "reason", header: "Reason", render: (c) => <ShortText text={c.reason} /> },
    { key: "total", header: "Total", num: true, render: (c) => money(c.total) }, { key: "status", header: "Status", render: (c) => <StatusBadge status={c.status} /> },
  ];
  return <ListPage title="Credit notes & sales returns" page="credit_notes" endpoint="/api/v1/credit-notes" columns={cols} rowLink={(c) => `/app/sales/credit-notes/${c.id}`} createTo="/app/sales/credit-notes/new" createLabel="New credit note" defaultOrdering="-date" filters={[{ name: "status", label: "Status", type: "select", options: ["draft", "posted", "cancelled"].map((s) => ({ value: s, label: s })) }]} />;
}

export function CreditNoteDetailPage() {
  const { id } = useParams();
  const { can, isOwner } = usePerms();
  const [deleting, setDeleting] = useState(false);
  const q = useDoc("/api/v1/credit-notes", id);
  const { run, busy } = useAction("/api/v1/credit-notes", id);
  const nav = useNavigate();
  if (q.isLoading) return <Spinner />;
  const cn = q.data;
  if (!cn) return null;
  return (
    <>
      <PageHeader title={cn.number} badge={<StatusBadge status={cn.status} />} crumbs={[{ label: "Credit notes", to: "/app/sales/credit-notes" }, { label: cn.number }]} actions={cn.status === "draft" && <>
        {pageRights("credit_notes").add && <button className="btn btn-success" disabled={!!busy} onClick={() => run("post", {}, { success: "Credit note posted" })}><i className="ti ti-check me-1" />Post</button>}
        {pageRights("credit_notes").delete && <button className="btn btn-outline-danger" disabled={!!busy} onClick={async () => {
          if (!window.confirm(`Delete the draft ${cn.number}? It moved no stock and booked nothing.`)) return;
          try { await api.delete(`/api/v1/credit-notes/${cn.id}`); toast.success("Draft deleted"); nav("/app/sales/credit-notes"); } catch (e: any) { toast.error(e.message); }
        }}><i className="ti ti-trash me-1" />Delete draft</button>}
      </> || cn.status === "posted" && (isOwner || can("sales.delete_posted_credit_note")) && <button className="btn btn-outline-danger" disabled={!!busy} onClick={() => setDeleting(true)}><i className="ti ti-trash me-1" />Delete</button>} />
      {/* a posted return deleted with everything it did (owner, 12 Nov 2026) */}
      <ConfirmDialog open={deleting} title={`Delete ${cn.number}?`} withReason danger confirmText="Delete credit note" onClose={() => setDeleting(false)}
        message={`Its credit comes off ${cn.invoice_number || "the invoices it settled"}, the goods it took back leave stock again, and its accounting entries and stock movements are deleted.${cn.delivery_note_number ? ` It was made at the stop of ${cn.delivery_note_number}: that stop goes back to Delivered.` : ""}`}
        onConfirm={async (r) => {
          try { await api.delete(`/api/v1/credit-notes/${cn.id}?reason=${encodeURIComponent(r || "")}`); toast.success(`${cn.number} deleted`); nav("/app/sales/credit-notes"); }
          catch (e: any) { toast.error(e.message); } finally { setDeleting(false); }
        }} />
      <div className="card mb-3"><div className="card-body">
        <div className="row g-3 mb-3"><InfoItem label="Customer"><Link to={`/app/customers/${cn.customer}`}>{cn.customer_name}</Link></InfoItem><InfoItem label="Invoice">{cn.invoice_number ? <Link to={`/app/sales/invoices/${cn.invoice}`}>{cn.invoice_number}</Link> : "—"}</InfoItem>{cn.delivery_note && <InfoItem label="Delivery note"><Link to={`/app/delivery/notes/${cn.delivery_note}`}>{cn.delivery_note_number}</Link></InfoItem>}<InfoItem label="Date">{date(cn.date)}</InfoItem><InfoItem label="Reason">{cn.reason || "—"}</InfoItem></div>
        {(() => {
          /* a credit note against a tax invoice credits its tax back, so it reads like one: Taxable → GST → Line Total */
          const taxTotal = (Number(cn.tax1_total) || 0) + (Number(cn.tax2_total) || 0);
          const otherOf = (l: any) => (Number(l.fed_amount) || 0) + (Number(l.extra_tax_amount) || 0) + (Number(l.further_tax_amount) || 0);
          const showOther = cn.lines.some((l: any) => otherOf(l) > 0);
          const taxed = taxTotal > 0 || showOther || Number(cn.wht_total) > 0;
          const span = (taxed ? 8 : 6) + (showOther ? 1 : 0);
          return <table className="table table-sm fs-12 mb-0"><thead className="table-light"><tr><th>Item</th><th className="num">Qty</th><th className="num">Price</th><th>Restock</th><th>Condition</th><th>Reason</th>{taxed && <><th className="num">Taxable</th><th className="num">GST</th></>}{showOther && <th className="num" title="FED + Extra Tax + Further Tax">Other Tax</th>}<th className="num">{taxed ? "Line Total" : "Total"}</th></tr></thead>
            <tbody>{cn.lines.map((l: any) => { const t = (Number(l.tax1_amount) || 0) + (Number(l.tax2_amount) || 0); return <tr key={l.id}><td>{l.variant_name}<div className="text-muted fs-11">{l.variant_sku}</div></td><td className="num">{qty(l.qty)}</td><td className="num">{money(l.unit_price)}</td><td>{l.stock_back ? <span className="text-muted" title="Refused at the door or the order was cancelled — the goods were already back">already back</span> : l.restock ? "yes" : "no"}</td><td>{l.condition}</td><td>{l.reason}</td>{taxed && <><td className="num">{money(Number(l.line_total) - t - otherOf(l))}</td><td className="num">{t ? <>{money(t)}{Number(l.tax1_rate) > 0 && <div className="text-muted fs-11">{Number(l.tax1_rate)}%</div>}</> : "—"}</td></>}{showOther && <td className="num">{otherOf(l) ? money(otherOf(l)) : "—"}</td>}<td className="num">{money(l.line_total)}</td></tr>; })}</tbody>
            <tfoot>{taxed ? <TaxFooterRows span={span} sub={Number(cn.subtotal)} discount={Number(cn.discount) || 0} net={Number(cn.subtotal) - (Number(cn.discount) || 0)} gst={taxTotal} gstPct={gstPct(cn.lines.map((l: any) => l.tax1_rate))} fed={Number(cn.fed_total)} extra={Number(cn.extra_tax_total)}
                further={Number(cn.further_tax_total)} wht={Number(cn.wht_total)} advance={Number(cn.advance_tax_total || 0)} advanceRate={cn.advance_tax_rate} payableLabel="Total Credit" /> : <PlainFooterRows span={span} sub={Number(cn.subtotal)} discount={Number(cn.discount) || 0} payable={Number(cn.total)} advance={Number(cn.advance_tax_total || 0)} advanceRate={cn.advance_tax_rate} payableLabel="Total Credit" hideZeroDiscount />}</tfoot></table>;
        })()}
      </div></div>
      {cn.status === "posted" && <CustomerCreditCard cn={cn} onDone={() => q.refetch()} />}
      <DocTabs model="CreditNote" id={cn.id} showMovements />
    </>
  );
}

/** Where a posted return's credit went — its invoice, other invoices, refunds — and what is left to use or refund. */
function CustomerCreditCard({ cn, onDone }: { cn: any; onDone: () => void }) {
  const [choice, setChoice] = useState<CreditChoice>(emptyCreditChoice("refund"));
  const [busy, setBusy] = useState(false);
  const left = Number(cn.available_credit) || 0;
  const may = pageRights("credit_notes").add;
  const go = async () => {
    const body: any = creditBody(choice);
    if (body.choice === "keep") return;
    setBusy(true);
    try {
      if (body.choice === "refund") await api.post(`/api/v1/credit-notes/${cn.id}/refund`, body.refund);
      else await api.post(`/api/v1/credit-notes/${cn.id}/apply`, { allocations: body.apply });
      toast.success(body.choice === "refund" ? "Refund recorded" : "Credit used on the invoice");
      setChoice(emptyCreditChoice("refund"));
      onDone();
    } catch (e: any) { toast.error(e.message); } finally { setBusy(false); }
  };
  return (
    <div className="card mb-3"><div className="card-body">
      <div className="row g-3 mb-2">
        <InfoItem label="Credit">{money(cn.total)}</InfoItem>
        <InfoItem label="Settled invoices">{money(cn.applied_amount)}{(cn.applications || []).map((a: any, i: number) => <div key={i} className="fs-12"><Link to={`/app/sales/invoices/${a.invoice}`}>{a.invoice_number}</Link> {money(a.amount)}</div>)}</InfoItem>
        <InfoItem label="Refunded">{money(cn.refunded_amount)}{(cn.refunds || []).map((r: any) => <div key={r.id} className="fs-12"><Link to={`/app/accounting/payments/${r.id}`}>{r.number}</Link> {money(r.amount)} · {r.method.replace("_", " ")}</div>)}</InfoItem>
        <InfoItem label="Customer credit left"><span className={left > 0 ? "fw-bold text-success" : ""}>{money(left)}</span>{left > 0 && <div className="fs-12 text-muted">used on their next invoice unless refunded or used now</div>}</InfoItem>
      </div>
      {left > 0 && may && <>
        <CreditOptions customer={cn.customer} exclude={cn.invoice} value={choice} onChange={setChoice} keepLabel={null} available={left} />
        <button className="btn btn-primary btn-sm mt-2" disabled={busy || (choice.choice === "apply" && !choice.apply.invoice)} onClick={go}>
          <i className={`ti ${choice.choice === "refund" ? "ti-cash" : "ti-file-invoice"} me-1`} />{choice.choice === "refund" ? "Record the refund" : "Use the credit"}
        </button>
      </>}
    </div></div>
  );
}

export function CreditNoteFormPage() {
  const [err, setErr] = useState<string | null>(null);
  const nav = useNavigate();
  const sp = new URLSearchParams(window.location.search);
  const invoiceId = sp.get("invoice");
  const [form, setForm] = useState<any>({ customer: null, invoice: invoiceId, warehouse: "", date: new Date().toISOString().slice(0, 10), reason: "", applied_to_invoice: true, notes: "" });
  const [lines, setLines] = useState<(EditLine & { restock?: boolean; condition?: string; reason?: string })[]>([]);
  const [credit, setCredit] = useState<CreditChoice>(emptyCreditChoice());
  // whichever way an invoice is chosen — the URL (from the invoice page) or the dropdown — its items load,
  // with their full quantities, ready to be trimmed, repriced or removed before issuing the credit note
  const inv = useDoc("/api/v1/invoices", form.invoice || undefined);
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const wh = useWarehouses();
  // restock targets are sellable warehouses — damaged/expired returns are routed to quarantine by the service
  const restockable = wh.rows.filter((w: any) => !["quarantine", "van"].includes(w.type));
  if (invoiceId && inv.isLoading && !loadedFor) return <Spinner />;
  if (form.invoice && inv.data && inv.data.id === form.invoice && loadedFor !== form.invoice) {
    setLoadedFor(form.invoice);
    setForm((f: any) => ({ ...f, customer: inv.data.customer }));
    // what the invoice charged per unit of each item, after its discount — a return credits exactly that (owner,
    // 30 Oct 2026); free units count, as the server counts them, so the preview and the credit agree
    const net: Record<string, { units: number; value: number }> = {};
    for (const il of inv.data.lines) {
      const n = net[il.variant] || (net[il.variant] = { units: 0, value: 0 });
      n.units += (Number(il.qty) || 0) + (Number(il.free_qty) || 0);
      n.value += (Number(il.qty) || 0) * (Number(il.unit_price) || 0) - (Number(il.discount_amount) || 0);
    }
    const unitNet = (v: string) => (net[v]?.units ? Math.round((net[v].value / net[v].units) * 10000) / 10000 : 0);
    setLines(inv.data.lines.map((l: any) => ({ key: l.id, variant: l.variant, variant_name: l.description, sku: l.variant_sku, qty: String((Number(l.qty) || 0) + (Number(l.free_qty) || 0)), unit_price: String(unitNet(l.variant)), batch: l.batch, restock: true, condition: "good", reason: "", extra: { fbr_others: { fed: l.product_fed_rate, extra: l.product_extra_tax_rate, further: l.product_further_tax_rate, wht: l.product_wht_rate } } })));
  }

  // a return against a tax invoice credits the tax the invoice CHARGED, per unit and per variant — mirrors
  // CreditNoteService.create; an item the invoice never carried takes the FBR rate when the invoice is switched on
  const invTaxed = Boolean(form.invoice && inv.data && (inv.data.force_tax_type || Number(inv.data.tax1_total) + Number(inv.data.tax2_total) > 0));
  const KEYS = ["t1", "t2", "fed", "extra", "further", "wht"] as const;
  const FIELD = { t1: "tax1_amount", t2: "tax2_amount", fed: "fed_amount", extra: "extra_tax_amount", further: "further_tax_amount", wht: "wht_amount" } as const;
  const perUnit: Record<string, Record<string, number>> = {};
  for (const il of (form.invoice && inv.data?.lines) || []) {
    const c = perUnit[il.variant] || (perUnit[il.variant] = { q: 0, t1: 0, t2: 0, fed: 0, extra: 0, further: 0, wht: 0 });
    c.q += (Number(il.qty) || 0) + (Number(il.free_qty) || 0);
    for (const k of KEYS) c[k] += Number(il[FIELD[k]]) || 0;
  }
  const creditTax = (l: EditLine, q: number, taxable: number): LineTax | null => {
    const c = l.variant ? perUnit[l.variant] : undefined;
    const r2 = (n: number) => Math.round(n * 100) / 100;
    if (c && c.q) {
      const u = (k: string) => r2((c[k] / c.q) * q);
      const fed = u("fed"), extra = u("extra"), further = u("further");
      return { label: "as invoiced", amount: u("t1") + u("t2"), fed, extra, further, wht: u("wht"), other: r2(fed + extra + further) };
    }
    if (inv.data?.force_tax_type) return fbrLineTax({ rate: l.extra?.fbr_rate, taxable, qty: q, others: l.extra?.fbr_others });
    return null;
  };
  const submit = async (post: boolean) => {
    const valid = lines.filter((l) => l.variant && Number(l.qty) > 0);
    if (!form.customer || !valid.length) return toast.error("Select a customer and at least one line with quantity");
    try {
      const r = await api.post("/api/v1/credit-notes", { ...form, warehouse: form.warehouse || null, post, settlement: post ? creditBody(credit) : undefined, lines: valid.map((l) => ({ variant: l.variant, batch: l.batch || null, qty: l.qty, unit_price: l.unit_price, restock: l.restock ?? true, condition: l.condition || "good", reason: l.reason || "" })) }, true);
      toast.success("Credit note created");
      nav(`/app/sales/credit-notes/${r.id}`);
    } catch (e: any) { setErr(e.message); toast.error(e.message); }
  };
  return (
    <>
      <PageHeader title="New credit note / sales return" crumbs={[{ label: "Credit notes", to: "/app/sales/credit-notes" }, { label: "New" }]} />
      <SaveError error={err} what="credit note" />
      <div className="card mb-3"><div className="card-body">
        <div className="row">
          <Field label="Customer *" col="col-md-4"><EntitySelect endpoint="/api/v1/customers" value={form.customer} onChange={(v) => setForm({ ...form, customer: v })} mapOption={(c) => ({ id: c.id, label: c.name, sub: c.code })} disabled={Boolean(form.invoice)} /></Field>
          <Field label="Against invoice" col="col-md-3"><EntitySelect endpoint="/api/v1/invoices" query={{ returnable: 1, customer: form.customer || undefined }} value={form.invoice} onChange={(v) => setForm({ ...form, invoice: v })} mapOption={(i) => ({ id: i.id, label: i.number, sub: `${i.customer_name} · balance ${money(i.balance)}` })} placeholder="optional" /></Field>
          <Field label="Restock to warehouse" col="col-md-2"><select className="form-select" value={form.warehouse || wh.defaultId || ""} onChange={(e) => setForm({ ...form, warehouse: e.target.value })}>{!restockable.length && <option value="">—</option>}{restockable.map((w: any) => <option key={w.id} value={w.id}>{w.name}{w.is_default ? " (default)" : ""}</option>)}</select></Field>
          <Field label="Date" col="col-md-2"><DateInput className="form-control" value={form.date} onChange={(e) => setForm({ ...form, date: e.target.value })} /></Field>
          <Field label="Reason" col="col-md-6"><input className="form-control" value={form.reason} onChange={(e) => setForm({ ...form, reason: e.target.value })} placeholder="e.g. damaged in transit, wrong shade" /></Field>
          <Field label="Notes" col="col-md-3"><input className="form-control" value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} placeholder="optional" /></Field>
          <Field label=" " col="col-md-3"><div className="form-check form-check-md mt-2"><input className="form-check-input" type="checkbox" id="applied" checked={form.applied_to_invoice} onChange={(e) => setForm({ ...form, applied_to_invoice: e.target.checked })} /><label htmlFor="applied" className="form-check-label">Apply to the invoice balance</label></div></Field>
        </div>
        {!form.invoice && <div className="alert alert-info py-2 fs-12 mb-2"><i className="ti ti-info-circle me-1" />No invoice selected — this is a <strong>blind return</strong>: add the returned items below. Use it when the goods weren't sold on a traceable invoice. Good stock goes back on hand; broken or expired stock is written off.</div>}
        <LinesEditor lines={lines} onChange={setLines as any} showDiscount={false} chargeTax={invTaxed} lineTax={creditTax} payableLabel="Total Credit" discountless advanceRate={inv.data?.advance_tax_rate} />
        {lines.length > 0 && <div className="table-responsive mt-2"><table className="table table-sm fs-12"><thead className="table-light"><tr><th>Item</th><th>Restock?</th><th>Condition</th><th>Line reason</th></tr></thead><tbody>{lines.map((l) => <tr key={l.key}><td>{l.variant_name || "—"}</td><td><input type="checkbox" className="form-check-input" checked={(l.condition || "good") === "good" ? (l.restock ?? true) : false} disabled={(l.condition || "good") !== "good"} title={(l.condition || "good") !== "good" ? "Broken or expired goods are written off, not put back in stock" : ""} onChange={(e) => setLines(lines.map((x) => (x.key === l.key ? { ...x, restock: e.target.checked } : x)))} /></td><td><select className="form-select form-select-sm" value={l.condition || "good"} onChange={(e) => setLines(lines.map((x) => (x.key === l.key ? { ...x, condition: e.target.value, restock: e.target.value === "good" } : x)))}><option value="good">good</option><option value="damaged">damaged</option><option value="expired">expired</option></select></td><td><input className="form-control form-control-sm" value={l.reason || ""} onChange={(e) => setLines(lines.map((x) => (x.key === l.key ? { ...x, reason: e.target.value } : x)))} /></td></tr>)}</tbody></table></div>}
      </div></div>
      {form.customer && (!form.invoice || Number(inv.data?.paid_amount) > 0) && <div className="card mb-3"><div className="card-body">
        <h6 className="fs-13 mb-2">Money the customer is owed after this return</h6>
        <CreditOptions customer={form.customer} exclude={form.invoice} value={credit} onChange={setCredit} />
      </div></div>}
      <div className="d-flex gap-2 justify-content-end"><button className="btn btn-light" onClick={() => nav(-1)}>Cancel</button><button className="btn btn-outline-primary" onClick={() => submit(false)}>Save Draft</button><button className="btn btn-primary" onClick={() => submit(true)}>Issue Credit Note</button></div>
    </>
  );
}

export function RepCollectionsPage() {
  const qc = useQueryClient();
  const { can } = usePerms();
  const collectionsPage = usePage("rep_collections");
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState<any>({ rep: null, customer: null, amount: "", method: "cash", reference: "", notes: "" });
  const unsettled = useQuery({ queryKey: ["rep-unsettled"], queryFn: () => api.get("/api/v1/rep-collections/unsettled"), enabled: collectionsPage.can("settle") });
  const cols: Column<any>[] = [
    { key: "number", header: "#", render: (c) => <span className="fw-semibold text-dark">{c.number}</span> }, { key: "date", header: "Date", render: (c) => date(c.date) }, { key: "sales_person", header: "Sales person", fields: ["rep_name"], render: (i: any) => i.sales_person || i.rep_name || <span className="text-muted">—</span> }, { key: "customer_name", header: "Customer" },
    { key: "method", header: "Method", render: (c) => <>{c.method}{c.reference ? <div className="text-muted fs-11">{c.reference}</div> : null}</> }, { key: "allocations", header: "Invoices", render: (c) => c.allocations.map((a: any) => a.number).join(", ") || "advance" },
    { key: "amount", header: "Amount", num: true, render: (c) => money(c.amount) }, { key: "status", header: "Status", render: (c) => <><StatusBadge status={c.status} />{c.settlement_number && <div className="fs-11 text-muted">{c.settlement_number}</div>}</> },
  ];
  return (
    <>
      <ListPage title="Rep collections" page="rep_collections" endpoint="/api/v1/rep-collections" columns={cols} defaultOrdering="-date" filters={[{ name: "status", label: "Status", type: "select", options: [{ value: "held_by_rep", label: "Held by rep" }, { value: "settled", label: "Settled" }] }, { name: "rep", label: "Sale Person", type: "entity", endpoint: "/api/v1/supplier-reps", mapOption: (r) => ({ id: r.id, label: r.name }) }]}
        actions={<>{collectionsPage.can("settle") && <Link to="/app/sales/rep-settlements" className="btn btn-outline-primary"><i className="ti ti-cash-banknote me-1" />Settle</Link>}{collectionsPage.add && <button className="btn btn-primary" onClick={() => setOpen(true)}><i className="ti ti-plus me-1" />Record collection</button>}</>}
        stats={unsettled.data && <div className="row g-3 mb-3">{unsettled.data.by_rep.map((r: any) => <div className="col-6 col-md-3" key={r.rep_id}><StatCard label={`Cash with ${r.rep}`} value={money(r.total, 0)} icon="ti-user-dollar" color="warning" sub={`${r.count} unsettled collection(s)`} /></div>)}{!unsettled.data.by_rep.length && <div className="col-12"><Alert kind="success">No cash held by reps.</Alert></div>}</div>} />
      <Modal open={open} title="Record rep collection (on behalf of a rep)" onClose={() => setOpen(false)} size="md" footer={<><button className="btn btn-light" onClick={() => setOpen(false)}>Cancel</button><button className="btn btn-primary" onClick={async () => { try { await api.post("/api/v1/rep-collections", { ...form, gps: undefined }, true); toast.success("Collection recorded"); setOpen(false); qc.invalidateQueries({ queryKey: ["list", "/api/v1/rep-collections"] }); qc.invalidateQueries({ queryKey: ["rep-unsettled"] }); } catch (e: any) { toast.error(e.message); } }}>Record</button></>}>
        <Field label="Rep *"><EntitySelect endpoint="/api/v1/supplier-reps" query={{ is_active: true }} value={form.rep} onChange={(v) => setForm({ ...form, rep: v })} mapOption={(r) => ({ id: r.id, label: r.name, sub: r.supplier_name })} /></Field>
        <Field label="Customer *"><EntitySelect endpoint="/api/v1/customers" query={{ assigned_reps: form.rep || undefined }} value={form.customer} onChange={(v) => setForm({ ...form, customer: v })} mapOption={(c) => ({ id: c.id, label: c.name, sub: `${c.code} · outstanding ${money(c.outstanding)}` })} /></Field>
        <div className="row"><Field label="Amount *" col="col-6"><input type="number" step="0.01" className="form-control" value={form.amount} onChange={(e) => setForm({ ...form, amount: e.target.value })} /></Field><Field label="Method" col="col-6"><select className="form-select" value={form.method} onChange={(e) => setForm({ ...form, method: e.target.value })}><option value="cash">Cash</option><option value="cheque">Cheque</option><option value="online">Online</option></select></Field></div>
        <Field label="Reference"><input className="form-control" value={form.reference} onChange={(e) => setForm({ ...form, reference: e.target.value })} /></Field>
        <div className="form-text">Allocated to the customer's oldest open invoices (FIFO). The amount sits in Rep Cash Clearing until settled.</div>
      </Modal>
    </>
  );
}

export function RepSettlementsPage() {
  const qc = useQueryClient();
  const { can } = usePerms();
  const settlementsPage = usePage("rep_settlements");
  const [open, setOpen] = useState(false);
  const [rep, setRep] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [cashAccount, setCashAccount] = useState("");
  const unsettled = useQuery({ queryKey: ["rep-unsettled", rep], queryFn: () => api.get("/api/v1/rep-collections/unsettled", { rep: rep || undefined }), enabled: open });
  const cols: Column<any>[] = [
    { key: "number", header: "#", render: (s) => <span className="fw-semibold text-dark">{s.number}</span> }, { key: "date", header: "Date", render: (s) => date(s.date) }, { key: "sales_person", header: "Sales person", fields: ["rep_name"], render: (i: any) => i.sales_person || i.rep_name || <span className="text-muted">—</span> }, { key: "received_by_name", header: "Received by" },
    { key: "collection_numbers", header: "Collections", render: (s) => s.collection_numbers?.map((c: any) => `${c.number} (${c.customer})`).join(", ") }, { key: "amount", header: "Amount", num: true, render: (s) => money(s.amount) }, { key: "journal_number", header: "Journal" },
  ];
  const total = (unsettled.data?.collections || []).filter((c: any) => selected.includes(c.id)).reduce((s: number, c: any) => s + Number(c.amount), 0);
  return (
    <>
      <ListPage title="Rep settlements" page="rep_settlements" crumbs={[{ label: "Rep collections", to: "/app/sales/rep-collections" }, { label: "Settlements" }]} endpoint="/api/v1/rep-settlements" columns={cols} defaultOrdering="-date" actions={settlementsPage.add && <button className="btn btn-primary" onClick={() => setOpen(true)}><i className="ti ti-cash-banknote me-1" />Settle rep cash</button>} />
      <Modal open={open} title="Rep hands over cash" onClose={() => setOpen(false)} size="lg" footer={<><button className="btn btn-light" onClick={() => setOpen(false)}>Cancel</button><button className="btn btn-primary" disabled={!selected.length} onClick={async () => { if (!cashAccount) return toast.error("Pick where the money went — a cash or bank account"); const [kind, mid] = cashAccount.split(":"); try { await api.post("/api/v1/rep-settlements", { rep, collections: selected, cash_account: kind === "cash" ? mid : null, bank_account: kind === "bank" ? mid : null }, true); toast.success("Settlement recorded"); setOpen(false); setSelected([]); qc.invalidateQueries({ queryKey: ["list", "/api/v1/rep-settlements"] }); qc.invalidateQueries({ queryKey: ["rep-unsettled"] }); } catch (e: any) { toast.error(e.message); } }}>Settle {money(total)}</button></>}>
        <div className="row"><Field label="Rep *" col="col-md-6"><EntitySelect endpoint="/api/v1/supplier-reps" value={rep} onChange={(v) => { setRep(v); setSelected([]); }} mapOption={(r) => ({ id: r.id, label: r.name, sub: r.supplier_name })} /></Field><Field label="Deposit into *" col="col-md-6"><EntitySelect endpoint="/api/v1/accounting/payments/money-accounts" value={cashAccount || null} onChange={(v) => setCashAccount(v || "")} mapOption={(r: any) => r} placeholder="search bank or cash…" /></Field></div>
        {rep && <table className="table table-sm fs-12"><thead className="table-light"><tr><th><input type="checkbox" className="form-check-input" onChange={(e) => setSelected(e.target.checked ? (unsettled.data?.collections || []).map((c: any) => c.id) : [])} /></th><th>Collection</th><th>Date</th><th>Customer</th><th>Method</th><th className="num">Amount</th></tr></thead>
          <tbody>{(unsettled.data?.collections || []).map((c: any) => <tr key={c.id}><td><input type="checkbox" className="form-check-input" checked={selected.includes(c.id)} onChange={(e) => setSelected(e.target.checked ? [...selected, c.id] : selected.filter((x) => x !== c.id))} /></td><td>{c.number}</td><td>{date(c.date)}</td><td>{c.customer_name}</td><td>{c.method}</td><td className="num">{money(c.amount)}</td></tr>)}{unsettled.data && !unsettled.data.collections.length && <tr><td colSpan={6} className="text-muted text-center">Nothing to settle for this rep</td></tr>}</tbody></table>}
      </Modal>
    </>
  );
}


/**
 * A tax invoice as FBR sees it (owner, 2 Nov 2026: "option to view tax invoice, also json data format option to view
 * and response got from FBR after submission"): the filed fields as a table, the JSON exactly as sent — or as it
 * would be sent, before any filing — and FBR's validation and posting replies.
 */
function FbrDataModal({ invoiceId, number, onClose }: { invoiceId: string; number: string; onClose: () => void }) {
  const q = useQuery({ queryKey: ["fbr-data", invoiceId], queryFn: () => api.get(`/api/v1/invoices/${invoiceId}/fbr-data`) });
  const [tab, setTab] = useState("invoice");
  const d: any = q.data;
  const p: any = d?.payload;
  const items: any[] = p?.items || [];
  const json = (v: any) => JSON.stringify(v, null, 2);
  const copy = (v: any) => { navigator.clipboard?.writeText(json(v)); toast.success("Copied"); };
  const download = (v: any, name: string) => {
    const url = URL.createObjectURL(new Blob([json(v)], { type: "application/json" }));
    const a = document.createElement("a"); a.href = url; a.download = name; a.click(); URL.revokeObjectURL(url);
  };
  const sum = (k: string) => items.reduce((a, it) => a + (Number(it[k]) || 0), 0);
  const JsonBlock = ({ v, name }: { v: any; name: string }) => (
    <>
      <div className="d-flex gap-2 justify-content-end mb-1">
        <button className="btn btn-sm btn-outline-secondary" onClick={() => copy(v)}><i className="ti ti-copy me-1" />Copy</button>
        <button className="btn btn-sm btn-outline-secondary" onClick={() => download(v, name)}><i className="ti ti-download me-1" />Download .json</button>
      </div>
      <pre className="bg-light border rounded p-2 fs-11 mb-0" style={{ maxHeight: "55vh", overflow: "auto", whiteSpace: "pre-wrap" }}>{typeof v === "string" ? v : json(v)}</pre>
    </>
  );
  const party = (title: string, ntn: any, name: any, province: any, address: any, reg?: any) => (
    <div className="col-md-6"><div className="border rounded p-2 h-100 fs-12">
      <div className="fw-semibold mb-1">{title}</div>
      <div><span className="text-muted">NTN / CNIC</span> {ntn || "—"}</div>
      <div><span className="text-muted">Name</span> {name || "—"}</div>
      <div><span className="text-muted">Province</span> {province || "—"}</div>
      <div><span className="text-muted">Address</span> {address || "—"}</div>
      {reg !== undefined && <div><span className="text-muted">Registration</span> {reg || "—"}</div>}
    </div></div>
  );
  return (
    <Modal open onClose={onClose} size="xl" title={<><i className="ti ti-building-bank me-2 text-info" />FBR — {number}</>}
      footer={<button className="btn btn-light" onClick={onClose}>Close</button>}>
      {q.isLoading || !d ? <Spinner /> : <>
        <div className="d-flex flex-wrap gap-3 align-items-center fs-13 mb-3">
          <StatusBadge status={d.status === "none" ? "draft" : d.status === "submitted" ? "posted" : d.status === "failed" ? "failed" : "pending"} label={d.status_label} />
          {d.sandbox ? <span className="badge bg-warning-light text-warning">SANDBOX — test filing</span> : <span className="badge bg-success-light text-success">PRODUCTION</span>}
          {d.fbr_invoice_number && <span>FBR No. <span className="font-monospace fw-semibold">{d.fbr_invoice_number}</span></span>}
          {d.validated_at && <span className="text-muted">validated {datetime(d.validated_at)}</span>}
          {d.submitted_at && <span className="text-muted">filed {datetime(d.submitted_at)}</span>}
        </div>
        {d.error && <Alert kind="danger">FBR: {d.error}</Alert>}
        <Tabs tabs={[{ key: "invoice", label: "Tax invoice" }, { key: "json", label: d.payload_source === "preview" ? "JSON (preview)" : "JSON sent" }, { key: "response", label: "FBR response" }]} active={tab} onChange={setTab} />
        {tab !== "response" && d.payload_source === "preview" && <Alert kind="info">Not sent to FBR yet — this is what will be sent, from today's seller and buyer details.</Alert>}
        {tab !== "response" && d.preview_error && <Alert kind="warning">{d.preview_error}</Alert>}
        {tab !== "response" && d.buyer_problems?.length > 0 && <Alert kind="warning">{d.buyer_problems.join(" ")}</Alert>}
        {tab === "invoice" && p && <>
          <div className="row g-2 mb-3 fs-12">
            <div className="col-md-4"><span className="text-muted">Type</span> {p.invoiceType} · <span className="text-muted">Date</span> {p.invoiceDate}{p.scenarioId ? <> · <span className="text-muted">Scenario</span> {p.scenarioId}</> : null}</div>
            <div className="col-md-8"><span className="text-muted">Reference</span> {p.invoiceRefNo || "—"}</div>
            {party("Seller", p.sellerNTNCNIC, p.sellerBusinessName, p.sellerProvince, p.sellerAddress)}
            {party("Buyer", p.buyerNTNCNIC, p.buyerBusinessName, p.buyerProvince, p.buyerAddress, p.buyerRegistrationType)}
          </div>
          <div className="table-responsive"><table className="table table-sm fs-11 mb-0">
            <thead className="table-light"><tr><th>#</th><th>HS code</th><th>Description</th><th>Sale type</th><th>Rate</th><th>UoM</th><th className="num">Qty</th><th className="num">Value excl. ST</th><th className="num">Sales tax</th><th className="num">FED</th><th className="num">Extra</th><th className="num">Further</th><th className="num">Withheld</th><th className="num">Discount</th><th className="num">Total</th></tr></thead>
            <tbody>{items.map((it, i) => <tr key={i}><td>{i + 1}</td><td className="font-monospace">{it.hsCode}</td><td>{it.productDescription}{it.sroScheduleNo ? <div className="text-muted">SRO {it.sroScheduleNo} {it.sroItemSerialNo}</div> : null}</td><td>{it.saleType}</td><td>{it.rate}</td><td>{it.uoM}</td>
              <td className="num">{qty(it.quantity)}</td><td className="num">{money(it.valueSalesExcludingST)}</td><td className="num">{money(it.salesTaxApplicable)}</td><td className="num">{money(it.fedPayable)}</td><td className="num">{money(it.extraTax || 0)}</td><td className="num">{money(it.furtherTax)}</td><td className="num">{money(it.salesTaxWithheldAtSource)}</td><td className="num">{money(it.discount)}</td><td className="num fw-medium">{money(it.totalValues)}</td></tr>)}</tbody>
            <tfoot><tr className="fw-bold"><td colSpan={7} className="text-end">Totals</td>{["valueSalesExcludingST", "salesTaxApplicable", "fedPayable", "extraTax", "furtherTax", "salesTaxWithheldAtSource", "discount", "totalValues"].map((k) => <td key={k} className="num">{money(sum(k))}</td>)}</tr></tfoot>
          </table></div>
        </>}
        {tab === "json" && p && <JsonBlock v={p} name={`${number}-fbr-${d.payload_source === "preview" ? "preview" : "sent"}.json`} />}
        {tab === "response" && <>
          <h6 className="fs-13">Validation {d.validate_code && <span className="badge bg-light text-dark ms-1">code {d.validate_code}</span>} {d.validated_at && <span className="fs-12 text-muted fw-normal">{datetime(d.validated_at)}</span>}</h6>
          {d.validate_response ? <JsonBlock v={d.validate_response} name={`${number}-fbr-validation.json`} /> : <p className="text-muted fs-13">Not validated yet.</p>}
          <h6 className="fs-13 mt-3">Submission {d.response_code && <span className="badge bg-light text-dark ms-1">code {d.response_code}</span>} {d.submitted_at && <span className="fs-12 text-muted fw-normal">{datetime(d.submitted_at)}</span>}</h6>
          {d.submit_response ? <JsonBlock v={d.submit_response} name={`${number}-fbr-response.json`} /> : <p className="text-muted fs-13">Not submitted yet.</p>}
        </>}
      </>}
    </Modal>
  );
}

/** Cash or Credit on the bill, which the owner may change, posted or not (owner, 29 Dec 2026: "owner can edit the invoice's
 *  payment methord as well"); the due date follows it on the server. */
function InvoicePaymentMode({ inv }: { inv: any }) {
  const owner = Boolean(useAuth((s) => s.me)?.is_owner);
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState("");
  const [saving, setSaving] = useState(false);
  const save = async () => {
    setSaving(true);
    try {
      await api.post(`/api/v1/invoices/${inv.id}/payment-mode`, { payment_mode: mode });
      toast.success(`${labelCase("payment")}: ${mode === "cash" ? "Cash" : "Credit"}`);
      setOpen(false);
      qc.invalidateQueries({ queryKey: ["doc", "/api/v1/invoices", inv.id] });
      qc.invalidateQueries({ queryKey: ["list", "/api/v1/invoices"] });
    } catch (e: any) { toast.error(e.message); } finally { setSaving(false); }
  };
  return (
    <>
      <PaymentMode mode={inv.payment_mode} />
      {owner && inv.status !== "cancelled" && <button type="button" className="btn btn-sm btn-link py-0 px-1" title={labelCase("change payment")} onClick={() => { setMode(inv.payment_mode || "cash"); setOpen(true); }}><i className="ti ti-pencil" /></button>}
      <Modal open={open} size="sm" title={labelCase("change payment")} onClose={() => setOpen(false)}
        footer={<><button className="btn btn-light" onClick={() => setOpen(false)}>Cancel</button><button className="btn btn-primary" disabled={saving || mode === inv.payment_mode} onClick={save}>Save</button></>}>
        <Field label={labelCase("payment")}><select className="form-select" value={mode} onChange={(e) => setMode(e.target.value)}><option value="cash">Cash</option><option value="credit">Credit</option></select></Field>
      </Modal>
    </>
  );
}

/** The customer paid our supplier (Keune) straight for this bill (owner, 29 Dec 2026: "for some customer pay directly to
 *  keune"): the bill is paid, what we owe the supplier goes down, on its oldest bills. The supplier's receipt number is a must. */
function PaidToSupplier({ inv }: { inv: any }) {
  const qc = useQueryClient();
  const info = useQuery<any>({ queryKey: ["paid-to-supplier", inv.id], queryFn: () => api.get(`/api/v1/invoices/${inv.id}/paid-to-supplier`) });
  const [show, setShow] = useState(false);
  const [f, setF] = useState<any>({ supplier: null, amount: "", date: "", reference: "" });
  const [err, setErr] = useState("");
  const [saving, setSaving] = useState(false);
  const [name, setName] = useState("");
  const shown = name || info.data?.supplier_name || "supplier";
  const start = () => {
    setF({ supplier: info.data?.supplier || null, amount: Number(inv.balance).toFixed(2), date: new Date().toISOString().slice(0, 10), reference: "" });
    setName(info.data?.supplier_name || ""); setErr(""); setShow(true);
  };
  const save = async () => {
    if (!f.supplier) { setErr("supplier"); return toast.error("Pick the supplier the customer paid"); }
    if (!String(f.reference).trim()) { setErr("reference"); return toast.error(`Write ${shown}'s receipt number`); }
    setSaving(true);
    try {
      const r = await api.post(`/api/v1/invoices/${inv.id}/paid-to-supplier`, f);
      toast.success(`${r.payment}: ${inv.number} paid to ${shown}`);
      setShow(false);
      qc.invalidateQueries();
    } catch (e: any) { toast.error(e.message); } finally { setSaving(false); }
  };
  return (
    <>
      <button className="btn btn-outline-success" onClick={start}><i className="ti ti-building-store me-1" />{labelCase(`paid to ${info.data?.supplier_name || "supplier"}`)}</button>
      <Modal open={show} size="md" title={`${labelCase(`paid to ${shown}`)} — ${inv.number}`} onClose={() => setShow(false)}
        footer={<><button className="btn btn-light" onClick={() => setShow(false)}>Cancel</button><button className="btn btn-success" disabled={saving} onClick={save}>Save</button></>}>
        <div className="row">
          <Field label="Supplier *" col="col-md-6"><EntitySelect endpoint="/api/v1/suppliers" query={{ is_active: true }} value={f.supplier} onChange={(v, raw) => { setF({ ...f, supplier: v }); setName(raw?.name || ""); }} mapOption={(x: any) => ({ id: x.id, label: x.name })} /></Field>
          <Field label="Amount *" col="col-md-6"><input type="number" step="0.01" className="form-control" value={f.amount} onChange={(e) => setF({ ...f, amount: e.target.value })} /></Field>
          <Field label="Date *" col="col-md-6"><DateInput className="form-control" value={f.date} onChange={(e) => setF({ ...f, date: e.target.value })} /></Field>
          <Field label={`${labelCase(`${shown} receipt no.`)} *`} col="col-md-6"><input className={`form-control ${err === "reference" && !String(f.reference).trim() ? "is-invalid" : ""}`} value={f.reference} onChange={(e) => setF({ ...f, reference: e.target.value })} /></Field>
        </div>
      </Modal>
    </>
  );
}
