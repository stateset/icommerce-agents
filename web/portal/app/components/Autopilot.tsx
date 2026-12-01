"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchAutopilot, pauseAutopilot, resumeAutopilot, runAutopilot } from "../../lib/api";
import type { AutopilotStatus } from "../../lib/types";

const DECISIONS: Record<string, string> = {
  applied: "Applied without a person",
  held: "Held for a person",
  failed: "Could not be applied",
};

/** What the autopilot is doing, with a switch to stop it. The host only answers when the
 * deployment has a policy file, so without one this renders nothing. Changes it held
 * appear in the list below like any other proposal, waiting for approval. */
export function Autopilot({ sessionId }: { sessionId: string | null }) {
  const [status, setStatus] = useState<AutopilotStatus | null>(null);
  const [working, setWorking] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!sessionId) return;
    setStatus(await fetchAutopilot());
  }, [sessionId]);

  useEffect(() => {
    // `refresh` only sets state after awaiting the host, so this is not a synchronous
    // setState in the effect body; the compiler lint cannot see past the await.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void refresh();
  }, [refresh]);

  async function act(action: () => Promise<{ ok: true; data: unknown } | { ok: false; error: string }>) {
    setWorking(true);
    setError(null);
    setMessage(null);
    const result = await action();
    if (!result.ok) setError(result.error);
    else {
      const note = (result.data as { note?: unknown } | null)?.note;
      if (typeof note === "string" && note) setMessage(note);
    }
    await refresh();
    setWorking(false);
  }

  if (!status?.enabled) return null;

  return (
    <div className="stablecoin-payments">
      <strong>Autopilot</strong>
      <span>{status.paused ? `Paused: ${status.paused_reason ?? "no reason given"}` : "Running"}</span>
      {status.last_run ? <span>Last run: {status.last_run.note}</span> : <span>No run yet.</span>}
      {message ? <span>{message}</span> : null}
      {error ? <div className="stablecoin-error">{error}</div> : null}
      <div className="stablecoin-actions">
        {status.paused ? (
          <button type="button" disabled={working} onClick={() => void act(resumeAutopilot)}>
            Resume
          </button>
        ) : (
          <button
            type="button"
            disabled={working}
            title="Nothing more is applied or proposed until someone resumes it. A change being written this instant completes."
            onClick={() => void act(pauseAutopilot)}
          >
            Pause
          </button>
        )}
        <button
          type="button"
          disabled={working || status.paused}
          title="The agent reviews the store once now; only changes inside the policy are applied."
          onClick={() => void act(runAutopilot)}
        >
          Run now
        </button>
      </div>
      {status.decisions.map((decision) => (
        <div className="stablecoin-payment" key={decision.decision_id}>
          <strong>{DECISIONS[decision.decision] ?? decision.decision}</strong>
          <code>{decision.change_id}</code>
          <span>{decision.reason}</span>
        </div>
      ))}
    </div>
  );
}
