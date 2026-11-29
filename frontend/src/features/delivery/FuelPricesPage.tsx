import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { DateInput } from "@/components/ui/DateInput";
import { EntitySelect } from "@/components/ui/EntitySelect";
import { Field, PageHeader, Spinner } from "@/components/ui/Bits";
import { ConfirmDialog } from "@/components/ui/Modal";
import { date, labelCase, money } from "@/lib/format";
import { pageRights } from "@/lib/perms";
import { toast } from "@/lib/toast";

/**
 * The price of a km in fuel, from a date (owner, 29 Nov 2026: "enter price per km and it take the latest price and keep
 * record of old as well"). Each trip takes the latest price on its own date; a new price never changes an older trip.
 */
const today = () => { const d = new Date(); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };

export function FuelPricesPage() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["fuel-rates"], queryFn: () => api.get("/api/v1/fuel-rates") });
  const [form, setForm] = useState<any>({ price_per_km: "", effective_from: today(), vehicle: null, note: "" });
  const [busy, setBusy] = useState(false);
  const [del, setDel] = useState<any>(null);
  const rights = pageRights("vehicles");
  const rows: any[] = Array.isArray(q.data) ? q.data : q.data?.results || [];
  const current = rows.find((r) => r.in_use && !r.vehicle);

  const save = async () => {
    setBusy(true);
    try {
      await api.post("/api/v1/fuel-rates", { ...form, vehicle: form.vehicle || null }, true);
      toast.success("Price saved");
      setForm({ price_per_km: "", effective_from: today(), vehicle: null, note: "" });
      qc.invalidateQueries({ queryKey: ["fuel-rates"] });
    } catch (e: any) { toast.error(e.message); } finally { setBusy(false); }
  };

  return (
    <>
      <PageHeader title={labelCase("fuel price per km")} crumbs={[{ label: "Dispatch" }, { label: labelCase("fuel price per km") }]} />
      <div className="row g-3">
        {rights.add && <div className="col-lg-4">
          <div className="card"><div className="card-header"><strong>{labelCase("new price")}</strong>
            {current && <span className="float-end fs-13 text-muted">{labelCase("now")}: <strong className="text-dark">{money(current.price_per_km)}</strong> / km</span>}</div>
            <div className="card-body"><div className="row">
              <Field label="Price per km (Rs) *" col="col-6"><input type="number" step="0.01" min="0" className="form-control" value={form.price_per_km} onChange={(e) => setForm({ ...form, price_per_km: e.target.value })} /></Field>
              <Field label="From date *" col="col-6"><DateInput className="form-control" value={form.effective_from} onChange={(e) => setForm({ ...form, effective_from: e.target.value })} /></Field>
              <Field label="Vehicle" col="col-12"><EntitySelect endpoint="/api/v1/vehicles" query={{ is_active: true }} value={form.vehicle} onChange={(v) => setForm({ ...form, vehicle: v })} mapOption={(v) => ({ id: v.id, label: v.reg_no, sub: v.make_model })} placeholder={labelCase("every vehicle")} /></Field>
              <Field label="Note" col="col-12"><input className="form-control" value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} /></Field>
            </div>
              <button className="btn btn-primary w-100" disabled={busy || !(Number(form.price_per_km) > 0) || !form.effective_from} onClick={save}><i className="ti ti-device-floppy me-1" />Save</button>
            </div></div>
        </div>}
        <div className={rights.add ? "col-lg-8" : "col-12"}>
          <div className="card"><div className="card-header"><strong>{labelCase("price history")}</strong></div><div className="card-body p-0">
            {q.isLoading ? <Spinner /> : <table className="table align-middle mb-0 fs-13">
              <thead className="table-light"><tr><th>{labelCase("from date")}</th><th className="num">{labelCase("price per km")}</th><th>{labelCase("vehicle")}</th><th>{labelCase("note")}</th><th>{labelCase("entered by")}</th><th /></tr></thead>
              <tbody>{rows.map((r) => <tr key={r.id}>
                <td>{date(r.effective_from)}{r.in_use && <span className="badge bg-success-light text-success border border-success ms-2 fs-11">{labelCase("in use")}</span>}</td>
                <td className="num fw-semibold">{money(r.price_per_km)}</td>
                <td>{r.vehicle_reg || <span className="text-muted">{labelCase("every vehicle")}</span>}</td>
                <td className="text-muted">{r.note}</td>
                <td className="text-muted fs-12">{r.created_by_name}<div className="fs-11">{date(r.created_at)}</div></td>
                <td className="text-end">{rights.delete && <button className="btn btn-sm btn-outline-danger" title={labelCase("delete a wrong entry")} onClick={() => setDel(r)}><i className="ti ti-trash" /></button>}</td>
              </tr>)}
                {!rows.length && <tr><td colSpan={6} className="text-center text-muted py-4">{labelCase("no price yet")}</td></tr>}
              </tbody></table>}
          </div></div>
        </div>
      </div>
      <ConfirmDialog open={!!del} title={`${labelCase("delete")} ${del ? money(del.price_per_km) : ""} / km?`} danger confirmText="Delete"
        message={`From ${del ? date(del.effective_from) : ""}${del?.vehicle_reg ? ` · ${del.vehicle_reg}` : ""}. Trips on those dates take the price before it.`}
        onClose={() => setDel(null)} onConfirm={async () => { try { await api.delete(`/api/v1/fuel-rates/${del.id}`); toast.success("Deleted"); qc.invalidateQueries({ queryKey: ["fuel-rates"] }); } catch (e: any) { toast.error(e.message); } setDel(null); }} />
    </>
  );
}
