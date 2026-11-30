"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchCardPayments, refundCardPayment, retryCardPayment } from "../../lib/api";
import type { CardPayment } from "../../lib/types";

/** Card payments that took money and have no order behind them: the stock went, or the
 * cart changed, after the shopper left to pay. The operator refunds each one, or retries
 * the order once the cause is put right. Completed payments are not listed here. */
export function CardPayments({
  enabled,
  sessionId,
}: {
  enabled: boolean;
  sessionId: string | null;
}) {
  const [payments, setPayments] = useState<CardPayment[]>([]);
  const [working, setWorking] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!enabled || !sessionId) return;
    const next = await fetchCardPayments();
    if (next) setPayments(next);
  }, [enabled, sessionId]);

  useEffect(() => {
    // `refresh` only sets state after awaiting the host, so this is not a synchronous
    // setState in the effect body; the compiler lint cannot see past the await.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void refresh();
  }, [refresh]);

  async function act(
    payment: CardPayment,
    action: typeof refundCardPayment | typeof retryCardPayment,
  ) {
    setWorking(payment.payment_id);
    setError(null);
    const result = await action(payment.payment_id);
    setWorking(null);
    if (!result.ok) setError(result.error);
    // Reload either way: a failed refund can still have moved the payment on the host.
    await refresh();
  }

  // The host decides what can be done with a payment: a refund that never heard back
  // can be finished, and a payment for the wrong amount can be refunded but not ordered.
  const parked = payments.filter((payment) => payment.refundable || payment.retryable);
  // Money the host is still settling: shown so it is not invisible, with nothing to do.
  const SETTLING: Record<string, string> = {
    paid: "Paid; the order is about to be placed",
    committing: "The order is being placed",
    refunding: "Refund in progress",
  };
  const settling = payments.filter(
    (payment) => payment.state in SETTLING && !payment.refundable && !payment.retryable,
  );
  if (!enabled || (parked.length === 0 && settling.length === 0)) return null;

  return (
    <div className="stablecoin-payments">
      <strong>Card payments without an order</strong>
      {error ? <div className="stablecoin-error">{error}</div> : null}
      {settling.map((payment) => (
        <div className="stablecoin-payment" key={payment.payment_id}>
          <strong>
            {payment.amount} {payment.currency}
          </strong>
          <code>{payment.payment_id}</code>
          <span>{SETTLING[payment.state]}</span>
        </div>
      ))}
      {parked.map((payment) => (
        <div className="stablecoin-payment" key={payment.payment_id}>
          <strong>
            {payment.amount} {payment.currency}
          </strong>
          <code>{payment.payment_id}</code>
          {payment.last_error ? <span>{payment.last_error}</span> : null}
          <div className="stablecoin-actions">
            <button
              type="button"
              disabled={working === payment.payment_id}
              title="Returns the whole payment to the shopper's card. Cannot be undone."
              onClick={() => void act(payment, refundCardPayment)}
            >
              Refund in full
            </button>
            {payment.retryable ? (
              <button
                type="button"
                disabled={working === payment.payment_id}
                title="Tries again to place the order. Works only if the cart is unchanged and the stock is back."
                onClick={() => void act(payment, retryCardPayment)}
              >
                Retry order
              </button>
            ) : null}
          </div>
        </div>
      ))}
    </div>
  );
}
