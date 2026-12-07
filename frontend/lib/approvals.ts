// How an approval request is shown: the rows of its frozen payload, the
// before→after rows of an update, and the guard against deciding twice.

import type { Approval, CurrentUser } from "./api";

const FIELD_LABELS: Record<string, string> = {
  account_id: "Account",
  subject: "Subject",
  description: "Description",
  priority: "Priority",
  status: "Status",
  assigned_team: "Assigned team",
};

// The order fields are listed in, whatever order the payload has them in.
const FIELD_ORDER = Object.keys(FIELD_LABELS);

export type PayloadRow = { field: string; label: string; value: string };
export type ChangeRow = { field: string; label: string; before: string | null; after: string };

export function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "none";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

const byFieldOrder = (a: string, b: string) => FIELD_ORDER.indexOf(a) - FIELD_ORDER.indexOf(b);

// A create request: every field of the ticket that would be made.
export function payloadRows(approval: Approval): PayloadRow[] {
  return Object.keys(approval.payload)
    .filter((field) => field !== "action")
    .sort(byFieldOrder)
    .map((field) => ({
      field,
      label: FIELD_LABELS[field] ?? field,
      value: displayValue(approval.payload[field]),
    }));
}

// An update request: each changed field, as it is now and as it would become.
// Once the update has run, the ticket already holds the new values, so there is
// no "before" left to show and it is null.
export function changeRows(approval: Approval): ChangeRow[] {
  const changes = (approval.payload.changes ?? {}) as Record<string, unknown>;
  const ticket = approval.ticket as Record<string, unknown> | null;
  const hasBefore = ticket !== null && approval.status !== "executed";
  return Object.keys(changes)
    .sort(byFieldOrder)
    .map((field) => ({
      field,
      label: FIELD_LABELS[field] ?? field,
      before: hasBefore ? displayValue(ticket[field]) : null,
      after: displayValue(changes[field]),
    }));
}

export function approvalTitle(approval: Approval): string {
  if (approval.action === "update_ticket") {
    return `Update CRM-${String(approval.payload.ticket_id)}`;
  }
  return approval.ticket
    ? `Create ticket CRM-${approval.ticket.id}`
    : `Create ticket for ${displayValue(approval.payload.account_id)}`;
}

// An approved request whose change has not been carried out, for example because
// the CRM was unavailable. Anyone who could have approved it may try again.
export function canRetry(approval: Approval, viewer: CurrentUser | null): boolean {
  return (
    approval.status === "approved" &&
    viewer !== null &&
    viewer.role !== "analyst" &&
    viewer.id !== approval.requester.id
  );
}

// Still waiting on a decision or on being carried out, so its status can change.
export const isOpen = (approval: Approval) =>
  approval.status === "pending" || approval.status === "approved";

// Wraps an async action so that a call made while an earlier one is still running
// is ignored. A second click on Approve must not send a second request, and React
// state alone is too late: two clicks can arrive before the button re-renders as
// disabled.
export function singleFlight<A extends unknown[]>(
  action: (...args: A) => Promise<void>,
): (...args: A) => Promise<boolean> {
  let running = false;
  return async (...args: A) => {
    if (running) return false;
    running = true;
    try {
      await action(...args);
    } finally {
      running = false;
    }
    return true;
  };
}
