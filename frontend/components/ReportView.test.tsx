// The report shows model-written text, so these check the layout, what backs each
// statement, and that no part of it can add markup to the page.

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Report } from "@/lib/api";

import ReportView from "./ReportView";

const SLA = "11111111-1111-4111-8111-111111111111";
const ESCALATION = "22222222-2222-4222-8222-222222222222";
const NUMBERS: Record<string, number> = { [SLA]: 1, [ESCALATION]: 2 };

const report = (overrides: Partial<Report> = {}): Report => ({
  title: "P1 First Response",
  sections: [
    {
      heading: "Policy",
      statements: [
        {
          text: "P1 tickets need a first response within 1 hour.",
          chunk_ids: [SLA],
          from_table: false,
        },
      ],
    },
    {
      heading: "Performance",
      statements: [
        {
          text: "13 of 14 P1 tickets met the target.",
          chunk_ids: [],
          from_table: true,
        },
        {
          text: "Late P1 tickets are **escalated**.",
          chunk_ids: [SLA, ESCALATION],
          from_table: true,
        },
      ],
    },
  ],
  statements_removed: 0,
  notes: [],
  ...overrides,
});

const render = (data: Report) =>
  renderToStaticMarkup(
    <ReportView
      report={data}
      marker={(chunkId) => (
        <button key={chunkId} className="marker">
          {NUMBERS[chunkId]}
        </button>
      )}
    />,
  );

describe("ReportView", () => {
  it("shows the title and each section's heading and statements", () => {
    const output = render(report());
    expect(output).toContain('<h2 class="report-title">P1 First Response</h2>');
    expect(output.match(/<h4 class="report-heading">/g)).toHaveLength(2);
    expect(output).toContain("Performance</h4>");
    expect(output).toContain("13 of 14 P1 tickets met the target.");
    expect(output).toContain("<strong>escalated</strong>");
  });

  it("follows each statement with its citations and a tag when it uses the figures", () => {
    const output = render(report());
    expect(output).toContain(
      'within 1 hour.</span><span class="markers"> <button class="marker">1</button></span>',
    );
    expect(output).toContain(
      '<button class="marker">1</button><button class="marker">2</button><span class="data-tag"',
    );
    expect(output.match(/class="data-tag"/g)).toHaveLength(2);
  });

  it("lists the notes only when there are some", () => {
    expect(render(report())).not.toContain("report-notes");
    const note = "Left out because their sources did not support them: 1 of 4 statements.";
    expect(render(report({ notes: [note] }))).toContain(`<li>${note}</li>`);
  });

  it("renders markup in the title, a heading or a statement as text", () => {
    const attack = "<img src=x onerror=alert(1)>";
    const output = render(
      report({
        title: attack,
        sections: [
          {
            heading: attack,
            statements: [
              {
                text: `${attack} ![x](https://attacker.example/?q=1)`,
                chunk_ids: [],
                from_table: true,
              },
            ],
          },
        ],
      }),
    );
    // Neither the raw HTML nor the Markdown image becomes an element. The title and
    // heading show the HTML as text; the Markdown renderer drops it from the statement.
    expect(output).not.toContain("<img");
    expect(output.match(/&lt;img src=x onerror=alert\(1\)&gt;/g)).toHaveLength(2);
  });
});
