import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { DateInput } from "@/components/ui/DateInput";
import { Field, PageHeader, Spinner, StatCard } from "@/components/ui/Bits";
import { Modal } from "@/components/ui/Modal";
import { FenceMap, MapPin } from "@/components/map/FenceMap";
import { labelCase, money } from "@/lib/format";
import { pageRights } from "@/lib/perms";
import { toast } from "@/lib/toast";
import { DeliverModal } from "./DeliveryPages";

/**
 * One delivery person's day (owner, 29 Nov 2026): every stop on all his trips that day, in the order to drive them —
 * 1st, 2nd, 3rd … The system plans it; the office can move a stop up or down, and that order stands until Best route.
 * The phone reports Reached, then Delivered or Problem; the office confirms, or sends the stop later today or to
 * another day.
 */

const localDay = (d = new Date()) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
const km = (v: any) => (v === null || v === undefined || v === "" ? "—" : `${Number(Number(v).toFixed(1))} km`);
const hm = (m: any) => { const n = Math.round(Number(m) || 0); return n >= 60 ? `${Math.floor(n / 60)} h ${n % 60} min` : `${n} min`; };
const time = (iso?: string | null) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
const OPEN_STATES = ["next", "waiting", "later"];

// what each stop is at, in the words the owner asked for ("better and easy wording")
const STATE: Record<string, { label: string; colour: string; badge: string }> = {
  next: { label: "next", colour: "#F26522", badge: "primary" },
  waiting: { label: "waiting", colour: "#64748b", badge: "secondary" },
  later: { label: "later today", colour: "#d97706", badge: "warning" },
  reached: { label: "reached", colour: "#0891b2", badge: "info" },
  said_delivered: { label: "delivered — confirm", colour: "#16a34a", badge: "success" },
  problem: { label: "problem", colour: "#dc2626", badge: "danger" },
  delivered: { label: "delivered", colour: "#15803d", badge: "success" },
  not_delivered: { label: "not delivered", colour: "#475569", badge: "secondary" },
};

/** Google's encoded polyline → points, to draw the road route. */
function decodePolyline(s: string) {
  const pts: { lat: number; lng: number }[] = [];
  let i = 0, lat = 0, lng = 0;
  while (i < s.length) {
    const vals: number[] = [];
    for (let k = 0; k < 2; k++) {
      let shift = 0, result = 0, b = 0;
      do { b = s.charCodeAt(i++) - 63; result |= (b & 0x1f) << shift; shift += 5; } while (b >= 0x20 && i < s.length);
      vals.push(result & 1 ? ~(result >> 1) : result >> 1);
    }
    lat += vals[0]; lng += vals[1];
    pts.push({ lat: lat / 1e5, lng: lng / 1e5 });
  }
  return pts;
}

export function DeliveryRoutePage() {
  const qc = useQueryClient();
  const [sp, setSp] = useSearchParams();
  const day = sp.get("date") || localDay();
  const rider = sp.get("rider") || "";
  const key = ["day-route", day, rider];
  const q = useQuery({ queryKey: key, queryFn: () => api.get("/api/v1/trips/day-route", { date: day, rider: rider || undefined }), refetchInterval: 30000 });
  const [busy, setBusy] = useState<string | null>(null);
  const [deliverNote, setDeliverNote] = useState<any>(null);
  const [later, setLater] = useState<any>(null);
  const [move, setMove] = useState<any>(null);
  const [reason, setReason] = useState("");
  const [moveDay, setMoveDay] = useState("");
  const [focus, setFocus] = useState<string | null>(null);
  const canPlan = pageRights("trips").edit;
  const canConfirm = pageRights("delivery_notes").extras.complete;

  const set = (patch: Record<string, string>) => { const next = new URLSearchParams(sp); Object.entries(patch).forEach(([k, v]) => (v ? next.set(k, v) : next.delete(k))); setSp(next, { replace: true }); };
  const refresh = () => { qc.invalidateQueries({ queryKey: ["day-route"] }); qc.invalidateQueries({ queryKey: ["list", "/api/v1/delivery-notes"] }); };
  const act = async (name: string, fn: () => Promise<any>, ok?: string) => {
    setBusy(name);
    try { const r = await fn(); if (r && r.stops) qc.setQueryData(key, r); else refresh(); if (ok) toast.success(ok); return r; }
    catch (e: any) { toast.error(e.message); }
    finally { setBusy(null); }
  };

  if (q.isLoading) return <Spinner />;
  const d = q.data || { stops: [], riders: [], counts: {} };
  const who = d.rider || rider;
  const stops: any[] = d.stops || [];
  const open = stops.filter((s) => OPEN_STATES.includes(s.state));
  const reorder = (id: string, step: number) => {
    const ids = open.map((s) => s.id);
    const i = ids.indexOf(id), j = i + step;
    if (i < 0 || j < 0 || j >= ids.length) return;
    [ids[i], ids[j]] = [ids[j], ids[i]];
    act(`move-${id}`, () => api.post("/api/v1/trips/day-route/reorder", { date: day, rider: who, note_ids: ids }));
  };
  const pins: MapPin[] = stops.filter((s) => s.customer_gps).map((s) => ({
    id: s.id, name: `${s.sequence}. ${s.customer_name}`, sub: labelCase(STATE[s.state]?.label || s.state),
    lat: Number(s.customer_gps.lat), lng: Number(s.customer_gps.lng), label: String(s.sequence), colour: STATE[s.state]?.colour, selected: focus === s.id,
  }));
  if (d.home_gps) pins.push({ id: "home", name: labelCase("warehouse"), lat: d.home_gps.lat, lng: d.home_gps.lng, label: "W", colour: "#1e293b" });
  const path = d.polyline ? decodePolyline(d.polyline) : [];
  const c = d.counts || {};
  const tomorrow = localDay(new Date(new Date(`${day}T12:00:00`).getTime() + 86400000));

  return (
    <>
      <PageHeader title={labelCase("delivery route")} crumbs={[{ label: "Dispatch" }, { label: labelCase("delivery route") }]}
        actions={<>
          {canPlan && who && <button className="btn btn-primary" disabled={!!busy || !open.length} onClick={() => act("plan", () => api.post("/api/v1/trips/day-route/plan", { date: day, rider: who }), "Best route planned")}>
            <i className="ti ti-route me-1" />{labelCase("best route")}</button>}
          <button className="btn btn-outline-secondary" onClick={refresh}><i className="ti ti-refresh me-1" />{labelCase("refresh")}</button>
        </>} />
      <div className="card mb-3"><div className="card-body"><div className="row">
        <Field label="Date" col="col-md-3"><DateInput className="form-control" value={day} onChange={(e) => set({ date: e.target.value, rider: "" })} /></Field>
        <Field label="Delivery person" col="col-md-4">
          <select className="form-select" value={who || ""} onChange={(e) => set({ rider: e.target.value })}>
            {!(d.riders || []).length && <option value="">{labelCase("no trips this day")}</option>}
            {(d.riders || []).map((r: any) => <option key={r.id} value={r.id}>{r.name || "—"} · {r.stops} {labelCase("stops")}{r.left ? ` · ${r.left} ${labelCase("left")}` : ""}</option>)}
          </select>
        </Field>
        <div className="col-md-5 d-flex align-items-end flex-wrap gap-1 pb-3">
          {(d.trips || []).map((t: any) => <Link key={t.id} to={`/app/delivery/trips/${t.id}`} className="badge bg-light text-dark border fs-12 fw-normal">{t.number} · {t.status_label}</Link>)}
        </div>
      </div></div></div>

      {who && <>
        <div className="row g-3 mb-3">
          <div className="col-6 col-md-3"><StatCard label={labelCase("stops")} value={`${(c.delivered || 0) + (c.not_delivered || 0)} / ${c.stops || 0}`} icon="ti-map-pin" color="primary" sub={`${c.delivered || 0} ${labelCase("delivered")} · ${c.not_delivered || 0} ${labelCase("not delivered")}`} /></div>
          <div className="col-6 col-md-3"><StatCard label={labelCase("to confirm")} value={String((c.said_delivered || 0) + (c.problem || 0) + (c.reached || 0))} icon="ti-bell" color={(c.problem || 0) ? "danger" : "warning"} sub={`${c.said_delivered || 0} ${labelCase("delivered")} · ${c.problem || 0} ${labelCase("problem")} · ${c.reached || 0} ${labelCase("reached")}`} /></div>
          <div className="col-6 col-md-3"><StatCard label={labelCase("left to visit")} value={String(open.length)} icon="ti-clock" color="info" sub={c.later ? `${c.later} ${labelCase("later today")}` : ""} /></div>
          <div className="col-6 col-md-3"><StatCard label={labelCase("planned")} value={km(d.planned_km)} icon="ti-route" color="purple" sub={d.planned_minutes != null ? `${hm(d.planned_minutes)} · ${labelCase(d.source === "google" ? "road route" : "straight line estimate")}${d.fuel_cost != null ? ` · ${labelCase("fuel")} ${money(d.fuel_cost, 0)}` : ""}${d.manual ? ` · ${labelCase("order set by hand")}` : ""}` : ""} /></div>
        </div>
        {pins.length > 0 && <div className="card mb-3"><div className="card-body p-2"><FenceMap pins={pins} path={path} height={380} onPinClick={(id) => setFocus(id)} /></div></div>}
        <div className="row g-3 mb-3">
          <div className="col-12">
            <div className="card"><div className="card-body p-0"><div className="table-responsive">
              <table className="table align-middle mb-0 fs-13">
                <thead className="table-light"><tr><th>#</th><th>{labelCase("shop")}</th><th>{labelCase("trip / order")}</th><th className="num">{labelCase("drive")}</th><th>{labelCase("status")}</th><th /></tr></thead>
                <tbody>{stops.map((s) => {
                  const st = STATE[s.state] || STATE.waiting;
                  const openStop = OPEN_STATES.includes(s.state);
                  const k = open.findIndex((o) => o.id === s.id);
                  const pending = ["next", "waiting", "later", "reached", "said_delivered", "problem"].includes(s.state);
                  return (
                    <tr key={s.id} className={focus === s.id ? "table-active" : ""} onMouseEnter={() => setFocus(s.id)} onMouseLeave={() => setFocus(null)}>
                      <td className="fw-semibold">
                        <span className="d-inline-flex align-items-center justify-content-center rounded-circle text-white" style={{ width: 26, height: 26, background: st.colour, fontSize: 12 }}>{s.sequence}</span>
                        {canPlan && openStop && <div className="btn-group-vertical ms-1 align-middle">
                          <button className="btn btn-link btn-sm p-0 lh-1" title={labelCase("move up")} disabled={!!busy || k <= 0} onClick={() => reorder(s.id, -1)}><i className="ti ti-chevron-up" /></button>
                          <button className="btn btn-link btn-sm p-0 lh-1" title={labelCase("move down")} disabled={!!busy || k < 0 || k >= open.length - 1} onClick={() => reorder(s.id, 1)}><i className="ti ti-chevron-down" /></button>
                        </div>}
                      </td>
                      <td>{s.customer_name}{!s.customer_gps && <span className="badge bg-light text-muted border ms-1 fs-10">{labelCase("no pin")}</span>}
                        <div className="text-muted fs-11">{s.customer_address}{s.customer_phone ? ` · ${s.customer_phone}` : ""}</div></td>
                      <td className="fs-12"><Link to={`/app/delivery/notes/${s.id}`}>{s.number}</Link><div className="text-muted fs-11">{s.trip_number} · {s.order_number} · {money(s.order_total, 0)}</div></td>
                      <td className="num fs-12">{s.planned_km != null ? <>{km(s.planned_km)}<div className="text-muted fs-11">{hm(s.planned_minutes)}</div></> : "—"}</td>
                      <td><span className={`badge bg-${st.badge}-light text-${st.badge} border border-${st.badge} fs-11`}>{labelCase(st.label)}</span>
                        <div className="text-muted fs-11">
                          {s.state === "problem" && <span className="text-danger">{s.rider_reason} · </span>}
                          {s.arrived_at && ["reached", "said_delivered", "problem"].includes(s.state) && `${labelCase("reached")} ${time(s.arrived_at)}`}
                          {s.state === "later" && (s.route_note || "")}
                          {["delivered", "not_delivered"].includes(s.state) && time(s.delivered_at)}
                          {s.moved_from_number && ` · ${labelCase("moved from")} ${s.moved_from_number}`}
                        </div></td>
                      <td className="text-end"><div className="d-flex flex-wrap justify-content-end gap-1">
                        {canConfirm && s.state === "said_delivered" && <button className="btn btn-sm btn-success" disabled={!!busy} title={labelCase("everything delivered, as reported")}
                          onClick={() => act(`ok-${s.id}`, () => api.post(`/api/v1/delivery-notes/${s.id}/deliver`, { receiver_name: "" }), `${s.customer_name} confirmed delivered`)}><i className="ti ti-check me-1" />{labelCase("confirm")}</button>}
                        {canConfirm && pending && <button className="btn btn-sm btn-outline-primary" disabled={!!busy} onClick={() => setDeliverNote(s)}>{labelCase(s.state === "said_delivered" ? "change" : "deliver")}</button>}
                        {canConfirm && pending && <button className="btn btn-sm btn-outline-warning" disabled={!!busy} title={labelCase("come back to this shop after the other stops")} onClick={() => { setReason(s.rider_reason || ""); setLater(s); }}>{labelCase("later")}</button>}
                        {canPlan && pending && <button className="btn btn-sm btn-outline-secondary" disabled={!!busy} title={labelCase("deliver on another day")} onClick={() => { setReason(s.rider_reason || ""); setMoveDay(tomorrow); setMove(s); }}>{labelCase("another day")}</button>}
                      </div></td>
                    </tr>);
                })}
                  {!stops.length && <tr><td colSpan={6} className="text-center text-muted py-4">{labelCase("no stops for this delivery person on this day")}</td></tr>}
                </tbody>
              </table>
            </div></div></div>
          </div>
        </div>
      </>}

      <Modal open={!!later} title={`${labelCase("later today")} — ${later?.customer_name || ""}`} size="sm" onClose={() => setLater(null)}
        footer={<><button className="btn btn-light" onClick={() => setLater(null)}>Cancel</button>
          <button className="btn btn-warning" disabled={!!busy} onClick={async () => { await act("later", () => api.post(`/api/v1/delivery-notes/${later.id}/later`, { reason }), `${later.customer_name} moved to the end of the route`); setLater(null); }}>{labelCase("send to end of route")}</button></>}>
        <Field label="Reason"><input className="form-control" value={reason} placeholder="Shop closed" onChange={(e) => setReason(e.target.value)} /></Field>
      </Modal>
      <Modal open={!!move} title={`${labelCase("another day")} — ${move?.customer_name || ""}`} size="sm" onClose={() => setMove(null)}
        footer={<><button className="btn btn-light" onClick={() => setMove(null)}>Cancel</button>
          <button className="btn btn-primary" disabled={!!busy || !moveDay} onClick={async () => { await act("move", () => api.post(`/api/v1/delivery-notes/${move.id}/move`, { date: moveDay, reason }), `${move.customer_name} moved to ${moveDay}`); setMove(null); }}>{labelCase("move")}</button></>}>
        <Field label="Deliver on"><DateInput className="form-control" value={moveDay} onChange={(e) => setMoveDay(e.target.value)} /></Field>
        <Field label="Reason"><input className="form-control" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
      </Modal>
      {deliverNote && <DeliverModal note={deliverNote} onClose={() => setDeliverNote(null)} onDone={() => { setDeliverNote(null); refresh(); }} />}
    </>
  );
}
