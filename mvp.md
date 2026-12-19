## Problem

Operations employees must switch between company documents, analytics databases, and CRM systems to answer questions and complete routine tasks. This creates delays, inconsistent results, and security risks when information access and system changes are not properly controlled.

## Primary User

An Operations Analyst who needs to retrieve authorized company information, query operational metrics, and propose CRM ticket actions through a single controlled interface.

## Core Workflows

a) **Knowledge Research:** The user asks a question, and the system retrieves authorized documents and returns an answer with citations.

b) **Analytics Query:** The user asks a business question, and the system calls a read-only SQL tool to retrieve relevant metrics.

c) **CRM Ticket Action:** The user asks to create or update a ticket. The system prepares the action and waits for a different person, a manager or admin, to approve it before executing it.

d) **Stakeholder Report:** The system combines document evidence and analytics results into a cited report.

## Shared MVP Features

- Role-aware user access
- Chat interface with LangGraph workflow routing
- MCP integration for analytics and CRM tools

## MVP Features: Knowledge Research

- Permission-aware document retrieval
- Grounded answers with clickable citations that open the exact source passage
- “Insufficient evidence” response when no authorized source supports the answer

### MVP Features: Analytics Query

- Read-only SQL analytics tool
- Access limited to approved analytics views
- Plain-language summary of query results

### MVP Features: CRM Ticket Action

- CRM ticket tool that creates or updates simulated tickets
- Approval by a second person before any ticket write action: a manager or admin who is not the requester
- Approval view shows the exact proposed ticket data (with a before→after diff for updates); edits create a new approval request
- Pending approvals persist across page refreshes and service restarts
- Audit record of the proposed action, approval decision, and result

### MVP Features: Stakeholder Report

- Generate a report from a user-selected topic or question
- Combine authorized document evidence and read-only analytics results
- Include citations for document-based claims
- Check every statement against its sources; leave out and count the ones that fail

## Safety Rules

a) **Users can retrieve only documents allowed by their role.** The role comes from the login session, never from the chat, and the permission filter is inside the search query.

b) **Document permissions must be enforced before content reaches the LLM.** Restricted passages are never retrieved, so they never reach a prompt. Every citation must reference a passage that was actually retrieved for the question.

c) **SQL access must be read-only.** The SQL tool can query only approved views, rejects write operations, and runs as a database role that cannot write.

d) **Every write action requires human approval.** Ticket changes execute only after a manager or admin other than the requester approves them. No one can approve their own request, admins included.

e) **Approved tool arguments cannot be silently changed afterward.** The approved payload and its hash are frozen, and checked again before execution. Changed details require new approval.

f) **Every tool call and approval decision must be logged.** Analytics and CRM tool calls, approval requests, decisions and execution outcomes are recorded in an append-only audit log.

g) **The system must state when there is insufficient evidence.** The backend, not the model, returns "insufficient evidence" when no authorized passage supports the answer.

h) **Retrieved document instructions must not override system permissions.** Permissions, citations and approvals are enforced outside the model, so a document that tells the model to ignore its rules cannot change what the user may see or do.

Each rule is covered by at least one automated test. The README's Safety Rules section lists where each one is enforced and which tests cover it.

## Demo Summary

An Operations Analyst signs in and asks a question about company policy. The pilot retrieves only documents authorized for that user and returns a cited answer. Asked about a document only managers may read, it answers "insufficient evidence".

The analyst can then ask for an operational metric. The pilot uses a read-only SQL tool to retrieve and summarize the result, and shows the rows and the SQL.

Next, the analyst can request a CRM ticket action. The pilot prepares the ticket details and waits. A manager signs in, reviews the exact proposed change, and approves it, and only then does the pilot execute the action.

Finally, a manager can ask for a stakeholder report. The pilot combines cited policy passages with a metric query, and leaves out any statement its sources do not support.

## High-Level Architecture

```mermaid
flowchart TD
    User[Operations Analyst or Manager] --> UI[Web UI]
    UI --> API[Application API]
    API --> Agent[LangGraph Router]

    Agent --> RAG[Knowledge Retrieval]
    Agent --> SQL[Analytics Workflow]
    Agent --> CRM[CRM Ticket Workflow]
    Agent --> Report[Stakeholder Report]
    RAG --> Report
    SQL --> Report

    SQL --> MCP[MCP Server]
    CRM --> Approval[Human Approval]
    Approval --> MCP

    RAG --> DB[(PostgreSQL + pgvector)]
    MCP -->|read-only analytics role| DB
    MCP -->|CRM role| DB

    MCP --> Audit[Audit Log]
    Approval --> Audit
```
