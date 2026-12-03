import { DateInput } from "@/components/ui/DateInput";
import { ReactNode, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { usePage } from "@/lib/perms";
import { DATE_PRESETS, labelCase, presetRange } from "@/lib/format";
import { PageHeader } from "./Bits";
import { ColumnSwitch, loadHidden, saveHidden } from "./ColumnSwitch";
import { Column, DataTable, Pagination } from "./DataTable";
import { EntitySelect, Select } from "./EntitySelect";

export type FilterDef =
  | { name: string; label?: string; type: "select"; options: { value: string; label: string }[]; /** what "nothing chosen" means, when it is not "All" */ emptyLabel?: string }
  | { name: string; label?: string; type: "date" }
  | { name: string; label?: string; type: "entity"; endpoint: string; mapOption: (r: any) => { id: string; label: string; sub?: string }; query?: Record<string, any> }
  | { name: string; label?: string; type: "toggle" }
  /** One dropdown for the date range — Today … Last Month, or Custom with its From and To (owner, 3 Dec 2026). It sets
   *  `from` and `to` (date_from, date_to unless named); `name` is only its key. */
  | { name: string; label?: string; type: "period"; from?: string; to?: string };

/** The date range as one dropdown; Custom opens the From and To boxes beside it. */
function PeriodFilter({ f, values, onChange }: { f: Extract<FilterDef, { type: "period" }>; values: Record<string, any>; onChange: (patch: Record<string, any>) => void }) {
  const fromKey = f.from || "date_from", toKey = f.to || "date_to";
  const from = values[fromKey] || "", to = values[toKey] || "";
  const [picked, setPicked] = useState("");
  const [custom, setCustom] = useState(false);
  const fits = (n: string) => { const [a, b] = presetRange(n); return a === from && b === to; };
  // on the 1st This Month and Today are the same dates (on a Monday This Week): keep the one that was picked
  const shown = custom ? "custom" : !from && !to ? "" : picked && fits(picked) ? picked : DATE_PRESETS.find(fits) || "custom";
  const pick = (v: string) => {
    setCustom(v === "custom");
    if (v === "custom") return;
    setPicked(v);
    const [a, b] = v ? presetRange(v) : ["", ""];
    onChange({ [fromKey]: a, [toKey]: b });
  };
  return (
    <>
      <div className="col-xl-2 col-md-3 col-6">
        <select className="form-select" value={shown} onChange={(e) => pick(e.target.value)} title={f.label || "Date"}>
          <option value="">All dates</option>
          {DATE_PRESETS.map((n) => <option key={n} value={n}>{n}</option>)}
          <option value="custom">Custom</option>
        </select>
      </div>
      {shown === "custom" && <>
        <div className="col-xl-2 col-md-3 col-6"><DateInput className="form-control" value={from} onChange={(e) => onChange({ [fromKey]: e.target.value })} placeholder="From" title="From" /></div>
        <div className="col-xl-2 col-md-3 col-6"><DateInput className="form-control" value={to} onChange={(e) => onChange({ [toKey]: e.target.value })} placeholder="To" title="To" /></div>
      </>}
    </>
  );
}

/** Hook: query-string backed list state (page, search, ordering, filters) + data. */
export function useListQuery<T = any>(endpoint: string, opts: { defaultOrdering?: string; extraQuery?: Record<string, any>; pageSize?: number; queryKey?: any[] } = {}) {
  const [sp, setSp] = useSearchParams();
  const page = Number(sp.get("page") || 1);
  const pageSize = Number(sp.get("page_size") || opts.pageSize || 25);
  const search = sp.get("search") || "";
  const ordering = sp.get("ordering") || opts.defaultOrdering || "";
  const filters = useMemo(() => Object.fromEntries([...sp.entries()].filter(([k]) => !["page", "page_size", "search", "ordering"].includes(k))), [sp]);
  const query = { page, page_size: pageSize, search: search || undefined, ordering: ordering || undefined, ...filters, ...(opts.extraQuery || {}) };
  const q = useQuery({ queryKey: ["list", endpoint, query, ...(opts.queryKey || [])], queryFn: () => api.list<T>(endpoint, query), placeholderData: (prev) => prev });
  const set = (patch: Record<string, any>, resetPage = true) => {
    const next = new URLSearchParams(sp);
    for (const [k, v] of Object.entries(patch)) { if (v === undefined || v === null || v === "") next.delete(k); else next.set(k, String(v)); }
    if (resetPage && !("page" in patch)) next.delete("page");
    setSp(next, { replace: true });
  };
  return { ...q, page, pageSize, search, ordering, filters, set, query };
}

export function FilterBar({ filters, values, onChange, searchPlaceholder = "Search…", search, onSearch, extra }: { filters?: FilterDef[]; values: Record<string, any>; onChange: (patch: Record<string, any>) => void; searchPlaceholder?: string; search: string; onSearch: (s: string) => void; extra?: ReactNode }) {
  const [text, setText] = useState(search);
  const [round, setRound] = useState(0);   // Reset starts the Period dropdown afresh too
  // the tick boxes sit side by side in one cell, not a wide cell each (owner, 3 Dec 2026: "fit all filter fields")
  const toggles = (filters || []).filter((f) => f.type === "toggle");
  const cells: (FilterDef | "toggles")[] = [];
  for (const f of filters || []) { if (f.type !== "toggle") cells.push(f); else if (!cells.includes("toggles")) cells.push("toggles"); }
  return (
    <div className="card mb-3">
      <div className="card-body py-2">
        <form className="row g-2 align-items-center" onSubmit={(e) => { e.preventDefault(); onSearch(text); }}>
          <div className="col-xl-4 col-md-6 col-12">
            <div className="input-group flex-nowrap">
              <input className="form-control" placeholder={searchPlaceholder} value={text} onChange={(e) => setText(e.target.value)} />
              <button className="btn btn-outline-primary" type="submit" title="Search"><i className="ti ti-search" /></button>
            </div>
          </div>
          {cells.map((f) => f === "toggles"
            ? <div className="col-auto d-flex flex-wrap align-items-center gap-3 px-2" key="toggles">
                {toggles.map((t) => <div className="form-check form-check-md mb-0" key={t.name}><input className="form-check-input" type="checkbox" id={`f-${t.name}`} checked={values[t.name] === "1"} onChange={(e) => onChange({ [t.name]: e.target.checked ? "1" : "" })} /><label className="form-check-label text-nowrap" htmlFor={`f-${t.name}`}>{t.label}</label></div>)}
              </div>
            : f.type === "period"
              ? <PeriodFilter key={`${f.name}-${round}`} f={f} values={values} onChange={onChange} />
              : <div className="col-xl-2 col-md-3 col-6" key={f.name}>
                  {f.type === "select" && <Select value={values[f.name]} onChange={(v) => onChange({ [f.name]: v })} options={f.options} empty={f.emptyLabel || (f.label ? `All ${f.label.toLowerCase()}` : "All")} />}
                  {f.type === "date" && <DateInput className="form-control" value={values[f.name] || ""} onChange={(e) => onChange({ [f.name]: e.target.value })} title={f.label} placeholder={f.label} />}
                  {f.type === "entity" && <EntitySelect endpoint={f.endpoint} query={f.query} value={values[f.name]} onChange={(v) => onChange({ [f.name]: v })} mapOption={f.mapOption} placeholder={f.label || "Select"} />}
                </div>)}
          <div className="col-auto ms-auto d-flex gap-1">
            <button className="btn btn-outline-secondary" type="button" onClick={() => { setText(""); setRound(round + 1); onChange(Object.fromEntries([...Object.keys(values), "search"].map((k) => [k, ""]))); }}>Reset</button>
            {extra}
          </div>
        </form>
      </div>
    </div>
  );
}

/**
 * Config-driven list page: header + optional stat cards + filter bar + table + pagination.
 */
/**
 * Print · PDF · Excel for whatever the list is currently showing.
 *
 * The filters, the search and the ordering go with it, so the file and the screen cannot disagree — the page
 * number deliberately does not: nobody wants page 2 of their export.
 */
export function ListExports({ endpoint, title, query, hide = [] }: { endpoint: string; title: string; query: Record<string, any>; hide?: string[] }) {
  // the file's columns switched off on the page are left out of it too (owner, 27 Nov 2026)
  const params = { ...query, page: undefined, page_size: undefined, title, ...(hide.length ? { hide_columns: hide.join(",") } : {}) };
  const file = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  return (
    <div className="btn-group">
      <button className="btn btn-outline-secondary" title="Print this list" onClick={() => api.printDoc(`${endpoint}/export`, { ...params, format: "pdf" })}>
        <i className="ti ti-printer me-1" />Print
      </button>
      <button className="btn btn-outline-secondary" title="Download as PDF" onClick={() => api.download(`${endpoint}/export`, `${file}.pdf`, { ...params, format: "pdf" })}>
        <i className="ti ti-file-type-pdf me-1" />PDF
      </button>
      <button className="btn btn-outline-success" title="Download as a spreadsheet" onClick={() => api.download(`${endpoint}/export`, `${file}.xlsx`, { ...params, format: "xlsx" })}>
        <i className="ti ti-file-spreadsheet me-1" />Excel
      </button>
      <button className="btn btn-outline-secondary" title="Download as CSV" onClick={() => api.download(`${endpoint}/export`, `${file}.csv`, { ...params, format: "csv" })}>
        <i className="ti ti-file-type-csv me-1" />CSV
      </button>
    </div>
  );
}

/**
 * Which of the file's columns each column on the screen stands for: one a column names (`fields`), else the field of its
 * own name, else the same thing by another ending (Customer on the screen is customer_name and customer_code in the
 * file). A file column no screen column stands for is offered in the switch on its own.
 */
const stem = (k: string) => k.replace(/_(name|code|sku|number|no|display)$/, "");
function fileOwners(columns: Column<any>[], fileKeys: string[]) {
  const owner: Record<string, string> = {};
  for (const c of columns) for (const k of c.fields || []) if (fileKeys.includes(k) && !owner[k]) owner[k] = c.key;
  for (const k of fileKeys) if (!owner[k] && columns.some((c) => !c.fields && c.key === k)) owner[k] = k;
  for (const k of fileKeys) { const c = !owner[k] && columns.find((c) => !c.fields && stem(c.key) === stem(k)); if (c) owner[k] = c.key; }
  return owner;
}

/** The Columns switch of one list: what it hides on the table and which file columns go with it. */
function useListColumns<T>(endpoint: string, title: string, columns: Column<T>[], exports: boolean) {
  const file = useQuery({ queryKey: ["list-columns", endpoint], queryFn: () => api.get(`${endpoint}/export`, { format: "columns" }), enabled: exports, staleTime: 10 * 60_000, retry: false });
  const fileCols: { key: string; label: string }[] = file.data?.columns || [];
  const fileKeys = fileCols.map((c) => c.key);
  const onScreen = columns.filter((c) => !c.hidden);
  const owner = fileOwners(onScreen, fileKeys);
  const fileOnly = fileCols.filter((c) => !owner[c.key]);
  const store = `list.hide.${endpoint}.${title}`;
  const [picked, setPicked] = useState<string[] | null>(null);
  const valid = new Set([...onScreen.map((c) => c.key), ...fileOnly.map((c) => c.key)]);
  const hidden = (picked ?? loadHidden(store)).filter((k) => valid.has(k));
  const setHidden = (hide: string[]) => { setPicked(hide); saveHidden(store, hide); };
  const choices = [
    ...onScreen.map((c) => ({ key: c.key, label: typeof c.header === "string" && c.header.trim() ? labelCase(c.header) : labelCase(c.key) })),
    ...fileOnly.map((c) => ({ key: c.key, label: c.label, fileOnly: true })),
  ];
  const hideInFile = fileKeys.filter((k) => hidden.includes(owner[k] || k));
  return { choices, hidden, setHidden, hideInFile, table: columns.map((c) => (hidden.includes(c.key) ? { ...c, hidden: true } : c)) };
}

export function ListPage<T extends { id?: string }>({ title, crumbs, endpoint, columns, filters, searchPlaceholder, createTo, createLabel = "Add", rowLink, actions, stats, defaultOrdering, extraQuery, children, emptyText, canCreate = true, page, rowClass, exports = true }: {
  title: string; crumbs?: { label: string; to?: string }[]; endpoint: string; columns: Column<T>[]; filters?: FilterDef[]; searchPlaceholder?: string; createTo?: string; createLabel?: string; rowLink?: (r: T) => string | undefined;
  actions?: ReactNode; stats?: ReactNode; defaultOrdering?: string; extraQuery?: Record<string, any>; children?: ReactNode; emptyText?: ReactNode; canCreate?: boolean;
  /** Page key from the permission matrix: the Add button only shows when that page's "Add" switch is on. */
  page?: string; rowClass?: (r: T) => string;
  /** Print/PDF/Excel of the current list. On by default; pass false where a list is not worth a file. */
  exports?: boolean;
}) {
  const mayAdd = page ? usePage(page).add : true;
  const list = useListQuery<T>(endpoint, { defaultOrdering, extraQuery });
  const cols = useListColumns(endpoint, title, columns, exports);
  return (
    <>
      <PageHeader title={title} crumbs={crumbs || [{ label: title }]} actions={<>{exports && <ListExports endpoint={endpoint} title={title} query={list.query} hide={cols.hideInFile} />}{actions}{createTo && canCreate && mayAdd && <Link to={createTo} className="btn btn-primary"><i className="ti ti-plus me-1" />{createLabel}</Link>}</>} />
      {stats}
      {children}
      <FilterBar filters={filters} values={list.filters} onChange={(p) => list.set(p)} search={list.search} onSearch={(s) => list.set({ search: s })} searchPlaceholder={searchPlaceholder} />
      {/* every list has the Columns switch, above the table on the right (owner, 27 Nov 2026) */}
      {cols.choices.length > 1 && <div className="d-flex justify-content-end mb-2"><ColumnSwitch columns={cols.choices} hidden={cols.hidden} onChange={cols.setHidden} /></div>}
      <div className="card">
        <div className="card-body p-0">
          <DataTable paginate={false} columns={cols.table} rows={list.data?.results} loading={list.isLoading} rowLink={rowLink} ordering={list.ordering} onSort={(k) => list.set({ ordering: k })} emptyText={emptyText} rowClass={rowClass} />
          {list.data && <Pagination page={list.data.page} pages={list.data.pages} count={list.data.count} pageSize={list.pageSize} onPage={(p) => list.set({ page: p }, false)} onPageSize={(n) => list.set({ page_size: n })} />}
        </div>
      </div>
    </>
  );
}
