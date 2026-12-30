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
import { useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { boxes, datetime, qty } from "@/lib/format";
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
  const cols: Column<any>[] = [
    { key: "number", header: "Count #", render: (c) => <span className="fw-semibold text-dark">{c.number}</span> },
    { key: "warehouse_name", header: "Warehouse" },
    { key: "mode_label", header: "Way", render: (c) => c.mode_label || "—" },
    { key: "products", header: "Products Counted", num: true, render: (c) => qty(c.products) },
    { key: "pieces", header: "Pieces Counted", num: true, render: (c) => qty(c.pieces) },
    { key: "started_by_name", header: "Started By" },
    { key: "created_at", header: "Started", render: (c) => datetime(c.created_at) },
    { key: "finished_at", header: "Finished", render: (c) => (c.finished_at ? datetime(c.finished_at) : "—") },
    { key: "status", header: "Status", render: (c) => <StatusBadge status={c.status} /> },
  ];
  return <ListPage title="Stock Counts" crumbs={[{ label: "Stock", to: "/app/inventory/stock" }, { label: "Stock Counts" }]} endpoint={BASE} columns={cols} rowLink={(c) => `/app/inventory/counts/${c.id}`} page="counts" createTo="/app/inventory/counts/new" createLabel="Start Stock Count" defaultOrdering="-created_at" />;
}

// ----------------------------------------------------------------------------------------------------------- start
export function CountFormPage() {
  const nav = useNavigate();
  const warehouses = useWarehouses();
  const [form, setForm] = useState({ warehouse: "", mode: "", notes: "" });
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const warehouse = form.warehouse || warehouses.defaultId || "";
  const start = async () => {
    if (busy) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await api.post(BASE, { warehouse, mode: form.mode, type: "full", notes: form.notes }, true);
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
        actions={<>
          {finished && <Link className="btn btn-primary" to={resultLink(c.id)}><i className="ti ti-list-check me-1" />See Result</Link>}
          {finished && mayExport && <><button className="btn btn-outline-secondary" onClick={print}><i className="ti ti-printer me-1" />Print</button><button className="btn btn-outline-secondary" onClick={() => file("pdf")}><i className="ti ti-file-type-pdf me-1" />PDF</button><button className="btn btn-outline-success" onClick={() => file("xlsx")}><i className="ti ti-file-type-xls me-1" />Excel</button></>}
          {counting && c.mode && counts.edit && <button className="btn btn-success" disabled={!!busy} onClick={() => setAsk("finish")}><i className="ti ti-flag-check me-1" />Finish Count</button>}
          {finished && counts.edit && <button className="btn btn-outline-primary" disabled={!!busy} onClick={() => setAsk("reopen")}><i className="ti ti-scan me-1" />Continue Counting</button>}
          {(counting || finished) && c.mode && counts.edit && <button className="btn btn-outline-warning" disabled={!!busy} onClick={() => setAsk("restart")}><i className="ti ti-refresh me-1" />Start Again</button>}
          {(counting || finished) && counts.delete && <button className="btn btn-outline-danger" disabled={!!busy} onClick={() => setAsk("cancel")}><i className="ti ti-x me-1" />Cancel Count</button>}
          {c.status !== "posted" && counts.delete && <button className="btn btn-outline-danger" disabled={!!busy} onClick={() => setAsk("delete")}><i className="ti ti-trash me-1" />Delete</button>}
        </>} />

      <div className="row g-3 mb-3">
        <div className="col-6 col-md-3"><StatCard label="Warehouse" value={c.warehouse_name} icon="ti-building-warehouse" color="primary" sub={c.notes || undefined} /></div>
        <div className="col-6 col-md-3"><StatCard label="How To Count" value={c.mode_label || "—"} icon={c.mode === "each" ? "ti-scan" : "ti-keyboard"} color="info" /></div>
        <div className="col-6 col-md-3"><StatCard label="Started" value={datetime(c.created_at)} icon="ti-clock" color="secondary" sub={c.started_by_name} /></div>
        <div className="col-6 col-md-3"><StatCard label={finished ? "Finished" : "Status"} value={finished ? datetime(c.finished_at) : <StatusBadge status={c.status} />} icon="ti-flag" color="secondary" sub={finished ? c.finished_by_name : undefined} /></div>
      </div>

      {finished && <div className="row g-3 mb-3">
        {(Object.keys(SHOW) as (keyof typeof SHOW)[]).map((k) => (
          <div className="col-6 col-md-3" key={k}><StatCard to={resultLink(c.id, SHOW[k])} label={SHOW[k]} value={qty(res[k]?.qty || 0)} sub={`${res[k]?.products || 0} product${res[k]?.products === 1 ? "" : "s"}`}
            icon={k === "lower" ? "ti-arrow-down" : k === "extra" ? "ti-arrow-up" : k === "not_counted" ? "ti-question-mark" : "ti-check"} color={k === "lower" ? "danger" : k === "extra" ? "warning" : k === "not_counted" ? "secondary" : "success"} /></div>
        ))}
      </div>}

      {counting && !c.mode && counts.edit && <PickWay count={c} />}
      {counting && c.mode && <Counter count={c} canEdit={counts.edit} handle={counter} />}
      {!counting && c.mode && <CountedList rows={(c.counted || []).map((r: any) => ({ ...r, qty: Number(r.qty) }))} />}

      <ConfirmDialog open={ask === "finish"} title={`Finish ${c.number}?`} message="The count closes and the result opens: what is lower than Qty, what is extra and what was not counted. Stock does not change." confirmText="Finish Count" loading={busy === "finish"} onConfirm={finish} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "restart"} danger title={`Start ${c.number} again?`} message={`Every scan on ${c.number} is cleared and the count starts from 0.`} confirmText="Start Again" loading={busy === "restart"} onConfirm={restart} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "reopen"} title={`Continue ${c.number}?`} message="The scans stay. Finish it again to see the new result." confirmText="Continue Counting" loading={busy === "reopen"} onConfirm={reopen} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "cancel"} danger title={`Cancel ${c.number}?`} message={`${c.number} stops. Its scans stay on it, and nothing more can be counted on it.`} confirmText="Cancel Count" loading={busy === "cancel"} onConfirm={cancel} onClose={() => setAsk("")} />
      <ConfirmDialog open={ask === "delete"} danger title={`Delete ${c.number}?`} message={`${c.number} and all its scans are deleted. Stock does not change.`} confirmText="Delete" onConfirm={remove} onClose={() => setAsk("")} />
    </>
  );
}

/** A count opened before 30 Dec 2026 has no way set: pick one to count on it. */
function PickWay({ count }: { count: any }) {
  const qc = useQueryClient();
  const pick = async (mode: string) => {
    try { await api.patch(`${BASE}/${count.id}`, { mode }); qc.invalidateQueries({ queryKey: ["doc", BASE, count.id] }); } catch (e: any) { toast.error(e.message); }
  };
  return <div className="card"><div className="card-body"><label className="form-label">How To Count</label><div className="row g-3">{WAYS.map((w) => <div className="col-md-6" key={w.key}><button type="button" className="btn btn-outline-primary w-100 py-4" onClick={() => pick(w.key)}><i className={`ti ${w.icon} d-block mb-2`} style={{ fontSize: 36 }} /><span className="fs-16 fw-semibold">{w.label}</span></button></div>)}</div></div></div>;
}

// --------------------------------------------------------------------------------------------------------- counter
type Entry = { client_id: string; variant: string; qty: number; kind: "scan" | "qty" | "undo" | "fix"; code: string };
type Item = { variant: string; name: string; item_code: string; upc?: string; packing: number };
type Hit = Item & { per: number; unit: string };
type Last = { tone: "ok" | "error" | "double" | "undo"; title: string; add?: number; total?: number; unit?: string };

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
      setLast({ tone: "ok", title: hit.name, add: hit.per, total: total(hit.variant), unit: hit.per > 1 ? `Box of ${hit.per}` : "" });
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
    setLast({ tone: "ok", title: current.name, add: n, total: total(current.variant) });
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
    setLast({ tone: "undo", title: `Undone: ${item?.name || e.code}`, add: -e.qty, total: total(e.variant) });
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
  const pieces = rows.reduce((n, r) => n + r.qty, 0);
  const waiting = pending.current.length;

  return (
    <>
      <div className="row g-3 mb-3">
        <div className="col-md-7">
          <div className="card h-100 mb-0"><div className="card-body">
            <div className="d-flex align-items-center justify-content-between mb-2">
              <label className="form-label mb-0 fw-semibold">{each ? "Scan Each Piece" : "Scan, Then Type Qty"}</label>
              <span className={`badge ${sync === "offline" ? "bg-danger" : waiting ? "bg-info" : "bg-success"}`} title={syncError}>{sync === "offline" ? `Not Saved: ${waiting} — Retrying` : waiting ? `Saving ${waiting}…` : "All Saved"}</span>
            </div>
            <div className="input-group input-group-lg mb-2">
              <span className="input-group-text"><i className="ti ti-barcode" /></span>
              <input ref={scanBox} className="form-control" autoFocus disabled={!canEdit || (!each && !!current)} placeholder="Scan Barcode Or QR" autoComplete="off"
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); const v = e.currentTarget.value; e.currentTarget.value = ""; onCode(v); } }} />
              <button className={`btn ${camera ? "btn-primary" : "btn-outline-primary"}`} type="button" title="Camera" onClick={() => setCamera(!camera)}><i className="ti ti-camera" /></button>
            </div>
            {camera && <Camera onRead={onCamera} onClose={() => setCamera(false)} />}

            {!each && current && (
              <div className="border border-primary rounded p-3 mb-2 bg-primary-subtle">
                <div className="fs-18 fw-bold">{current.name}</div>
                <div className="text-muted fs-12 mb-2">{current.item_code && `Item Code: ${current.item_code}`}{current.packing > 1 && ` · Box of ${current.packing}`}{total(current.variant) > 0 && <span className="text-dark fw-semibold"> · Already Counted: {qty(total(current.variant))}</span>}</div>
                <div className="d-flex gap-2 align-items-end flex-wrap">
                  {current.packing > 1 && <div><label className="form-label fs-12 mb-1">Boxes</label><input ref={boxesBox} className="form-control form-control-lg" style={{ width: 120 }} inputMode="numeric" value={form.boxes} onChange={(e) => setForm({ ...form, boxes: e.target.value })} onKeyDown={(e) => keyIn(e, piecesBox)} /></div>}
                  <div><label className="form-label fs-12 mb-1">{current.packing > 1 ? "Loose Pieces" : "Qty"}</label><input ref={piecesBox} className="form-control form-control-lg" style={{ width: 120 }} inputMode="numeric" value={form.pieces} onChange={(e) => setForm({ ...form, pieces: e.target.value })} onKeyDown={(e) => keyIn(e)} /></div>
                  <button className="btn btn-primary btn-lg" onClick={saveQty}>Save</button>
                  <button className="btn btn-light btn-lg" onClick={() => { setCurrent(null); focusScan(); }}>Skip</button>
                </div>
                {(form.boxes || form.pieces) && <div className="mt-2 fs-13">Total: <b>{qty(Number(form.boxes || 0) * (current.packing > 1 ? current.packing : 1) + Number(form.pieces || 0))}</b>{total(current.variant) > 0 && <> · After Save: <b>{qty(total(current.variant) + Number(form.boxes || 0) * (current.packing > 1 ? current.packing : 1) + Number(form.pieces || 0))}</b></>}</div>}
              </div>
            )}

            {last && (
              <div className={`rounded p-3 mb-2 ${last.tone === "ok" ? "bg-success-subtle border border-success" : last.tone === "error" ? "bg-danger-subtle border border-danger" : last.tone === "double" ? "bg-warning-subtle border border-warning" : "bg-secondary-subtle border"}`}>
                <div className="d-flex justify-content-between align-items-center gap-3">
                  <div className="min-w-0"><div className={`fs-18 fw-bold text-truncate ${last.tone === "error" ? "text-danger" : ""}`}>{last.title}</div>{last.unit && <div className="fs-12 text-muted">{last.unit}</div>}</div>
                  {last.add !== undefined && <div className="text-end flex-shrink-0"><div className={`fw-bold ${last.add > 0 ? "text-success" : "text-danger"}`} style={{ fontSize: 30, lineHeight: 1 }}>{last.add > 0 ? "+" : ""}{qty(last.add)}</div><div className="fs-13">Total: <b>{qty(last.total)}</b></div></div>}
                </div>
              </div>
            )}

            <div className="d-flex gap-2 flex-wrap">
              {canEdit && <button className="btn btn-outline-secondary" disabled={!mine.current.length} onClick={undo}><i className="ti ti-arrow-back-up me-1" />Undo Last</button>}
              {unknown.length > 0 && <div className="fs-12 text-danger align-self-center">Not Found: {unknown.join(", ")} <button className="btn btn-link btn-sm p-0 ms-1" onClick={() => setUnknown([])}>Clear</button></div>}
            </div>
          </div></div>
        </div>
        <div className="col-md-5">
          <div className="row g-3">
            <div className="col-6"><StatCard label="Products Counted" value={rows.length} icon="ti-packages" color="primary" /></div>
            <div className="col-6"><StatCard label="Pieces Counted" value={qty(pieces)} icon="ti-box" color="success" /></div>
          </div>
        </div>
      </div>

      <CountedList rows={rows} onFix={canEdit ? (r) => setFix({ item: r, now: r.qty }) : undefined} />
      {fix && <FixQty item={fix.item} now={fix.now} onClose={() => { setFix(null); focusScan(); }} onSave={(n) => { const d = n - fix.now; if (d) { add(fix.item, d, "fix", "correction"); setLast({ tone: "undo", title: `Corrected: ${fix.item.name}`, add: d, total: n }); } setFix(null); focusScan(); }} />}
    </>
  );
}

function CountedList({ rows, onFix }: { rows: (Item & { qty: number; at?: string; by?: string })[]; onFix?: (r: any) => void }) {
  return (
    <div className="card"><div className="card-body p-0"><div className="table-responsive"><table className="table table-sm align-middle mb-0 fs-13">
      <thead className="table-light"><tr><th>Product Name</th><th className="num">Counted</th><th className="num">Boxes + Loose</th><th>Counted By</th>{onFix && <th />}</tr></thead>
      <tbody>
        {rows.map((r) => <tr key={r.variant}><td><span className="fw-semibold text-dark">{r.name}</span>{(r.item_code || r.upc) && <div className="text-muted fs-11">{[r.item_code && `Item Code: ${r.item_code}`, r.upc && `UPC: ${r.upc}`].filter(Boolean).join(" · ")}</div>}</td>
          <td className="num fw-bold">{qty(r.qty)}</td><td className="num">{r.packing > 1 ? boxes(r.qty, r.packing) : "—"}</td><td className="fs-12 text-muted">{r.by || ""}</td>
          {onFix && <td className="text-end"><button className="btn btn-sm btn-light" title="Correct Qty" onClick={() => onFix(r)}><i className="ti ti-pencil" /></button></td>}</tr>)}
        {!rows.length && <tr><td colSpan={onFix ? 5 : 4} className="text-muted text-center py-4">Nothing counted yet</td></tr>}
      </tbody>
    </table></div></div></div>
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
