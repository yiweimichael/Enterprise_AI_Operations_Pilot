// The rows an approval request is shown as, and the guard against deciding twice.

import { describe, expect, it } from "vitest";

import type { CurrentUser } from "./api";
import { approval, person, ticket, update } from "./approval-fixtures";
import { approvalTitle, canRetry, changeRows, payloadRows, singleFlight } from "./approvals";

describe("payloadRows", () => {
  it("lists every field of a new ticket in a fixed order, without the action", () => {
    expect(payloadRows(approval()).map((row) => [row.label, row.value])).toEqual([
      ["Account", "ACC-1027"],
      ["Subject", "Schedule a renewal call"],
      ["Description", "none"],
      ["Priority", "P2"],
      ["Assigned team", "none"],
    ]);
  });
});

describe("changeRows", () => {
  it("pairs each changed field with the ticket's current value", () => {
    expect(changeRows(update())).toEqual([
      { field: "priority", label: "Priority", before: "P2", after: "P1" },
      { field: "assigned_team", label: "Assigned team", before: "none", after: "Customer Success" },
    ]);
  });

  it("has no before once the update has run, because the ticket now holds the new values", () => {
    const executed = update({ status: "executed", ticket: ticket({ priority: "P1", version: 2 }) });
    expect(changeRows(executed).map((row) => [row.before, row.after])).toEqual([
      [null, "P1"],
      [null, "Customer Success"],
    ]);
  });
});

describe("approvalTitle", () => {
  it("names the account, the ticket to update, or the ticket that was created", () => {
    expect(approvalTitle(approval())).toBe("Create ticket for ACC-1027");
    expect(approvalTitle(update())).toBe("Update CRM-1151");
    expect(approvalTitle(approval({ status: "executed", ticket: ticket() }))).toBe(
      "Create ticket CRM-1151",
    );
  });
});

describe("canRetry", () => {
  const viewer = (name: string, role: CurrentUser["role"]): CurrentUser => ({
    ...person(name, role),
    email: `${name}@example.com`,
  });

  it("is only for an approved request, a manager or admin, and not the requester", () => {
    const stuck = approval({ status: "approved", requester: person("Mia", "manager") });
    expect(canRetry(stuck, viewer("Adam", "admin"))).toBe(true);
    expect(canRetry(stuck, viewer("Mia", "manager"))).toBe(false);
    expect(canRetry(stuck, viewer("Ana", "analyst"))).toBe(false);
    expect(canRetry(approval(), viewer("Adam", "admin"))).toBe(false);
  });
});

describe("singleFlight", () => {
  it("ignores a second call while the first is still running", async () => {
    let finish = () => {};
    const calls: string[] = [];
    const decide = singleFlight(async (decision: string) => {
      calls.push(decision);
      await new Promise<void>((resolve) => (finish = resolve));
    });

    const first = decide("approve");
    const second = decide("approve");
    const third = decide("reject");
    finish();

    expect(await Promise.all([first, second, third])).toEqual([true, false, false]);
    expect(calls).toEqual(["approve"]);
  });

  it("accepts a new call once the first has finished, even if it failed", async () => {
    let calls = 0;
    const decide = singleFlight(async () => {
      calls += 1;
      if (calls === 1) throw new Error("offline");
    });

    await expect(decide()).rejects.toThrow("offline");
    expect(await decide()).toBe(true);
    expect(calls).toBe(2);
  });
});
