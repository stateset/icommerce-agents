import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  fetchAutopilot: vi.fn(),
  runAutopilot: vi.fn(),
  pauseAutopilot: vi.fn(),
  resumeAutopilot: vi.fn(),
}));
vi.mock("../../lib/api", () => api);

import { Autopilot } from "./Autopilot";

const running = {
  enabled: true,
  paused: false,
  paused_reason: null,
  paused_by: null,
  policy_digest: "d1",
  last_run: { run_id: "r1", at: "2026-11-30T10:00:00+00:00", note: "agent turn completed" },
  decisions: [
    { decision_id: 2, change_id: "chg_2", kind: "inventory_action", decision: "applied", reason: "inside the policy", decided_at: "2026-11-30T10:00:01+00:00" },
    { decision_id: 1, change_id: "chg_1", kind: "price_update", decision: "held", reason: "price move of 15.0% on TENT is over the policy's 10% limit", decided_at: "2026-11-30T10:00:00+00:00" },
  ],
};
const paused = { ...running, paused: true, paused_reason: "paused by operator", paused_by: "user:acme-operator" };

beforeEach(() => {
  for (const fn of Object.values(api)) fn.mockReset();
  api.fetchAutopilot.mockResolvedValue(running);
});
afterEach(cleanup);

describe("Autopilot", () => {
  it("shows nothing when the deployment has no autopilot", async () => {
    api.fetchAutopilot.mockResolvedValue(null);
    const { container } = render(<Autopilot sessionId="s" />);
    await waitFor(() => expect(api.fetchAutopilot).toHaveBeenCalled());
    expect(container.innerHTML).toBe("");
  });

  it("does not ask the host before there is a session", () => {
    render(<Autopilot sessionId={null} />);
    expect(api.fetchAutopilot).not.toHaveBeenCalled();
  });

  it("shows that it is running, and each decision with its reason", async () => {
    render(<Autopilot sessionId="s" />);
    expect(await screen.findByText("Running")).toBeTruthy();
    expect(screen.getByText("chg_2")).toBeTruthy();
    expect(screen.getByText(/Applied without a person/)).toBeTruthy();
    expect(screen.getByText(/over the policy's 10% limit/)).toBeTruthy();
    expect(screen.getByText(/Held for a person/)).toBeTruthy();
    expect(screen.getByText(/agent turn completed/)).toBeTruthy();
  });

  it("shows why it is paused and offers to resume", async () => {
    api.fetchAutopilot.mockResolvedValue(paused);
    api.resumeAutopilot.mockResolvedValue({ ok: true, data: running });
    render(<Autopilot sessionId="s" />);
    expect(await screen.findByText(/Paused: paused by operator/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Resume" }));

    await waitFor(() => expect(api.resumeAutopilot).toHaveBeenCalled());
    await waitFor(() => expect(api.fetchAutopilot).toHaveBeenCalledTimes(2));
  });

  it("pauses and reloads", async () => {
    api.pauseAutopilot.mockResolvedValue({ ok: true, data: paused });
    render(<Autopilot sessionId="s" />);
    fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
    await waitFor(() => expect(api.pauseAutopilot).toHaveBeenCalled());
    await waitFor(() => expect(api.fetchAutopilot).toHaveBeenCalledTimes(2));
  });

  it("runs now, waits for it, and says what the run did", async () => {
    let finish: (value: unknown) => void = () => {};
    api.runAutopilot.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<Autopilot sessionId="s" />);
    const button = await screen.findByRole("button", { name: "Run now" });

    fireEvent.click(button);
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(true));
    finish({ ok: true, data: { run_id: "r2", status: "ran", agent: "skipped", note: "agent skipped: no model is configured", decisions: [] } });

    expect(await screen.findByText(/agent skipped: no model is configured/)).toBeTruthy();
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  });

  it("shows the host's message when an action is refused", async () => {
    api.pauseAutopilot.mockResolvedValue({ ok: false, error: "autopilot management access required" });
    render(<Autopilot sessionId="s" />);
    fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
    expect(await screen.findByText("autopilot management access required")).toBeTruthy();
  });
});
