import { useState } from "react";
import { Link } from "react-router-dom";
import { date, labelCase, qty } from "@/lib/format";
import { Modal } from "@/components/ui/Modal";

export type OutVsSold = {
  qty_out: string; sold: string; difference: string;
  reasons: { reason: string; qty: string }[];
  rows: { order_id: string | null; order: string; customer: string; date: string | null; qty_out: string; sold: string; difference: string; invoices: { id: string; number: string }[]; why: string[]; check: boolean }[];
};

/**
 * Why a product's Out on the Stock ledger is more than Sales by product sold (owner, 16 Dec 2026: Cream Bleach 50 G, Out
 * 776, sold 633, "why"): the figure opens every order behind the difference with what happened to its pieces.
 */
export function OutNotSold({ tie, title }: { tie: OutVsSold; title?: string }) {
  const [open, setOpen] = useState(false);
  if (Number(tie.difference) === 0 && !tie.rows.length) return <div className="fw-bold">{qty(tie.difference)}</div>;
  return (
    <>
      <button type="button" className="btn btn-link p-0 fw-bold text-info text-decoration-underline" onClick={() => setOpen(true)}>{qty(tie.difference)}</button>
      <Modal open={open} onClose={() => setOpen(false)} size="xl" title={<>{labelCase("out, not sold")}{title ? <span className="text-muted fw-normal"> · {title}</span> : null}</>}>
        <div className="d-flex flex-wrap gap-4 mb-3">
          <div><div className="fs-24 fw-bold">{qty(tie.qty_out)}</div><div className="text-muted fs-12">{labelCase("out")}</div></div>
          <div><div className="fs-24 fw-bold">{qty(tie.sold)}</div><div className="text-muted fs-12">{labelCase("sold")}</div></div>
          <div><div className="fs-24 fw-bold text-info">{qty(tie.difference)}</div><div className="text-muted fs-12">{labelCase("out, not sold")}</div></div>
          <div className="vr d-none d-md-block" />
          {tie.reasons.map((r) => <div key={r.reason}><div className={`fs-18 fw-semibold ${r.reason === "Please Check" ? "text-danger" : ""}`}>{qty(r.qty)}</div><div className="text-muted fs-12">{r.reason}</div></div>)}
        </div>
        <div className="table-responsive">
          <table className="table table-sm table-hover align-middle fs-13 mb-0">
            <thead className="table-light"><tr><th>{labelCase("date")}</th><th>{labelCase("order")}</th><th>{labelCase("customer")}</th><th className="num">{labelCase("out")}</th><th className="num">{labelCase("sold")}</th><th className="num">{labelCase("out, not sold")}</th><th>{labelCase("why")}</th><th>{labelCase("invoice")}</th></tr></thead>
            <tbody>
              {tie.rows.map((r) => (
                <tr key={r.order_id ?? r.order}>
                  <td className="text-nowrap">{r.date ? date(r.date) : "—"}</td>
                  <td className="text-nowrap">{r.order_id ? <Link to={`/app/sales/orders/${r.order_id}`} target="_blank" rel="noopener noreferrer">{r.order}</Link> : r.order}</td>
                  <td>{r.customer || "—"}</td>
                  <td className="num">{qty(r.qty_out)}</td>
                  <td className="num">{qty(r.sold)}</td>
                  <td className="num fw-bold">{qty(r.difference)}</td>
                  <td className={r.check ? "text-danger" : ""}>{r.why.map((w) => <div key={w}>{w}</div>)}</td>
                  <td className="text-nowrap">{r.invoices.length ? r.invoices.map((i) => <div key={i.id}><Link to={`/app/sales/invoices/${i.id}`} target="_blank" rel="noopener noreferrer">{i.number}</Link></div>) : "—"}</td>
                </tr>
              ))}
            </tbody>
            <tfoot><tr className="fw-bold table-light"><td colSpan={5}>{labelCase("total")}</td><td className="num">{qty(tie.difference)}</td><td colSpan={2} /></tr></tfoot>
          </table>
        </div>
      </Modal>
    </>
  );
}
