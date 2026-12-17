import { useEffect, useRef, useState } from "react";
import { api } from "@/api/client";
import { useAuth } from "@/lib/auth";
import { toast } from "@/lib/toast";

/* The columns left out of a table — on the page and in every file printed or downloaded from it (owner, 26 Nov 2026 for
   Sales by Sale Person, 27 Nov for every report and list: "column selection for all reports and for all table and pdf or
   print or csv excel"). Kept on the login, per table, so the choice is there next time on any computer (17 Dec 2026). */

// what was switched in this tab: newer than the profile read when the page opened
const mine: Record<string, string[]> = {};
let sending: Promise<unknown> = Promise.resolve();
const who = () => useAuth.getState().user?.id || "";

/** Choices made before 17 Dec 2026 were kept in the browser alone. */
function inBrowser(store: string): string[] | undefined {
  try { const v = JSON.parse(localStorage.getItem(store) || "null"); return Array.isArray(v) ? v.map(String) : undefined; } catch { return undefined; }
}
function dropFromBrowser(store: string) { try { localStorage.removeItem(store); } catch { /* private window */ } }

function saveHidden(store: string, hide: string[]) {
  mine[`${who()}|${store}`] = hide;
  // one after the other, so the last click is the one that stays
  sending = sending.then(() => api.post("/api/v1/me/columns", { key: store, hide })).then(() => dropFromBrowser(store)).catch(() => toast.error("The columns could not be saved."));
}

/** Put the browser's old choices on the login, once. Not while acting as somebody else. */
export function moveOldColumns(saved: Record<string, string[]>) {
  let keys: string[] = [];
  try { keys = Object.keys(localStorage).filter((k) => /^(report|list)\.hide\./.test(k)); } catch { return; }
  for (const k of keys) { const hide = inBrowser(k); if (saved[k] || !hide?.length) dropFromBrowser(k); else saveHidden(k, hide); }
}

/** The columns left out of one table, and how to change them. `available` are the ones it has now: a choice about a column it
 *  lacks today (another filter, another setting) is kept for when it is back. */
export function useHiddenColumns(store: string, available: string[]): [string[], (hide: string[]) => void] {
  const [, redraw] = useState(0);
  const saved = useAuth((s) => s.me?.hidden_columns?.[store]);
  const all = mine[`${who()}|${store}`] ?? saved ?? inBrowser(store) ?? [];
  const has = new Set(available);
  return [all.filter((k) => has.has(k)), (hide) => { saveHidden(store, [...all.filter((k) => !has.has(k)), ...hide]); redraw((n) => n + 1); }];
}

/** The switch above a table, on the right. One column always stays. */
export function ColumnSwitch({ columns, hidden, onChange }: { columns: { key: string; label: string; fileOnly?: boolean }[]; hidden: string[]; onChange: (hide: string[]) => void }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setOpen(false); };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);
  const left = columns.filter((c) => !hidden.includes(c.key)).length;
  // the table keeps one column of its own: a column only the files carry does not count for it
  const onTable = columns.filter((c) => !c.fileOnly && !hidden.includes(c.key)).length;
  return (
    <div className="position-relative" ref={box}>
      <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setOpen(!open)}><i className="ti ti-columns me-1" />Columns <span className="badge bg-light text-dark ms-1">{left}/{columns.length}</span></button>
      {open && <div className="card shadow position-absolute end-0 mt-1" style={{ zIndex: 1050, width: 300 }}><div className="card-body p-2">
        <div className="d-flex gap-2 mb-2"><button type="button" className="btn btn-sm btn-light" onClick={() => onChange([])}>Select all</button><button type="button" className="btn btn-sm btn-light" onClick={() => onChange(columns.slice(1).map((c) => c.key))}>Clear all</button></div>
        <div style={{ maxHeight: 360, overflowY: "auto" }}>{columns.map((c, i) => { const on = !hidden.includes(c.key); return (
          <div key={c.key}>{c.fileOnly && !columns[i - 1]?.fileOnly && i > 0 && <div className="fs-11 text-muted text-uppercase border-top mt-2 pt-2 mb-1">Files only</div>}<div className="form-check"><input className="form-check-input" type="checkbox" id={`col-${c.key}`} checked={on} disabled={on && (left <= 1 || (!c.fileOnly && onTable <= 1))}
            onChange={(e) => onChange(e.target.checked ? hidden.filter((k) => k !== c.key) : [...hidden, c.key])} /><label className="form-check-label" htmlFor={`col-${c.key}`}>{c.label}</label></div></div>); })}</div>
      </div></div>}
    </div>
  );
}
