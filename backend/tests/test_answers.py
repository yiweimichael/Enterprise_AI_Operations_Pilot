import uuid

import pytest

from app.integrations.llm import FakeLLM
from app.schemas import Passage
from app.services.answers import (
    INSUFFICIENT_EVIDENCE,
    SYSTEM_PROMPT,
    CitationError,
    answer_question,
)


def passage(content: str, section: str | None = "Daily limits") -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="Travel and Expense Policy",
        source="travel-and-expense-policy.md",
        section=section,
        page=None,
        start_char=0,
        end_char=len(content),
        content=content,
        similarity=0.7,
    )


HOTEL = passage("- Hotel: up to **$250** per night in major cities and $180 per night elsewhere.")
MEALS = passage("- Meals: up to $75 per day, including tips.")
APPROVAL = passage("Your direct manager approves expense reports up to $2,500.", section="Approval")
PASSAGES = [HOTEL, MEALS, APPROVAL]


def cite(source: Passage | str, quote: str) -> dict:
    chunk_id = source if isinstance(source, str) else str(source.chunk_id)
    return {"chunk_id": chunk_id, "quote": quote}


def reply(answer: str, *claims: tuple[str, list[dict]]) -> dict:
    return {"answer": answer, "claims": [{"text": t, "citations": c} for t, c in claims]}


def ask(draft: dict, question: str = "What are the travel limits?"):
    return answer_question(question, PASSAGES, FakeLLM(replies=[draft]))


def test_supported_claims_are_returned_with_their_chunk_ids():
    result = ask(
        reply(
            "Hotels are capped at $250 a night in major cities; meals at $75 a day.",
            # Case, punctuation, and markdown in the chunk do not matter.
            ("Hotels are capped at $250 a night.", [cite(HOTEL, "hotel: up to $250 per night")]),
            (
                "Meals are capped at $75 a day, tips included.",
                [cite(MEALS, "Meals: up to $75 per day"), cite(MEALS, "per day, including tips")],
            ),
        )
    )

    assert not result.insufficient_evidence
    # Two quotes from one chunk are one citation.
    assert [claim.chunk_ids for claim in result.claims] == [[HOTEL.chunk_id], [MEALS.chunk_id]]


def test_a_claims_numbers_may_come_from_several_quotes():
    result = ask(
        reply(
            "Up to $250 for hotels and $75 for meals.",
            (
                "Hotels up to $250 a night and meals up to $75 a day.",
                [cite(HOTEL, "up to $250 per night"), cite(MEALS, "up to $75 per day")],
            ),
        )
    )

    assert result.claims[0].chunk_ids == [HOTEL.chunk_id, MEALS.chunk_id]


def test_the_prompt_carries_each_passage_with_its_chunk_id_and_the_question():
    llm = FakeLLM(replies=[reply("No.")])

    answer_question("Is first class allowed?", PASSAGES, llm)

    ((system, messages),) = llm.calls
    assert system == SYSTEM_PROMPT
    prompt = messages[0].content
    assert f'chunk_id="{HOTEL.chunk_id}"' in prompt
    assert MEALS.content in prompt
    assert prompt.endswith("Question: Is first class allowed?")


def test_no_passages_means_insufficient_evidence_without_calling_the_model():
    llm = FakeLLM(replies=[])

    result = answer_question("What is the hotel limit?", [], llm)

    assert result.insufficient_evidence
    assert result.answer == INSUFFICIENT_EVIDENCE
    assert llm.calls == []


def test_an_answer_with_no_claims_is_insufficient_evidence():
    result = ask(reply("The documents do not say."), "Is first class allowed?")

    assert result.insufficient_evidence
    assert result.answer == INSUFFICIENT_EVIDENCE
    assert result.claims == []


@pytest.mark.parametrize(
    "claim, citations, problem",
    [
        # Not a retrieved chunk.
        ("Hotels up to $250.", [cite(str(uuid.uuid4()), "up to $250 per night")], "not retrieved"),
        ("Hotels up to $250.", [cite("passage-1", "up to $250 per night")], "'passage-1'"),
        ("Hotels up to $250.", [], "cites no passage"),
        # A real chunk that does not contain the quote.
        ("Meals up to $75.", [cite(HOTEL, "up to $75 per day")], "not in chunk"),
        # A quote too short to show anything.
        ("Hotels up to $250.", [cite(HOTEL, "$250")], "fewer than 3 words"),
        # A changed figure, with a genuine quote.
        ("Hotels up to $300 a night.", [cite(HOTEL, "up to $250 per night")], "states 300"),
        ("Managers approve up to $25,000.", [cite(APPROVAL, "up to $2,500")], "states 25,000"),
    ],
)
def test_an_unsupported_citation_rejects_the_whole_answer(claim, citations, problem):
    draft = reply(
        "An answer with one good claim and one bad one.",
        ("Meals up to $75 a day.", [cite(MEALS, "up to $75 per day")]),
        (claim, citations),
    )

    with pytest.raises(CitationError, match=problem) as error:
        ask(draft)
    assert all(p.startswith("claim 2") for p in error.value.problems)


def test_a_valid_citation_does_not_rescue_a_claim_with_an_invalid_one():
    draft = reply(
        "Hotels up to $250.",
        ("Hotels up to $250.", [cite(HOTEL, "up to $250 per night"), cite("x", "up to $250")]),
    )

    with pytest.raises(CitationError, match="'x'"):
        ask(draft)


def test_cited_claims_with_an_empty_answer_are_rejected():
    draft = reply(" ", ("Hotels up to $250.", [cite(HOTEL, "up to $250 per night")]))

    with pytest.raises(CitationError, match="answer is empty"):
        ask(draft)
