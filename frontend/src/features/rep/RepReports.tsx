import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { DateInput } from "@/components/ui/DateInput";
import { Alert, EmptyState, PageHeader, Spinner } from "@/components/ui/Bits";
import { DATE_PRESETS, date, labelCase, money, presetRange, qty } from "@/lib/format";

type Filter = { name: string; type: string; label?: string; options?: string[]; default?: any };
type Item = { key: string; title: string; group: string; about: string; filters: Filter[] };
const useReportList = () => useQuery<{ results: Item[] }>({ queryKey: ["rep-reports"], queryFn: () => api.get("/ext/v1/reports") });

/** The reports this login was given (owner, 17 Dec 2026) — the same list the mobile app opens. */
export function RepReportsPage() {
  const q = useReportList();
  if (q.isLoading) return <Spinner />;
  const rows = q.data?.results || [];
  return (
    <>
      <PageHeader title="Reports" crumbs={[{ label: "Reports" }]} />
      {!rows.length && <EmptyState text="No reports yet." />}
      <div className="row g-3">{[...new Set(rows.map((r) => r.group))].map((g) => (
        <div className="col-md-6 col-xl-4" key={g}><div className="card h-100"><div className="card-header"><strong>{labelCase(g)}</strong></div>
          <div className="list-group list-group-flush">{rows.filter((r) => r.group === g).map((r) => <Link key={r.key} to={`/rep/reports/${r.key}`} className="list-group-item list-group-item-action fs-13">{labelCase(r.title)}</Link>)}</div></div></div>))}
      </div>
    </>
  );
}

const cell = (v: any, type: string) => (v === null || v === undefined || v === "" ? "" : type === "money" ? money(v) : type === "number" ? qty(v) : type === "pct" ? `${Number(Number(v).toFixed(2))}%` : type === "date" ? date(v) : String(v));
const right = (type: string) => (["money", "number", "pct"].includes(type) ? "num" : "");

/** One report, as the phone gets it: its filters, cards, rows and totals, with every column already typed by the server. */
export function RepReportPage() {
  const { key } = useParams();
  const [sp, setSp] = useSearchParams();
  const list = useReportList();
  const item = list.data?.results.find((r) => r.key === key);
  const chosen = Object.fromEntries(sp.entries());
  const q = useQuery<any>({ queryKey: ["rep-report", key, chosen], queryFn: () => api.get(`/ext/v1/reports/${key}`, chosen), enabled: Boolean(item) });
  const [draft, setDraft] = useState<Record<string, string>>({});
  if (list.isLoading) return <Spinner />;
  if (!item) return <Alert kind="danger">You can't open this report.</Alert>;
  const form: Record<string, string> = { ...(q.data?.params || {}), ...chosen, ...draft };
  const run = (values: Record<string, string>) => { setDraft({}); setSp(new URLSearchParams(Object.fromEntries(Object.entries(values).filter(([, v]) => v))), { replace: true }); };
  const shown = item.filters.filter((f) => ["date", "select", "number"].includes(f.type));
  const ranged = shown.some((f) => f.name === "date_from") && shown.some((f) => f.name === "date_to");
  const preset = DATE_PRESETS.find((n) => { const [a, b] = presetRange(n); return form.date_from === a && form.date_to === b; }) || "";
  const cols: any[] = q.data?.columns || [];
  const totals = q.data?.totals || {};
  return (
    <>
      <PageHeader title={labelCase(item.title)} crumbs={[{ label: "Reports", to: "/rep/reports" }, { label: labelCase(item.title) }]} />
      {shown.length > 0 && <div className="card mb-3"><div className="card-body py-2"><form className="row g-2 align-items-end" onSubmit={(e) => { e.preventDefault(); run(form); }}>
        {ranged && <div className="col-md-2 col-6"><label className="form-label fs-11 mb-1">Preset</label><select className="form-select form-select-sm" value={preset} onChange={(e) => { if (!e.target.value) return; const [date_from, date_to] = presetRange(e.target.value); run({ ...form, date_from, date_to }); }}><option value="">Custom</option>{DATE_PRESETS.map((n) => <option key={n} value={n}>{n}</option>)}</select></div>}
        {shown.map((f) => <div className="col-md-2 col-6" key={f.name}><label className="form-label fs-11 mb-1">{labelCase(f.label || f.name.replace(/_/g, " "))}</label>{f.type === "date"
          ? <DateInput className="form-control form-control-sm" value={form[f.name] || ""} onChange={(e) => setDraft({ ...draft, [f.name]: e.target.value })} />
          : f.type === "number" ? <input type="number" className="form-control form-control-sm" value={form[f.name] || ""} onChange={(e) => setDraft({ ...draft, [f.name]: e.target.value })} />
          : <select className="form-select form-select-sm" value={form[f.name] ?? String(f.default ?? "")} onChange={(e) => run({ ...form, [f.name]: e.target.value })}>{(f.options || []).map((o) => <option key={o} value={o}>{o ? labelCase(o) : "All"}</option>)}</select>}</div>)}
        <div className="col-auto"><button className="btn btn-primary btn-sm" type="submit"><i className="ti ti-player-play me-1" />Run</button></div>
      </form></div></div>}
      {q.isLoading ? <Spinner /> : q.isError ? <Alert kind="danger">{(q.error as any).message}</Alert> : (
        <>
          {Boolean(q.data.summary?.length) && <div className="d-flex flex-wrap gap-2 mb-3">{q.data.summary.map((c: any) => <div key={c.label} className="border rounded bg-white px-3 py-2"><div className="fs-11 text-muted">{labelCase(c.label)}</div><div className="fw-bold">{cell(c.value, c.type)}</div></div>)}</div>}
          <div className="card"><div className="card-body p-0"><div className="table-responsive"><table className="table table-sm table-hover report-table mb-0">
            <thead className="table-light"><tr>{cols.map((c) => <th key={c.key} className={right(c.type)}>{labelCase(c.label)}</th>)}</tr></thead>
            <tbody>{q.data.rows.map((r: any, i: number) => <tr key={i}>{cols.map((c) => <td key={c.key} className={right(c.type)}>{cell(r[c.key], c.type)}</td>)}</tr>)}
              {!q.data.rows.length && <tr><td colSpan={cols.length || 1} className="text-center text-muted py-4">No data for these filters</td></tr>}</tbody>
            {q.data.rows.length > 0 && !q.data.totals_in_rows && cols.some((c) => c.key in totals) && <tfoot className="fw-bold table-light"><tr>{cols.map((c, i) => <td key={c.key} className={right(c.type)}>{c.key in totals ? cell(totals[c.key], c.type) : i === 0 ? "Total" : ""}</td>)}</tr></tfoot>}
          </table></div></div></div>
        </>
      )}
    </>
  );
}
