import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { EmptyState, PageHeader, Spinner } from "@/components/ui/Bits";
import { labelCase } from "@/lib/format";
import { ReportViewPage } from "@/features/reports/ReportsPages";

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

/** One report: the office's own report page — filters, columns, paging, Print, PDF, Excel and CSV (owner, 17 Dec 2026: "Keune
 *  reporting should be same like other report") — over what this login may see. */
export function RepReportPage() {
  const { key } = useParams();
  return <ReportViewPage portal key={key} />;
}
