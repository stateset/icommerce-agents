import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  fetchCardPayments: vi.fn(),
  refundCardPayment: vi.fn(),
  retryCardPayment: vi.fn(),
}));
vi.mock("../../lib/api", () => api);

import { CardPayments } from "./CardPayments";

const parked = {
  payment_id: "card_1",
  state: "paid_unfulfilled",
  amount: "219.00",
  currency: "USD",
  order_number: null,
  refundable: true,
  retryable: true,
  last_error: "paid but not ordered: TENT-RIDGE-TAN: 1 in the cart, 0 available",
};
const completed = { ...parked, payment_id: "card_2", state: "completed", order_number: "ORD-2", refundable: false, retryable: false, last_error: null };

beforeEach(() => {
  for (const fn of Object.values(api)) fn.mockReset();
  api.fetchCardPayments.mockResolvedValue([parked, completed]);
});
afterEach(cleanup);

describe("CardPayments", () => {
  it("shows nothing when card checkout is off", () => {
    const { container } = render(<CardPayments enabled={false} sessionId="s" />);
    expect(container.innerHTML).toBe("");
    expect(api.fetchCardPayments).not.toHaveBeenCalled();
  });

  it("lists only payments that have money and no order, with the reason", async () => {
    render(<CardPayments enabled sessionId="s" />);
    expect(await screen.findByText("card_1")).toBeTruthy();
    expect(screen.getByText(/1 in the cart, 0 available/)).toBeTruthy();
    expect(screen.queryByText("card_2")).toBeNull();
  });

  it("refunds a parked payment and reloads the queue", async () => {
    api.refundCardPayment.mockResolvedValue({ ok: true, data: { ...parked, state: "refunded" } });
    render(<CardPayments enabled sessionId="s" />);
    fireEvent.click(await screen.findByText("Refund in full"));
    await waitFor(() => expect(api.refundCardPayment).toHaveBeenCalledWith("card_1"));
    await waitFor(() => expect(api.fetchCardPayments).toHaveBeenCalledTimes(2));
  });

  it("shows why a retry did not place the order", async () => {
    api.retryCardPayment.mockResolvedValue({ ok: false, error: "card payment is refunding" });
    render(<CardPayments enabled sessionId="s" />);
    fireEvent.click(await screen.findByText("Retry order"));
    expect(await screen.findByText("card payment is refunding")).toBeTruthy();
  });

  it("offers only a refund for a payment that must not be ordered", async () => {
    const mismatched = { ...parked, retryable: false, last_error: "amount mismatch: provider reported 100 usd" };
    api.fetchCardPayments.mockResolvedValue([mismatched]);
    render(<CardPayments enabled sessionId="s" />);
    expect(await screen.findByText(/amount mismatch/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Refund in full" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry order" })).toBeNull();
  });

  it("shows money that is still being settled, with nothing to press", async () => {
    const settling = { ...parked, payment_id: "card_3", state: "refunding", refundable: false, retryable: false, last_error: null };
    api.fetchCardPayments.mockResolvedValue([settling]);
    render(<CardPayments enabled sessionId="s" />);

    expect(await screen.findByText("card_3")).toBeTruthy();
    expect(screen.getByText(/refund in progress/i)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
