import hashlib
import hmac
import logging
import os
import secrets
import time

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import JSONResponse


logger = logging.getLogger("textanalyzerwithai.auth")
COOKIE_NAME = "textanalyzerwithai_session"
SESSION_TTL_SECONDS = 8 * 60 * 60
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "TenderPZU")
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD")
AUTH_SECRET = os.getenv("AUTH_SECRET") or AUTH_PASSWORD


def _secure_compare(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _signature(value: str) -> str:
    if not AUTH_SECRET:
        raise RuntimeError("Authentication session signing is not configured.")
    return hmac.new(
        AUTH_SECRET.encode(),
        value.encode(),
        hashlib.sha256,
    ).hexdigest()


def create_session() -> str:
    payload = f"{secrets.token_urlsafe(32)}:{int(time.time())}"
    return f"{payload}.{_signature(payload)}"


def is_valid_session(value: str | None) -> bool:
    if not value or "." not in value or not AUTH_SECRET:
        return False

    payload, signature = value.rsplit(".", 1)
    try:
        _, created_at = payload.rsplit(":", 1)
        is_fresh = 0 <= time.time() - int(created_at) <= SESSION_TTL_SECONDS
    except (ValueError, TypeError):
        return False

    return is_fresh and _secure_compare(signature, _signature(payload))


def require_authentication(request: Request) -> None:
    if not is_valid_session(request.cookies.get(COOKIE_NAME)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Wymagane logowanie.",
        )


def is_configured_account(username: str) -> bool:
    return bool(
        AUTH_USERNAME
        and AUTH_PASSWORD
        and _secure_compare(username, AUTH_USERNAME)
    )


def secure_cookie_for(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0]
    return (
        request.url.scheme == "https"
        or forwarded_proto.strip().lower() == "https"
        or os.getenv("RENDER", "").lower() == "true"
        or os.getenv("COOKIE_SECURE", "").lower() == "true"
    )


def set_session_cookie(response: Response, *, secure: bool) -> None:
    response.set_cookie(
        COOKIE_NAME,
        create_session(),
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=SESSION_TTL_SECONDS,
    )


def login(username: str, password: str, *, secure_cookie: bool = False) -> JSONResponse:
    if not AUTH_USERNAME or not AUTH_PASSWORD or not AUTH_SECRET:
        logger.error("Logowanie niedostępne: nie skonfigurowano poświadczeń aplikacji.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logowanie jest niedostępne.",
        )

    if not (
        _secure_compare(username, AUTH_USERNAME)
        and _secure_compare(password, AUTH_PASSWORD)
    ):
        logger.warning("Nieudana próba logowania.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Nieprawidłowy login lub hasło.",
        )

    response = JSONResponse({"authenticated": True, "username": AUTH_USERNAME})
    set_session_cookie(response, secure=secure_cookie)
    logger.info("Użytkownik zalogował się.")
    return response
