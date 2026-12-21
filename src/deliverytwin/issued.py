"""Server-kept copies of what the server showed a person, so a decision uses them and not the browser's echo.

SHAPE and COMMIT used to accept the forecast basis and the question set back from the browser, INTERVENE
accepted an echoed AI prediction, and the decision pack accepted the review (and its model name) the browser
sent. Any of those could be edited and then approved or recorded as the AI's. Now the server stores each one when
it produces it and returns an id; the browser sends only the id back.
"""
from __future__ import annotations

from typing import Any

from .storage import IssuedOutputRepository
from .storage.connection import Connection

MAX_ID_LENGTH = 64
EXPIRED = {
    "questions": "The clarification questions are no longer on record; analyze the request again.",
    "basis": "The forecast is no longer on record; run the prediction again.",
    "prediction": "The scenario prediction is no longer on record; preview the scenario again.",
    "review": "The pre-commit review is no longer on record; reload the review and try again.",
}
ECHOED = {
    "questions": "Send the questions_id the analysis returned, not the questions themselves.",
    "basis": "Send the basis_id the prediction returned, not the forecast itself.",
    "prediction": "Send the prediction_id the preview returned, not the prediction itself.",
    "review": "Send the review_id the review returned, not the review itself.",
}


def issue(connection: Connection, kind: str, payload: Any) -> str:
    return IssuedOutputRepository(connection.app_database()).issue(kind, payload)


def stored(connection: Connection, kind: str, output_id: object) -> Any:
    """The stored output for an id the browser sent back; ValueError when it is malformed or unknown."""
    if not isinstance(output_id, str) or not output_id or len(output_id) > MAX_ID_LENGTH:
        raise ValueError(EXPIRED[kind])
    payload = IssuedOutputRepository(connection.app_database()).get(kind, output_id)
    if payload is None:
        raise ValueError(EXPIRED[kind])
    return payload


def from_request(connection: Connection, payload: dict[str, Any], kind: str) -> tuple[Any, str | None]:
    """(stored value, its id) for `<kind>_id` in a request; (None, None) when absent. A raw `<kind>` is refused."""
    output_id = payload.get(f"{kind}_id")
    if output_id is not None:
        return stored(connection, kind, output_id), output_id
    if payload.get(kind) is not None:
        raise ValueError(ECHOED[kind])
    return None, None
