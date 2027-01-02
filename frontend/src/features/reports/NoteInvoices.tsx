import { useState } from "react";
import { Link } from "react-router-dom";
import { date, labelCase, money } from "@/lib/format";
import { Modal } from "@/components/ui/Modal";

/**
 * A report note such as "6 invoices" under Awaiting Delivery, as a link that opens those invoices (owner, 28 Dec 2026:
 * "when click on it it should show those invoices"): the invoice, its date, the shop, the delivery note and trip, the amount.
 */
export function NoteInvoices({ text, rows, title, who }: { text: string; rows: any[]; title: string; who?: string }) {
  const [open, setOpen] = useState(false);
  const total = rows.reduce((s, r) => s + Number(r.amount || 0), 0);
  return (
    <>
      <button type="button" className="btn btn-link p-0 fs-11 text-info text-decoration-underline" onClick={(e) => { e.preventDefault(); e.stopPropagation(); setOpen(true); }}>{text}</button>
      {open && (
        <span onClick={(e) => e.stopPropagation()}>
          <Modal open onClose={() => setOpen(false)} size="xl" title={<>{labelCase(title)}{who ? <span className="text-muted fw-normal"> · {who}</span> : null}</>}>
            <div className="table-responsive">
              <table className="table table-sm table-hover align-middle fs-13 mb-0">
                <thead className="table-light"><tr>
                  <th>{labelCase("invoice")}</th><th>{labelCase("date")}</th><th>{labelCase("customer")}</th><th>{labelCase("delivery note")}</th><th>{labelCase("trip")}</th><th className="num">{labelCase("amount")}</th>
                </tr></thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.id || r.number}>
                      <td className="text-nowrap">{r.id ? <Link to={`/app/sales/invoices/${r.id}`} target="_blank" rel="noopener noreferrer">{r.number}</Link> : r.number}{r.payment_mode && <div className="fs-11 text-muted">{r.payment_mode}</div>}</td>
                      <td className="text-nowrap">{date(r.date)}</td>
                      <td>{r.customer_id ? <Link to={`/app/customers/${r.customer_id}`} target="_blank" rel="noopener noreferrer" className="text-dark">{r.customer}</Link> : r.customer}</td>
                      <td className="text-nowrap">{r.delivery_note_id ? <Link to={`/app/delivery/notes/${r.delivery_note_id}`} target="_blank" rel="noopener noreferrer">{r.delivery_note}</Link> : r.delivery_note}<div><span className="badge bg-info-light text-info fw-medium">{r.delivery_status}</span></div></td>
                      <td className="text-nowrap">{r.trip ? <>{r.trip_id ? <Link to={`/app/delivery/trips/${r.trip_id}`} target="_blank" rel="noopener noreferrer">{r.trip}</Link> : r.trip}<div className="fs-11 text-muted">{r.trip_status}</div></> : <span className="badge bg-warning-light text-warning fw-medium">{labelCase("no trip yet")}</span>}</td>
                      <td className="num fw-semibold">{money(r.amount)}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot><tr className="fw-bold table-light"><td colSpan={5}>{labelCase("total")} · {rows.length} {rows.length === 1 ? "invoice" : "invoices"}</td><td className="num">{money(total)}</td></tr></tfoot>
              </table>
            </div>
          </Modal>
        </span>
      )}
    </>
  );
}
