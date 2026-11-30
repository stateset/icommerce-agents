"use client";

import { useState } from "react";
import { refundPayment } from "../../lib/api";
import type { PaymentSummary, RefundResponse } from "../../lib/types";

export function RefundsPanel({
  payments,
  onRefresh,
}: {
  payments: PaymentSummary[];
  onRefresh?: () => void;
}) {
  const [amounts, setAmounts] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [outcomes, setOutcomes] = useState<
    Record<string, { status: number; body: RefundResponse | null; detail?: string }>
  >({});

  async function submitRefund(paymentId: string, amount: string) {
    setBusyId(paymentId);
    const outcome = await refundPayment(paymentId, amount);
    setBusyId(null);
    setOutcomes((prev) => ({ ...prev, [paymentId]: outcome }));
    if (outcome.status === 200) {
      onRefresh?.();
    }
  }

  return (
    <section className="refunds-section">
      <div className="changes-header">
        <h2>Governed refunds</h2>
        <p>
          Runs <code>payments.create_refund</code> through the engine policy kernel with host
          approval evidence.
        </p>
      </div>
      {payments.length === 0 ? (
        <div className="changes-empty">No captured payments found.</div>
      ) : (
        <div className="refunds-list">
          {payments.slice(0, 4).map((payment) => {
            const amount = amounts[payment.payment_id] ?? "10.00";
            const outcome = outcomes[payment.payment_id];
            const receipt = outcome?.body?.receipt;
            return (
              <div className="payment-card" key={payment.payment_id}>
                <div className="item-line">
                  <span className="summary-inline">
                    {payment.order_number ?? payment.payment_number ?? payment.payment_id.slice(0, 12)}
                  </span>
                  <span>
                    {payment.currency} {payment.amount_exact}
                  </span>
                </div>
                <div className="payment-meta">
                  <span>{payment.status}</span>
                  <code>{payment.payment_id.slice(0, 8)}...</code>
                </div>
                <div className="refund-controls">
                  <input
                    aria-label={`Refund amount for ${payment.payment_id}`}
                    value={amount}
                    onChange={(event) =>
                      setAmounts((prev) => ({
                        ...prev,
                        [payment.payment_id]: event.target.value,
                      }))
                    }
                    disabled={busyId === payment.payment_id}
                  />
                  <button
                    type="button"
                    className="approve-btn compact"
                    disabled={busyId === payment.payment_id || !amount.trim()}
                    onClick={() => submitRefund(payment.payment_id, amount)}
                  >
                    Refund
                  </button>
                  <button
                    type="button"
                    className="discard-btn compact"
                    disabled={busyId === payment.payment_id}
                    onClick={() => submitRefund(payment.payment_id, "10000.00")}
                  >
                    Test $10k refusal
                  </button>
                </div>
                {receipt ? (
                  <div
                    className={`refund-receipt ${receipt.status === "succeeded" ? "ok" : "refused"}`}
                  >
                    <span className="evidence-label">
                      {receipt.status === "succeeded"
                        ? "Sealed kernel receipt (refund succeeded)"
                        : `Kernel refused in transaction (${receipt.error_code ?? receipt.status})`}
                    </span>
                    <div>Receipt: {receipt.receipt_id || "(unsealed)"}</div>
                    {receipt.error_message ? <div>{receipt.error_message}</div> : null}
                  </div>
                ) : outcome?.detail ? (
                  <div className="refund-receipt refused">{outcome.detail}</div>
                ) : null}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
