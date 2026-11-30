export interface ChangeItem {
  target: string;
  field: string;
  before?: unknown;
  after?: unknown;
}

export type ChangeStatus = "staged" | "applied" | "discarded";

/** The engine's two enforcement layers: a write the kernel governed and sealed a
 * receipt for, or one that only went through an ungoverned direct binding write and
 * left an activity-log entry. `engine_backend.apply` records this as structured
 * evidence at apply time, `engine_backend.staging` persists it keyed by `change_id`,
 * and the host attaches it verbatim (`host/merchant_routes.py::_with_change_evidence`) -- nothing
 * parses `guardrail_notes` to recover it. */
export type EvidenceKind = "kernel_receipt" | "activity_log";

export interface ChangeEvidence {
  kind: EvidenceKind;
  id: string;
  note: string;
}

export interface StagedChange {
  change_id: string;
  kind: string;
  status: ChangeStatus;
  summary: string;
  items: ChangeItem[];
  created_at: string;
  created_by: string;
  applied_at?: string | null;
  applied_by?: string | null;
  approved?: boolean;
  approved_by?: string | null;
  approved_at?: string | null;
  guardrail_notes: string[];
  /** Structured evidence for applied changes; empty until the host attaches it. */
  evidence?: ChangeEvidence[];
  currency?: string | null;
}

export interface PaymentSummary {
  payment_id: string;
  payment_number?: string | null;
  order_id?: string | null;
  order_number?: string | null;
  amount_exact: string;
  currency: string;
  status: string;
  created_at: string;
}

export interface KernelReceipt {
  receipt_id: string;
  command_id: string;
  command_type: string;
  status: string;
  idempotency_key: string;
  result?: Record<string, unknown> | null;
  error_code?: string | null;
  error_message?: string | null;
  sealed: boolean;
}

export interface RefundResponse {
  payment_id: string;
  amount_exact: string;
  receipt: KernelReceipt;
}

/** `GET /capabilities` -- whether a model is configured for this deployment. Present
 * or absent only, never valid or invalid. */
export interface Capabilities {
  assistant: "available" | "unconfigured";
  /** "required" when the host was started with `MERCHANT_OPERATOR_TOKEN`: the portal
   * must present that token to get an operator session at all. */
  operator_auth?: "open" | "required";
}
