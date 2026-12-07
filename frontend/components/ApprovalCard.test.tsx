// The approval card shows a request written by a model from a user's message. These
// check what it shows for each kind of request and viewer, and that none of the
// request's text can add markup to the page.

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Approval, CurrentUser } from "@/lib/api";
import { approval, ticket, update } from "@/lib/approval-fixtures";

import ApprovalCard from "./ApprovalCard";

const admin: CurrentUser = {
  id: "Adam-id",
  email: "adam@example.com",
  display_name: "Adam",
  role: "admin",
};

const render = (data: Approval, viewer: CurrentUser | null = admin) =>
  renderToStaticMarkup(<ApprovalCard approval={data} viewer={viewer} onChange={() => {}} />);

describe("ApprovalCard", () => {
  it("shows the frozen payload of a new ticket, who asked, and its fingerprint", () => {
    const output = render(approval());
    expect(output).toContain("Create ticket for ACC-1027");
    expect(output).toContain("<dt>Subject</dt><dd>Schedule a renewal call</dd>");
    expect(output).toContain("<dt>Priority</dt><dd>P2</dd>");
    expect(output).toContain("Requested by Ana");
    expect(output).toContain("It cannot be edited");
    expect(output).toContain(">a1b2c3d4e5f6</code>");
    expect(output).toContain("Waiting for approval");
  });

  it("shows an update as before and after, for the changed fields only", () => {
    const output = render(update());
    expect(output).toContain(
      '<th scope="row">Priority</th><td class="before">P2</td><td class="after">P1</td>',
    );
    expect(output).toContain('<td class="before">none</td><td class="after">Customer Success</td>');
    expect(output).not.toContain("Subject");
  });

  it("offers Approve and Reject only to someone who may decide", () => {
    const output = render(approval({ can_decide: true }));
    expect(output).toContain("Approve</button>");
    expect(output).toContain("Reject</button>");
    expect(render(approval({ can_decide: false }))).not.toContain("<button");
  });

  it("offers no decision once the request is decided", () => {
    const done = approval({
      status: "executed",
      ticket: ticket(),
      approver: { id: "Mia-id", display_name: "Mia", role: "manager" },
      decided_at: "2026-12-06T10:05:00Z",
      executed_at: "2026-12-06T10:05:01Z",
    });
    const output = render(done);
    expect(output).not.toContain("<button");
    expect(output).toContain("Create ticket CRM-1151");
    expect(output).toContain("approved by Mia");
    expect(output).toContain("Done");
  });

  it("offers a retry for an approval that was not carried out, but not to the requester", () => {
    const stuck = approval({ status: "approved" });
    expect(render(stuck)).toContain("Carry out now</button>");
    expect(render(stuck)).not.toContain("Reject");
    expect(render(stuck, { ...admin, id: "Ana-id" })).not.toContain("<button");
  });

  it("warns when the ticket has changed, and says why a request failed", () => {
    expect(render(update({ stale: true }))).toContain("this update will be refused");
    const failed = update({ status: "failed", failure_reason: "CRM-1151 has changed." });
    expect(render(failed)).toContain("It could not be carried out: CRM-1151 has changed.");
  });

  it("renders markup in the request as text", () => {
    const attack = "<img src=x onerror=alert(1)>";
    const output = render(
      approval({
        payload: { action: "create_ticket", subject: attack, account_id: attack },
        requester: { id: "x", display_name: attack, role: "analyst" },
        failure_reason: attack,
        status: "failed",
      }),
    );
    expect(output).not.toContain("<img");
    expect(output.match(/&lt;img src=x onerror=alert\(1\)&gt;/g)?.length).toBeGreaterThanOrEqual(4);
  });
});
