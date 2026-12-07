// Example approval requests for the tests.

import type { Approval, CurrentUser } from "./api";

export const person = (name: string, role: CurrentUser["role"]) => ({
  id: `${name}-id`,
  display_name: name,
  role,
});

export const approval = (overrides: Partial<Approval> = {}): Approval => ({
  id: "11111111-1111-1111-1111-111111111111",
  action: "create_ticket",
  status: "pending",
  payload: {
    action: "create_ticket",
    subject: "Schedule a renewal call",
    priority: "P2",
    account_id: "ACC-1027",
    description: "",
    assigned_team: null,
  },
  payload_hash: "a1b2c3d4e5f6".padEnd(64, "0"),
  requester: person("Ana", "analyst"),
  approver: null,
  created_at: "2026-12-06T10:00:00Z",
  decided_at: null,
  executed_at: null,
  failure_reason: null,
  ticket: null,
  stale: false,
  can_decide: false,
  ...overrides,
});

export const ticket = (overrides: Partial<NonNullable<Approval["ticket"]>> = {}) => ({
  id: 1151,
  account_id: "ACC-1027",
  subject: "Schedule a renewal call",
  description: "",
  priority: "P2" as const,
  status: "open" as const,
  assigned_team: null,
  version: 1,
  created_at: "2026-12-06T10:05:00Z",
  updated_at: "2026-12-06T10:05:00Z",
  ...overrides,
});

export const update = (overrides: Partial<Approval> = {}): Approval =>
  approval({
    action: "update_ticket",
    payload: {
      action: "update_ticket",
      ticket_id: 1151,
      expected_version: 1,
      changes: { assigned_team: "Customer Success", priority: "P1" },
    },
    ticket: ticket(),
    ...overrides,
  });
