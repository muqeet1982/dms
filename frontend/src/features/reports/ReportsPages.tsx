import { AwaitingQty } from "@/features/inventory/AwaitingDelivery";
import { OutNotSold } from "./OutVsSold";
import { NoteInvoices } from "./NoteInvoices";
import { DateInput } from "@/components/ui/DateInput";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { date, datetime, DATE_PRESETS, labelCase, money, presetRange, qty, startOfMonth, titleCase, today } from "@/lib/format";
import { pageRights, usePerms } from "@/lib/perms";
import { toast } from "@/lib/toast";
import { Alert, PageHeader, Spinner, StatCard } from "@/components/ui/Bits";
import { EntitySelect } from "@/components/ui/EntitySelect";
import { SearchSelect } from "@/components/ui/SearchSelect";
import { Pagination } from "@/components/ui/DataTable";
import { ColumnSwitch, useHiddenColumns } from "@/components/ui/ColumnSwitch";
import "./reports.css";

// columns that hold codes, not amounts, however they look (a UPC, an NTN, a phone number) — exporters.IDENT_COL
export const IDENT_COL = /(^|_)(code|sku|upc|barcode|ntn|strn|cnic|phone|mobile|whatsapp|number|no|batch|reference|ref)(_|$)/i;

const AREA_ICON: Record<string, string> = { sales: "ti-shopping-cart", purchasing: "ti-shopping-bag", inventory: "ti-box", delivery: "ti-truck", receivables: "ti-receipt", payables: "ti-building-factory-2", financial: "ti-report-money" };

export function ReportsPage() {
  const q = useQuery({ queryKey: ["report-catalog"], queryFn: () => api.get("/api/v1/reports") });
  if (q.isLoading) return <Spinner />;
  const areas: Record<string, any[]> = {};
  for (const r of q.data || []) (areas[r.area] ||= []).push(r);
  return (
    <>
      <PageHeader title="Reports" crumbs={[{ label: "Reports" }]} />
      <div className="row g-3">{Object.entries(areas).map(([area, reports]) => (
        <div className="col-md-6 col-xl-4" key={area}><div className="card h-100"><div className="card-header d-flex align-items-center gap-2"><i className={`ti ${AREA_ICON[area] || "ti-chart-bar"} text-primary`} /><strong>{titleCase(area)}</strong><span className="badge bg-light text-dark ms-auto">{reports.length}</span></div><div className="list-group list-group-flush">{reports.map((r) => <Link key={r.key} to={`/app/reports/${r.key}`} className="list-group-item list-group-item-action fs-13">{r.title}</Link>)}</div></div></div>
      ))}</div>
    </>
  );
}

const ENTITY_ENDPOINTS: Record<string, { endpoint: string; query?: Record<string, any>; map: (r: any) => { id: string; label: string; sub?: string } }> = {
  warehouse: { endpoint: "/api/v1/settings/warehouses", map: (w) => ({ id: w.id, label: w.name }) }, customer: { endpoint: "/api/v1/customers", map: (c) => ({ id: c.id, label: c.name, sub: c.code }) }, supplier: { endpoint: "/api/v1/suppliers", map: (s) => ({ id: s.id, label: s.name }) },
  variant: { endpoint: "/api/v1/variants", map: (v) => ({ id: v.id, label: v.name, sub: v.sku }) }, category: { endpoint: "/api/v1/categories", map: (c) => ({ id: c.id, label: c.name }) }, account: { endpoint: "/api/v1/accounting/accounts", query: { is_group: false }, map: (a) => ({ id: a.id, label: `${a.code} ${a.name}` }) }, cost_centre: { endpoint: "/api/v1/accounting/cost-centres", map: (c) => ({ id: c.id, label: c.name }) }, rep: { endpoint: "/api/v1/supplier-reps", map: (r) => ({ id: r.id, label: r.name, sub: r.code }) },
  // a delivery rider (Delivery Rider Performance, 27 Nov 2026): a login, picked by name
  person: { endpoint: "/api/v1/people", map: (u) => ({ id: u.user_id || u.id, label: u.full_name || u.email }) },
  vehicle: { endpoint: "/api/v1/vehicles", map: (v) => ({ id: v.id, label: v.reg_no, sub: v.make_model }) },
  // a finished stock count (Stock count result, 30 Dec 2026)
  stock_count: { endpoint: "/api/v1/inventory/counts", query: { status: "finished" }, map: (c) => ({ id: c.id, label: c.number, sub: `${c.warehouse_name}${c.finished_at ? ` · ${datetime(c.finished_at)}` : ""}` }) },
};

/** The sale person filter: a dropdown like the report's other filters (owner, 24 Nov 2026), searchable by name or code
 *  (25 Nov), of sale persons only — not a manager or supplier with a rep record (27 Nov). Two of the same name read with their code. */
function RepSelect({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const reps = useQuery({ queryKey: ["report-reps"], queryFn: () => api.list("/api/v1/supplier-reps", { is_active: true, sale_persons: 1, page_size: 500 }), staleTime: 60_000 });
  const active = reps.data?.results || [];
  // someone no longer active, opened from a name on the summary: the filter still says who it is
  const one = useQuery({ queryKey: ["report-rep", value], queryFn: () => api.get(`/api/v1/supplier-reps/${value}`), enabled: Boolean(value && reps.data && !active.some((r: any) => r.id === value)), staleTime: 60_000, retry: false });
  const rows = [...active, ...(one.data && !active.some((r: any) => r.id === one.data.id) ? [one.data] : [])].sort((a: any, b: any) => String(a.name).localeCompare(String(b.name)));
  const seen: Record<string, number> = {};
  rows.forEach((r: any) => { const k = String(r.name).trim().toLowerCase(); seen[k] = (seen[k] || 0) + 1; });
  return <SearchSelect empty="All" value={value} onChange={onChange} options={rows.map((r: any) => ({ value: r.id, label: seen[String(r.name).trim().toLowerCase()] > 1 ? `${r.name} (${r.code})` : r.name, search: r.code }))} />;
}

/** Several at once (owner, 2 Dec 2026: "add customer type and sale person in all report and option to multiselect"): the box
 *  reads what is chosen, and opens on a list of tick boxes — with a search when the list is long. The value is a comma list. */
type PickOption = { value: string; label: string; search?: string; sub?: string };
function MultiPick({ value, onChange, options, searchable = false, width = 260, empty = "All", onSearch, loading, single }: { value: string; onChange: (v: string) => void; options: PickOption[]; searchable?: boolean; width?: number; empty?: string;
  /** the list is looked up as it is typed (customers), instead of being all here */ onSearch?: (text: string) => void; loading?: boolean; single?: boolean }) {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const chosen = (value || "").split(",").filter(Boolean);
  const type = (text: string) => { setQ(text); onSearch?.(text); };
  const shut = () => { setOpen(false); type(""); };
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) shut(); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);   // eslint-disable-line react-hooks/exhaustive-deps
  const nameOf = (v: string) => options.find((o) => o.value === v)?.label || "…";
  const toggle = (v: string) => single ? (onChange(chosen.includes(v) ? "" : v), shut()) : onChange((chosen.includes(v) ? chosen.filter((x) => x !== v) : [...chosen, v]).join(","));
  const found = options.filter((o) => onSearch || !q || `${o.label} ${o.search || ""}`.toLowerCase().includes(q.trim().toLowerCase()));
  return (
    <div className="position-relative" ref={box}>
      <button type="button" className={`form-select text-start ${chosen.length ? "rf-on" : ""}`} aria-haspopup="listbox" aria-expanded={open} title={chosen.map(nameOf).join(", ")} onClick={() => (open ? shut() : setOpen(true))}>
        <span className={`text-truncate ${chosen.length ? "fw-medium" : "text-muted"}`}>{chosen.length ? nameOf(chosen[0]) : empty}</span>
        {chosen.length > 1 && <span className="badge bg-primary ms-2 flex-shrink-0">+{chosen.length - 1}</span>}
      </button>
      {open && <div className="rf-menu" style={{ width }} onKeyDown={(e) => { if (e.key === "Escape") shut(); }}>
        {searchable && <div className="rf-search"><i className="ti ti-search" /><input autoFocus className="form-control" placeholder="Search…" value={q} onChange={(e) => type(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); if (found.length === 1) toggle(found[0].value); } }} /></div>}
        <div className="rf-list">
          {found.map((o) => <label key={o.value} className="rf-item"><input type="checkbox" className="form-check-input" checked={chosen.includes(o.value)} onChange={() => toggle(o.value)} /><span>{o.label}{o.sub && <small>{o.sub}</small>}</span></label>)}
          {!found.length && <div className="text-muted fs-12 p-2">{loading ? "Searching…" : "No Match"}</div>}
        </div>
        {chosen.length > 0 && <div className="rf-foot"><span>{chosen.length} Chosen</span><button type="button" className="btn btn-link btn-sm p-0" onClick={() => onChange("")}>Clear</button></div>}
      </div>}
    </div>
  );
}

/** A filter of the rep and company portal: its choices come with the report itself, so a login picks only among what it may see
 *  (owner, 17 Dec 2026: "Keune reporting should be same like other report like filters"). */
function PortalPick({ report, param, value, onChange, empty }: { report: string; param: { name: string; type: string; multi?: boolean }; value: string; onChange: (v: string) => void; empty?: string }) {
  const rows = useQuery<{ results: PickOption[] }>({ queryKey: ["portal-options", report, param.name], queryFn: () => api.get(`/ext/v1/reports/${report}/options`, { filter: param.name }), staleTime: 60_000 });
  return <MultiPick searchable single={!param.multi} width={param.type === "rep" ? 260 : 340} empty={empty} value={value} onChange={onChange} loading={rows.isFetching} options={rows.data?.results || []} />;
}

/** Customers to tick, looked up as you type by name, code, phone or address (owner, 17 Dec 2026, Sales by Customer). */
function CustomerMulti({ value, onChange, empty }: { value: string; onChange: (v: string) => void; empty?: string }) {
  const [text, setText] = useState("");
  const [search, setSearch] = useState("");
  useEffect(() => { const t = setTimeout(() => setSearch(text.trim()), 250); return () => clearTimeout(t); }, [text]);
  const option = (c: any): PickOption => ({ value: c.id, label: c.name, sub: [c.code, c.address].filter(Boolean).join(" · ") });
  const rows = useQuery({ queryKey: ["report-customers", search], queryFn: () => api.list("/api/v1/customers", { search: search || undefined, ordering: "name", page_size: 50 }), staleTime: 60_000, placeholderData: (prev: any) => prev });
  const chosen = (value || "").split(",").filter(Boolean);
  // the ones already chosen keep their names when a search leaves them out, or when the page opens with them
  const known = useRef<Record<string, PickOption>>({});
  const listed = (rows.data?.results || []).map(option);
  listed.forEach((o: PickOption) => { known.current[o.value] = o; });
  const missing = chosen.filter((v) => !known.current[v]);
  useQuery({ queryKey: ["report-customer-names", missing.join(",")], enabled: missing.length > 0 && Boolean(rows.data), retry: false, queryFn: async () => {
    for (const c of await Promise.all(missing.map((v) => api.get(`/api/v1/customers/${v}`).catch(() => null)))) if (c) known.current[c.id] = option(c);
    return Date.now();
  } });
  const typing = Boolean(text.trim());
  const first = chosen.map((v) => known.current[v]).filter(Boolean);
  const options = typing ? listed : [...first, ...listed.filter((o: PickOption) => !chosen.includes(o.value))];
  return <MultiPick searchable width={340} empty={empty} value={value} onChange={onChange} onSearch={setText} loading={rows.isFetching} options={typing ? [...options, ...first.filter((o) => !options.some((x) => x.value === o.value))] : options} />;
}

/** The product filter: a dropdown of the products, searchable by name, SKU, item code or UPC (owner, 2 Dec 2026: "need Product
 *  searchable dropdown field in Stock Ageing"). It looked like a text box before and was missed. */
function useProductOptions() {
  const rows = useQuery({ queryKey: ["report-products"], queryFn: () => api.list("/api/v1/variants", { is_active: true, page_size: 2000 }), staleTime: 300_000 });
  return [...(rows.data?.results || [])].sort((a: any, b: any) => String(a.name).localeCompare(String(b.name)))
    .map((v: any) => ({ value: v.id, label: v.name, search: [v.sku, v.product_sku, v.item_code, v.upc].filter(Boolean).join(" ") }));
}

function ProductSelect({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return <SearchSelect empty="All" value={value} onChange={onChange} options={useProductOptions()} />;
}

/** Several products at once, searched the same way (owner, 7 Dec 2026, Sales by Product: "add a searchable dropdown for product
 *  and it should be multiselect as well"). */
function ProductMulti({ value, onChange, empty }: { value: string; onChange: (v: string) => void; empty?: string }) {
  return <MultiPick searchable width={340} empty={empty} value={value} onChange={onChange} options={useProductOptions()} />;
}

/** Purchase orders to tick, searched by number, supplier or reference (owner, 16 Dec 2026, Ordered vs Received: "searchable dropdown po"). */
function PoMulti({ value, onChange, empty }: { value: string; onChange: (v: string) => void; empty?: string }) {
  const rows = useQuery({ queryKey: ["report-pos"], queryFn: () => api.list("/api/v1/purchase-orders", { ordering: "-date,-number", page_size: 500 }), staleTime: 60_000 });
  return <MultiPick searchable width={340} empty={empty} value={value} onChange={onChange} options={(rows.data?.results || []).filter((p: any) => p.status !== "draft").map((p: any) => ({ value: p.id, label: `${p.number} · ${date(p.date)}`, search: [p.supplier_name, p.reference, p.supplier_ref].filter(Boolean).join(" ") }))} />;
}

/** Suppliers to tick, searched by name or code. */
function SupplierMulti({ value, onChange, empty }: { value: string; onChange: (v: string) => void; empty?: string }) {
  const rows = useQuery({ queryKey: ["report-suppliers"], queryFn: () => api.list("/api/v1/suppliers", { page_size: 500 }), staleTime: 60_000 });
  return <MultiPick searchable empty={empty} value={value} onChange={onChange} options={[...(rows.data?.results || [])].sort((a: any, b: any) => String(a.name).localeCompare(String(b.name))).map((x: any) => ({ value: x.id, label: x.name, search: x.code }))} />;
}

/** Sale persons to tick, several at once: the same list as the single picker (active sale persons, a shared name with its code). */
function RepMulti({ value, onChange, empty }: { value: string; onChange: (v: string) => void; empty?: string }) {
  const reps = useQuery({ queryKey: ["report-reps"], queryFn: () => api.list("/api/v1/supplier-reps", { is_active: true, sale_persons: 1, page_size: 500 }), staleTime: 60_000 });
  const rows = [...(reps.data?.results || [])].sort((a: any, b: any) => String(a.name).localeCompare(String(b.name)));
  const seen: Record<string, number> = {};
  rows.forEach((r: any) => { const k = String(r.name).trim().toLowerCase(); seen[k] = (seen[k] || 0) + 1; });
  return <MultiPick searchable empty={empty} value={value} onChange={onChange} options={rows.map((r: any) => ({ value: r.id, label: seen[String(r.name).trim().toLowerCase()] > 1 ? `${r.name} (${r.code})` : r.name, search: r.code }))} />;
}

type Out = "print" | "pdf" | "xlsx" | "csv";

/** One report. `portal`: the same page in the rep and company portal, over the reports that login was given. */
export function ReportViewPage({ portal = false }: { portal?: boolean }) {
  const { key } = useParams();
  const [sp, setSp] = useSearchParams();
  const { can } = usePerms();
  const base = portal ? "/ext/v1/reports" : "/api/v1/reports";
  const catalog = useQuery<any[]>({ queryKey: portal ? ["portal-report-catalog"] : ["report-catalog"], queryFn: async () => portal ? (await api.get(base, { options: 1 })).results.map((r: any) => ({ ...r, params: r.filters })) : api.get(base) });
  const spec = catalog.data?.find((r: any) => r.key === key);
  const defaults = useMemo(() => { const d: Record<string, string> = {}; for (const p of spec?.params || []) { if (p.name === "date_from") d[p.name] = spec.opens_on === "month" ? startOfMonth() : today(); if (p.name === "date_to" || p.name === "as_of" || p.name === "date") d[p.name] = today(); if (p.default !== undefined) d[p.name] = p.default === "today" ? today() : String(p.default); } return d; }, [spec]);
  const params = { ...defaults, ...Object.fromEntries(sp.entries()) };
  const [draft, setDraft] = useState<Record<string, string> | null>(null);
  const [picked, setPicked] = useState("");
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(25);
  const form = draft || params;
  const q = useQuery({ queryKey: [portal ? "portal-report" : "report", key, params], queryFn: () => api.get(`${base}/${key}`, portal ? { ...params, view: "web" } : params), enabled: Boolean(spec) });
  // the columns switched off: off the table, its totals and every file
  const [hidden, setHidden] = useHiddenColumns(`${portal ? "portal" : "report"}.hide.${key}`, [...(q.data?.columns || []), ...(q.data?.export_columns || [])]);
  if (catalog.isLoading) return <Spinner />;
  if (!spec) return <Alert kind="danger">You can't open this report.</Alert>;
  const run = (values: Record<string, string> = form) => { setPage(1); setSp(new URLSearchParams(Object.fromEntries(Object.entries(values).filter(([, v]) => v !== ""))), { replace: true }); setDraft(null); };
  const hasRange = spec.params.some((p: any) => p.name === "date_from") && spec.params.some((p: any) => p.name === "date_to");
  const fits = (name: string) => { const [from, to] = presetRange(name); return form.date_from === from && form.date_to === to; };
  // on the 1st This Month and Today are the same dates: keep the one that was picked
  // dates a report can do without (Pending payments, 6 Dec 2026) open on All dates
  const datesOptional = spec.params.some((p: any) => p.name === "date_from" && p.default === "");
  const preset = datesOptional && !form.date_from && !form.date_to ? "all" : picked && fits(picked) ? picked : DATE_PRESETS.find(fits) || "";
  const pickPreset = (name: string) => {
    if (!name) return;
    if (name === "all") { setPicked(""); run({ ...form, date_from: "", date_to: "" }); return; }
    const [date_from, date_to] = presetRange(name); setPicked(name);
    // a report may set its other filters to fit a period (Pending payments: all of that period's unpaid bills)
    run({ ...form, date_from, date_to, ...(spec.preset_sets || {}) });
  };
  const allOf = (p: any) => `All ${labelCase(p.label ?? titleCase(p.name))}s`;
  const cols: string[] = q.data?.columns || [];
  // a column under a heading is named with it: "Developer 60 ml", "Keratin Straight Pack"
  const colHeads: string[] = (q.data?.header_groups || []).flatMap((g: any) => Array(g.span).fill(g.prefix === false ? "" : g.label || ""));
  // every report has the switch (owner, 27 Nov 2026); a column only the files carry (a code beside the name) is in it too
  const fileOnly: string[] = (q.data?.export_columns || []).filter((c: string) => !cols.includes(c));
  const pickable = [...cols.map((c, i) => ({ key: c, label: `${colHeads[i] || ""} ${q.data?.column_labels?.[c] ?? titleCase(c)}`.trim() })), ...fileOnly.map((c) => ({ key: c, label: q.data?.column_labels?.[c] ?? titleCase(c), fileOnly: true }))];
  const shown = cols.filter((c) => !hidden.includes(c));
  // a heading over several columns spans the ones left (the daily sheet's families)
  const groupOf: number[] = (q.data?.header_groups || []).flatMap((g: any, gi: number) => Array(g.span).fill(gi));
  const shownGroups: { label: string; span: number }[] = [];
  cols.forEach((c, i) => { if (hidden.includes(c)) return; const gi = groupOf[i]; const last = shownGroups[shownGroups.length - 1] as any; if (last && last._gi === gi) last.span += 1; else shownGroups.push({ label: q.data?.header_groups?.[gi]?.label || "", span: 1, _gi: gi } as any); });
  const send = (out: Out, hide: string[] = []) => {
    const query = { ...params, format: out === "print" ? "pdf" : out, ...(hide.length ? { hide_columns: hide.join(",") } : {}) };
    if (out === "print") api.printDoc(`${base}/${key}?${new URLSearchParams(query).toString()}`);
    else api.download(`${base}/${key}`, `${key}.${out}`, query);
  };
  const ask = (out: Out) => send(out, hidden);
  const pageCount = Math.max(1, Math.ceil((q.data?.rows.length || 0) / size));
  const pageRows: any[] = q.data?.rows.slice((Math.min(page, pageCount) - 1) * size, Math.min(page, pageCount) * size) || [];
  // a value running down a column (a category over its products) is one merged cell, as on the owner's sheets
  const spans: Record<string, number[]> = Object.fromEntries((q.data?.merge_down || []).map((c: string) => {
    const out = pageRows.map(() => 1);
    for (let s = 0, i = 1; i <= pageRows.length; i++) if (i === pageRows.length || pageRows[i][c] !== pageRows[s][c] || pageRows[i].kind) { out[s] = i - s; for (let k = s + 1; k < i; k++) out[k] = 0; s = i; }
    return [c, out];
  }));
  const isNum = (v: any) => (typeof v === "number" && Number.isFinite(v)) || (typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v) && v.length < 20);
  // words left, figures right, by column (owner, 8 Nov 2026) — the same rule as the PDF (exporters.numeric_columns)
  const numCols = new Set(cols.filter((c) => !(q.data?.text_columns || []).includes(c) && !IDENT_COL.test(c) && (q.data?.rows || []).some((r: any) => isNum(r[c])) && (q.data?.rows || []).every((r: any) => r[c] === null || r[c] === undefined || r[c] === "" || isNum(r[c]))));
  // amounts arrive with four decimals and quantities with three (the API's money and quantity fields): an amount
  // always reads 1,234.56 (owner, 27 Oct 2026), a quantity keeps its own shape (12, 1.5)
  // a column of units or counts keeps its shape too ("12", never "12.00") — same rule as the PDF (exporters.QTY_COL)
  const qtyCol = (c?: string) => !!c && /(^|_)(qty|quantity|per_box|packing|count|units|boxes|pieces|days|lines|stops|orders|invoices)(_|$)/i.test(c);
  // a percentage column reads 7% (owner, 26 Nov 2026: Discount % read 7.00 beside amounts, and a run of 0.00 as broken)
  const pctCol = (c?: string) => !!c && /(^|_)pct$/.test(c);
  // a code, a phone, a number is never an amount: 03358351090 read 3,358,351,090.00 (Overdue invoices, 26 Nov 2026)
  const fmtCell = (v: any, c?: string) => (v === null || v === undefined ? "" : c && (IDENT_COL.test(c) || (q.data?.text_columns || []).includes(c)) ? String(v) : pctCol(c) && isNum(v) ? `${Number(Number(v).toFixed(2))}%` : typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v) ? date(v) : typeof v === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(v) ? datetime(v) : isNum(v) ? (/\.\d{3}$/.test(v) || qtyCol(c) ? qty(v) : money(v)) : typeof v === "boolean" ? (v ? "yes" : "no") : typeof v === "object" ? JSON.stringify(v) : String(v));
  return (
    <>
      <PageHeader title={q.data?.title || spec.title} crumbs={[{ label: "Reports", to: portal ? "/rep/reports" : "/app/reports" }, { label: spec.title }]} actions={<>{!portal && (q.data as any)?.action && <Link className="btn btn-primary" to={(q.data as any).action.to}><i className={`ti ${(q.data as any).action.icon || "ti-arrow-right"} me-1`} />{labelCase((q.data as any).action.label)}</Link>}{(portal || pageRights("reports").extras.export) && <><button className="btn btn-outline-secondary" onClick={() => ask("print")}><i className="ti ti-printer me-1" />Print</button><button className="btn btn-outline-secondary" onClick={() => ask("pdf")}><i className="ti ti-file-type-pdf me-1" />PDF</button><button className="btn btn-outline-success" onClick={() => ask("xlsx")}><i className="ti ti-file-type-xls me-1" />Excel</button><button className="btn btn-outline-secondary" onClick={() => ask("csv")}><i className="ti ti-file-type-csv me-1" />CSV</button></>}</>} />
      {spec.params.length > 0 && <div className="card mb-3"><div className="card-body py-3"><form className="report-filters" onSubmit={(e) => { e.preventDefault(); run(); }}>
        {hasRange && <div><label className="rf-label">{datesOptional ? "Date" : "Period"}</label><select className="form-select" value={preset} onChange={(e) => pickPreset(e.target.value)}>{datesOptional ? <><option value="all">All dates</option>{DATE_PRESETS.map((n) => <option key={n} value={n}>{n}</option>)}<option value="">Custom</option></> : <><option value="">Custom</option>{DATE_PRESETS.map((n) => <option key={n} value={n}>{n}</option>)}</>}</select></div>}
        {spec.params.map((p: any) => <div key={p.name}><label className="rf-label">{p.label ?? titleCase(p.name)}</label>{p.type === "date" ? <DateInput className="form-control" value={form[p.name] || ""} onChange={(e) => setDraft({ ...form, [p.name]: e.target.value })} /> : p.type === "number" ? <input type="number" className="form-control" value={form[p.name] || ""} onChange={(e) => setDraft({ ...form, [p.name]: e.target.value })} /> : p.type === "checkbox" ? <div className="form-check form-switch pt-1"><input type="checkbox" className="form-check-input" checked={["1", "true", "yes"].includes(String(form[p.name] || "").toLowerCase())} onChange={(e) => setDraft({ ...form, [p.name]: e.target.checked ? "1" : "" })} /></div> : p.type === "select" ? <select className="form-select" value={form[p.name] || ""} onChange={(e) => setDraft({ ...form, [p.name]: e.target.value })}>{p.options.map((o: string) => <option key={o} value={o}>{o || "All"}</option>)}</select> : portal && ["customer", "variant", "rep"].includes(p.type) ? <PortalPick report={key!} param={p} empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "variant" && p.multi ? <ProductMulti empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "variant" ? <ProductSelect value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "po" ? <PoMulti empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "supplier" && p.multi ? <SupplierMulti empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "rep" && p.multi ? <RepMulti empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "customer" && p.multi ? <CustomerMulti empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : p.type === "customer_type" ? <MultiPick empty={allOf(p)} value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} options={(p.options || []).map((o: string) => ({ value: o, label: o }))} /> : p.type === "rep" ? <RepSelect value={form[p.name] || ""} onChange={(v) => setDraft({ ...form, [p.name]: v })} /> : ENTITY_ENDPOINTS[p.type] ? <EntitySelect endpoint={ENTITY_ENDPOINTS[p.type].endpoint} query={ENTITY_ENDPOINTS[p.type].query} mapOption={ENTITY_ENDPOINTS[p.type].map} value={form[p.name] || null} onChange={(v) => setDraft({ ...form, [p.name]: v || "" })} placeholder={p.placeholder || "All"} /> : <input className="form-control" value={form[p.name] || ""} onChange={(e) => setDraft({ ...form, [p.name]: e.target.value })} />}</div>)}
        <div className="rf-actions"><button className="btn btn-primary" type="submit"><i className="ti ti-player-play me-1" />Run</button><button className="btn btn-outline-secondary" type="button" onClick={() => { setPicked(""); run({}); }}>Reset</button></div>
      </form></div></div>}
      {/* a report that leads with its own cards does not repeat its totals as a second row of them (owner, 24 Nov 2026) */}
      {q.data?.totals && !q.data.totals_in_rows && !q.data.summary?.length && Object.keys(q.data.totals).length > 0 && <div className="d-flex flex-wrap gap-2 mb-3">{Object.entries(q.data.totals).filter(([k]) => !hidden.includes(k)).map(([k, v]) => <div key={k} className="border rounded bg-white px-3 py-2"><div className="fs-11 text-muted">{q.data.column_labels?.[k] ?? titleCase(k)}</div>{k === "out_not_sold" && q.data.out_vs_sold ? <OutNotSold tie={q.data.out_vs_sold} title={q.data.rows[0]?.name} /> : <div className={`fw-bold ${k === "balanced" ? (v ? "text-success" : "text-danger") : ""}`}>{fmtCell(v, k)}</div>}</div>)}</div>}
      {/* a report can lead with a few figures (Pending payments, 24 Nov 2026) */}
      {q.data?.summary?.length ? <div className="row g-3 mb-3">{q.data.summary.map((c: any) => <div className="col-6 col-md" key={c.label}><StatCard compact={q.data.summary.length > 4} label={labelCase(c.label)} value={c.qty ? qty(c.value) : money(c.value)} sub={c.sub ?? (c.count != null ? `${c.count} invoice${c.count === 1 ? "" : "s"}` : undefined)} icon={c.icon || (c.tone === "danger" ? "ti-alert-triangle" : c.tone === "warning" ? "ti-calendar-due" : "ti-coins")} color={c.tone || "primary"}
          /* a card can be a filter (Stock count result: Lower Than Qty, Extra ...) */ to={c.params ? `?${new URLSearchParams(Object.fromEntries(Object.entries({ ...params, ...c.params }).filter(([, v]) => v !== "" && v != null)) as Record<string, string>).toString()}` : undefined} /></div>)}</div> : null}
      {cols.length > 0 && <div className="d-flex justify-content-end mb-2"><ColumnSwitch columns={pickable} hidden={hidden} onChange={setHidden} /></div>}
      <div className="card"><div className="card-body p-0">{q.isLoading ? <Spinner /> : <div className="table-responsive"><table className={`table table-sm table-hover report-table mb-0 ${q.data.header_groups && !q.data.plain_header ? "report-grouped" : ""} ${q.data.column_lines ? "report-lines" : ""}`}><thead className={q.data.header_groups && !q.data.plain_header ? "" : "table-light"}>{q.data.header_groups && (() => { const seps: number[] = []; let at = 0; shownGroups.forEach((g: any, gi: number) => { if (at > 0 && (g.span > 1 || shownGroups[gi - 1]?.span > 1)) seps.push(at); at += g.span; }); (q.data as any)._seps = seps; return <tr className="rg-top">{shownGroups.map((g: any, i: number) => <th key={i} colSpan={g.span} className={`text-center ${g.span > 1 && i > 0 ? "rg-sep" : ""}`}>{g.label}</th>)}</tr>; })()}<tr className={q.data.header_groups ? "rg-sub" : ""}>{shown.map((c, i) => <th key={c} className={`${numCols.has(c) ? "num" : ""} ${((q.data as any)._seps || []).includes(i) ? "rg-sep" : ""}`}>{q.data.column_labels?.[c] ?? titleCase(c)}</th>)}</tr></thead>
        <tbody>{pageRows.map((r: any, i: number) => <tr key={i} className={r.is_group ? "fw-semibold table-light" : ""}>{shown.map((c, ci) => spans[c]?.[i] === 0 ? null : <td key={c} rowSpan={spans[c]?.[i] > 1 ? spans[c][i] : undefined} className={`${spans[c] ? "align-middle border-end" : ""} ` + `${numCols.has(c) ? "num" : ""} ${q.data.faint_zeros && isNum(r[c]) && Number(r[c]) === 0 ? "opacity-25" : ""} ${((q.data as any)._seps || []).includes(ci) ? "rg-sep" : ""} ${({ success: "text-success", danger: "text-danger", bold: "fw-bold" } as any)[q.data.column_styles?.[c]] || ""}`} style={c === "name" && r.level ? { paddingLeft: 8 + (r.level - 1) * 16 } : undefined}>{q.data.popups?.[c]?.kind === "awaiting_delivery" && Number(r[c]) > 0 ? <AwaitingQty value={r[c]} params={Object.fromEntries(Object.entries(q.data.popups[c].params as Record<string, string>).map(([k, f]) => [k, r[f]]))} title={r.name || r.product} /> : q.data.downloads?.[c] && r[q.data.downloads[c].url] ? <button type="button" className="btn btn-sm btn-outline-danger py-0 px-2" onClick={() => api.download(r[q.data.downloads[c].url])}><i className="ti ti-file-type-pdf me-1" />{r[c]}</button> : q.data.links?.[c] && (r[q.data.links[c].href] || r[q.data.links[c].id]) ? <Link target="_blank" rel="noopener noreferrer" to={q.data.links[c].href ? r[q.data.links[c].href] : `${q.data.links[c].to}${r[q.data.links[c].id]}${q.data.links[c].query ? `?${q.data.links[c].query}` : ""}`}>{c === "view" ? <><i className="ti ti-eye me-1" />{r[c]}</> : fmtCell(r[c], c)}</Link> : c === "journal" && r.journal_id ? <Link to={`/app/accounting/journals/${r.journal_id}`}>{r[c]}</Link> : c === "name" && r.account_id && !r.is_group ? <Link to={`/app/accounting/accounts/${r.account_id}`}>{r[c]}</Link> : c === q.data.drill?.column && r.key && r.key !== "None" ? <Link to={`/app/reports/${q.data.drill.report}?${new URLSearchParams({ ...params, [q.data.drill.param]: r.key }).toString()}`}>{fmtCell(r[c], c)}</Link> : fmtCell(r[c], c)}{q.data.tags?.[c] && r[q.data.tags[c]] ? <span className="badge bg-secondary-light text-secondary ms-2 fw-medium">{r[q.data.tags[c]]}</span> : null}{q.data.notes?.[c] && r[q.data.notes[c]] ? <div className="text-muted fs-11" style={String(r[q.data.notes[c]]).includes("\n") ? { whiteSpace: "pre" } : undefined}>{(q.data as any).note_lists?.[c] && r[(q.data as any).note_lists[c].rows]?.length ? <NoteInvoices text={r[q.data.notes[c]]} rows={r[(q.data as any).note_lists[c].rows]} title={(q.data as any).note_lists[c].title} who={r.label} /> : r[q.data.notes[c]]}</div> : null}</td>)}</tr>)}{q.data && !q.data.rows.length && <tr><td colSpan={shown.length || 1} className="text-muted text-center py-4">No data for these parameters</td></tr>}</tbody></table></div>}
        {(q.data?.rows.length || 0) > size && <Pagination page={Math.min(page, pageCount)} pages={pageCount} count={q.data.rows.length} pageSize={size} onPage={setPage} onPageSize={(n) => { setSize(n); setPage(1); }} />}</div></div>
      {q.data?.compare && <div className="card mt-3"><div className="card-header"><strong>Comparison period</strong></div><div className="card-body"><div className="d-flex flex-wrap gap-2">{Object.entries(q.data.compare.totals).map(([k, v]) => <div key={k} className="border rounded px-3 py-2"><div className="fs-11 text-muted">{titleCase(k)}</div><div className="fw-bold">{fmtCell(v, k)}</div></div>)}</div></div></div>}
    </>
  );
}
