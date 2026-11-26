"""Pydantic request and response models shared with the frontend via OpenAPI."""

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

Role = Literal["analyst", "manager", "admin"]


class LoginRequest(BaseModel):
    email: str
    # Bounded so a huge password cannot make hashing expensive.
    password: str = Field(max_length=256)


class CurrentUser(BaseModel):
    """The signed-in user, as carried in the session token."""

    id: uuid.UUID
    email: str
    display_name: str
    role: Role


class Citation(BaseModel):
    """A cited document chunk and its exact location in the source file."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    source: str
    section: str | None
    page: int | None
    # Character offsets into the source file: file_text[start_char:end_char] == content.
    start_char: int
    end_char: int
    content: str


class Passage(Citation):
    """A retrieved document chunk, with how closely it matched the query."""

    # Cosine similarity to the query, from -1 to 1; higher is closer.
    similarity: float


class Claim(BaseModel):
    """One statement in an answer and the retrieved passages that support it."""

    text: str
    # Every id is a chunk that was retrieved for this question and readable by the user.
    chunk_ids: list[uuid.UUID]


class CitedAnswer(BaseModel):
    answer: str
    claims: list[Claim]
    # True when no authorized passage supports an answer; `claims` is then empty.
    insufficient_evidence: bool


class ChatRequest(BaseModel):
    # Bounded so one request cannot send an arbitrarily large prompt to the model.
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class ChatResponse(CitedAnswer):
    # The chunks the claims cite, each once, in the order first cited.
    citations: list[Citation]
