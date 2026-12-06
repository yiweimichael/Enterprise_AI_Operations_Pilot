// The rows an analytics answer was written from, with the SQL that returned them in
// a block the reader can open. Values come from the database and the SQL from the
// model, so both are only ever rendered as text.

import type { ResultTable as ResultTableData } from "@/lib/api";

export default function ResultTable({ table }: { table: ResultTableData }) {
  const count = table.rows.length;
  return (
    <div className="result">
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              {table.columns.map((column, i) => (
                <th key={i} scope="col" title={column.type}>
                  {column.name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {table.rows.map((row, r) => (
              <tr key={r}>
                {row.map((value, c) => (
                  <td key={c} className={typeof value === "number" ? "number" : undefined}>
                    {value === null ? <span className="muted">null</span> : cellText(value)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">
        {count === 0 ? "No rows" : count === 1 ? "1 row" : `${count} rows`}
        {table.truncated && ". The query matched more rows than are shown."}
      </p>
      <details className="sql">
        <summary>SQL</summary>
        <pre>
          <code>{table.sql}</code>
        </pre>
      </details>
    </div>
  );
}

function cellText(value: unknown): string {
  if (Array.isArray(value)) return value.map(cellText).join(", ");
  if (value === null) return "null";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
