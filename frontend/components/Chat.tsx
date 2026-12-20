"use client";

// Chat with cited answers. Each answer lists its claims with numbered citations;
// clicking one opens the exact source passage the backend checked it against. An
// answer from analytics data shows the query's rows as a table instead, a report
// shows its sections with citations and the rows its figures came from, and a
// request to change a ticket shows the approval request it is waiting on. The model
// switch above the message box picks the model for each message, and every answer
// says which model wrote it.

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type FormEvent,
  type KeyboardEvent,
} from "react";

import ApprovalPanel from "@/components/ApprovalPanel";
import Markdown from "@/components/Markdown";
import ReportView from "@/components/ReportView";
import ResultTable from "@/components/ResultTable";
import TrackedApproval from "@/components/TrackedApproval";
import {
  ApiError,
  getMe,
  listApprovals,
  logout,
  MAX_MESSAGE_LENGTH,
  sendChat,
  type Approval,
  type ChatResponse,
  type Citation,
  type CurrentUser,
  type ModelChoice,
} from "@/lib/api";
import {
  DEFAULT_MODEL,
  MODEL_CHOICES,
  choiceLabel,
  modelLabel,
  readModelChoice,
  saveModelChoice,
  subscribeModelChoice,
} from "@/lib/models";

type Turn =
  | { id: number; question: string; status: "pending"; model: ModelChoice }
  | { id: number; question: string; status: "answered"; response: ChatResponse }
  | { id: number; question: string; status: "failed"; error: string };

const EXAMPLE_QUESTIONS = [
  "What is the hotel limit per night in major cities?",
  "What equipment does the company provide for remote work?",
  "What is the maximum renewal discount for an at-risk customer?",
  "How many tickets were opened last month, by priority?",
  "Create a P2 ticket for ACC-1027: schedule a renewal call",
  "Write a report on P1 first-response performance against the support policy",
];

// A full page load, not a client navigation: with Cache Components, Next.js keeps a
// page's React state when you navigate away, so this conversation would otherwise
// still be on screen for the next person who signs in on this browser.
function leaveToLogin() {
  window.location.replace("/login");
}

export default function Chat() {
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState("");
  const [openCitation, setOpenCitation] = useState<Citation | null>(null);
  const [approvalsOpen, setApprovalsOpen] = useState(false);
  // Remembered in this browser; the server renders the default.
  const model = useSyncExternalStore(subscribeModelChoice, readModelChoice, () => DEFAULT_MODEL);
  // Requests waiting for this user's decision, shown on the Approvals button.
  const [toDecide, setToDecide] = useState(0);
  const nextId = useRef(0);
  // The user this conversation belongs to.
  const ownerId = useRef<string | null>(null);
  // The backend thread for this conversation, set by the first answer.
  const threadId = useRef<string | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  const pending = turns.some((turn) => turn.status === "pending");

  const countToDecide = useCallback((approvals: Approval[]) => {
    setToDecide(approvals.filter((approval) => approval.can_decide).length);
  }, []);

  const refreshToDecide = useCallback(() => {
    // The count is a hint; the panel shows the error if the list cannot be loaded.
    listApprovals().then(countToDecide, () => undefined);
  }, [countToDecide]);

  function showCitation(citation: Citation) {
    setApprovalsOpen(false);
    setOpenCitation(citation);
  }

  function toggleApprovals() {
    setOpenCitation(null);
    setApprovalsOpen((open) => !open);
  }

  useEffect(() => {
    getMe().then(
      (me) => {
        // Second guard against showing one user's conversation to another.
        if (ownerId.current !== null && ownerId.current !== me.id) {
          setTurns([]);
          setDraft("");
          setOpenCitation(null);
          setApprovalsOpen(false);
          threadId.current = null;
        }
        ownerId.current = me.id;
        setUser(me);
        refreshToDecide();
      },
      (error) => {
        if (error instanceof ApiError && error.status === 401) {
          leaveToLogin();
        }
      },
    );
  }, [refreshToDecide]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns]);

  useEffect(() => {
    if (!openCitation) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") setOpenCitation(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openCitation]);

  async function ask(question: string) {
    question = question.trim();
    if (!question || pending) return;
    const id = nextId.current++;
    setTurns((previous) => [...previous, { id, question, status: "pending", model }]);
    setDraft("");

    let settled: Turn;
    try {
      const response = await sendChat(question, threadId.current, model);
      threadId.current = response.thread_id;
      settled = { id, question, status: "answered", response };
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        leaveToLogin();
        return;
      }
      settled = {
        id,
        question,
        status: "failed",
        error:
          error instanceof ApiError ? error.message : "Could not reach the server. Please try again.",
      };
    }
    setTurns((previous) => previous.map((turn) => (turn.id === id ? settled : turn)));
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    void ask(draft);
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    // Enter sends; Shift+Enter adds a line. Ignore Enter while an IME is composing.
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void ask(draft);
    }
  }

  async function signOut() {
    try {
      await logout();
    } finally {
      leaveToLogin();
    }
  }

  return (
    <div className="app">
      <header className="topbar">
        <span className="brand">Enterprise AI Operations Pilot</span>
        {user && (
          <div className="user">
            <span>{user.display_name}</span>
            <span className={`role role-${user.role}`}>{user.role}</span>
            <button
              type="button"
              className="link-button"
              onClick={toggleApprovals}
              aria-expanded={approvalsOpen}
            >
              Approvals
              {toDecide > 0 && (
                <span className="badge" aria-label={`${toDecide} waiting for your decision`}>
                  {toDecide}
                </span>
              )}
            </button>
            <button type="button" className="link-button" onClick={signOut}>
              Sign out
            </button>
          </div>
        )}
      </header>

      <div className={openCitation || approvalsOpen ? "workspace with-panel" : "workspace"}>
        <section className="chat" aria-label="Chat">
          <div className="transcript" aria-live="polite">
            {turns.length === 0 && (
              <div className="empty">
                <h2>
                  Ask about company documents or support metrics, request a ticket, or ask for a
                  report
                </h2>
                <p className="muted">
                  Answers and reports use only the documents and data your role can read. A
                  statement from a document links to its source, and figures come with the query
                  behind them. A ticket change is only made after a manager or admin other than you
                  approves it.
                </p>
                <div className="examples">
                  {EXAMPLE_QUESTIONS.map((question) => (
                    <button
                      key={question}
                      type="button"
                      onClick={() => void ask(question)}
                      disabled={!user}
                    >
                      {question}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {turns.map((turn) => (
              <div key={turn.id} className="turn">
                <div className="bubble question">{turn.question}</div>
                {turn.status === "pending" && (
                  <div className="bubble answer muted">
                    Working on your question with {choiceLabel(turn.model)}…
                  </div>
                )}
                {turn.status === "failed" && (
                  <div className="bubble answer error" role="alert">
                    {turn.error}
                  </div>
                )}
                {turn.status === "answered" && (
                  <Answer
                    response={turn.response}
                    viewer={user}
                    openChunkId={openCitation?.chunk_id}
                    onOpen={showCitation}
                  />
                )}
              </div>
            ))}
            <div ref={bottom} />
          </div>

          <div className="model-switch" role="group" aria-label="Model">
            <span className="muted small">Model</span>
            {MODEL_CHOICES.map((choice) => (
              <button
                key={choice.value}
                type="button"
                className={choice.value === model ? "active" : undefined}
                aria-pressed={choice.value === model}
                title={choice.hint}
                onClick={() => saveModelChoice(choice.value)}
              >
                {choice.label}
              </button>
            ))}
          </div>

          <form className="composer" onSubmit={onSubmit}>
            <textarea
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={onKeyDown}
              placeholder="Ask a question…"
              aria-label="Message"
              rows={2}
              maxLength={MAX_MESSAGE_LENGTH}
            />
            <button type="submit" disabled={pending || !draft.trim() || !user}>
              {pending ? "Answering…" : "Send"}
            </button>
          </form>
        </section>

        {openCitation && (
          <SourcePanel citation={openCitation} onClose={() => setOpenCitation(null)} />
        )}
        {approvalsOpen && (
          <ApprovalPanel
            viewer={user}
            onClose={() => setApprovalsOpen(false)}
            onLoaded={countToDecide}
          />
        )}
      </div>
    </div>
  );
}

function Answer({
  response,
  viewer,
  openChunkId,
  onOpen,
}: {
  response: ChatResponse;
  viewer: CurrentUser | null;
  openChunkId: string | undefined;
  onOpen: (citation: Citation) => void;
}) {
  // Citations are numbered in the order the backend lists them (first cited first).
  const byId = new Map(response.citations.map((citation) => [citation.chunk_id, citation]));
  const numberOf = new Map(response.citations.map((citation, i) => [citation.chunk_id, i + 1]));

  const marker = (chunkId: string) => {
    const citation = byId.get(chunkId);
    if (!citation) return null;
    return (
      <button
        key={chunkId}
        type="button"
        className={chunkId === openChunkId ? "marker active" : "marker"}
        onClick={() => onOpen(citation)}
        title={`${citation.document_title}${citation.section ? ` › ${citation.section}` : ""}`}
        aria-label={`Open source ${numberOf.get(chunkId)}: ${citation.document_title}`}
      >
        {numberOf.get(chunkId)}
      </button>
    );
  };

  if (response.insufficient_evidence) {
    return (
      <div className="bubble answer insufficient">
        {response.answer}
        <ModelTag modelId={response.model} />
      </div>
    );
  }

  const segments = inlineClaims(response);

  return (
    <div className="bubble answer">
      {response.report ? (
        <ReportView report={response.report} marker={marker} />
      ) : segments ? (
        <p className="answer-text inline-claims">
          {segments.map((segment, i) => (
            <span key={i}>
              <Markdown text={segment.text} inline />
              {segment.chunkIds.length > 0 && (
                <span className="markers"> {segment.chunkIds.map(marker)}</span>
              )}
            </span>
          ))}
        </p>
      ) : (
        <Markdown text={response.answer} />
      )}

      {response.table && (
        <>
          {response.report && <h3>Figures</h3>}
          <ResultTable table={response.table} />
        </>
      )}

      {response.approval && <TrackedApproval initial={response.approval} viewer={viewer} />}

      {!segments && response.claims.length > 0 && (
        <>
          <h3>Supported statements</h3>
          <ul className="claims">
            {response.claims.map((claim, i) => (
              <li key={i}>
                <Markdown text={claim.text} inline />{" "}
                <span className="markers">{claim.chunk_ids.map(marker)}</span>
              </li>
            ))}
          </ul>
        </>
      )}

      {response.citations.length > 0 && (
        <>
          <h3>Sources</h3>
          <ol className="sources">
            {response.citations.map((citation) => (
              <li key={citation.chunk_id}>
                <button
                  type="button"
                  className={
                    citation.chunk_id === openChunkId ? "source-link active" : "source-link"
                  }
                  onClick={() => onOpen(citation)}
                >
                  <span className="source-number">{numberOf.get(citation.chunk_id)}</span>
                  <span>
                    {citation.document_title}
                    {citation.section && <span className="muted"> › {citation.section}</span>}
                  </span>
                </button>
              </li>
            ))}
          </ol>
        </>
      )}

      <ModelTag modelId={response.model} />
    </div>
  );
}

function ModelTag({ modelId }: { modelId: string }) {
  return <p className="model-tag small muted">Answered by {modelLabel(modelId)}</p>;
}

// Lines that start a Markdown block: a heading, list item, quote, table, or code fence.
const MARKDOWN_BLOCK = /^\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\||```)/m;

// When the answer is plain prose and every claim appears word for word in it, in
// order, the answer is split so each claim's citation markers follow it inline.
// Otherwise null: the answer is rendered as Markdown, with the claims listed under it.
function inlineClaims(response: ChatResponse): { text: string; chunkIds: string[] }[] | null {
  if (response.claims.length === 0 || MARKDOWN_BLOCK.test(response.answer)) return null;
  const segments: { text: string; chunkIds: string[] }[] = [];
  let cursor = 0;
  for (const claim of response.claims) {
    const start = response.answer.indexOf(claim.text, cursor);
    if (start === -1 || !claim.text) return null;
    const end = start + claim.text.length;
    segments.push({ text: response.answer.slice(cursor, end), chunkIds: claim.chunk_ids });
    cursor = end;
  }
  if (cursor < response.answer.length) {
    segments.push({ text: response.answer.slice(cursor), chunkIds: [] });
  }
  return segments;
}

function SourcePanel({ citation, onClose }: { citation: Citation; onClose: () => void }) {
  return (
    <aside className="source-panel" aria-label="Source passage">
      <div className="source-panel-header">
        <div>
          <h2>{citation.document_title}</h2>
          {citation.section && <p className="muted">{citation.section}</p>}
        </div>
        <button type="button" className="link-button" onClick={onClose} aria-label="Close source">
          ✕
        </button>
      </div>
      <p className="source-location muted small">
        <code>{citation.source}</code>
        {citation.page !== null && <> · page {citation.page}</>} · characters{" "}
        {citation.start_char.toLocaleString()}–{citation.end_char.toLocaleString()}
      </p>
      <div className="passage">
        <Markdown text={citation.content} />
      </div>
    </aside>
  );
}
