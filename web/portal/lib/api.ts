import { AgentApi } from "web-shared";
import type { Capabilities, PaymentSummary, RefundResponse, StagedChange } from "./types";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/** `/merchant/session`, `/merchant/chat`, `/merchant/changes/{id}/approve` all line up
 * with the host's own routes under this prefix. */
class PortalApi extends AgentApi {
  /** Held in memory only, for the life of the tab -- never written to storage. */
  operatorToken: string | null = null;

  /** The token buys a session and is then not sent again: every later request is
   * identified by the `X-Session-Id` the host minted for it. */
  headers(json = false): Record<string, string> {
    const headers = super.headers(json);
    if (this.operatorToken && !this.session) {
      headers["Authorization"] = `Bearer ${this.operatorToken}`;
    }
    return headers;
  }
}

export const api = new PortalApi(API_URL, "/merchant");

export const UNREACHABLE =
  "Couldn't reach the ACME Supply API. Start it and try again.";

export async function healthy(): Promise<boolean> {
  try {
    const response = await fetch(`${API_URL}/healthz`, { cache: "no-store" });
    return response.ok;
  } catch {
    return false;
  }
}

/** `GET /capabilities` -- not session-scoped, no header required. Distinguishes an
 * unconfigured deployment (no model) from an unreachable one (checked separately by
 * `healthy()`); never called unless the API already answered `healthy()`. */
export async function capabilities(): Promise<Capabilities | null> {
  try {
    const response = await fetch(`${API_URL}/capabilities`, { cache: "no-store" });
    if (!response.ok) return null;
    return (await response.json()) as Capabilities;
  } catch {
    return null;
  }
}

/** Staged and applied changes with their evidence -- a read, no write involved. This is
 * the artifact a keyless tour run leaves behind; fetched on load so it is visible with
 * no typing, whether or not an assistant is configured. */
export async function fetchChanges(): Promise<StagedChange[] | null> {
  const data = await api.get<{ changes: StagedChange[] }>("/changes");
  return data?.changes ?? null;
}

/** The only place approval happens over HTTP; the operator comes from the session
 * binding on the host, never from this call's body. */
export async function approveChange(
  changeId: string,
): Promise<{ change_id: string; approved_by: string; approved_at?: string } | null> {
  return api.post<{ change_id: string; approved_by: string; approved_at?: string }>(
    `/changes/${encodeURIComponent(changeId)}/approve`,
  );
}

/** Apply an already-approved staged change directly from the portal (works even without
 * an LLM configured). */
export async function applyChange(
  changeId: string,
): Promise<{ status: number; change: StagedChange | null; detail?: string }> {
  try {
    const response = await fetch(
      `${api.base}/changes/${encodeURIComponent(changeId)}/apply`,
      { method: "POST", headers: api.headers() },
    );
    const body = (await response.json().catch(() => null)) as {
      change?: StagedChange;
      detail?: string;
    } | null;
    return {
      status: response.status,
      change: body?.change ?? null,
      detail: body?.detail,
    };
  } catch {
    return { status: 0, change: null, detail: UNREACHABLE };
  }
}

/** Discard a staged change without mutating live store state. */
export async function discardChange(changeId: string): Promise<boolean> {
  const result = await api.post<{ change: StagedChange }>(
    `/changes/${encodeURIComponent(changeId)}/discard`,
  );
  return result !== null;
}

/** Captured payments for the portal's governed refund panel (`payments.create_refund`). */
export async function fetchPayments(): Promise<PaymentSummary[] | null> {
  const data = await api.get<{ payments: PaymentSummary[] }>("/payments");
  return data?.payments ?? null;
}

/** Issue a governed `payments.create_refund` command through the host kernel seam. */
export async function refundPayment(
  paymentId: string,
  amount: string,
  reason?: string,
): Promise<{ status: number; body: RefundResponse | null; detail?: string }> {
  try {
    const response = await fetch(
      `${api.base}/payments/${encodeURIComponent(paymentId)}/refund`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json", ...api.headers() },
        body: JSON.stringify({ amount, reason: reason || undefined }),
      },
    );
    const body = (await response.json().catch(() => null)) as
      | (RefundResponse & { detail?: string })
      | null;
    return {
      status: response.status,
      body: body?.receipt ? (body as RefundResponse) : null,
      detail: typeof body?.detail === "string" ? body.detail : undefined,
    };
  } catch {
    return { status: 0, body: null, detail: UNREACHABLE };
  }
}
