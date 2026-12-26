import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { date, labelCase, money, titleCase } from "@/lib/format";
import { useDoc, useOptions } from "@/lib/hooks";
import { pageRights, usePage, usePerms } from "@/lib/perms";
import { toast } from "@/lib/toast";
import { useAuth } from "@/lib/auth";
import { Alert, InfoItem, PageHeader, Spinner, StatCard, StatusBadge, Tabs } from "@/components/ui/Bits";
import { CrudPage } from "@/components/ui/CrudPage";
import { Column } from "@/components/ui/DataTable";
import { ListPage } from "@/components/ui/ListPage";
import { ConfirmDialog } from "@/components/ui/Modal";
import { CitySelect } from "@/components/ui/CitySelect";
import { FieldDef, ResourceForm } from "@/components/ui/ResourceForm";
import { AttachmentsTab, HistoryTab } from "@/components/documents/DocTabs";
import { DiscountPctSelect } from "@/components/documents/DiscountPick";
import { StorePinPicker } from "./StorePinPicker";

const TYPES = [{ value: "retailer", label: "Retailer" }, { value: "salon", label: "Salon" }, { value: "wholesaler", label: "Wholesaler" }, { value: "lmt", label: "LMT" }, { value: "other", label: "Other" }];

/** How this shop's pin was set, in words the office can judge before approving — "Set at the shop ±8 m"
 *  beats "Placed on the map — rep was 3.1 km away" every time an order later measures against the pin. */
function pinStory(c: any): string {
  const dist = c.pin_rep_distance_m != null ? Number(c.pin_rep_distance_m) : null;
  const far = dist == null ? "" : dist < 100 ? ` ±${Math.round(dist)} m` : ` — rep was ${(dist / 1000).toFixed(1)} km away`;
  switch (c.pin_source) {
    case "gps": return `Set standing at the shop${far}`;
    case "search": case "map": return `Placed on the map${far}`;
    case "coordinates": return `Typed as coordinates${far}`;
    case "link": return `From a shared maps link${far}`;
    default: return c.requested_by_rep ? `Set by the rep${far}` : "Set by the office";
  }
}

function LocationsEditor({ value, onChange }: { value: any[]; onChange: (v: any[]) => void }) {
  const row = (r: any, i: number, patch: any) => { const next = [...value]; next[i] = { ...r, ...patch }; onChange(next); };
  return (
    <div>
      {value.map((r, i) => (
        <div className="d-flex flex-wrap gap-2 align-items-center mb-1" key={i}>
          <input className="form-control form-control-sm" style={{ width: 180 }} placeholder="Shop name *" value={r.name ?? ""} onChange={(e) => row(r, i, { name: e.target.value })} />
          <input className="form-control form-control-sm" style={{ width: 220 }} placeholder="Address" value={r.address ?? ""} onChange={(e) => row(r, i, { address: e.target.value })} />
          <input className="form-control form-control-sm" style={{ width: 260 }} placeholder="Maps link or lat, lng" value={r.map_url ?? (r.gps_lat ? `${r.gps_lat}, ${r.gps_lng}` : "")} onChange={(e) => row(r, i, { map_url: e.target.value, gps_lat: null, gps_lng: null })} />
          <input type="number" className="form-control form-control-sm" style={{ width: 90 }} placeholder="radius m" value={r.order_radius_m ?? ""} onChange={(e) => row(r, i, { order_radius_m: e.target.value })} />
          <button type="button" className="btn btn-sm btn-outline-danger" onClick={() => onChange(value.filter((_, j) => j !== i))}><i className="ti ti-trash" /></button>
        </div>
      ))}
      <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => onChange([...value, { name: "", address: "", map_url: "", order_radius_m: "" }])}><i className="ti ti-plus me-1" />Add Shop</button>
    </div>
  );
}

export function CustomersPage() {
  const stats = useQuery({ queryKey: ["customer-stats"], queryFn: () => api.get("/api/v1/customers/stats") });
  const { can } = usePerms();
  const cols: Column<any>[] = [
    { key: "name", header: "Customer", sortKey: "name", render: (c) => (
      <><span className="fw-semibold text-dark">{c.name}</span>{Number(c.default_discount_pct) > 0 && <span className="badge bg-success-light text-success ms-2">{Number(c.default_discount_pct)}% off</span>}
        <div className="text-muted fs-11 font-monospace">{c.code}</div>
        {c.business_name && c.business_name !== c.name && <div className="text-muted fs-11">{c.business_name}</div>}</>
    ) },
    { key: "type", header: "Type", render: (c) => <>{titleCase(c.type)}{c.ntn || c.strn ? <div className="text-muted fs-11">{c.ntn ? `NTN ${c.ntn}` : ""}{c.ntn && c.strn ? " · " : ""}{c.strn ? `STRN ${c.strn}` : ""}</div> : c.cnic ? <div className="text-muted fs-11">CNIC {c.cnic}</div> : null}</> },
    { key: "phone", header: "Contact", render: (c) => (
      <>{c.phone ? <a href={`tel:${c.phone}`} onClick={(e) => e.stopPropagation()}>{c.phone}</a> : <span className="text-muted">—</span>}
        {(c.alt_mobile || c.landline) && <div className="text-muted fs-11">{[c.alt_mobile, c.landline].filter(Boolean).join(" · ")}</div>}
        {c.contact_person && <div className="text-muted fs-11">{c.contact_person}</div>}</>
    ) },
    { key: "city", header: "City", render: (c) => c.city || "—" },
    { key: "rep_names", header: "Sale person", render: (c) => c.rep_names?.join(", ") || <span className="text-muted">—</span> },
    { key: "outstanding", header: "Outstanding", num: true, render: (c) => (
      <><span className={Number(c.outstanding) > Number(c.credit_limit) && Number(c.credit_limit) > 0 ? "text-danger fw-semibold" : Number(c.outstanding) > 0 ? "fw-semibold" : "text-muted"}>{money(c.outstanding, 0)}</span>
        {Number(c.credit_limit) > 0 && <div className="text-muted fs-11">limit {money(c.credit_limit, 0)}</div>}</>
    ) },
    { key: "status", header: "Status", render: (c) => <StatusBadge status={c.is_blocked ? "blocked" : c.status} /> },
  ];
  return (
    <ListPage title="Customers" endpoint="/api/v1/customers" columns={cols} rowLink={(c) => `/app/customers/${c.id}`} page="customers" createTo="/app/customers/new" createLabel="Add customer" defaultOrdering="name" searchPlaceholder="Search name, code, phone, address…"
      filters={[{ name: "assigned_reps", label: "Sale person", type: "entity", endpoint: "/api/v1/supplier-reps", mapOption: (r: any) => ({ id: r.id, label: r.name, sub: r.supplier_name }) }, { name: "type", label: "Type", type: "select", options: TYPES }, { name: "status", label: "Status", type: "select", options: ["active", "pending", "blocked", "inactive"].map((s) => ({ value: s, label: s })) }]}
      actions={<button className="btn btn-outline-success" onClick={() => api.download("/api/v1/exports/customers", "customers.csv")}><i className="ti ti-file-type-csv me-1" />Export</button>}
      stats={stats.data && <div className="row g-3 mb-3"><div className="col-6 col-md-3"><StatCard label="Total" value={stats.data.total} icon="ti-users" color="primary" /></div><div className="col-6 col-md-3"><StatCard label="Active" value={stats.data.active} icon="ti-user-check" color="success" /></div><div className="col-6 col-md-3"><StatCard label="Pending approval" value={stats.data.pending} icon="ti-user-question" color="warning" /></div><div className="col-6 col-md-3"><StatCard label="Blocked" value={stats.data.blocked} icon="ti-user-off" color="danger" sub={Number(stats.data.blocked_refusals) > 0 ? `${labelCase("for refusals")} ${stats.data.blocked_refusals}` : undefined} to={Number(stats.data.blocked_refusals) > 0 && can("reports.view_report") ? "/app/reports/customer_rejections?blocked=Blocked%20Only" : undefined} /></div></div>} />
  );
}

/** Checkbox list of the manufacturer/sales reps that may visit this customer (one or many). */
function RepPicker({ value, onChange }: { value: string[]; onChange: (ids: string[]) => void }) {
  const reps = useOptions("/api/v1/supplier-reps", { is_active: true });
  const [q, setQ] = useState("");
  const rows = (reps.data || []).filter((r: any) => !q || `${r.name} ${r.code} ${r.supplier_name || ""} ${r.territory || ""}`.toLowerCase().includes(q.toLowerCase()));
  const toggle = (id: string, on: boolean) => onChange(on ? [...value, id] : value.filter((x) => x !== id));
  return (
    <div className="border rounded p-2">
      {(reps.data || []).length > 6 && <input className="form-control form-control-sm mb-2" placeholder="Search reps…" value={q} onChange={(e) => setQ(e.target.value)} />}
      <div className="d-flex flex-wrap gap-3" style={{ maxHeight: 160, overflowY: "auto" }}>
        {rows.map((r: any) => (
          <div className="form-check" key={r.id}>
            <input className="form-check-input" type="checkbox" id={`rep-${r.id}`} checked={value.includes(r.id)} onChange={(e) => toggle(r.id, e.target.checked)} />
            <label className="form-check-label fs-13" htmlFor={`rep-${r.id}`}>{r.name} <span className="text-muted fs-11">{r.code}{r.supplier_name ? ` · ${r.supplier_name}` : ""}{r.territory ? ` · ${r.territory}` : ""}</span></label>
          </div>
        ))}
        {!rows.length && <span className="text-muted fs-13">{reps.isLoading ? "Loading reps…" : "No reps yet — add them under Suppliers → reps."}</span>}
      </div>
      {value.length > 0 && <div className="fs-11 text-muted mt-1">{value.length} rep(s) attached — they see this customer in the rep app and can order for it.</div>}
    </div>
  );
}

/** Settings → Rules: the advance income tax % a customer takes when its Tax invoice is switched on. */
const taxCustomerAdvancePct = () => Number((useAuth.getState().me as any)?.tenant?.settings?.tax_customer_advance_tax_pct ?? 0.5);

export function customerFields(can: (p: string) => boolean): FieldDef[] {
  const sec = (section: string, sectionIcon: string, sectionHint?: string, sectionCollapsed = false) => ({ section, sectionIcon, sectionHint, sectionCollapsed });
  return [
    // ── the owner's field order (24 Oct 2026): identity, contacts, place, notes, status — all on top ──
    { ...sec("The shop", "ti-building-store"), name: "name", label: "Trading name", required: true, col: "col-md-4", placeholder: "Al-Madina Store", autoComplete: "off", icon: "ti-building-store" },
    { ...sec("The shop", "ti-building-store"), name: "business_name", label: "Registered business name", col: "col-md-4", placeholder: "same as trading name if left blank" },
    { ...sec("The shop", "ti-building-store"), name: "code", label: "Customer code", col: "col-md-2", hint: "auto if left blank", maxLength: 30 },
    { ...sec("The shop", "ti-building-store"), name: "type", label: "Type", type: "select", options: TYPES, default: "retailer", col: "col-md-2", required: true },
    { ...sec("The shop", "ti-building-store"), name: "contact_person", label: "Contact person", col: "col-md-3", icon: "ti-user", autoComplete: "name" },
    { ...sec("The shop", "ti-building-store"), name: "phone", label: "Mobile", col: "col-md-3", mask: "phone", prefix: "🇵🇰", placeholder: "+92 300 1234567", autoComplete: "tel" },
    { ...sec("The shop", "ti-building-store"), name: "alt_mobile", label: "Alt mobile", col: "col-md-2", mask: "phone", prefix: "🇵🇰" },
    { ...sec("The shop", "ti-building-store"), name: "landline", label: "Landline", col: "col-md-2", mask: "phone", prefix: "🇵🇰" },
    { ...sec("The shop", "ti-building-store"), name: "email", label: "Email", type: "email", col: "col-md-2", autoComplete: "email" },

    { ...sec("The shop", "ti-building-store"), name: "address", label: "Shop address", col: "col-md-5" },
    { ...sec("The shop", "ti-building-store"), name: "territory", label: "Area", type: "entity", col: "col-md-2", endpoint: "/api/v1/territories", mapOption: (t: any) => ({ id: t.id, label: t.name }) },
    { ...sec("The shop", "ti-building-store"), name: "city", label: "City", type: "custom", col: "col-md-2", render: (v, set) => <CitySelect value={v || ""} onChange={set} /> },
    { ...sec("The shop", "ti-building-store"), name: "province", label: "Province", type: "select", col: "col-md-3", default: "Punjab", options: ["Punjab", "Sindh", "Khyber Pakhtunkhwa", "Balochistan", "Gilgit-Baltistan", "Azad Jammu & Kashmir", "Islamabad Capital Territory"].map((p) => ({ value: p, label: p })) },
    // the textarea stretches to the row's height so its bottom line meets the Min Shelf Life field beside it
    { ...sec("The shop", "ti-building-store"), name: "notes", label: "Notes", type: "custom", col: "col-md-10 d-flex flex-column",
      render: (v, set) => <textarea className="form-control flex-grow-1" rows={3} value={v ?? ""} onChange={(e) => set(e.target.value)} /> },
    // Status with Min Shelf Life stacked right under it, the pair bottom-aligned to the Notes box
    { ...sec("The shop", "ti-building-store"), name: "status", label: "Status", type: "custom", default: "active", col: "col-md-2 d-flex flex-column",
      render: (v, set, values, setField) => (
        <div className="flex-grow-1 d-flex flex-column justify-content-between gap-2">
          <select className="form-select" value={v || "active"} onChange={(e) => set(e.target.value)}>
            <option value="active">Active</option>
            <option value="pending">Pending approval</option>
            <option value="inactive">Inactive</option>
          </select>
          <div>
            <label className="form-label fs-13 fw-medium">Min Shelf Life</label>
            <div className="input-group">
              <input type="number" className="form-control" min={0} placeholder="0" title="refuse stock expiring sooner"
                value={values.min_shelf_life_days ?? ""} onChange={(e) => setField("min_shelf_life_days", e.target.value)} />
              <span className="input-group-text fs-13">days</span>
            </div>
          </div>
        </div>
      ) },
    { ...sec("The shop", "ti-building-store"), name: "min_shelf_life_days", label: "", type: "number", col: "d-none" },
    { ...sec("The shop", "ti-building-store"), name: "order_radius_m", label: "", errorLabel: "Order radius (m)", type: "custom", col: "d-none", default: 50, render: () => null },
    { ...sec("The shop", "ti-building-store"), name: "assigned_reps", label: "Sale person(s) *", type: "custom", col: "col-md-12", default: [],
      validate: (v) => (Array.isArray(v) && v.length ? null : "Link at least one sale person — a shop without one reaches no rep."),
      render: (v, set) => <RepPicker value={Array.isArray(v) ? v : []} onChange={set} /> },
    { ...sec("The shop", "ti-building-store"), name: "gps_lat", label: "Shop pin", type: "custom", col: "col-md-12",
      render: (v, _set, values, setField) => <StorePinPicker compact lat={v} lng={values.gps_lng} name={values.name}
        onChange={(lat, lng) => { setField("gps_lat", lat); setField("gps_lng", lng); }}
        onAddress={(a) => { if (!String(values.address || "").trim()) setField("address", a); }}
        radius={values.order_radius_m} onRadiusChange={(m) => setField("order_radius_m", m)} /> },
    { ...sec("The shop", "ti-building-store"), name: "gps_lng", label: "", errorLabel: "Shop pin (longitude)", type: "custom", col: "d-none", render: () => null },

    { ...sec("Tax & FBR", "ti-receipt", "NTN or CNIC — one of the two is required. The FBR row matters only for customers who get tax invoices."), name: "ntn", label: "NTN", type: "custom", col: "col-md-4", alwaysValidate: true,
      validate: (_v, vals) => (String(vals.ntn || "").trim() || String(vals.cnic || "").trim() ? null : "Give NTN or CNIC — one of the two"),
      render: (v, set, values, setField) => <NTNWithFBRCheck value={v || ""} onChange={set} cnic={values.cnic} customerId={values.id} checkedAt={values.fbr_reg_checked_at} regType={values.fbr_registration_type} onRegType={(rt) => setField("fbr_registration_type", rt)} /> },
    { ...sec("Tax & FBR", "ti-receipt"), name: "cnic", label: "CNIC", col: "col-md-3", mask: "cnic", placeholder: "35202-1234567-1", maxLength: 15, alwaysValidate: true,
      validate: (_v, vals) => (String(vals.ntn || "").trim() || String(vals.cnic || "").trim() ? null : "Give NTN or CNIC — one of the two") },
    { ...sec("Tax & FBR", "ti-receipt"), name: "strn", label: "STRN (sales tax)", col: "col-md-3", mask: "strn", placeholder: "03-01-2345-678-90", maxLength: 17, hint: "your records only — not sent to FBR" },
    { ...sec("Tax & FBR", "ti-receipt"), name: "fbr_registration_type", label: "Registration Status", type: "select", col: "col-md-3",
      options: [{ value: "", label: "Not set" }, { value: "Registered", label: "Registered" }, { value: "Unregistered", label: "Unregistered" }] },
    { ...sec("Tax & FBR", "ti-receipt"), name: "advance_income_tax_rate", label: "Advance Income Tax (Section 236G/236H)", type: "number", col: "col-md-4", default: 0, suffix: "%", hint: "charged on the invoice total — your invoice and ledger, never sent to FBR" },
    { ...sec("Tax & FBR", "ti-receipt"), name: "charge_tax", label: "Tax invoice — charge FBR sales tax on this customer's invoices (each item at the GST rate of its HS classification)", type: "checkbox", col: "col-md-8", default: false,
      // a tax-invoice customer is charged advance income tax at the company's rate (owner, 14 Nov 2026: 0.5%) unless one is
      // set; switched off, it goes back to 0
      follow: (on, vals) => (!on ? { advance_income_tax_rate: "0" } : !Number(vals.advance_income_tax_rate) ? { advance_income_tax_rate: String(taxCustomerAdvancePct()) } : undefined) },

    // the customer's total discount (owner, 27 Oct 2026); who funds each % is shown only in Settings → Discount
    // contributions, where the splits are set (owner, 29 Oct 2026: "do not want to show anywhere other then the form
    // where they are created")
    { ...sec("Discount", "ti-percentage"),
      name: "default_discount_pct", label: "Total discount", type: "custom", col: "col-md-12", default: 0,
      render: (v: any, set: any) => (
        <div className="row g-2"><div className="col-md-5"><DiscountPctSelect value={String(Number(v || 0))} onChange={set} /></div></div>
      ),
      hint: "changing it also updates this customer's orders not yet delivered and their invoices (posted ones are re-posted, ledger included); delivered, paid or FBR-filed invoices keep the old % and are listed for you", validate: (v) => (Number(v) > 100 ? "A discount cannot be more than 100%" : Number(v) < 0 ? "Cannot be negative" : null) },

    // ── everything occasional folds away until asked for ─────────────────────────────────────────────
    { ...sec("More shops (multi-shop account)", "ti-building-community", "Orders can be taken at any of these; each delivery goes to the shop the order was taken at.", true), name: "locations_write", label: "", type: "custom", col: "col-md-12", default: [],
      render: (v: any, set: any) => <LocationsEditor value={Array.isArray(v) ? v : []} onChange={set} /> },


    { ...sec("Opening balance", "ti-scale", "What they already owed when you started using DMS. Saving posts it to the ledger, so it shows in their statement and ageing.", true), name: "opening_balance", label: "Amount they owe", type: "money", col: "col-md-3", default: 0, prefix: "PKR" },
    { ...sec("Opening balance", "ti-scale", undefined, true), name: "opening_balance_date", label: "As at", type: "date", col: "col-md-3", hint: "the date this balance is from" },
    { ...sec("Opening balance", "ti-scale", undefined, true), name: "credit_days", label: "Credit days", type: "number", col: "col-md-2", default: 0, suffix: "days", readOnly: !can("customers.set_credit_limit"), hint: "0 days = a cash customer" },
    { ...sec("Opening balance", "ti-scale", undefined, true), name: "credit_limit", label: "Credit limit", type: "money", col: "col-md-2", default: 0, prefix: "PKR", readOnly: !can("customers.set_credit_limit") },

  ];
}

export function CustomerFormPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const { can } = usePerms();
  const q = useDoc("/api/v1/customers", id);
  if (id && q.isLoading) return <Spinner />;
  return (
    <>
      <PageHeader title={id ? `Edit ${q.data?.name}` : "New customer"} crumbs={[{ label: "Customers", to: "/app/customers" }, { label: id ? "Edit" : "New" }]} />
      <div className="card"><div className="card-body">
        <ResourceForm dense fields={customerFields(can)} initial={q.data ? { ...q.data, locations_write: (q.data.locations || []).map((l: any) => ({ name: l.name, address: l.address, gps_lat: l.gps_lat, gps_lng: l.gps_lng, order_radius_m: l.order_radius_m ?? "" })) } : q.data} onCancel={() => nav(-1)}
          onSubmit={async (v) => { const r = id ? await api.patch(`/api/v1/customers/${id}`, v) : await api.post("/api/v1/customers", v); toast.success("Saved"); nav(`/app/customers/${r.id}`); }} />
      </div></div>
    </>
  );
}

export function CustomerDetailPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const qc = useQueryClient();
  const { can, isOwner } = usePerms();
  const page = usePage("customers");
  const q = useDoc("/api/v1/customers", id);
  // refused or cancelled orders; 2 refusals block new orders and only the owner unblocks (owner, 22 Dec 2026)
  const refusals = useQuery<any>({ queryKey: ["customer-refusals", id], queryFn: () => api.get(`/api/v1/customers/${id}/refusals`) });
  const [tab, setTab] = useState(page.can("ledger") ? "ledger" : "orders");
  const [dlg, setDlg] = useState<null | "block" | "unblock" | "delete" | "refusals">(null);
  const ledger = useQuery({ queryKey: ["customer-ledger", id], queryFn: () => api.get(`/api/v1/customers/${id}/ledger`), enabled: tab === "ledger" && page.can("ledger") });
  const statement = useQuery({ queryKey: ["customer-statement", id], queryFn: () => api.get(`/api/v1/customers/${id}/statement`), enabled: tab === "statement" });
  const orders = useQuery({ queryKey: ["customer-orders", id], queryFn: () => api.get(`/api/v1/customers/${id}/orders`), enabled: tab === "orders" });
  const invoices = useQuery({ queryKey: ["customer-invoices", id], queryFn: () => api.list("/api/v1/invoices", { customer: id, page_size: 100 }), enabled: tab === "invoices" });
  if (q.isLoading) return <Spinner />;
  const c = q.data;
  if (!c) return null;
  const act = async (a: string, body: any = {}) => { try { await api.post(`/api/v1/customers/${id}/${a}`, body); toast.success("Done"); qc.invalidateQueries({ queryKey: ["doc", "/api/v1/customers", id] }); } catch (e: any) { toast.error(e.message); } setDlg(null); };
  return (
    <>
      <PageHeader title={c.name} badge={<StatusBadge status={c.is_blocked ? "blocked" : c.status} />} crumbs={[{ label: "Customers", to: "/app/customers" }, { label: c.name }]}
        actions={<>
          {pageRights("sales_orders").add && <Link to={`/app/sales/orders/new?customer=${c.id}`} className="btn btn-primary"><i className="ti ti-shopping-cart-plus me-1" />New order</Link>}
          {pageRights("payments").extras.receive && Number(c.outstanding) > 0 && <Link to={`/app/accounting/payments/new?direction=in&partner_type=customer&partner_id=${c.id}`} className="btn btn-success"><i className="ti ti-cash me-1" />Receive payment</Link>}
          {c.status === "pending" && page.edit && <button className="btn btn-outline-success" onClick={() => act("approve")}>Approve</button>}
          {page.edit && <Link to={`/app/customers/${c.id}/edit`} className="btn btn-outline-primary"><i className="ti ti-edit me-1" />Edit</Link>}
          {isOwner && refusals.data?.blocked && <button className="btn btn-outline-success" onClick={() => setDlg("refusals")}><i className="ti ti-lock-open me-1" />{labelCase("unblock for orders")}</button>}
          {page.can("block") && (c.is_blocked ? <button className="btn btn-outline-secondary" onClick={() => setDlg("unblock")}>Unblock</button> : <button className="btn btn-outline-danger" onClick={() => setDlg("block")}>Block</button>)}
          {page.delete && c.status !== "inactive" && <button className="btn btn-outline-danger" onClick={() => setDlg("delete")}><i className="ti ti-trash me-1" />Delete</button>}
          {page.can("ledger") && <button className="btn btn-outline-secondary" onClick={() => api.download(`/api/v1/customers/${c.id}/statement?format=pdf`)}><i className="ti ti-printer me-1" />Statement PDF</button>}
        </>} />
      {c.is_blocked && <Alert kind="danger">Blocked: {c.blocked_reason || "no reason given"}</Alert>}
      {refusals.data?.message && <Alert kind={refusals.data.blocked ? "danger" : "warning"}>{refusals.data.message}</Alert>}
      <div className="row g-3 mb-3">
        <div className="col-6 col-md-4"><StatCard label="Outstanding" value={money(c.outstanding, 0)} icon="ti-receipt" color={Number(c.outstanding) > 0 ? "warning" : "success"} sub={Number(c.available_credit) > 0 ? `includes credit of ${money(c.available_credit)} from returns` : undefined} /></div>
        <div className="col-6 col-md-4"><StatCard label="Credit limit" value={money(c.credit_limit, 0)} icon="ti-credit-card" color="primary" sub={`${c.credit_days} credit days`} /></div>
        <div className="col-6 col-md-4"><StatCard label="Sale Person" value={(c.rep_names || []).join(", ") || "—"} icon="ti-user-star" color="secondary" /></div>
      </div>
      <div className="card mb-3"><div className="card-body"><div className="row g-3">
        <InfoItem label="Code">{c.code}</InfoItem><InfoItem label="Type">{titleCase(c.type)}</InfoItem><InfoItem label="Contact">{c.contact_person || "—"}<div className="fs-12 text-muted">{c.phone} {c.phone2} {c.email}</div></InfoItem><InfoItem label="Address">{c.address || "—"}<div className="fs-12 text-muted">{c.city}</div></InfoItem>
        <InfoItem label="Discount">{Number(c.default_discount_pct) > 0 ? `${Number(c.default_discount_pct)}%` : "None"}</InfoItem>
        <InfoItem label="Reps">{c.rep_names?.join(", ") || "—"}</InfoItem><InfoItem label="GPS">{c.gps_lat ? <><a href={`https://maps.google.com/?q=${c.gps_lat},${c.gps_lng}`} target="_blank" rel="noreferrer">{c.gps_lat}, {c.gps_lng}</a><div className="fs-12 text-muted">{pinStory(c)}</div></> : <span className="text-warning">No location yet — the rep can set it at the first visit</span>}</InfoItem><InfoItem label="Tax numbers">{Object.entries(c.tax_numbers || {}).map(([k, v]) => `${k}: ${v}`).join(" · ") || "—"}{c.tax_class_override_name && <div className="fs-12 text-muted">tax class {c.tax_class_override_name}</div>}</InfoItem><InfoItem label="FBR">{(c.fbr_problems || []).length === 0 ? <span className="text-success"><i className="ti ti-check me-1" />Ready for tax invoices{c.fbr_registration_type ? ` · ${c.fbr_registration_type}` : ""}{c.fbr_reg_checked_at ? <div className="fs-12 text-muted">checked {date(c.fbr_reg_checked_at)}</div> : null}</span> : <span className="text-warning" title={(c.fbr_problems || []).join(" ")}>{c.fbr_problems.length} issue(s) before a tax invoice can file<div className="fs-12 text-muted">{c.fbr_problems[0]}</div></span>}</InfoItem><InfoItem label="Notes">{c.notes || "—"}</InfoItem>
      </div></div></div>
      <div className="card"><div className="card-body">
        <Tabs tabs={[...(page.can("ledger") ? [{ key: "ledger", label: "Ledger" }, { key: "statement", label: "Statement & ageing" }] : []), { key: "orders", label: "Orders" }, { key: "invoices", label: "Invoices" }, { key: "attachments", label: "Documents" }, { key: "history", label: "History" }]} active={tab} onChange={setTab} />
        {tab === "ledger" && (ledger.isLoading ? <Spinner /> : ledger.data ? <LedgerTable data={ledger.data} /> : <p className="text-muted">No access to the ledger.</p>)}
        {tab === "statement" && (statement.isLoading ? <Spinner /> : statement.data && <>
          <div className="row g-2 mb-3">{Object.entries(statement.data.ageing).map(([k, v]) => <div className="col" key={k}><div className="border rounded p-2 text-center"><div className="fs-11 text-muted">{k}</div><div className="fw-semibold">{money(v as any, 0)}</div></div></div>)}</div>
          <h6 className="fs-13">Open invoices</h6><table className="table table-sm fs-12"><thead className="table-light"><tr><th>Invoice</th><th>Date</th><th>Due</th><th className="num">Total</th><th className="num">Paid</th><th className="num">Credited</th><th className="num">Balance</th></tr></thead><tbody>{statement.data.open_invoices.map((i: any) => <tr key={i.id}><td><Link to={`/app/sales/invoices/${i.id}`}>{i.number}</Link></td><td>{date(i.date)}</td><td>{date(i.due_date)}</td><td className="num">{money(i.total)}</td><td className="num">{money(i.cash_paid)}</td><td className="num">{money(i.credited_amount)}</td><td className="num fw-semibold">{money(i.balance)}</td></tr>)}</tbody></table>
        </>)}
        {tab === "orders" && (orders.isLoading ? <Spinner /> : <table className="table table-sm fs-12"><thead className="table-light"><tr><th>Order</th><th>Date</th><th>Rep</th><th className="num">Total</th><th>Status</th></tr></thead><tbody>{orders.data?.map((o: any) => <tr key={o.id}><td><Link to={`/app/sales/orders/${o.id}`}>{o.number}</Link></td><td>{date(o.order_date)}</td><td>{o.rep_name}</td><td className="num">{money(o.total)}</td><td><StatusBadge status={o.status} /></td></tr>)}</tbody></table>)}
        {tab === "invoices" && (invoices.isLoading ? <Spinner /> : <table className="table table-sm fs-12"><thead className="table-light"><tr><th>Invoice</th><th>Date</th><th>Due</th><th className="num">Total</th><th className="num">Balance</th><th>Status</th></tr></thead><tbody>{invoices.data?.results.map((i: any) => <tr key={i.id}><td><Link to={`/app/sales/invoices/${i.id}`}>{i.number}</Link></td><td>{date(i.date)}</td><td>{date(i.due_date)}</td><td className="num">{money(i.total)}</td><td className="num">{money(i.balance)}</td><td><StatusBadge status={i.status} /></td></tr>)}</tbody></table>)}
        {tab === "attachments" && <AttachmentsTab model="Customer" id={c.id} />}
        {tab === "history" && <HistoryTab model="Customer" id={c.id} />}
      </div></div>
      <ConfirmDialog open={dlg === "block"} title="Block customer" withReason danger confirmText="Block" onClose={() => setDlg(null)} onConfirm={(r) => act("block", { reason: r })} />
      <ConfirmDialog open={dlg === "unblock"} title="Unblock customer" confirmText="Unblock" onClose={() => setDlg(null)} onConfirm={() => act("unblock")} />
      <ConfirmDialog open={dlg === "refusals"} title="Unblock for orders" message={refusals.data?.message} confirmText="Unblock" onClose={() => setDlg(null)} onConfirm={async () => { await act("refusals-unblock"); qc.invalidateQueries({ queryKey: ["customer-refusals", id] }); }} />
      <ConfirmDialog open={dlg === "delete"} title="Delete customer" message={<>Make <strong>{c.name}</strong> inactive? Their orders, invoices and ledger stay exactly as they are.</>} danger confirmText="Delete" onClose={() => setDlg(null)} onConfirm={async () => { try { await api.delete(`/api/v1/customers/${c.id}`); toast.success("Customer deleted"); qc.invalidateQueries({ queryKey: ["list", "/api/v1/customers"] }); nav("/app/customers"); } catch (e: any) { toast.error(e.message); } setDlg(null); }} />
    </>
  );
}

export function LedgerTable({ data }: { data: any }) {
  return (
    <div className="table-responsive"><table className="table table-sm fs-12 mb-0"><thead className="table-light"><tr><th>Date</th><th>Journal</th><th>Description</th><th>Account</th><th className="num">Debit</th><th className="num">Credit</th><th className="num">Balance</th></tr></thead>
      <tbody><tr className="table-light"><td colSpan={6}>Opening balance</td><td className="num">{money(data.opening_balance)}</td></tr>{data.rows.map((r: any, i: number) => <tr key={i}><td>{date(r.date)}</td><td><Link to={`/app/accounting/journals/${r.journal_id}`}>{r.journal}</Link></td><td>{r.description}</td><td className="text-muted">{r.account}</td><td className="num">{Number(r.debit) ? money(r.debit) : ""}</td><td className="num">{Number(r.credit) ? money(r.credit) : ""}</td><td className="num fw-medium">{money(r.balance)}</td></tr>)}<tr className="fw-bold"><td colSpan={6}>Closing balance</td><td className="num">{money(data.closing_balance)}</td></tr></tbody></table></div>
  );
}

export function TerritoriesPage() {
  return <CrudPage page="territories" title="Areas" crumbs={[{ label: "Customers", to: "/app/customers" }, { label: "Areas" }]} endpoint="/api/v1/territories" columns={[{ key: "name", header: "Name" }, { key: "parent_name", header: "Parent" }, { key: "customers_count", header: "Customers", num: true }]} fields={[{ name: "name", label: "Name", required: true }, { name: "parent", label: "Parent area", type: "entity", endpoint: "/api/v1/territories", mapOption: (t) => ({ id: t.id, label: t.name }) }]} />;
}

export function RoutesPage() {
  const days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  return <CrudPage page="territories" title="Routes" crumbs={[{ label: "Customers", to: "/app/customers" }, { label: "Routes" }]} endpoint="/api/v1/routes" columns={[{ key: "name", header: "Route" }, { key: "territory_name", header: "Area" }, { key: "day_of_week", header: "Day", render: (r: any) => (r.day_of_week === null ? "—" : days[r.day_of_week]) }, { key: "customers_count", header: "Customers", num: true }, { key: "is_active", header: "Active", render: (r: any) => (r.is_active ? "Yes" : "No") }]} fields={[{ name: "name", label: "Name", required: true }, { name: "territory", label: "Area", type: "entity", endpoint: "/api/v1/territories", mapOption: (t) => ({ id: t.id, label: t.name }) }, { name: "day_of_week", label: "Day of week", type: "select", options: days.map((d, i) => ({ value: String(i), label: d })) }, { name: "is_active", label: "Active", type: "checkbox", default: true }]} />;
}


/** "Registered" / "Unregistered" for FBR tax invoices — the Check button asks FBR's Get_Reg_Type for
 *  the customer's NTN/CNIC, because guessing it wrong is a filing rejection. */
function NTNWithFBRCheck({ value, onChange, cnic, customerId, checkedAt, regType, onRegType }: {
  value: string; onChange: (v: string) => void; cnic?: string; customerId?: string; checkedAt?: string; regType?: string; onRegType: (v: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState<string | null>(null);
  return (
    <>
      <div className="input-group">
        <input className="form-control" placeholder="1234567-8" maxLength={9} value={value} onChange={(e) => onChange(e.target.value)} />
        <button type="button" className="btn btn-outline-secondary text-nowrap" disabled={busy || !(value || cnic)}
          title={value || cnic ? "Ask FBR whether this NTN/CNIC is registered" : "Enter the NTN or CNIC first"}
          onClick={async () => {
            setBusy(true);
            try {
              const r = await api.post("/api/v1/fbr/check-registration", { registration_no: value || cnic, ...(customerId ? { customer_id: customerId } : {}) });
              if (r.registration_type) { onRegType(r.registration_type); setAnswer(r.registration_type); }
              else setAnswer("no answer");
            } catch (e: any) { setAnswer(e.message); } finally { setBusy(false); }
          }}><i className="ti ti-building-bank me-1" />{busy ? "Checking…" : "Check with FBR"}</button>
      </div>
      {(answer || regType) && <div className={`fs-12 mt-1 fw-semibold ${(answer || regType) === "Registered" ? "text-success" : (answer || regType) === "Unregistered" ? "text-warning" : "text-danger"}`}>{answer || regType}</div>}
    </>
  );
}
