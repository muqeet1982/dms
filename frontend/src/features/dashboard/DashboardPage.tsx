import { AwaitingQty } from "@/features/inventory/AwaitingDelivery";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import Chart from "react-apexcharts";
import { api } from "@/api/client";
import { useAuth } from "@/lib/auth";
import { date, labelCase, money, titleCase } from "@/lib/format";
import { PageHeader, Spinner, StatCard, StatusBadge } from "@/components/ui/Bits";

export function DashboardPage() {
  const me = useAuth((s) => s.me);
  const q = useQuery({ queryKey: ["dashboard"], queryFn: () => api.get("/api/v1/dashboard") });
  const alerts = useQuery({ queryKey: ["inventory-alerts-top"], queryFn: () => api.list("/api/v1/inventory/alerts", { page_size: 6 }), enabled: Boolean(q.data?.inventory) });
  const inbox = useQuery({ queryKey: ["dash-inbox"], queryFn: () => api.list("/api/v1/sales-orders/inbox", { page_size: 6 }), enabled: Boolean(q.data?.orders) });
  const trips = useQuery({ queryKey: ["dash-trips"], queryFn: () => api.list("/api/v1/trips", { active: 1, page_size: 6 }), enabled: Boolean(q.data?.trips) });
  if (q.isLoading) return <Spinner />;
  const d = q.data || {};
  const cur = me?.tenant?.base_currency || "PKR";
  const trend = d.sales_trend || [];
  const statuses = d.orders?.by_status || {};
  // the cards share the top row with the stock panel when it shows (owner, 11 Nov 2026: "on dashboard at top right")
  const cc = d.stock ? "col-6 col-lg-4" : "col-6 col-xl-3";
  return (
    <>
      <PageHeader title={`Welcome, ${me?.user.full_name?.split(" ")[0] || ""}`} crumbs={[]} actions={<span className="text-muted fs-13"><i className="ti ti-calendar me-1" />{date(d.date)}</span>} />
      <div className="row g-3 mb-3">
        <div className={d.stock ? "col-xl-8" : "col-12"}><div className="row g-3">
        {d.orders && <><div className={cc}><StatCard label="Orders inbox" value={d.orders.inbox} icon="ti-inbox" color="warning" sub="awaiting review / on hold" to="/app/sales/inbox" /></div>
          <div className={cc}><StatCard label="Orders today" value={d.orders.today} icon="ti-shopping-cart" color="primary" sub={`${d.orders.confirmed} confirmed · ${d.orders.dispatched} on the road`} to="/app/sales/orders" /></div></>}
        {d.sales && <div className={cc}><StatCard label={`${labelCase("total sale this month")} (${cur})`} value={money(d.sales.month, 0)} icon="ti-cash" color="success" sub={<>
          <div>{labelCase("delivered sale")} {money(d.sales.delivered, 0)} · {labelCase("awaiting delivery")} {money(d.sales.awaiting_delivery, 0)}</div>
          {d.sales.delivered_in_month !== undefined && <div>{labelCase("delivered in")} {d.sales.month_name} {money(d.sales.delivered_in_month, 0)}{Number(d.sales.earlier_bills) > 0 && <>, with {d.sales.earlier_bills} {d.sales.earlier_month || "earlier"} {Number(d.sales.earlier_bills) === 1 ? "bill" : "bills"}</>}</div>}
          <span className={Number(d.sales.change_pct) >= 0 ? "text-success" : "text-danger"}>{Number(d.sales.change_pct) >= 0 ? "▲" : "▼"} {Math.abs(Number(d.sales.change_pct))}% vs last month ({money(d.sales.last_month, 0)})</span></>} to="/app/sales/invoices" /></div>}
        {d.cash && <div className={cc}><StatCard label="Cash in hand" value={money(d.cash.in_hand, 0)} icon="ti-wallet" color="info" sub={`with reps: ${money(d.cash.with_reps, 0)} · collected today ${money(d.cash.collected_today, 0)}`} to="/app/accounting" /></div>}
        {d.cash && <><div className={cc}><StatCard label="Receivables" value={money(d.cash.receivables, 0)} icon="ti-receipt" color="purple" sub={<><span className="text-danger">overdue {money(d.cash.receivables_overdue, 0)}</span>{Number(d.cash.receivables_awaiting) > 0 && <div className="text-muted">Awaiting Delivery {money(d.cash.receivables_awaiting, 0)} ({d.cash.receivables_awaiting_count})</div>}</>} to="/app/sales/invoices?open=1&delivered=1" /></div>
          <div className={cc}><StatCard label="Payables" value={money(d.cash.payables, 0)} icon="ti-building-factory-2" color="secondary" to="/app/purchasing/bills" /></div></>}
        {d.trips && <div className={cc}><StatCard label="Trips out for delivery" value={d.trips.out} icon="ti-truck-delivery" color="primary" sub={`${d.trips.planned} planned`} to="/app/delivery/trips?active=1" /></div>}
        {d.inventory && <div className={cc}><StatCard label="Stock alerts" value={d.inventory.low_stock + d.inventory.expiring + d.inventory.expired + d.inventory.negative} icon="ti-alert-triangle" color="danger" sub={`${d.inventory.low_stock} low · ${d.inventory.expiring} expiring · ${d.inventory.expired} expired`} to="/app/inventory/alerts" /></div>}
        </div></div>
        {d.stock && <div className="col-xl-4"><StockPanel s={d.stock} /></div>}
      </div>
      {d.performance && <SalesPerformance p={d.performance} cash={d.cash} cur={cur} />}
      <div className="row g-3 mb-3">
        {d.sales && (
          <div className="col-xl-8">
            <div className="card h-100"><div className="card-header d-flex align-items-center justify-content-between"><h5 className="card-title mb-0">{labelCase("total sale")} — last 30 days</h5><span className="text-muted fs-12">{labelCase("delivered and awaiting delivery")}</span></div>
              <div className="card-body">
                <Chart type="area" height={280} series={[{ name: "Sales", data: trend.map((t: any) => Number(t.total)) }]} options={{ chart: { toolbar: { show: false }, fontFamily: "Roboto" }, colors: ["#F26522"], stroke: { curve: "smooth", width: 2 }, fill: { type: "gradient", gradient: { opacityFrom: 0.35, opacityTo: 0.05 } }, dataLabels: { enabled: false }, xaxis: { categories: trend.map((t: any) => t.date.slice(5)), labels: { style: { fontSize: "11px" } } }, yaxis: { labels: { formatter: (v: number) => money(v, 0) } }, grid: { borderColor: "#f1f1f1" }, tooltip: { y: { formatter: (v: number) => `${cur} ${money(v)}` } } }} />
              </div></div>
          </div>
        )}
        {d.orders && (
          <div className="col-xl-4">
            <div className="card h-100"><div className="card-header"><h5 className="card-title mb-0">Orders this month by status</h5></div>
              <div className="card-body">
                {Object.keys(statuses).length ? <Chart type="donut" height={220} series={Object.values(statuses) as number[]} options={{ labels: Object.keys(statuses).map(titleCase), legend: { show: false }, colors: ["#F26522", "#1B84FF", "#03C95A", "#FFC107", "#AB47BC", "#E70D0D", "#3B7080", "#212529"], dataLabels: { enabled: false } }} /> : <div className="text-muted text-center py-4">No orders yet</div>}
                <div className="mt-2">{Object.entries(statuses).map(([k, v]) => <div key={k} className="d-flex justify-content-between mb-1"><StatusBadge status={k} /><strong>{v as number}</strong></div>)}</div>
              </div></div>
          </div>
        )}
      </div>
      <div className="row g-3">
        {d.orders && (
          <div className="col-xl-4">
            <div className="card h-100"><div className="card-header d-flex justify-content-between align-items-center"><h5 className="card-title mb-0">Orders inbox</h5><Link to="/app/sales/inbox" className="fs-12">View all</Link></div>
              <div className="card-body p-0"><table className="table table-sm mb-0 fs-13"><tbody>{inbox.data?.results.map((o: any) => <tr key={o.id}><td><Link to={`/app/sales/orders/${o.id}`} className="fw-medium">{o.number}</Link><div className="text-muted fs-12">{o.customer_name}{o.rep_name ? ` · ${o.rep_name}` : ""}</div></td><td className="num">{money(o.total, 0)}</td><td className="text-end"><StatusBadge status={o.status} /></td></tr>)}{inbox.data && !inbox.data.results.length && <tr><td className="text-muted text-center py-3">Inbox is empty</td></tr>}</tbody></table></div></div>
          </div>
        )}
        {d.trips && (
          <div className="col-xl-4">
            <div className="card h-100"><div className="card-header d-flex justify-content-between align-items-center"><h5 className="card-title mb-0">Active trips</h5><Link to="/app/delivery/trips" className="fs-12">View all</Link></div>
              <div className="card-body p-0"><table className="table table-sm mb-0 fs-13"><tbody>{trips.data?.results.map((t: any) => <tr key={t.id}><td><Link to={`/app/delivery/trips/${t.id}`} className="fw-medium">{t.number}</Link><div className="text-muted fs-12">{t.driver_name} · {t.vehicle_reg}</div></td><td>{t.delivered_count}/{t.stops_count} stops</td><td className="text-end"><StatusBadge status={t.status} /></td></tr>)}{trips.data && !trips.data.results.length && <tr><td className="text-muted text-center py-3">No active trips</td></tr>}</tbody></table></div></div>
          </div>
        )}
        {d.inventory && (
          <div className="col-xl-4">
            <div className="card h-100"><div className="card-header d-flex justify-content-between align-items-center"><h5 className="card-title mb-0">Stock alerts</h5><Link to="/app/inventory/alerts" className="fs-12">View all</Link></div>
              <div className="card-body p-0"><table className="table table-sm mb-0 fs-13"><tbody>{alerts.data?.results.map((a: any) => <tr key={a.id}><td><StatusBadge status={a.type} /></td><td className="fs-12">{a.message}</td></tr>)}{alerts.data && !alerts.data.results.length && <tr><td className="text-muted text-center py-3">All stock levels OK</td></tr>}</tbody></table></div></div>
          </div>
        )}
        {d.top_customers?.length > 0 && (
          <div className="col-xl-4">
            <div className="card h-100"><div className="card-header"><h5 className="card-title mb-0">Top customers this month ({labelCase("total sale")})</h5></div>
              <div className="card-body p-0"><table className="table table-sm mb-0 fs-13"><tbody>{d.top_customers.map((c: any, i: number) => <tr key={i}><td>{c.name}</td><td className="num fw-medium">{money(c.total, 0)}</td></tr>)}</tbody></table></div></div>
          </div>
        )}
      </div>
    </>
  );
}

/** The MD's sales performance this month (owner, 29 Dec 2026: "want this info on the dashboard"): every bill of the month,
 *  the figures Sales by Sale Person's All Sales view reads. Gross − Discounts − Returns = Net Sales; Cash + Credit = Total Sale. */
function SalesPerformance({ p, cash, cur }: { p: any; cash: any; cur: string }) {
  const m = (v: any) => money(v, 0);
  const report = `/app/reports/sales_by_rep?${new URLSearchParams({ date_from: p.date_from, date_to: p.date_to, delivery: "All Sales" }).toString()}`;
  const tiles: { label: string; value: string; sub?: string; color: string; count?: boolean }[] = [
    { label: "gross sales", value: m(p.gross_sales), color: "primary" },
    { label: "discounts allowed", value: m(p.discounts), sub: `${p.discounts_pct}% · ${labelCase("bill discount")} ${m(p.bill_discount)} · ${labelCase("settlement")} ${m(p.settlement)}`, color: "warning" },
    { label: "sales returns", value: m(p.returns), sub: `${p.returns_pct}%`, color: "danger" },
    { label: "net sales", value: m(p.net_sales), sub: `${labelCase("gross sales")} − ${labelCase("discounts")} − ${labelCase("returns")}`, color: "success" },
    { label: "cash sales", value: m(p.cash_sale), sub: `${p.cash_pct}% of ${labelCase("total sale")}`, color: "info" },
    { label: "credit sales", value: m(p.credit_sale), sub: `${p.credit_pct}% of ${labelCase("total sale")}`, color: "purple" },
    { label: "number of sales invoices", value: String(p.invoices), sub: `${labelCase("total sale")} ${m(p.total_sale)}`, color: "secondary", count: true },
    { label: "average order value", value: m(p.average), sub: `${labelCase("total sale")} ÷ ${p.invoices} ${Number(p.invoices) === 1 ? "invoice" : "invoices"}`, color: "secondary" },
    { label: "today's orders", value: m(p.orders_today_value), sub: `${p.orders_today} ${Number(p.orders_today) === 1 ? "order" : "orders"}`, color: "primary" },
    ...(cash ? [
      { label: "total collections", value: m(cash.collected_month), sub: `${cash.receipts_month} ${Number(cash.receipts_month) === 1 ? "receipt" : "receipts"} this month${Number(cash.paid_to_supplier_month) > 0 ? ` · ${labelCase("paid to supplier")} ${m(cash.paid_to_supplier_month)}` : ""}`, color: "success" },
      { label: "cash & bank balance", value: m(cash.cash_and_bank), sub: `${labelCase("cash")} ${m(cash.in_hand)} · ${labelCase("bank")} ${m(cash.bank)}`, color: "info" },
    ] : []),
  ];
  return (
    <div className="card mb-3">
      <div className="card-header d-flex align-items-center justify-content-between flex-wrap gap-2">
        <h5 className="card-title mb-0">{labelCase("sales performance")} — {p.month_name}</h5>
        <span className="fs-12 text-muted">{labelCase("all bills (total sale)")} · <Link to={report}>{labelCase("sales by sale person")}</Link></span>
      </div>
      <div className="card-body"><div className="row g-3">
        {tiles.map((t) => <div key={t.label} className="col-6 col-md-4 col-xl-3"><div className={`border border-start border-3 border-${t.color} rounded p-3 h-100`}>
          <div className="text-muted fs-12">{labelCase(t.label)}{t.count ? "" : ` (${cur})`}</div>
          <div className="fs-20 fw-bold">{t.value}</div>
          {t.sub && <div className="text-muted fs-12">{t.sub}</div>}
        </div></div>)}
      </div></div>
    </div>
  );
}

/** Where the stock is, at cost (owner, 11 Nov 2026): what we hold — ready to sell, booked for orders, out for delivery —
 *  and, apart from it, what customers received this month. */
function StockPanel({ s }: { s: any }) {
  // quantities, not amounts (owner, 11 Nov 2026: "dashboard stock NOT amount. need quantity")
  const held = Number(s.held.units) || 0;
  const share = (u: string) => (held > 0 ? Math.min(100, Math.round((Number(u) / held) * 100)) : 0);
  const pcs = (u: string) => Number(u).toLocaleString();
  const row = (label: string, a: any, color: string, note: string, partOfHeld = true, opens = false) => (
    <div className="mb-3" key={label}>
      <div className="d-flex justify-content-between align-items-baseline"><span className="fw-semibold">{labelCase(label)}</span><span className={`fw-bold fs-16 text-${color}`}>{opens ? <AwaitingQty value={a.units} params={{}} className="fs-16" /> : pcs(a.units)} <span className="fs-12 fw-normal text-muted">pcs</span></span></div>
      {partOfHeld && <div className="progress my-1" style={{ height: 8 }}><div className={`progress-bar bg-${color}`} style={{ width: `${share(a.units)}%` }} /></div>}
      <div className="text-muted fs-12">{note}{partOfHeld ? ` · ${share(a.units)}% of stock held` : ""}</div>
    </div>
  );
  return (
    <div className="card h-100">
      <div className="card-header"><h5 className="card-title mb-0">{labelCase("stock position")}</h5></div>
      <div className="card-body">
        <div className="fs-24 fw-bold">{pcs(s.held.units)} <span className="fs-14 fw-normal text-muted">pcs</span></div>
        <div className="text-muted fs-12 mb-3 pb-3 border-bottom">Stock we hold, in the warehouse and on the way to customers</div>
        {row("ready to sell", s.free, "success", "In the warehouse, free for new orders")}
        {row("booked for orders", s.booked, "warning", "In the warehouse, held for confirmed orders")}
        {row("issued, awaiting delivery", s.out, "info", "Issued from the warehouse, not yet delivered", true, true)}
        <div className="border-top pt-3">{row("delivered this month", s.delivered_month, "secondary", "Handed to customers since the 1st", false)}</div>
      </div>
    </div>
  );
}
