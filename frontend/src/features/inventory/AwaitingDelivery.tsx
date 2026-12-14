import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { datetime, labelCase, money, qty } from "@/lib/format";
import { Spinner } from "@/components/ui/Bits";
import { Modal } from "@/components/ui/Modal";

/** Which stock the figure is about: a product (variant), a warehouse, a batch ("none" = no batch); none of them = all. */
export type AwaitingParams = { variant?: string; warehouse?: string; batch?: string };

const badge = (text: string, kind: "warning" | "secondary" | "success" | "info" = "secondary") => <span className={`badge bg-${kind}-light text-${kind} fw-medium`}>{text}</span>;

/**
 * Every order behind an "Issued, Awaiting Delivery" figure (owner, 14 Dec 2026: "when click on 37 show on modal complete
 * detail"): when it left the warehouse and how long it has waited, the order and shop, the load form, the delivery note,
 * the invoice, the trip — each one a link.
 */
export function AwaitingDeliveryModal({ open, onClose, params, title }: { open: boolean; onClose: () => void; params: AwaitingParams; title?: string }) {
  const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v)) as Record<string, string>;
  const q = useQuery({ queryKey: ["awaiting-delivery", clean], queryFn: () => api.get("/api/v1/inventory/stock/awaiting-delivery", clean), enabled: open });
  const rows: any[] = q.data?.rows || [];
  const oneProduct = Boolean(clean.variant);
  return (
    <Modal open={open} onClose={onClose} size="xl" title={<>{labelCase("issued, awaiting delivery")}{title ? <span className="text-muted fw-normal"> · {title}</span> : null}</>}>
      {q.isLoading ? <Spinner /> : (
        <>
          <div className="d-flex flex-wrap gap-4 mb-3">
            <div><div className="fs-24 fw-bold text-info">{qty(q.data?.total || 0)}</div><div className="text-muted fs-12">{labelCase("pieces")}</div></div>
            <div><div className="fs-24 fw-bold">{q.data?.orders || 0}</div><div className="text-muted fs-12">{labelCase("orders")}</div></div>
            <div><div className="fs-24 fw-bold">{rows.filter((r) => !r.trip).length}</div><div className="text-muted fs-12">{labelCase("not on a trip yet")}</div></div>
          </div>
          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle fs-13 mb-0">
              <thead className="table-light"><tr>
                <th>{labelCase("issued on")}</th><th>{labelCase("order")}</th><th>{labelCase("customer")}</th>{!oneProduct && <th>{labelCase("product")}</th>}
                <th className="num">{labelCase("pieces")}</th><th>{labelCase("load form")}</th><th>{labelCase("delivery note")}</th><th>{labelCase("invoice")}</th><th>{labelCase("trip")}</th>
              </tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={`${r.delivery_note_id}-${r.variant_id}`}>
                    <td className="text-nowrap">{datetime(r.issued_at)}<div className={`fs-11 ${r.days_waiting >= 2 ? "text-danger fw-semibold" : "text-muted"}`}>{r.days_waiting === 0 ? labelCase("today") : `${r.days_waiting} ${r.days_waiting === 1 ? "day" : "days"} waiting`}</div></td>
                    <td className="text-nowrap"><Link to={`/app/sales/orders/${r.order_id}`} target="_blank" rel="noopener noreferrer">{r.order}</Link><div className="fs-11 text-muted">{[r.payment_mode, r.sale_person].filter(Boolean).join(" · ")}</div></td>
                    <td><Link to={`/app/customers/${r.customer_id}`} target="_blank" rel="noopener noreferrer" className="text-dark">{r.customer}</Link>{(r.warehouse || r.batch) && <div className="fs-11 text-muted">{[r.warehouse, r.batch && `Batch ${r.batch}`].filter(Boolean).join(" · ")}</div>}</td>
                    {!oneProduct && <td>{r.product}<div className="fs-11 text-muted">{r.item_code}</div></td>}
                    <td className="num fw-bold">{qty(r.qty)}</td>
                    <td className="text-nowrap">{r.load_form_id ? <Link to={`/app/delivery/pick-lists/${r.load_form_id}`} target="_blank" rel="noopener noreferrer">{r.load_form}</Link> : "—"}{r.load_form_status && <div>{badge(r.load_form_status, r.load_form_status === "Issued" ? "success" : "warning")}</div>}</td>
                    <td className="text-nowrap"><Link to={`/app/delivery/notes/${r.delivery_note_id}`} target="_blank" rel="noopener noreferrer">{r.delivery_note}</Link><div>{badge(r.delivery_status, "info")}</div></td>
                    <td className="text-nowrap">{r.invoice_id ? <><Link to={`/app/sales/invoices/${r.invoice_id}`} target="_blank" rel="noopener noreferrer">{r.invoice}</Link><div className="fs-11">{r.invoice_status} · {money(r.invoice_total)}{Number(r.invoice_due) > 0 ? <span className="text-danger"> · {labelCase("due")} {money(r.invoice_due)}</span> : null}</div></> : badge(labelCase("no invoice yet"), "warning")}</td>
                    <td className="text-nowrap">{r.trip_id ? <><Link to={`/app/delivery/trips/${r.trip_id}`} target="_blank" rel="noopener noreferrer">{r.trip}</Link><div className="fs-11 text-muted">{[r.trip_status, r.driver].filter(Boolean).join(" · ")}</div></> : badge(labelCase("no trip yet"), "warning")}</td>
                  </tr>
                ))}
                {!rows.length && <tr><td colSpan={oneProduct ? 8 : 9} className="text-muted text-center py-4">{labelCase("nothing awaiting delivery")}</td></tr>}
              </tbody>
              {rows.length > 0 && <tfoot><tr className="fw-bold table-light"><td colSpan={oneProduct ? 3 : 4}>{labelCase("total")}</td><td className="num">{qty(q.data?.total)}</td><td colSpan={4} /></tr></tfoot>}
            </table>
          </div>
        </>
      )}
    </Modal>
  );
}

/** The figure itself: a link that opens the orders behind it, or a plain 0. */
export function AwaitingQty({ value, params, title, className = "" }: { value: any; params: AwaitingParams; title?: string; className?: string }) {
  const [open, setOpen] = useState(false);
  if (!(Number(value) > 0)) return <span className={`text-muted ${className}`}>{qty(value || 0)}</span>;
  return (
    <>
      <button type="button" className={`btn btn-link p-0 fw-semibold text-info text-decoration-underline ${className}`} onClick={(e) => { e.preventDefault(); e.stopPropagation(); setOpen(true); }}>{qty(value)}</button>
      {/* a click in the pop-up must not reach the row under it (a row opens its product) */}
      {open && <span onClick={(e) => e.stopPropagation()}><AwaitingDeliveryModal open onClose={() => setOpen(false)} params={params} title={title} /></span>}
    </>
  );
}
