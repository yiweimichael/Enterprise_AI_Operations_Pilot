// The table shows database values and model-written SQL. These check the layout and
// that neither can add markup to the page.

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { ResultTable as ResultTableData } from "@/lib/api";

import ResultTable from "./ResultTable";

const table = (overrides: Partial<ResultTableData> = {}): ResultTableData => ({
  sql: "SELECT priority, count(*) AS tickets\nFROM analytics.v_ticket_facts",
  columns: [
    { name: "priority", type: "text" },
    { name: "tickets", type: "bigint" },
  ],
  rows: [
    ["P1", 2],
    ["P2", 23],
  ],
  truncated: false,
  ...overrides,
});

const render = (data: ResultTableData) => renderToStaticMarkup(<ResultTable table={data} />);

describe("ResultTable", () => {
  it("shows a header per column and a row per result row", () => {
    const output = render(table());
    expect(output).toContain('<th scope="col" title="text">priority</th>');
    expect(output).toContain('<td>P1</td><td class="number">2</td>');
    expect(output.match(/<tr>/g)).toHaveLength(3);
    expect(output).toContain("2 rows");
  });

  it("keeps the SQL in a block that starts closed", () => {
    const output = render(table());
    expect(output).toMatch(/<details class="sql"><summary>SQL<\/summary>/);
    expect(output).not.toContain("<details open");
    expect(output).toContain("FROM analytics.v_ticket_facts");
  });

  it("shows nulls, lists and false, and says when rows were cut off", () => {
    const output = render(
      table({
        columns: [
          { name: "account", type: "text" },
          { name: "reasons", type: "text[]" },
          { name: "at_risk", type: "boolean" },
        ],
        rows: [[null, ["usage drop", "sponsor left"], false]],
        truncated: true,
      }),
    );
    expect(output).toContain('<span class="muted">null</span>');
    expect(output).toContain("<td>usage drop, sponsor left</td>");
    expect(output).toContain("<td>false</td>");
    expect(output).toContain("1 row. The query matched more rows than are shown.");
  });

  it("renders markup in a value or in the SQL as text", () => {
    const attack = "<img src=x onerror=alert(1)>";
    const output = render(table({ sql: `SELECT '${attack}'`, rows: [[attack, 1]] }));
    expect(output).not.toContain("<img");
    expect(output.match(/&lt;img src=x onerror=alert\(1\)&gt;/g)).toHaveLength(2);
  });
});
