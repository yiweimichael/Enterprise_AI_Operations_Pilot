"use client";

// The approval request a chat answer refers to, kept in step with the server. The
// answer holds the request as it stood when the answer was written, so this reloads
// it at once and then every few seconds for as long as it can still change.

import { useEffect, useState } from "react";

import ApprovalCard from "@/components/ApprovalCard";
import { getApproval, type Approval, type CurrentUser } from "@/lib/api";
import { isOpen } from "@/lib/approvals";

const POLL_MS = 5000;

export default function TrackedApproval({
  initial,
  viewer,
}: {
  initial: Approval;
  viewer: CurrentUser | null;
}) {
  const [approval, setApproval] = useState(initial);
  const open = isOpen(approval);

  useEffect(() => {
    let stopped = false;
    const refresh = () =>
      getApproval(initial.id).then(
        (loaded) => {
          if (!stopped) setApproval(loaded);
        },
        () => {
          // Keep the last known copy; the next poll tries again.
        },
      );
    void refresh();
    const timer = open ? window.setInterval(() => void refresh(), POLL_MS) : undefined;
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [initial.id, open]);

  return <ApprovalCard approval={approval} viewer={viewer} onChange={setApproval} />;
}
