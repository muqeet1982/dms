import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { Spinner } from "@/components/ui/Bits";
import { labelCase } from "@/lib/format";

type Action = { action: string; label: string; codename: string };
type Extra = { key: string; label: string; perm: string | string[] };
type Legacy = { code: string; grants: string[] };
type Page = { key: string; label: string; path: string; note: string; actions: Action[]; extras: Extra[]; legacy?: Legacy[] };
type Group = { group: string; pages: Page[] };
type ReportItem = { key: string; title: string; codename: string; financial: boolean };
export type ReportList = { only_chosen: string; areas: { area: string; label: string; reports: ReportItem[] }[] };

const COLUMNS = ["view", "add", "edit", "delete"] as const;
const COLUMN_LABELS: Record<string, string> = { view: "View", add: "Add", edit: "Edit", delete: "Delete" };
const first = (perm: string | string[]) => (Array.isArray(perm) ? perm[0] : perm);
const allOf = (perm: string | string[]) => (Array.isArray(perm) ? perm : [perm]);

/**
 * Permissions as one switch per action per page — the shape the server enforces (`page_permissions.py`).
 * "View" is the gate: with it off the page is not reachable, so the other switches on that row go off with it,
 * and switching Add/Edit/Delete on turns View on.
 */
export function PermissionMatrix({ value, onChange }: { value: string[]; onChange: (codenames: string[]) => void }) {
  const q = useQuery<Group[]>({ queryKey: ["permission-pages"], queryFn: () => api.get("/api/v1/permission-pages"), staleTime: 600_000 });
  const rq = useQuery<ReportList>({ queryKey: ["permission-reports"], queryFn: () => api.get("/api/v1/permission-reports"), staleTime: 600_000 });
  const [filter, setFilter] = useState("");
  const [reportFilter, setReportFilter] = useState("");
  const held = useMemo(() => new Set(value), [value]);
  // Old roles may still hold a coarse codename that grants several page switches. It is invisible in the matrix,
  // so turning every one of its switches off would leave it behind to re-grant the lot on the next save (the
  // Taxes "turn all off, it comes back" bug). The backend cannot tell that all-off deselect apart from a
  // deliberate coarse-only payload, but the editor can — so it is dropped here, where a switch was clicked.
  const legacyMap = useMemo(() => {
    const m = new Map<string, string[]>();
    (q.data || []).forEach((g) => g.pages.forEach((p) => (p.legacy || []).forEach((l) => { if (!m.has(l.code)) m.set(l.code, l.grants); })));
    return m;
  }, [q.data]);
  if (q.isLoading) return <Spinner />;
  const groups = q.data || [];
  // the report choice shows once the role can open the Reports page at all
  const reportsView = groups.flatMap((g) => g.pages).find((p) => p.key === "reports")?.actions.find((a) => a.action === "view")?.codename;
  const reportsOn = Boolean(reportsView && held.has(reportsView));

  const commit = (next: Set<string>) => {
    legacyMap.forEach((grants, code) => { if (next.has(code) && !grants.some((g) => next.has(g))) next.delete(code); });
    onChange([...next]);
  };
  const set = (codes: string[], on: boolean) => {
    const next = new Set(held);
    codes.forEach((c) => (on ? next.add(c) : next.delete(c)));
    commit(next);
  };
  const setCell = (p: Page, action: string, on: boolean) => {
    const next = new Set(held);
    const code = p.actions.find((a) => a.action === action)?.codename;
    if (!code) return;
    const view = p.actions.find((a) => a.action === "view")?.codename;
    if (on) {
      next.add(code);
      if (view) next.add(view); // you cannot act on a page you cannot open
    } else {
      next.delete(code);
      if (action === "view") {
        p.actions.forEach((a) => next.delete(a.codename));
        p.extras.forEach((e) => allOf(e.perm).forEach((c) => next.delete(c)));
      }
    }
    commit(next);
  };
  const pageCodes = (p: Page) => [...p.actions.map((a) => a.codename), ...p.extras.map((e) => first(e.perm))];
  const rowOn = (p: Page) => p.actions.every((a) => held.has(a.codename));
  const setRow = (p: Page, on: boolean) => {
    const next = new Set(held);
    pageCodes(p).forEach((c) => (on ? next.add(c) : next.delete(c)));
    if (!on) p.extras.forEach((e) => allOf(e.perm).forEach((c) => next.delete(c)));
    commit(next);
  };
  const setColumn = (g: Group, action: string, on: boolean) => {
    const next = new Set(held);
    g.pages.forEach((p) => {
      const code = p.actions.find((a) => a.action === action)?.codename;
      if (!code) return;
      if (on) {
        next.add(code);
        const view = p.actions.find((a) => a.action === "view")?.codename;
        if (view) next.add(view);
      } else {
        next.delete(code);
        if (action === "view") {
          p.actions.forEach((a) => next.delete(a.codename));
          p.extras.forEach((e) => allOf(e.perm).forEach((c) => next.delete(c)));
        }
      }
    });
    commit(next);
  };

  const needle = filter.trim().toLowerCase();
  const visible = groups
    .map((g) => ({ ...g, pages: g.pages.filter((p) => !needle || p.label.toLowerCase().includes(needle) || g.group.toLowerCase().includes(needle)) }))
    .filter((g) => g.pages.length);
  const onCount = groups.reduce((n, g) => n + g.pages.reduce((m, p) => m + p.actions.filter((a) => held.has(a.codename)).length + p.extras.filter((e) => allOf(e.perm).some((c) => held.has(c))).length, 0), 0);
  const totalPages = groups.reduce((n, g) => n + g.pages.length, 0);
  const viewable = groups.reduce((n, g) => n + g.pages.filter((p) => held.has(p.actions.find((a) => a.action === "view")?.codename || "")).length, 0);

  return (
    <>
      <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
        <div>
          <h6 className="mb-0">Permissions</h6>
          <div className="fs-12 text-muted">One switch per action per page. <strong>View</strong> decides whether the page opens at all; Add, Edit and Delete decide which buttons appear on it.</div>
        </div>
        <div className="d-flex align-items-center gap-2">
          <span className="badge bg-primary-light text-primary">{viewable} of {totalPages} pages · {onCount} switches on</span>
          <input className="form-control form-control-sm" style={{ width: 190 }} placeholder="Find a page…" value={filter} onChange={(e) => setFilter(e.target.value)} />
        </div>
      </div>
      {visible.map((g) => (
        <div className="card mb-3" key={g.group}>
          <div className="card-header d-flex flex-wrap align-items-center justify-content-between gap-2 py-2">
            <strong className="fs-13">{g.group}</strong>
            <div className="d-flex align-items-center gap-3">
              {COLUMNS.map((c) => {
                const pages = g.pages.filter((p) => p.actions.some((a) => a.action === c));
                const all = pages.length > 0 && pages.every((p) => held.has(p.actions.find((a) => a.action === c)!.codename));
                return (
                  <label key={c} className="d-flex align-items-center gap-1 mb-0 fs-11 text-muted" style={{ cursor: pages.length ? "pointer" : "default" }}>
                    <input type="checkbox" className="form-check-input mt-0" disabled={!pages.length} checked={all} onChange={(e) => setColumn(g, c, e.target.checked)} />
                    all {COLUMN_LABELS[c].toLowerCase()}
                  </label>
                );
              })}
            </div>
          </div>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0 fs-12 perm-matrix">
              <thead className="table-light">
                <tr>
                  <th style={{ minWidth: 220 }}>Page</th>
                  {COLUMNS.map((c) => <th key={c} className="text-center" style={{ width: 86 }}>{COLUMN_LABELS[c]}</th>)}
                  <th>Also allowed on this page</th>
                  <th style={{ width: 60 }} />
                </tr>
              </thead>
              <tbody>
                {g.pages.map((p) => {
                  const canView = held.has(p.actions.find((a) => a.action === "view")?.codename || "");
                  return (
                    <tr key={p.key} className={canView ? "" : "text-muted"}>
                      <td>
                        <div className="fw-medium">{p.label}</div>
                      </td>
                      {COLUMNS.map((c) => {
                        const action = p.actions.find((a) => a.action === c);
                        if (!action) return <td key={c} className="text-center text-muted">—</td>;
                        const on = held.has(action.codename);
                        const locked = c !== "view" && !canView;
                        return (
                          <td key={c} className="text-center">
                            <div className="form-check form-switch d-inline-flex justify-content-center mb-0" title={locked ? "Switch View on first" : action.codename}>
                              <input className="form-check-input" type="checkbox" checked={on} onChange={(e) => setCell(p, c, e.target.checked)} />
                            </div>
                          </td>
                        );
                      })}
                      <td>
                        <div className="d-flex flex-wrap gap-2">
                          {p.extras.length === 0 && <span className="text-muted fs-11">—</span>}
                          {p.extras.map((e) => {
                            const on = allOf(e.perm).some((c) => held.has(c));
                            return (
                              <button
                                type="button"
                                key={e.key}
                                className={`btn btn-sm py-0 px-2 fs-11 ${on ? "btn-primary" : "btn-outline-secondary"}`}
                                disabled={!canView}
                                title={allOf(e.perm).join(" / ")}
                                onClick={() => set(on ? allOf(e.perm) : [first(e.perm)], !on)}
                              >
                                <i className={`ti ${on ? "ti-check" : "ti-plus"} me-1`} />{e.label}
                              </button>
                            );
                          })}
                        </div>
                      </td>
                      <td className="text-end">
                        <button type="button" className="btn btn-sm btn-outline-secondary py-0 px-2 fs-11" onClick={() => setRow(p, !rowOn(p))}>{rowOn(p) ? "None" : "All"}</button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ))}
      {reportsOn && rq.data && (
        <ReportPicker list={rq.data} held={held} filter={reportFilter} setFilter={setReportFilter} set={set} />
      )}
    </>
  );
}

/**
 * Which reports the role opens (owner, 13 Dec 2026: "management role where i will select what report ... upper management
 * should be able to see"). "All reports" is every role made before: the Reports switches decide. "Only the ticked
 * reports" holds `only_chosen` and opens exactly the ticked ones — on the web and on the phone.
 */
export function ReportPicker({ list, held, filter, setFilter, set, title = "reports this role can open", allLabel = "all reports" }: { title?: string; allLabel?: string; list: ReportList; held: Set<string>; filter: string; setFilter: (v: string) => void; set: (codes: string[], on: boolean) => void }) {
  const chosen = held.has(list.only_chosen);
  const every = list.areas.flatMap((a) => a.reports);
  const ticked = every.filter((r) => held.has(r.codename)).length;
  const f = filter.trim().toLowerCase();
  return (
    <div className="card mb-3">
      <div className="card-header d-flex flex-wrap align-items-center gap-3">
        <strong>{labelCase(title)}</strong>
        <div className="form-check form-check-inline mb-0">
          <input className="form-check-input" type="radio" id="rep-all" checked={!chosen} onChange={() => set([list.only_chosen, ...every.map((r) => r.codename)], false)} />
          <label className="form-check-label" htmlFor="rep-all">{labelCase(allLabel)}</label>
        </div>
        <div className="form-check form-check-inline mb-0">
          <input className="form-check-input" type="radio" id="rep-chosen" checked={chosen} onChange={() => set([list.only_chosen], true)} />
          <label className="form-check-label" htmlFor="rep-chosen">{labelCase("only the ticked reports")}</label>
        </div>
        {chosen && <span className="badge bg-primary-light text-primary">{ticked} of {every.length}</span>}
        {chosen && <input className="form-control form-control-sm ms-auto" style={{ width: 190 }} placeholder="Find a report…" value={filter} onChange={(e) => setFilter(e.target.value)} />}
      </div>
      {chosen && (
        <div className="card-body">
          <div className="row g-3">
            {list.areas.map((a) => {
              const rows = a.reports.filter((r) => !f || r.title.toLowerCase().includes(f));
              if (!rows.length) return null;
              const allOn = rows.every((r) => held.has(r.codename));
              return (
                <div className="col-md-6 col-xl-4" key={a.area}>
                  <div className="border rounded p-2 h-100">
                    <div className="d-flex align-items-center mb-1">
                      <span className="fw-semibold">{a.label}</span>
                      <button type="button" className="btn btn-sm btn-outline-secondary py-0 px-2 fs-11 ms-auto" onClick={() => set(rows.map((r) => r.codename), !allOn)}>{allOn ? "None" : "All"}</button>
                    </div>
                    {rows.map((r) => (
                      <div className="form-check mb-1" key={r.key}>
                        <input className="form-check-input" type="checkbox" id={`rep-${r.key}`} checked={held.has(r.codename)} onChange={(e) => set([r.codename], e.target.checked)} />
                        <label className="form-check-label fs-13" htmlFor={`rep-${r.key}`}>{r.title}{r.financial && <span className="badge bg-secondary-light text-secondary ms-1 fs-10">Financial</span>}</label>
                      </div>
                    ))}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
