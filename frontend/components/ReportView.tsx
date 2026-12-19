// A stakeholder report: sections of statements the backend checked one by one. Each
// statement is followed by numbered markers for the passages that back it, and a
// "data" tag when its figures come from the query result shown under the report.
// Notes say what evidence the report could not use and how many statements were
// left out.
//
// The title and headings are written by the model, so they are rendered as text.
// Statements may carry inline Markdown and go through the sanitizing renderer.

import type { ReactNode } from "react";

import Markdown from "@/components/Markdown";
import type { Report } from "@/lib/api";

export default function ReportView({
  report,
  marker,
}: {
  report: Report;
  // The citation marker for a chunk the report cites, numbered like the sources list.
  marker: (chunkId: string) => ReactNode;
}) {
  return (
    <article className="report">
      <h2 className="report-title">{report.title}</h2>
      {report.notes.length > 0 && (
        <ul className="report-notes">
          {report.notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      {report.sections.map((section, i) => (
        <section key={i} className="report-section">
          <h4 className="report-heading">{section.heading}</h4>
          <p className="report-paragraph">
            {section.statements.map((statement, j) => (
              <span key={j}>
                {j > 0 && " "}
                <Markdown text={statement.text} inline />
                {(statement.chunk_ids.length > 0 || statement.from_table) && (
                  <span className="markers">
                    {" "}
                    {statement.chunk_ids.map(marker)}
                    {statement.from_table && (
                      <span
                        className="data-tag"
                        title="Figures from the query result below"
                        aria-label="Figures from the query result below"
                      >
                        data
                      </span>
                    )}
                  </span>
                )}
              </span>
            ))}
          </p>
        </section>
      ))}
    </article>
  );
}
