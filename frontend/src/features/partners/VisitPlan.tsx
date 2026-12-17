import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { usePage } from "@/lib/perms";
import { useOptions } from "@/lib/hooks";
import { toast } from "@/lib/toast";
import { Field, Tabs } from "@/components/ui/Bits";
import { Column } from "@/components/ui/DataTable";
import { ListPage } from "@/components/ui/ListPage";
import { Modal } from "@/components/ui/Modal";

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const WEEKS = ["Week 1/2", "Week 1", "Week 2"];

/** Working areas and the visit plan are two views of one thing: where the bookers go. */
export function AreaTabs({ active }: { active: "areas" | "plan" }) {
  const nav = useNavigate();
  return <Tabs active={active} onChange={(k) => nav(k === "plan" ? "/app/customers/areas/plan" : "/app/customers/areas")}
    tabs={[{ key: "areas", label: "Working Areas" }, { key: "plan", label: "Visit Plan" }]} />;
}

export function VisitPlanPage() {
  const cols: Column<any>[] = [
    { key: "booker", header: "Booker", sortKey: "rep__name", render: (r) => <span className="fw-semibold text-dark">{r.booker}</span> },
    { key: "week_name", header: "Week", sortKey: "week" },
    { key: "day", header: "Day", sortKey: "day_of_week" },
    { key: "name", header: "Area / Location", sortKey: "name", render: (r) => r.area ? <><Link to={`/app/customers/areas/${r.area.id}`}>{r.name}</Link>{!r.area.placed && <span className="badge bg-danger-transparent ms-2">Not On Map</span>}</>
      : r.customer ? <Link to={`/app/customers/${r.customer}`}>{r.name}</Link> : r.name },
  ];
  return (
    <ListPage page="geofences" title="Visit plan" crumbs={[{ label: "Working areas", to: "/app/customers/areas" }, { label: "Visit plan" }]}
      endpoint="/api/v1/visit-plan" columns={cols} actions={<UploadPlanButton />}
      filters={[{ name: "rep", label: "Booker", type: "entity", endpoint: "/api/v1/supplier-reps", mapOption: (r) => ({ id: r.id, label: r.name, sub: r.supplier_name }) },
                { name: "week", label: "Weeks", type: "select", options: [{ value: "1", label: "Week 1" }, { value: "2", label: "Week 2" }] },
                { name: "day_of_week", label: "Days", type: "select", options: DAYS.map((d, i) => ({ value: String(i), label: d })) }]}
      emptyText="No visit plan yet.">
      <AreaTabs active="plan" />
    </ListPage>
  );
}

/** Upload the Area Visit Plan workbook: read it, look at who and what it found, then save. */
export function UploadPlanButton() {
  const rights = usePage("geofences");
  const qc = useQueryClient();
  const reps = useOptions("/api/v1/supplier-reps", { is_active: true });
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [plan, setPlan] = useState<any>(null);
  const input = useRef<HTMLInputElement>(null);
  if (!rights.add || !rights.can("assign")) return null;

  const close = () => { setOpen(false); setPlan(null); };
  const read = async (file?: File) => {
    setPlan(null);
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    setBusy(true);
    try { setPlan(await api.upload("/api/v1/visit-plan/preview", fd)); }
    catch (e: any) { toast.error(e.message); if (input.current) input.current.value = ""; }
    finally { setBusy(false); }
  };
  const setBooker = (name: string, patch: any) => setPlan({ ...plan, bookers: plan.bookers.map((b: any) => (b.name === name ? { ...b, ...patch } : b)) });
  const chosen = (plan?.bookers || []).filter((b: any) => b.rep);
  const kindOf: Record<string, string> = Object.fromEntries((plan?.bookers || []).map((b: any) => [b.name, b.kind]));
  const save = async () => {
    setBusy(true);
    try {
      const r = await api.post("/api/v1/visit-plan/upload", { rows: plan.rows.map(({ booker, week, day, place }: any) => ({ booker, week, day, place })), bookers: plan.bookers }, true);
      toast.success(`Visit plan saved: ${r.bookers} bookers, ${r.areas} areas (${r.created} new)${r.shops ? `, ${r.shops} shop visits` : ""}${r.to_place ? `. ${r.to_place} areas are being looked up on the map` : ""}`);
      qc.invalidateQueries({ queryKey: ["list"] });
      close();
    } catch (e: any) { toast.error(e.message); }
    finally { setBusy(false); }
  };
  return (
    <>
      <button className="btn btn-outline-primary me-2" onClick={() => setOpen(true)}><i className="ti ti-file-spreadsheet me-1" />Upload Excel</button>
      <Modal open={open} onClose={close} size="xl" title="Upload Visit Plan"
        footer={<><button className="btn btn-light" onClick={close}>Cancel</button><button className="btn btn-primary" disabled={busy || !chosen.length} onClick={save}><i className="ti ti-check me-1" />{busy ? "Please Wait…" : "Save Plan"}</button></>}>
        <Field label="Excel File *"><input ref={input} type="file" accept=".xlsx,.csv" className="form-control" disabled={busy} onChange={(e) => read(e.target.files?.[0])} /></Field>
        {plan && <>
          {plan.problems.length > 0 && <div className="alert alert-warning py-2 fs-13">{plan.problems.slice(0, 10).map((p: any) => <div key={p.row}>Row {p.row}: {p.error}</div>)}{plan.problems.length > 10 && <div>and {plan.problems.length - 10} more</div>}</div>}
          <div className="table-responsive mb-3">
            <table className="table table-sm align-middle fs-13 mb-0">
              <thead className="table-light"><tr><th>Booker</th><th style={{ width: 280 }}>Sale Person</th><th style={{ width: 150 }}>Visits</th><th className="num">Places</th></tr></thead>
              <tbody>{plan.bookers.map((b: any) => (
                <tr key={b.name}><td className="fw-medium">{b.name}</td>
                  <td><select className={`form-select form-select-sm ${b.rep ? "" : "is-invalid"}`} value={b.rep || ""} onChange={(e) => setBooker(b.name, { rep: e.target.value || null })}>
                    <option value="">Leave Out</option>{(reps.data || []).map((r: any) => <option key={r.id} value={r.id}>{r.name}</option>)}</select></td>
                  <td><select className="form-select form-select-sm" value={b.kind} onChange={(e) => setBooker(b.name, { kind: e.target.value })}><option value="areas">Areas</option><option value="shops">Shops</option></select></td>
                  <td className="num">{b.places}</td></tr>))}</tbody>
            </table>
          </div>
          <div className="table-responsive border rounded" style={{ maxHeight: 320, overflow: "auto" }}>
            <table className="table table-sm fs-12 mb-0">
              <thead className="table-light"><tr><th>Booker</th><th>Week</th><th>Day</th><th>Area / Location</th><th>Found</th></tr></thead>
              <tbody>{plan.rows.map((x: any, i: number) => (
                <tr key={i}><td>{x.booker}</td><td>{WEEKS[x.week]}</td><td>{DAYS[x.day]}</td><td>{x.place}</td>
                  <td>{kindOf[x.booker] === "shops"
                    ? (x.shop ? <span className="text-success">{x.shop}</span> : <span className="text-muted">Not In Customers</span>)
                    : (x.area ? <span className="text-success">{x.area}</span> : <span className="text-primary">New Area</span>)}</td></tr>))}</tbody>
            </table>
          </div>
        </>}
      </Modal>
    </>
  );
}
