import type { ChangeEvidence } from "../../lib/types";

/** The host attaches this structured field to every `change_update` event
 * (`host/merchant_routes.py::_with_change_evidence`), read from the persisted staged-change record
 * (`engine_backend.staging.load_evidence`) rather than parsed from prose. The UI
 * switches on `entry.kind`, never on the note text -- a wording change to the note
 * cannot silently break this distinction the way a regex would. */
export function Evidence({ entries }: { entries: ChangeEvidence[] | undefined }) {
  if (!entries || !entries.length) return null;
  return (
    <div>
      {entries.map((entry, index) => (
        <div className={`evidence ${entry.kind === "kernel_receipt" ? "kernel" : "log"}`} key={index}>
          <span className="evidence-label">
            {entry.kind === "kernel_receipt"
              ? "Sealed kernel receipt -- engine governed"
              : "Activity log -- engine did not govern this"}
          </span>
          {entry.note}
        </div>
      ))}
    </div>
  );
}
