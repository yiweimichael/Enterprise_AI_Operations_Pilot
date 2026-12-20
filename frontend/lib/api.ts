// Typed client for the FastAPI backend. Requests go to same-origin /api/*,
// which next.config.ts proxies to the backend. The session lives in an httpOnly
// cookie, so this code never sees the token; the browser sends it automatically.

import type { components } from "./api-types";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, {
    ...init,
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (!response.ok) {
    throw new ApiError(response.status, await errorMessage(response));
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

// FastAPI errors look like {"detail": "..."} for HTTPException, or
// {"detail": [{"msg": "..."}]} for validation errors.
async function errorMessage(response: Response): Promise<string> {
  const fallback = `Request failed (${response.status})`;
  try {
    const body: unknown = await response.json();
    const detail = (body as { detail?: unknown })?.detail;
    if (typeof detail === "string") {
      return detail;
    }
    if (Array.isArray(detail) && typeof detail[0]?.msg === "string") {
      return detail[0].msg;
    }
  } catch {
    // Not JSON, e.g. the proxy could not reach the backend.
  }
  return fallback;
}

// Types come from the backend's OpenAPI schema (backend/app/schemas.py), generated
// into api-types.ts by `npm run gen:api`. Do not write them by hand here.
type Schemas = components["schemas"];

export type CurrentUser = Schemas["CurrentUser"];
export type Role = CurrentUser["role"];
export type Citation = Schemas["Citation"];
export type Claim = Schemas["Claim"];
export type ChatResponse = Schemas["ChatResponse"];
export type ResultTable = Schemas["ResultTable"];
export type Report = Schemas["Report"];
export type Approval = Schemas["Approval"];
export type Ticket = Schemas["Ticket"];
type LoginRequest = Schemas["LoginRequest"];
type ChatRequest = Schemas["ChatRequest"];
export type ModelChoice = NonNullable<ChatRequest["model"]>;

// ChatRequest.message's max_length. OpenAPI types carry no length limits, so this is
// kept in step by hand; the backend still enforces it (422).
export const MAX_MESSAGE_LENGTH = 4000;

export const login = (email: string, password: string) =>
  apiFetch<CurrentUser>("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password } satisfies LoginRequest),
  });

export const logout = () => apiFetch<void>("/auth/logout", { method: "POST" });

export const getMe = () => apiFetch<CurrentUser>("/auth/me");

// threadId continues a conversation (from an earlier response); null starts a new one.
// model picks the model that answers this message (see lib/models.ts).
export const sendChat = (message: string, threadId: string | null, model: ModelChoice) =>
  apiFetch<ChatResponse>("/chat", {
    method: "POST",
    body: JSON.stringify({ message, thread_id: threadId, model } satisfies ChatRequest),
  });

// Approval requests the signed-in user may see, newest first.
export const listApprovals = () => apiFetch<Approval[]>("/approvals");

export const getApproval = (id: string) => apiFetch<Approval>(`/approvals/${id}`);

// Returns the request as the server has it after the decision: for an approval,
// already executed or failed.
export const decideApproval = (id: string, decision: "approve" | "reject") =>
  apiFetch<Approval>(`/approvals/${id}/${decision}`, { method: "POST" });
