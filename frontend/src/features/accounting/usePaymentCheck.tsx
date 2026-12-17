import { useState } from "react";
import { ConfirmDialog } from "@/components/ui/Modal";

/**
 * What the server asks before money goes out (owner, 17 Dec 2026): this supplier was just paid, the bank does not hold
 * that much, the voucher is more than the bills. `caught(e, goAhead)` takes such a refusal and asks; the person going
 * ahead sends the same thing again, confirmed. Put `dialog` anywhere on the page.
 */
export function usePaymentCheck(confirmText: string) {
  const [ask, setAsk] = useState<{ checks: string[]; goAhead: () => void } | null>(null);
  const caught = (e: any, goAhead: () => void): boolean => {
    if (e?.problem?.type !== "payment_check") return false;
    setAsk({ checks: e.problem.errors?.checks || [e.problem.detail], goAhead });
    return true;
  };
  const dialog = (
    <ConfirmDialog open={Boolean(ask)} title="Please Check" confirmText={confirmText} danger
      message={ask?.checks.map((c) => <span key={c} className="d-block mb-2">{c}</span>)}
      onClose={() => setAsk(null)} onConfirm={() => { setAsk(null); ask?.goAhead(); }} />
  );
  return { caught, dialog };
}
