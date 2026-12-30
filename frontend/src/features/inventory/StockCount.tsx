/**
 * Stock count by scanning (owner, 30 Dec 2026): "scan qr or bar code and add qty ... once stock count is done, it should
 * tell me what is lower than qty and which items are extra. 2 options when start stock count: scan and enter qty, or scan
 * each item one by one as fast as possible without error or duplicate scan". Also: start, cancel, delete or restart a
 * count, and the result in Excel and PDF.
 *
 * Every scan is kept on this device first (it survives a refresh or a lost connection) and sent in batches, each with its
 * own id, so a retry never counts twice. The software's Qty is not shown while counting; the result compares at the end.
 */
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { boxes, datetime, labelCase, qty } from "@/lib/format";
import { useAuth } from "@/lib/auth";
import { useAction, useDoc, useWarehouses } from "@/lib/hooks";
import { pageRights, usePage } from "@/lib/perms";
import { useScanListener } from "@/lib/scan";
import { toast } from "@/lib/toast";
import { Field, PageHeader, SaveError, Spinner, StatCard, StatusBadge } from "@/components/ui/Bits";
import { Column } from "@/components/ui/DataTable";
import { ListPage } from "@/components/ui/ListPage";
import { ConfirmDialog, Modal } from "@/components/ui/Modal";
import { useHiddenColumns } from "@/components/ui/ColumnSwitch";

const BASE = "/api/v1/inventory/counts";
const RESULT = "stock_count_result";
const RESULT_COLUMNS = ["name", "item_code", "upc", "result", "system_qty", "counted_qty", "difference_qty", "awaiting", "value", "by", "counted_at", "note"];
const SHOW = { lower: "Lower Than Qty", extra: "Extra", not_counted: "Not Counted", matched: "Matched" } as const;
// a scanner that reads one label twice sends it again within a few hundredths of a second; nobody presents two pieces that fast
const DOUBLE_READ_MS = 300;
// the camera reads a label many times a second while it is in view: a piece counts again only after it has left the view
const CAMERA_GONE_MS = 800;
const MAX_QTY = 99999;

const WAYS = [
  { key: "qty", label: "Scan And Type Qty", icon: "ti-keyboard" },
  { key: "each", label: "Scan Each Piece", icon: "ti-scan" },
];

const resultLink = (id: string, show?: string) => `/app/reports/${RESULT}?${new URLSearchParams({ count: id, ...(show ? { show } : {}) }).toString()}`;

// ------------------------------------------------------------------------------------------------------------ list
export function CountsPage() {
  const page = usePage("counts");
  const qc = useQueryClient();
  const [del, setDel] = useState<any>(null);
  const [reset, setReset] = useState<any>(null);
  const [deleting, setDeleting] = useState(false);
  const [joining, setJoining] = useState(false);
  const startAgain = async () => {
    if (!reset || deleting) return;
    setDeleting(true);
    try {
      await api.post(`${BASE}/${reset.id}/restart`, {});
      try { localStorage.removeItem(`stock-count:${reset.id}`); } catch { /* nothing kept */ }
      qc.invalidateQueries({ queryKey: ["list", BASE] });
      qc.invalidateQueries({ queryKey: ["doc", BASE, reset.id] });
      toast.success(`${reset.number} started again from 0`);
      setReset(null);
    } catch (e: any) { toast.error(e.message); } finally { setDeleting(false); }
  };
  const remove = async () => {
    if (!del || deleting) return;
    setDeleting(true);
    try {
      await api.delete(`${BASE}/${del.id}`);
      try { localStorage.removeItem(`stock-count:${del.id}`); } catch { /* nothing kept */ }
      qc.invalidateQueries({ queryKey: ["list", BASE] });
      toast.success(`${del.number} deleted`);
      setDel(null);
    } catch (e: any) { toast.error(e.message); } finally { setDeleting(false); }
  };
  const cols: Column<any>[] = [
    { key: "number", header: "Count #", render: (c) => <span className="fw-semibold text-dark">{c.number}</span> },
    { key: "warehouse_name", header: "Warehouse" },
    { key: "mode_label", header: "Way", render: (c) => c.mode_label || "—" },
    { key: "products", header: "Products", num: true, render: (c) => qty(c.products) },
    { key: "pieces", header: "Pieces", num: true, render: (c) => qty(c.pieces) },
    { key: "created_at", header: "Started", fields: ["created_at", "started_by_name"], render: (c) => <>{datetime(c.created_at)}<div className="text-muted fs-11">{c.started_by_name}</div></> },
    { key: "status", header: "Status", fields: ["status", "finished_at", "joined_into_number"], render: (c) => <><StatusBadge status={c.status} />{c.joined_into_number ? <div className="text-muted fs-11 mt-1">Joined Into {c.joined_into_number}</div> : c.finished_at && <div className="text-muted fs-11 mt-1">{datetime(c.finished_at)}</div>}</> },
  ];
  // a delete button on each row (owner, 30 Dec 2026); a count posted to stock as an adjustment has none
  // and Reset beside it: the count starts again from 0
  if (page.delete || page.edit) cols.push({ key: "actions", header: "", className: "no-row-click text-end text-nowrap", render: (c) => (c.status === "posted" ? null : <div className="d-inline-flex gap-1">
    {page.edit && <button className="btn btn-sm btn-outline-secondary py-0" title={`Reset ${c.number}`} onClick={(e) => { e.stopPropagation(); setReset(c); }}><i className="ti ti-refresh me-1" />Reset</button>}
    {page.delete && <button className="btn btn-sm btn-outline-danger py-0" title={`Delete ${c.number}`} onClick={(e) => { e.stopPropagation(); setDel(c); }}><i className="ti ti-trash me-1" />Delete</button>}
  </div>) });
  return (
    <>
      <ListPage title="Stock Counts" crumbs={[{ label: "Stock", to: "/app/inventory/stock" }, { label: "Stock Counts" }]} endpoint={BASE} columns={cols} rowLink={(c) => `/app/inventory/counts/${c.id}`} page="counts" createTo="/app/inventory/counts/new" createLabel="Start Stock Count" defaultOrdering="-created_at"
        actions={page.edit && <button className="btn btn-outline-primary" onClick={() => setJoining(true)}><i className="ti ti-arrows-join me-1" />Join Counts</button>} />
      {joining && <JoinCounts onClose={() => setJoining(false)} />}
      <ConfirmDialog open={!!reset} danger title={`Reset ${reset?.number || ""}?`} message={`Every scan on ${reset?.number || ""} is cleared and the count starts again from 0.`} confirmText="Reset" loading={deleting} onConfirm={startAgain} onClose={() => setReset(null)} />
      <ConfirmDialog open={!!del} danger title={`Delete ${del?.number || ""}?`} message={`${del?.number || ""} and all its scans are deleted. Stock does not change.`} confirmText="Delete" loading={deleting} onConfirm={remove} onClose={() => setDel(null)} />
    </>
  );
}

/**
 * Several counts of one warehouse made into one (owner, 30 Dec 2026: "they did it 6 Stock Counts. make it in one"). Pick
 * the counts; the products counted in more than one of them are listed with each count's qty and what they add up to.
 */
function JoinCounts({ onClose }: { onClose: () => void }) {
  const nav = useNavigate();
  const qc = useQueryClient();
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const list = useQuery({ queryKey: ["count-join-list"], queryFn: () => api.get(BASE, { page_size: 100, ordering: "-created_at" }) });
  const rows: any[] = (((list.data as any)?.results ?? list.data ?? []) as any[]).filter((c) => c.mode && c.status !== "posted" && !c.joined_into);
  const wh = rows.find((c) => c.id === picked[0])?.warehouse;
  const check = useQuery({ queryKey: ["count-join-check", picked], enabled: picked.length > 1, retry: false, queryFn: () => api.get(`${BASE}/join`, { counts: picked.join(",") }) });
  const ck = picked.length > 1 ? (check.data as any) : null;
  const toggle = (id: string) => setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id]));
  const join = async () => {
    if (busy || picked.length < 2) return;
    setBusy(true);
    try {
      const made: any = await api.post(`${BASE}/join`, { counts: picked });
      qc.invalidateQueries({ queryKey: ["list", BASE] });
      qc.invalidateQueries({ queryKey: ["count-join-list"] });
      toast.success(`${made.number} made from ${picked.length} counts`);
      nav(`/app/inventory/counts/${made.id}`);
    } catch (e: any) { toast.error(e.message); } finally { setBusy(false); }
  };
  return (
    <Modal open size="xl" title="Join Counts" onClose={onClose} footer={<>
      <button className="btn btn-light" onClick={onClose}>Close</button>
      <button className="btn btn-primary" disabled={picked.length < 2 || busy || !ck} onClick={join}>{busy ? <span className="spinner-border spinner-border-sm me-1" /> : <i className="ti ti-arrows-join me-1" />}Join {picked.length > 1 ? `${picked.length} Counts ` : ""}Into One</button>
    </>}>
      {list.isLoading ? <Spinner /> : !rows.length ? <div className="text-muted text-center py-4">No counts to join.</div> : (
        <div className="table-responsive border rounded" style={{ maxHeight: "40vh" }}>
          <table className="table table-sm table-hover align-middle mb-0">
            <thead className="table-light" style={{ position: "sticky", top: 0 }}><tr><th style={{ width: 36 }} /><th>Count #</th><th>Warehouse</th><th>Way</th><th className="text-end">Products</th><th className="text-end">Pieces</th><th>Started</th><th>Status</th></tr></thead>
            <tbody>{rows.map((c) => {
              const off = !!wh && c.warehouse !== wh;
              const on = picked.includes(c.id);
              return (
                <tr key={c.id} className={on ? "table-primary" : off ? "text-muted" : ""} style={{ cursor: off ? "not-allowed" : "pointer" }} onClick={() => !off && toggle(c.id)}>
                  <td><input type="checkbox" className="form-check-input" checked={on} disabled={off} readOnly aria-label={`Pick ${c.number}`} /></td>
                  <td className="fw-semibold">{c.number}</td><td>{c.warehouse_name}</td><td>{c.mode_label}</td>
                  <td className="text-end">{qty(c.products)}</td><td className="text-end">{qty(c.pieces)}</td>
                  <td className="text-nowrap">{datetime(c.created_at)}</td><td><StatusBadge status={c.status} /></td>
                </tr>
              );
            })}</tbody>
          </table>
        </div>
      )}
      {picked.length > 1 && check.isFetching && !ck && <div className="mt-3"><Spinner /></div>}
      {picked.length > 1 && check.error && <div className="alert alert-danger py-2 mt-3 mb-0">{(check.error as any).message}</div>}
      {ck && <div className="mt-3">
        <div className="d-flex flex-wrap gap-2 mb-2">
          <span className="badge bg-primary-light text-primary fs-13 px-3 py-2">{qty(ck.products)} Products</span>
          <span className="badge bg-primary-light text-primary fs-13 px-3 py-2">{qty(ck.pieces)} Pieces</span>
          <span className={`badge fs-13 px-3 py-2 ${ck.in_more_than_one.length ? "bg-warning-light text-warning" : "bg-success-light text-success"}`}>{ck.in_more_than_one.length} In More Than One Count</span>
        </div>
        {ck.in_more_than_one.length > 0 && <div className="table-responsive border rounded" style={{ maxHeight: "30vh" }}>
          <table className="table table-sm align-middle mb-0">
            <thead className="table-light" style={{ position: "sticky", top: 0 }}><tr><th>Product</th><th>Counts</th><th className="text-end">Joined Qty</th></tr></thead>
            <tbody>{ck.in_more_than_one.map((r: any) => (
              <tr key={r.variant}><td>{r.name}{r.item_code && <div className="text-muted fs-11">{r.item_code}</div>}</td>
                <td className="fs-12">{r.counts.map((x: any) => <span key={x.number} className="badge bg-light text-dark border me-1">{x.number}: {qty(x.qty)}</span>)}</td>
                <td className="text-end fw-semibold">{qty(r.total)}</td></tr>
            ))}</tbody>
          </table>
        </div>}
      </div>}
    </Modal>
  );
}

// ----------------------------------------------------------------------------------------------------------- start
export function CountFormPage() {
  const nav = useNavigate();
  const warehouses = useWarehouses();
  const owner = useAuth((s) => Boolean(s.me?.is_owner));
  const [form, setForm] = useState({ warehouse: "", mode: "", notes: "", show_qty: false });
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const warehouse = form.warehouse || warehouses.defaultId || "";
  const start = async () => {
    if (busy) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await api.post(BASE, { warehouse, mode: form.mode, type: "full", notes: form.notes, show_qty: owner && form.show_qty }, true);
      nav(`/app/inventory/counts/${r.id}`);
    } catch (e: any) {
      setErr(e.message);
      toast.error(e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <PageHeader title="Start Stock Count" crumbs={[{ label: "Stock Counts", to: "/app/inventory/counts" }, { label: "Start" }]} />
      <SaveError error={err} what="document" />
      <div className="card"><div className="card-body">
        <div className="row">
          <Field label="Warehouse *" col="col-md-4"><select className="form-select" value={warehouse} onChange={(e) => setForm({ ...form, warehouse: e.target.value })}><option value="">Select…</option>{warehouses.rows.map((w: any) => <option key={w.id} value={w.id}>{w.name}</option>)}</select></Field>
          <Field label="Notes" col="col-md-8"><input className="form-control" value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} /></Field>
        </div>
        <label className="form-label">How To Count *</label>
        <div className="row g-3 mb-3">
          {WAYS.map((w) => (
            <div className="col-md-6" key={w.key}>
              <button type="button" className={`btn w-100 py-4 border-2 ${form.mode === w.key ? "btn-primary" : "btn-outline-primary"}`} onClick={() => setForm({ ...form, mode: w.key })}>
                <i className={`ti ${w.icon} d-block mb-2`} style={{ fontSize: 36 }} /><span className="fs-16 fw-semibold">{w.label}</span>
              </button>
            </div>
          ))}
        </div>
        {owner && <div className="form-check form-switch mb-3"><input className="form-check-input" type="checkbox" id="show-qty" checked={form.show_qty} onChange={(e) => setForm({ ...form, show_qty: e.target.checked })} /><label className="form-check-label fw-medium" htmlFor="show-qty">Show Qty While Counting</label></div>}
        <div className="text-end"><button className="btn btn-primary btn-lg" disabled={!warehouse || !form.mode || busy} onClick={start}><i className="ti ti-player-play me-1" />Start Count</button></div>
      </div></div>
    </>
  );
}

// ---------------------------------------------------------------------------------------------------------- detail
export function CountDetailPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const qc = useQueryClient();
  const counts = usePage("counts");
  const q = useDoc(BASE, id, { fresh: true });
  const { run, busy } = useAction(BASE, id, [["list", BASE]]);
  const [ask, setAsk] = useState<"" | "finish" | "restart" | "cancel" | "delete" | "reopen">("");
  const counter = useRef<{ flushAll: () => Promise<number>; clear: () => void } | null>(null);
  const [hidden] = useHiddenColumns(`report.hide.${RESULT}`, RESULT_COLUMNS);
  if (q.isLoading) return <Spinner />;
  const c = q.data;
  if (!c) return null;
  const counting = c.status === "counting";
  const finished = c.status === "finished";
  const mayExport = pageRights("reports").extras.export;
  const file = (format: "xlsx" | "pdf") => api.download(`/api/v1/reports/${RESULT}`, `${c.number}.${format}`, { count: c.id, format, ...(hidden.length ? { hide_columns: hidden.join(",") } : {}) });
  const print = () => api.printDoc(`/api/v1/reports/${RESULT}`, { count: c.id, format: "pdf", ...(hidden.length ? { hide_columns: hidden.join(",") } : {}) });

  const finish = async () => {
    const left = (await counter.current?.flushAll()) ?? 0;
    if (left) { setAsk(""); toast.error(`${left} scan${left === 1 ? " is" : "s are"} not saved yet. Check the internet and try again.`); return; }
    try { await run("finish", {}, { success: `${c.number} finished` }); nav(resultLink(c.id)); } catch { /* the message is shown */ } finally { setAsk(""); }
  };
  const restart = async () => {
    try { await run("restart", {}, { success: `${c.number} started again` }); counter.current?.clear(); } catch { /* the message is shown */ } finally { setAsk(""); }
  };
  const cancel = async () => { try { await run("cancel", {}, { success: `${c.number} cancelled` }); } catch { /* shown */ } finally { setAsk(""); } };
  const reopen = async () => { try { await run("reopen", {}, { success: `${c.number} is open for counting again` }); } catch { /* shown */ } finally { setAsk(""); } };
  const remove = async () => {
    try {
      await api.delete(`${BASE}/${c.id}`);
      counter.current?.clear();
      qc.invalidateQueries({ queryKey: ["list", BASE] });
      toast.success(`${c.number} deleted`);
      nav("/app/inventory/counts");
    } catch (e: any) { toast.error(e.message); }
    setAsk("");
  };

  const res = c.result || {};
  return (
    <>
      <PageHeader title={c.number} badge={<StatusBadge status={c.status} />} crumbs={[{ label: "Stock Counts", to: "/app/inventory/counts" }, { label: c.number }]}
        actions={<div className="d-flex flex-wrap gap-2 align-items-center">
          {finished && <Link className="btn btn-primary" to={resultLink(c.id)}><i className="ti ti-list-check me-1" />See Result</Link>}
          {finished && mayExport && <div className="btn-group"><button className="btn btn-outline-secondary" onClick={print}><i className="ti ti-printer me-1" />Print</button><button className="btn btn-outline-secondary" onClick={() => file("pdf")}><i className="ti ti-file-type-pdf me-1" />PDF</button><button className="btn btn-outline-secondary" onClick={() => file("xlsx")}><i className="ti ti-file-type-xls me-1" />Excel</button></div>}
          {counting && c.mode && counts.edit && <button className="btn btn-success btn-lg px-4" disabled={!!busy} onClick={() => setAsk("finish")}><i className="ti ti-flag-check me-1" />Finish Count</button>}
          {finished && counts.edit && <button className="btn btn-outline-primary" disabled={!!busy} onClick={() => setAsk("reopen")}><i className="ti ti-scan me-1" />Continue Counting</button>}
          {c.status !== "posted" && (counts.edit || counts.delete) && <div className="btn-group">
            {c.status !== "posted" && counts.edit && <button className="btn btn-outline-secondary" disabled={!!busy} onClick={() => setAsk("restart")}><i className="ti ti-refresh me-1" />Start Again</button>}
            {(counting || finished) && counts.delete && <button className="btn btn-outline-secondary" disabled={!!busy} onClick={() => setAsk("cancel")}><i className="ti ti-ban me-1" />Cancel Count</button>}
            {c.status !== "posted" && counts.delete && <button className="btn btn-outline-danger" disabled={!!busy} onClick={() => setAsk("delete")}><i className="ti ti-trash me-1" />Delete</button>}
          </div>}
        </div>} />

      <div className="card mb-3"><div className="card-body py-3"><div className="row g-3 align-items-center">
        <Fact icon="ti-building-warehouse" tone="primary" label="Warehouse" value={c.warehouse_name} sub={c.notes} />
        <Fact icon={c.mode === "each" ? "ti-scan" : "ti-keyboard"} tone="info" label="How To Count" value={c.mode_label || "—"} sub={c.show_qty ? "Qty Shown While Counting" : undefined} />
        <Fact icon="ti-clock" tone="secondary" label="Started" value={datetime(c.created_at)} sub={c.started_by_name} />
        {finished ? <Fact icon="ti-flag-check" tone="success" label="Finished" value={datetime(c.finished_at)} sub={c.finished_by_name} />
          : <Fact icon="ti-progress" tone="success" label="Status" value={labelCase(String(c.status))} />}
      </div>
      {(c.joined_into || c.joined_from?.length > 0) && <div className="mt-3 pt-3 border-top d-flex flex-wrap gap-2 align-items-center fs-13">
        <span className="text-muted"><i className="ti ti-arrows-join me-1" />{c.joined_into ? "Joined Into" : "Joined From"}</span>
        {(c.joined_into ? [{ id: c.joined_into, number: c.joined_into_number }] : c.joined_from).map((x: any) => <Link key={x.id} to={`/app/inventory/counts/${x.id}`} className="badge bg-light text-dark border fs-12">{x.number}</Link>)}
      </div>}
      </div></div>

      {finished && <div className="row g-3 mb-3">
        {(Object.keys(SHOW) as (keyof typeof SHOW)[]).map((k) => (
          <div className="col-6 col-lg-3" key={k}><StatCard compact to={resultLink(c.id, SHOW[k])} label={SHOW[k]} value={qty(res[k]?.qty || 0)} sub={`${res[k]?.products || 0} product${res[k]?.products === 1 ? "" : "s"}`}
            icon={k === "lower" ? "ti-arrow-down" : k === "extra" ? "ti-arrow-up" : k === "not_counted" ? "ti-question-mark" : "ti-check"} color={k === "lower" ? "danger" : k === "extra" ? "warning" : k === "not_counted" ? "secondary" : "success"} /></div>
        ))}
      </div>}

      {counting && !c.mode && counts.edit && <PickWay count={c} />}
      {counting && c.mode && <Counter count={c} canEdit={counts.edit} handle={counter} />}
      {!counting && c.mode && <CountedList rows={(c.counted || []).map((r: any) => ({ ...r, qty: Number(r.qty) }))} />}
      {!counting && !c.mode && <div className="card"><div className="card-body text-muted text-center py-5">Nothing was counted on {c.number}.</div></div>}

      <ConfirmDialog open={ask === "finish"} title={`Finish ${c.number}?`} message="The count closes and the result opens: what is lower than Qty, what is extra and what was not counted. Stock does not change." confirmText="Finish Count" loading={busy === "finish"} onConfirm={finish} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "restart"} danger title={`Start ${c.number} again?`} message={`Every scan on ${c.number} is cleared and the count starts from 0.`} confirmText="Start Again" loading={busy === "restart"} onConfirm={restart} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "reopen"} title={`Continue ${c.number}?`} message="The scans stay. Finish it again to see the new result." confirmText="Continue Counting" loading={busy === "reopen"} onConfirm={reopen} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "cancel"} danger title={`Cancel ${c.number}?`} message={`${c.number} stops. Its scans stay on it, and nothing more can be counted on it.`} confirmText="Cancel Count" loading={busy === "cancel"} onConfirm={cancel} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "delete"} danger title={`Delete ${c.number}?`} message={`${c.number} and all its scans are deleted. Stock does not change.`} confirmText="Delete" onConfirm={remove} onClose={() => setAsk("")} />
    </>
  );
}

/** One fact in the strip at the top of a count: an icon, a label, the value and a line under it. */
function Fact({ icon, tone, label, value, sub }: { icon: string; tone: string; label: string; value: React.ReactNode; sub?: React.ReactNode }) {
  return (
    <div className="col-6 col-lg-3">
      <div className="d-flex align-items-center gap-3">
        <div className={`rounded bg-${tone} text-white d-flex align-items-center justify-content-center flex-shrink-0`} style={{ width: 40, height: 40 }}><i className={`ti ${icon} fs-20`} /></div>
        <div className="min-w-0"><div className="fs-12 text-muted">{label}</div><div className="fw-semibold text-dark text-truncate">{value}</div>{sub ? <div className="fs-12 text-muted text-truncate">{sub}</div> : null}</div>
      </div>
    </div>
  );
}

/** A count opened before 30 Dec 2026 has no way set: pick one to count on it. */
function PickWay({ count }: { count: any }) {
  const qc = useQueryClient();
  const pick = async (mode: string) => {
    try { await api.patch(`${BASE}/${count.id}`, { mode }); qc.invalidateQueries({ queryKey: ["doc", BASE, count.id] }); } catch (e: any) { toast.error(e.message); }
  };
  return <div className="card"><div className="card-body"><h5 className="mb-3">How To Count</h5><div className="row g-3">{WAYS.map((w) => <div className="col-md-6" key={w.key}><button type="button" className="btn btn-outline-primary border-2 w-100 py-4" onClick={() => pick(w.key)}><i className={`ti ${w.icon} d-block mb-2`} style={{ fontSize: 40 }} /><span className="fs-16 fw-semibold">{w.label}</span></button></div>)}</div></div></div>;
}

// --------------------------------------------------------------------------------------------------------- counter
type Entry = { client_id: string; variant: string; qty: number; kind: "scan" | "qty" | "undo" | "fix"; code: string };
type Item = { variant: string; name: string; item_code: string; upc?: string; packing: number };
type Hit = Item & { per: number; unit: string };
type Last = { tone: "ok" | "error" | "double" | "undo"; title: string; add?: number; total?: number; unit?: string; variant?: string };

const uid = () => (typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`);

let audio: AudioContext | null = null;
function beep(freq: number, ms: number) {
  try {
    audio = audio || new (window.AudioContext || (window as any).webkitAudioContext)();
    const o = audio.createOscillator(), g = audio.createGain();
    o.type = "square"; o.frequency.value = freq; g.gain.value = 0.08;
    o.connect(g); g.connect(audio.destination); o.start(); o.stop(audio.currentTime + ms / 1000);
  } catch { /* no sound on this device */ }
}
const okSound = () => beep(1300, 60);
const badSound = () => { beep(200, 320); try { navigator.vibrate?.(250); } catch { /* no vibration */ } };

function Counter({ count, canEdit, handle }: { count: any; canEdit: boolean; handle: React.MutableRefObject<{ flushAll: () => Promise<number>; clear: () => void } | null> }) {
  const qc = useQueryClient();
  const each = count.mode === "each";
  const store = `stock-count:${count.id}`;
  const [, redraw] = useState(0);
  const rerender = () => redraw((n) => n + 1);
  // what the server has, what is waiting to go, and the names of every item seen
  const totals = useRef<Record<string, number>>({});
  const pending = useRef<Entry[]>((() => { try { return JSON.parse(localStorage.getItem(store) || "[]"); } catch { return []; } })());
  const items = useRef<Record<string, Item>>({});
  const touched = useRef<string[]>([]);
  const mine = useRef<Entry[]>([]);
  const [sync, setSync] = useState<"saved" | "saving" | "offline">("saved");
  const [syncError, setSyncError] = useState("");
  const [last, setLast] = useState<Last | null>(null);
  const [current, setCurrent] = useState<(Hit & { code: string }) | null>(null);
  const [form, setForm] = useState({ boxes: "", pieces: "" });
  const [unknown, setUnknown] = useState<string[]>([]);
  const [camera, setCamera] = useState(false);
  const [focused, setFocused] = useState(true);
  // the software's Qty, only on a count the owner started with Show Qty While Counting
  const stock = useQuery<Record<string, string>>({ queryKey: ["count-stock", count.id], queryFn: () => api.get(`${BASE}/${count.id}/stock`), enabled: Boolean(count.show_qty), refetchInterval: 30000 });
  const system = (v: string) => (count.show_qty && stock.data ? Number(stock.data[v] || 0) : null);
  const [fix, setFix] = useState<{ item: Item; now: number } | null>(null);
  const scanBox = useRef<HTMLInputElement>(null);
  const piecesBox = useRef<HTMLInputElement>(null);
  const boxesBox = useRef<HTMLInputElement>(null);
  const lastRead = useRef({ code: "", at: 0 });
  const cameraSeen = useRef(new Map<string, number>());
  const cache = useRef(new Map<string, Promise<Hit | null>>());
  const flushing = useRef(false);

  // the server's figures, whenever the count is read again (another phone counting the same count)
  useEffect(() => {
    for (const r of count.counted || []) items.current[r.variant] = { variant: r.variant, name: r.name, item_code: r.item_code, upc: r.upc, packing: Number(r.packing || 1) };
    if (!flushing.current && !pending.current.length) totals.current = Object.fromEntries((count.counted || []).map((r: any) => [r.variant, Number(r.qty)]));
    else if (!Object.keys(totals.current).length) totals.current = Object.fromEntries((count.counted || []).map((r: any) => [r.variant, Number(r.qty)]));
    rerender();
  }, [count]);

  const keep = () => { try { if (pending.current.length) localStorage.setItem(store, JSON.stringify(pending.current)); else localStorage.removeItem(store); } catch { /* storage full */ } };
  const total = (v: string) => (totals.current[v] || 0) + pending.current.filter((e) => e.variant === v).reduce((n, e) => n + e.qty, 0);

  const send = async (batch: Entry[]) => {
    const r = await api.post(`${BASE}/${count.id}/entries`, { entries: batch });
    const sent = new Set(batch.map((b) => b.client_id));
    pending.current = pending.current.filter((p) => !sent.has(p.client_id));
    keep();
    totals.current = Object.fromEntries(Object.entries(r.totals || {}).map(([k, v]) => [k, Number(v)]));
  };
  const flush = async () => {
    if (flushing.current || !pending.current.length) return;
    flushing.current = true;
    setSync("saving");
    try {
      while (pending.current.length) {
        const batch = pending.current.slice(0, 200);
        try {
          await send(batch);
        } catch (e: any) {
          // one entry the server refuses (a qty it cannot take) must not hold back every scan after it
          if (e?.status !== 400) throw e;
          for (const one of batch) {
            try { await send([one]); } catch (e1: any) {
              if (e1?.status !== 400) throw e1;
              pending.current = pending.current.filter((p) => p.client_id !== one.client_id);
              keep();
              toast.error(`Not saved: ${items.current[one.variant]?.name || one.code}: ${e1.message}`);
            }
          }
        }
        rerender();
      }
      setSync("saved");
      setSyncError("");
    } catch (e: any) {
      setSync("offline");
      setSyncError(e?.message || "No connection");
    } finally {
      flushing.current = false;
      rerender();
    }
  };
  useEffect(() => {
    flush();
    const t = setInterval(flush, 2500);
    // the count is read again now and then: what other phones counted shows here too
    const r = setInterval(() => { if (!pending.current.length) qc.invalidateQueries({ queryKey: ["doc", BASE, count.id] }); }, 20000);
    const away = (e: BeforeUnloadEvent) => { if (pending.current.length) { e.preventDefault(); e.returnValue = ""; } };
    window.addEventListener("beforeunload", away);
    return () => { clearInterval(t); clearInterval(r); window.removeEventListener("beforeunload", away); };
  }, []);

  handle.current = {
    flushAll: async () => { await flush(); if (pending.current.length) await flush(); return pending.current.length; },
    clear: () => { pending.current = []; keep(); totals.current = {}; touched.current = []; mine.current = []; setLast(null); setCurrent(null); setUnknown([]); rerender(); },
  };

  const add = (item: Item, q: number, kind: Entry["kind"], code: string) => {
    const e: Entry = { client_id: uid(), variant: item.variant, qty: q, kind, code };
    items.current[item.variant] = items.current[item.variant] || item;
    pending.current = [...pending.current, e];
    keep();
    touched.current = [item.variant, ...touched.current.filter((v) => v !== item.variant)];
    if (kind === "scan" || kind === "qty") mine.current.push(e);
    setTimeout(flush, 200);
    rerender();
    return e;
  };

  const resolve = (code: string) => {
    let p = cache.current.get(code);
    if (!p) {
      p = api.get("/api/v1/barcodes/resolve", { code })
        .then((h: any) => ({ variant: h.variant.id, name: h.variant.name, item_code: h.item_code || "", packing: Number(h.packing || 1), per: Number(h.qty_per_scan || 1), unit: h.unit || "unit" }))
        .catch((e: any) => {
          if (e?.status === 404 || e?.status === 400) return null; // not a product: remembered, so a second scan answers at once
          cache.current.delete(code);
          throw e;
        });
      cache.current.set(code, p);
    }
    return p;
  };

  const focusScan = () => setTimeout(() => scanBox.current?.focus(), 30);

  const onCode = async (raw: string, fromCamera = false) => {
    const code = raw.trim();
    if (!code || !canEdit) return;
    const now = Date.now();
    if (each && !fromCamera && code === lastRead.current.code && now - lastRead.current.at < DOUBLE_READ_MS) {
      setLast({ tone: "double", title: "Double read — not counted" });
      return;
    }
    lastRead.current = { code, at: now };
    if (!each && current) {
      if (fromCamera) return;
      badSound();
      setLast({ tone: "error", title: `Type the qty for ${current.name} first` });
      setTimeout(() => (current.packing > 1 ? boxesBox : piecesBox).current?.focus(), 30);
      return;
    }
    let hit: Hit | null;
    try { hit = await resolve(code); } catch (e: any) { badSound(); setLast({ tone: "error", title: e?.message || "No connection" }); return; }
    if (!hit) {
      badSound();
      setUnknown((u) => (u.includes(code) ? u : [code, ...u].slice(0, 30)));
      setLast({ tone: "error", title: `Not found: ${code}` });
      return;
    }
    if (each) {
      add(hit, hit.per, "scan", code);
      okSound();
      setLast({ tone: "ok", title: hit.name, add: hit.per, total: total(hit.variant), unit: hit.per > 1 ? `Box of ${hit.per}` : "", variant: hit.variant });
    } else {
      okSound();
      setCurrent({ ...hit, code });
      setForm({ boxes: "", pieces: "" });
      setLast(null);
      setTimeout(() => (hit!.packing > 1 ? boxesBox : piecesBox).current?.focus(), 30);
    }
  };
  // a scan when the cursor is not in a box still counts (a click on the list took the focus away)
  useScanListener((code) => onCode(code), { enabled: canEdit });

  const onCamera = (code: string) => {
    const now = Date.now();
    const prev = cameraSeen.current.get(code);
    cameraSeen.current.set(code, now);
    if (prev && now - prev < CAMERA_GONE_MS) return;
    onCode(code, true);
  };

  /** A scanner fired into the qty box types a long number: that is a scan, never a qty. */
  const looksScanned = (v: string) => v.trim().length >= 7 || /[^0-9.]/.test(v.trim());
  const saveQty = () => {
    if (!current) return;
    if (looksScanned(form.boxes) || looksScanned(form.pieces)) {
      badSound();
      setForm({ boxes: "", pieces: "" });
      setLast({ tone: "error", title: `That was a scan. Type the qty for ${current.name}.` });
      setTimeout(() => (current.packing > 1 ? boxesBox : piecesBox).current?.focus(), 30);
      return;
    }
    const n = Number(form.boxes || 0) * (current.packing > 1 ? current.packing : 1) + Number(form.pieces || 0);
    if (!(n > 0) || n > MAX_QTY) {
      badSound();
      setLast({ tone: "error", title: n > MAX_QTY ? `${qty(n)} is too many. Check the qty.` : `Type how many ${current.name}.` });
      return;
    }
    add(current, n, "qty", current.code);
    okSound();
    setLast({ tone: "ok", title: current.name, add: n, total: total(current.variant), variant: current.variant });
    setCurrent(null);
    focusScan();
  };
  const keyIn = (e: React.KeyboardEvent<HTMLInputElement>, next?: React.RefObject<HTMLInputElement>) => {
    if (e.key === "Escape") { setCurrent(null); focusScan(); return; }
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (next && !looksScanned((e.target as HTMLInputElement).value)) next.current?.focus();
    else saveQty();
  };

  const undo = () => {
    const e = mine.current.pop();
    if (!e) return;
    const item = items.current[e.variant];
    if (total(e.variant) - e.qty < 0) return;
    add(item, -e.qty, "undo", e.code);
    setLast({ tone: "undo", title: `Undone: ${item?.name || e.code}`, add: -e.qty, total: total(e.variant), variant: e.variant });
    focusScan();
  };

  const rows = Object.keys({ ...totals.current, ...Object.fromEntries(pending.current.map((e) => [e.variant, 1])) })
    .map((v) => ({ ...(items.current[v] || { variant: v, name: v, item_code: "", packing: 1 }), qty: total(v), at: count.counted?.find((r: any) => r.variant === v)?.last_at, by: count.counted?.find((r: any) => r.variant === v)?.by }))
    .filter((r) => r.qty !== 0)
    .sort((a, b) => {
      const ia = touched.current.indexOf(a.variant), ib = touched.current.indexOf(b.variant);
      if (ia !== -1 || ib !== -1) return (ia === -1 ? 1e9 : ia) - (ib === -1 ? 1e9 : ib);
      return String(b.at || "").localeCompare(String(a.at || ""));
    });
  const waiting = pending.current.length;

  const ready = focused && canEdit && (each || !current);
  return (
    <div className="row g-3">
      <div className="col-lg-5">
        <div className="card mb-0 position-sticky" style={{ top: 76 }}>
          <div className="card-header d-flex align-items-center justify-content-between py-2">
            <span className="fw-semibold"><i className={`ti ${each ? "ti-scan" : "ti-keyboard"} me-2 text-primary`} />{each ? "Scan Each Piece" : "Scan And Type Qty"}</span>
            <span className={`badge rounded-pill ${sync === "offline" ? "bg-danger" : waiting ? "bg-info" : "bg-success"}`} title={syncError}><i className={`ti ${sync === "offline" ? "ti-wifi-off" : waiting ? "ti-loader-2" : "ti-cloud-check"} me-1`} />{sync === "offline" ? `Not Saved: ${waiting} — Retrying` : waiting ? `Saving ${waiting}…` : "All Saved"}</span>
          </div>
          <div className="card-body">
            <div className={`input-group input-group-lg mb-1 ${ready ? "shadow-sm" : ""}`}>
              <span className={`input-group-text ${ready ? "bg-success text-white border-success" : ""}`}><i className="ti ti-barcode" /></span>
              <input ref={scanBox} className={`form-control fw-semibold ${ready ? "border-success" : ""}`} autoFocus disabled={!canEdit || (!each && !!current)} placeholder="Scan Barcode Or QR" autoComplete="off"
                onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); const v = e.currentTarget.value; e.currentTarget.value = ""; onCode(v); } }} />
              <button className={`btn ${camera ? "btn-primary" : "btn-outline-primary"}`} type="button" title="Camera" onClick={() => setCamera(!camera)}><i className="ti ti-camera" /></button>
            </div>
            <div className={`fs-12 mb-3 ${ready ? "text-success" : "text-muted"}`} role={ready ? undefined : "button"} onClick={() => !ready && focusScan()}>
              <i className={`ti ${ready ? "ti-circle-filled" : "ti-circle"} me-1`} style={{ fontSize: 9 }} />{ready ? "Ready To Scan" : !each && current ? "Type The Qty" : "Click Here To Scan"}
            </div>
            {camera && <Camera onRead={onCamera} onClose={() => setCamera(false)} />}

            {!each && current && (
              <div className="rounded p-3 mb-3 border border-2 border-primary bg-white shadow-sm">
                <div className="fs-18 fw-bold text-dark">{current.name}</div>
                <div className="text-muted fs-12 mb-3">{[current.item_code && `Item Code: ${current.item_code}`, current.packing > 1 && `Box of ${current.packing}`].filter(Boolean).join(" · ")}{total(current.variant) > 0 && <span className="badge bg-warning-subtle text-dark ms-2">Already Counted: {qty(total(current.variant))}</span>}{system(current.variant) !== null && <span className="badge bg-info-subtle text-dark ms-2">Qty (Software): {qty(system(current.variant))}</span>}</div>
                <div className="d-flex gap-2 align-items-end flex-wrap">
                  {current.packing > 1 && <div><label className="form-label fs-12 mb-1">Boxes</label><input ref={boxesBox} className="form-control form-control-lg text-center fw-bold" style={{ width: 110 }} inputMode="numeric" value={form.boxes} onChange={(e) => setForm({ ...form, boxes: e.target.value })} onKeyDown={(e) => keyIn(e, piecesBox)} /></div>}
                  <div><label className="form-label fs-12 mb-1">{current.packing > 1 ? "Loose Pieces" : "Qty"}</label><input ref={piecesBox} className="form-control form-control-lg text-center fw-bold" style={{ width: 110 }} inputMode="numeric" value={form.pieces} onChange={(e) => setForm({ ...form, pieces: e.target.value })} onKeyDown={(e) => keyIn(e)} /></div>
                  <button className="btn btn-primary btn-lg" onClick={saveQty}><i className="ti ti-check me-1" />Save</button>
                  <button className="btn btn-light btn-lg" onClick={() => { setCurrent(null); focusScan(); }}>Skip</button>
                </div>
                {(form.boxes || form.pieces) && <div className="mt-2 fs-13">Total: <b>{qty(Number(form.boxes || 0) * (current.packing > 1 ? current.packing : 1) + Number(form.pieces || 0))}</b>{total(current.variant) > 0 && <> · After Save: <b>{qty(total(current.variant) + Number(form.boxes || 0) * (current.packing > 1 ? current.packing : 1) + Number(form.pieces || 0))}</b></>}</div>}
              </div>
            )}

            {last ? (
              <div className={`rounded p-3 mb-3 border-start border-4 ${last.tone === "ok" ? "bg-success-subtle border-success" : last.tone === "error" ? "bg-danger-subtle border-danger" : last.tone === "double" ? "bg-warning-subtle border-warning" : "bg-light border-secondary"}`}>
                <div className="fs-11 text-uppercase text-muted mb-1">{last.tone === "ok" ? "Last Scan" : last.tone === "error" ? "Not Counted" : last.tone === "double" ? "Ignored" : "Changed"}</div>
                <div className="d-flex justify-content-between align-items-center gap-3">
                  <div className="min-w-0"><div className={`fs-18 fw-bold ${last.tone === "error" ? "text-danger" : "text-dark"}`} style={{ wordBreak: "break-word" }}>{last.title}</div>{last.unit && <div className="fs-12 text-muted">{last.unit}</div>}</div>
                  {last.add !== undefined && <div className="text-end flex-shrink-0"><div className={`fw-bold ${last.add > 0 ? "text-success" : "text-danger"}`} style={{ fontSize: 34, lineHeight: 1 }}>{last.add > 0 ? "+" : ""}{qty(last.add)}</div><div className="fs-13 mt-1">Total <b className="fs-16">{qty(last.total)}</b></div>
                    {last.variant && system(last.variant) !== null && <div className="fs-12 mt-1">Qty (Software) <b>{qty(system(last.variant))}</b>{(() => { const d = (last.total || 0) - (system(last.variant!) || 0); return d ? <span className={`ms-1 fw-semibold ${d < 0 ? "text-danger" : "text-warning"}`}>{d > 0 ? "+" : ""}{qty(d)}</span> : <span className="ms-1 text-success"><i className="ti ti-check" /></span>; })()}</div>}</div>}
                </div>
              </div>
            ) : !current && <div className="rounded p-4 mb-3 bg-light text-center text-muted"><i className="ti ti-scan d-block mb-1" style={{ fontSize: 34 }} />{rows.length ? "Scan The Next Item" : "Scan The First Item"}</div>}

            <div className="d-flex gap-2 flex-wrap align-items-center">
              {canEdit && <button className="btn btn-outline-secondary" disabled={!mine.current.length} onClick={undo}><i className="ti ti-arrow-back-up me-1" />Undo Last</button>}
              {unknown.length > 0 && <div className="fs-12"><span className="text-danger fw-semibold me-1">Not Found:</span>{unknown.map((u) => <span key={u} className="badge bg-danger-subtle text-danger me-1 font-monospace">{u}</span>)}<button className="btn btn-link btn-sm p-0" onClick={() => setUnknown([])}>Clear</button></div>}
            </div>
          </div>
        </div>
      </div>
      <div className="col-lg-7">
        <CountedList rows={rows} highlight={touched.current[0]} system={count.show_qty ? system : undefined} onFix={canEdit ? (r) => setFix({ item: r, now: r.qty }) : undefined} />
      </div>
      {fix && <FixQty item={fix.item} now={fix.now} onClose={() => { setFix(null); focusScan(); }} onSave={(n) => { const d = n - fix.now; if (d) { add(fix.item, d, "fix", "correction"); setLast({ tone: "undo", title: `Corrected: ${fix.item.name}`, add: d, total: n }); } setFix(null); focusScan(); }} />}
    </div>
  );
}

function CountedList({ rows, onFix, highlight, system }: { rows: (Item & { qty: number; at?: string; by?: string })[]; onFix?: (r: any) => void; highlight?: string; system?: (v: string) => number | null }) {
  const [find, setFind] = useState("");
  const f = find.trim().toLowerCase();
  const shown = f ? rows.filter((r) => [r.name, r.item_code, r.upc].some((x) => String(x || "").toLowerCase().includes(f))) : rows;
  const pieces = rows.reduce((n, r) => n + r.qty, 0);
  return (
    <div className="card mb-0">
      <div className="card-header d-flex flex-wrap gap-2 align-items-center justify-content-between py-2">
        <div className="d-flex gap-2 align-items-center"><span className="fw-semibold me-1">Counted</span><span className="badge rounded-pill bg-primary-subtle text-primary">{rows.length} Product{rows.length === 1 ? "" : "s"}</span><span className="badge rounded-pill bg-success-subtle text-success">{qty(pieces)} Piece{pieces === 1 ? "" : "s"}</span></div>
        {rows.length > 5 && <div className="input-group input-group-sm" style={{ maxWidth: 240 }}><span className="input-group-text"><i className="ti ti-search" /></span><input className="form-control" placeholder="Find Product" value={find} onChange={(e) => setFind(e.target.value)} /></div>}
      </div>
      <div style={{ maxHeight: "65vh", overflowY: "auto" }}>
        <table className="table table-sm table-hover align-middle mb-0 fs-13">
          <thead className="table-light" style={{ position: "sticky", top: 0, zIndex: 1 }}><tr><th className="ps-3">Product Name</th><th className="num">Counted</th>{system && <><th className="num">Qty (Software)</th><th className="num">Difference</th></>}<th className="num">Boxes + Loose</th>{onFix && <th />}</tr></thead>
          <tbody>
            {shown.map((r) => <tr key={r.variant} className={r.variant === highlight ? "table-success" : ""}><td className="ps-3"><span className="fw-semibold text-dark">{r.name}</span>{(r.item_code || r.upc || r.by) && <div className="text-muted fs-11">{[r.item_code && `Item Code: ${r.item_code}`, r.upc && `UPC: ${r.upc}`, r.by && `Counted By: ${r.by}`].filter(Boolean).join(" · ")}</div>}</td>
              <td className="num fw-bold fs-15">{qty(r.qty)}</td>
              {system && (() => { const sq = system(r.variant); const d = sq === null ? null : r.qty - sq; return <><td className="num">{sq === null ? "…" : qty(sq)}</td><td className={`num fw-semibold ${d === null ? "" : d < 0 ? "text-danger" : d > 0 ? "text-warning" : "text-success"}`}>{d === null ? "" : d === 0 ? <i className="ti ti-check" /> : `${d > 0 ? "+" : ""}${qty(d)}`}</td></>; })()}
              <td className="num text-muted">{r.packing > 1 ? boxes(r.qty, r.packing) : "—"}</td>
              {onFix && <td className="text-end pe-3"><button className="btn btn-sm btn-light" title="Correct Qty" onClick={() => onFix(r)}><i className="ti ti-pencil" /></button></td>}</tr>)}
            {!shown.length && <tr><td colSpan={(onFix ? 4 : 3) + (system ? 2 : 0)} className="text-muted text-center py-5"><i className="ti ti-list-search d-block mb-1" style={{ fontSize: 30 }} />{rows.length ? "No product matches" : "Nothing counted yet"}</td></tr>}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function FixQty({ item, now, onSave, onClose }: { item: Item; now: number; onSave: (n: number) => void; onClose: () => void }) {
  const [v, setV] = useState(String(now));
  const n = Number(v);
  const ok = v.trim() !== "" && Number.isFinite(n) && n >= 0 && n <= MAX_QTY && v.trim().length < 7;
  return (
    <Modal open title={item.name} onClose={onClose} size="sm" footer={<><button className="btn btn-light" onClick={onClose}>Close</button><button className="btn btn-primary" disabled={!ok} onClick={() => onSave(n)}>Save</button></>}>
      <Field label={`Counted: ${qty(now)} · Correct Qty`}><input className="form-control form-control-lg" autoFocus inputMode="numeric" value={v} onChange={(e) => setV(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && ok) { e.preventDefault(); onSave(n); } }} /></Field>
    </Modal>
  );
}

/** The phone's back camera; every label it reads goes to `onRead`, which decides whether it is a new piece. */
function Camera({ onRead, onClose }: { onRead: (code: string) => void; onClose: () => void }) {
  const video = useRef<HTMLVideoElement>(null);
  const read = useRef(onRead);
  read.current = onRead;
  useEffect(() => {
    let controls: { stop: () => void } | null = null;
    let stopped = false;
    import("@zxing/browser").then(async ({ BrowserMultiFormatReader }) => {
      if (stopped || !video.current) return;
      try {
        const reader = new BrowserMultiFormatReader();
        controls = await reader.decodeFromConstraints({ video: { facingMode: "environment" } }, video.current, (res) => { if (res) read.current(res.getText()); });
        if (stopped) controls.stop();
      } catch {
        toast.error("The camera could not be opened.");
        onClose();
      }
    });
    return () => { stopped = true; controls?.stop(); };
  }, []);
  return <div className="mb-2"><video ref={video} muted playsInline style={{ width: "100%", maxHeight: 280, objectFit: "cover", borderRadius: 8, background: "#000" }} /></div>;
}
