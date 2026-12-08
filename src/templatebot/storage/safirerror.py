"""Parsing of error responses from Safir-based services."""

from __future__ import annotations

from dataclasses import dataclass

from httpx2 import Response

__all__ = ["SafirError", "parse_safir_error"]


@dataclass(frozen=True)
class SafirError:
    """What a Safir-based service said about a failed request."""

    error_type: str | None
    """The first error type in the response, or `None` if the response did
    not carry one (for example, an error page from the ingress).
    """

    detail: str
    """Every error message in the response, or the start of the response
    body if it had none.
    """


def parse_safir_error(response: Response) -> SafirError:
    """Parse an error response in the Safir format.

    Safir-based services, such as Docverse and Gafaelfawr, report errors as
    ``{"detail": [{"msg": "...", "type": "..."}]}``. FastAPI's own errors
    may carry a plain string as ``detail`` instead.

    Parameters
    ----------
    response
        The error response.

    Returns
    -------
    SafirError
        The error type and messages of the response.
    """
    error_type: str | None = None
    detail = response.text[:200]
    try:
        errors = response.json()["detail"]
    except ValueError, KeyError, TypeError:
        errors = None
    if isinstance(errors, str):
        detail = errors
    elif isinstance(errors, list):
        entries = [error for error in errors if isinstance(error, dict)]
        messages = [str(error["msg"]) for error in entries if "msg" in error]
        if messages:
            detail = "; ".join(messages)
        if entries and entries[0].get("type"):
            error_type = str(entries[0]["type"])
    return SafirError(error_type=error_type, detail=detail)
