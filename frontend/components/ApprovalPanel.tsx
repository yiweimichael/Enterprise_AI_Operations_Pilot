"use client";

// The approvals panel: every request the signed-in user may see, loaded from the
// server. A manager or admin sees all of them and decides the ones that are not
// their own; anyone else sees their own requests and how they stand.

import { useCallback, useEffect, useState } from "react";

import ApprovalCard from "@/components/ApprovalCard";
import { ApiError, listApprovals, type Approval, type CurrentUser } from "@/lib/api";
import { isOpen } from "@/lib/approvals";

// How many decided requests to show under the open ones.
const HISTORY_LENGTH = 10;

export default function ApprovalPanel({
  viewer,
  onClose,
  onLoaded,
}: {
  viewer: CurrentUser | null;
  onClose: () => void;
  // Called with the list each time it is loaded or a request in it changes.
  onLoaded: (approvals: Approval[]) => void;
}) {
  const [approvals, setApprovals] = useState<Approval[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const loaded = await listApprovals();
      setApprovals(loaded);
      setError(null);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : "Could not load the approvals.");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (approvals !== null) onLoaded(approvals);
  }, [approvals, onLoaded]);

  function replace(updated: Approval) {
    setApprovals((previous) =>
      (previous ?? []).map((item) => (item.id === updated.id ? updated : item)),
    );
  }

  const toDecide = (approvals ?? []).filter((approval) => approval.can_decide);
  const waiting = (approvals ?? []).filter((approval) => isOpen(approval) && !approval.can_decide);
  const decided = (approvals ?? []).filter((approval) => !isOpen(approval)).slice(0, HISTORY_LENGTH);

  const section = (title: string, items: Approval[]) =>
    items.length > 0 && (
      <section aria-label={title}>
        <h3>{title}</h3>
        {items.map((approval) => (
          <ApprovalCard key={approval.id} approval={approval} viewer={viewer} onChange={replace} />
        ))}
      </section>
    );

  return (
    <aside className="source-panel approvals-panel" aria-label="Approvals">
      <div className="source-panel-header">
        <h2>Approvals</h2>
        <div>
          <button type="button" className="link-button" onClick={() => void load()}>
            Refresh
          </button>{" "}
          <button type="button" className="link-button" onClick={onClose} aria-label="Close approvals">
            ✕
          </button>
        </div>
      </div>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
      {approvals === null && !error && <p className="muted">Loading…</p>}
      {approvals !== null && approvals.length === 0 && (
        <p className="muted">No approval requests yet.</p>
      )}
      {section("Waiting for your decision", toDecide)}
      {section("Waiting", waiting)}
      {section("Decided", decided)}
    </aside>
  );
}
