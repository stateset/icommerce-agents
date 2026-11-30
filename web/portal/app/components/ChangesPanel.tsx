"use client";

import { useState } from "react";
import { applyChange, approveChange, discardChange } from "../../lib/api";
import type { PaymentSummary, StagedChange } from "../../lib/types";
import { Evidence } from "./Evidence";
import { RefundsPanel } from "./RefundsPanel";

function formatValue(value: unknown): string {
  if (value === null || value === undefined) return "--";
  return String(value);
}

export function ChangesPanel({
  changes,
  payments = [],
  onChangeUpdated,
  onChangeDiscarded,
  onRefresh,
}: {
  changes: Record<string, StagedChange>;
  payments?: PaymentSummary[];
  onChangeUpdated?: (change: StagedChange) => void;
  onChangeDiscarded?: (changeId: string) => void;
  onRefresh?: () => void;
}) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [approvedIds, setApprovedIds] = useState<Set<string>>(new Set());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const list = Object.values(changes).sort((a, b) => a.created_at.localeCompare(b.created_at));

  async function approve(changeId: string) {
    setBusyId(changeId);
    setErrors((prev) => ({ ...prev, [changeId]: "" }));
    const result = await approveChange(changeId);
    setBusyId(null);
    if (result) {
      setApprovedIds((prev) => new Set(prev).add(changeId));
      const existing = changes[changeId];
      if (existing) {
        onChangeUpdated?.({
          ...existing,
          approved: true,
          approved_by: result.approved_by,
          approved_at: result.approved_at ?? null,
        });
      }
    }
  }

  async function apply(changeId: string) {
    setBusyId(changeId);
    setErrors((prev) => ({ ...prev, [changeId]: "" }));
    const result = await applyChange(changeId);
    setBusyId(null);
    if (result.status === 200 && result.change) {
      onChangeUpdated?.(result.change);
      return;
    }
    setErrors((prev) => ({
      ...prev,
      [changeId]: result.detail ?? "Could not apply change.",
    }));
  }

  async function discard(changeId: string) {
    setBusyId(changeId);
    const ok = await discardChange(changeId);
    setBusyId(null);
    if (ok) {
      onChangeDiscarded?.(changeId);
    }
  }

  return (
    <aside className="changes-col">
      <div className="changes-header">
        <div className="changes-header-row">
          <h2>Staged changes</h2>
          {onRefresh ? (
            <button type="button" className="refresh-btn" onClick={onRefresh}>
              Refresh
            </button>
          ) : null}
        </div>
        <p>Approve here, then apply directly or via chat.</p>
      </div>
      {list.length === 0 ? (
        <div className="changes-empty">
          Nothing staged yet. Ask the assistant to draft a price change, a restock, or a
          listing update and it will land here.
        </div>
      ) : (
        <div className="changes-list">
          {list.map((change) => {
            const approved = Boolean(change.approved) || approvedIds.has(change.change_id);
            const isBusy = busyId === change.change_id;
            const error = errors[change.change_id];
            return (
              <div className="change-card" key={change.change_id}>
                <div className="kind">{change.kind.replace(/_/g, " ")}</div>
                <div className="summary">{change.summary}</div>
                <div className="items">
                  {change.items.map((item, index) => (
                    <div className="item-line" key={index}>
                      <span>
                        {item.target} · {item.field}
                      </span>
                      <span>
                        {formatValue(item.before)} -&gt; {formatValue(item.after)}
                      </span>
                    </div>
                  ))}
                </div>
                <span className={`status-tag ${approved && change.status === "staged" ? "approved" : change.status}`}>
                  {approved && change.status === "staged" ? "approved" : change.status}
                </span>
                {change.status === "staged" ? (
                  <div className="change-actions">
                    <button
                      type="button"
                      className="approve-btn"
                      disabled={isBusy || approved}
                      onClick={() => approve(change.change_id)}
                    >
                      {approved ? "Approved" : isBusy ? "Working..." : "Approve"}
                    </button>
                    {approved ? (
                      <button
                        type="button"
                        className="apply-btn"
                        disabled={isBusy}
                        onClick={() => apply(change.change_id)}
                      >
                        {isBusy ? "Applying..." : "Apply"}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="discard-btn"
                      disabled={isBusy}
                      onClick={() => discard(change.change_id)}
                    >
                      Discard
                    </button>
                  </div>
                ) : null}
                {change.status === "staged" && approved ? (
                  <p className="apply-hint">
                    Approved{change.approved_by ? ` by ${change.approved_by}` : ""}. Apply here or
                    ask the assistant to apply {change.change_id}.
                  </p>
                ) : null}
                {error ? <p className="apply-error">{error}</p> : null}
                {change.status === "applied" ? <Evidence entries={change.evidence} /> : null}
              </div>
            );
          })}
        </div>
      )}
      <RefundsPanel payments={payments} onRefresh={onRefresh} />
    </aside>
  );
}
