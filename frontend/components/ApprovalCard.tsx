"use client";

// One approval request: the exact change that was requested, who asked and who
// decided, and, for someone allowed to decide, Approve and Reject.
//
// The payload is frozen on the server when the request is made. Nothing here can
// edit it: a different change needs a new request. Everything shown comes from the
// server's copy of the request, and every value is rendered as text.

import { useRef, useState } from "react";

import { ApiError, decideApproval, getApproval, type Approval, type CurrentUser } from "@/lib/api";
import {
  approvalTitle,
  canRetry,
  changeRows,
  payloadRows,
  singleFlight,
} from "@/lib/approvals";

const STATUS_LABELS: Record<Approval["status"], string> = {
  pending: "Waiting for approval",
  approved: "Approved, not carried out yet",
  rejected: "Rejected",
  cancelled: "Cancelled",
  executed: "Done",
  failed: "Failed",
};

type Decision = "approve" | "reject";

export default function ApprovalCard({
  approval,
  viewer,
  onChange,
}: {
  approval: Approval;
  viewer: CurrentUser | null;
  // Called with the server's copy of the request whenever it is reloaded.
  onChange: (approval: Approval) => void;
}) {
  const [busy, setBusy] = useState<Decision | null>(null);
  const [error, setError] = useState<string | null>(null);

  const decide = useRef(
    singleFlight(async (decision: Decision, id: string, report: (a: Approval) => void) => {
      setBusy(decision);
      setError(null);
      try {
        report(await decideApproval(id, decision));
      } catch (caught) {
        setError(
          caught instanceof ApiError ? caught.message : "Could not reach the server. Try again.",
        );
        // Someone else may have decided it, or it was approved but not carried
        // out: show what the server has now instead of what this page assumed.
        try {
          report(await getApproval(id));
        } catch {
          // Keep the last known copy.
        }
      } finally {
        setBusy(null);
      }
    }),
  ).current;

  const retry = canRetry(approval, viewer);
  const isUpdate = approval.action === "update_ticket";
  const changes = isUpdate ? changeRows(approval) : [];
  const showBefore = changes.some((row) => row.before !== null);

  return (
    <article className="approval" aria-label={approvalTitle(approval)}>
      <header className="approval-header">
        <strong>{approvalTitle(approval)}</strong>
        <span className={`status status-${approval.status}`}>{STATUS_LABELS[approval.status]}</span>
      </header>

      <p className="muted small">
        Requested by {approval.requester.display_name} on {formatTime(approval.created_at)}
        {approval.approver && approval.decided_at && (
          <>
            {" · "}
            {approval.status === "rejected" ? "rejected" : "approved"} by{" "}
            {approval.approver.display_name} on {formatTime(approval.decided_at)}
          </>
        )}
      </p>

      {isUpdate ? (
        <table className="diff">
          <thead>
            <tr>
              <th scope="col">Field</th>
              {showBefore && <th scope="col">Before</th>}
              <th scope="col">{showBefore ? "After" : "Changed to"}</th>
            </tr>
          </thead>
          <tbody>
            {changes.map((row) => (
              <tr key={row.field}>
                <th scope="row">{row.label}</th>
                {showBefore && <td className="before">{row.before}</td>}
                <td className="after">{row.after}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <dl className="fields">
          {payloadRows(approval).map((row) => (
            <div key={row.field}>
              <dt>{row.label}</dt>
              <dd>{row.value}</dd>
            </div>
          ))}
        </dl>
      )}

      <p className="muted small">
        This is the exact change that was requested. It cannot be edited; a different change
        needs a new request. Fingerprint{" "}
        <code title={approval.payload_hash}>{approval.payload_hash.slice(0, 12)}</code>
      </p>

      {approval.stale && (
        <p className="approval-note warning" role="status">
          The ticket has changed since this was requested, so this update will be refused. Ask
          for it again to see the current values.
        </p>
      )}
      {approval.failure_reason && (
        <p className="approval-note failure" role="status">
          It could not be carried out: {approval.failure_reason}
        </p>
      )}

      {(approval.can_decide || retry) && (
        <div className="approval-actions">
          <button
            type="button"
            className="primary"
            disabled={busy !== null}
            onClick={() => void decide("approve", approval.id, onChange)}
          >
            {busy === "approve" ? "Working…" : retry ? "Carry out now" : "Approve"}
          </button>
          {approval.can_decide && (
            <button
              type="button"
              disabled={busy !== null}
              onClick={() => void decide("reject", approval.id, onChange)}
            >
              {busy === "reject" ? "Working…" : "Reject"}
            </button>
          )}
        </div>
      )}
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </article>
  );
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}
