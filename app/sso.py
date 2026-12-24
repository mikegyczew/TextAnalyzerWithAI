import math
import os
import time
from dataclasses import dataclass

import jwt
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool


SSO_ISSUER = "PortfolioHub"
SSO_AUDIENCE = "tender-ai"
SSO_CLOCK_SKEW_SECONDS = 5
SSO_TICKET_LIFETIME_SECONDS = 60
MAX_TICKET_LENGTH = 8192
MIN_SECRET_LENGTH_BYTES = 32


class SSOConfigurationError(Exception):
    pass


class InvalidSSOTicket(Exception):
    pass


@dataclass(frozen=True)
class SSOTicket:
    subject: str
    jti: str
    expires_at: int


def _sso_secret() -> str:
    secret = os.getenv("PORTFOLIO_HUB_SSO_SECRET")
    if not secret or len(secret.encode("utf-8")) < MIN_SECRET_LENGTH_BYTES:
        raise SSOConfigurationError("SSO shared secret is missing or invalid.")
    return secret


def _decode_ticket(token: str, secret: str) -> SSOTicket:
    if not token or len(token) > MAX_TICKET_LENGTH:
        raise InvalidSSOTicket("Invalid SSO ticket.")

    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=SSO_AUDIENCE,
            issuer=SSO_ISSUER,
            leeway=SSO_CLOCK_SKEW_SECONDS,
            options={
                "require": ["iss", "aud", "sub", "iat", "exp", "jti"],
            },
        )
    except jwt.InvalidTokenError as error:
        raise InvalidSSOTicket("Invalid SSO ticket.") from error

    issued_at = claims.get("iat")
    expires_at = claims.get("exp")
    subject = claims.get("sub")
    jti = claims.get("jti")
    if (
        claims.get("iss") != SSO_ISSUER
        or claims.get("aud") != SSO_AUDIENCE
        or not isinstance(subject, str)
        or not subject
        or not isinstance(jti, str)
        or not jti
        or len(jti) > 256
        or isinstance(issued_at, bool)
        or not isinstance(issued_at, (int, float))
        or not math.isfinite(issued_at)
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not math.isfinite(expires_at)
        or expires_at <= issued_at
        or expires_at - issued_at > SSO_TICKET_LIFETIME_SECONDS
    ):
        raise InvalidSSOTicket("Invalid SSO ticket.")

    return SSOTicket(
        subject=subject,
        jti=jti,
        expires_at=math.ceil(expires_at) + SSO_CLOCK_SKEW_SECONDS,
    )


def validate_ticket(token: str) -> SSOTicket:
    return _decode_ticket(token, _sso_secret())


def _database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SSOConfigurationError("SSO replay database is not configured.")

    is_postgres_url = database_url.startswith(
        ("postgres://", "postgresql://", "postgresql+psycopg://")
    )
    if os.getenv("RENDER", "").lower() == "true" and not is_postgres_url:
        raise SSOConfigurationError("SSO replay database is not persistent.")

    if database_url.startswith("postgres://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix("postgres://")
    elif database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix(
            "postgresql://"
        )

    try:
        parsed_url = make_url(database_url)
    except ArgumentError as error:
        raise SSOConfigurationError("SSO replay database configuration is invalid.") from error
    if not (
        parsed_url.drivername.startswith("postgresql+psycopg")
        or parsed_url.drivername.startswith("sqlite")
    ):
        raise SSOConfigurationError("SSO replay database type is unsupported.")
    return database_url


def claim_ticket_id(jti: str, expires_at: int) -> bool:
    database_url = _database_url()
    parsed_url = make_url(database_url)
    connect_args = {"timeout": 10} if parsed_url.drivername.startswith("sqlite") else {}
    try:
        engine = create_engine(
            database_url,
            poolclass=NullPool,
            connect_args=connect_args,
        )
    except (ArgumentError, ImportError) as error:
        raise SSOConfigurationError("SSO replay database configuration is invalid.") from error

    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS sso_ticket_replays (
                        jti VARCHAR(256) PRIMARY KEY,
                        expires_at BIGINT NOT NULL
                    )
                    """
                )
            )
            connection.execute(
                text("DELETE FROM sso_ticket_replays WHERE expires_at < :now"),
                {"now": int(time.time())},
            )
            result = connection.execute(
                text(
                    """
                    INSERT INTO sso_ticket_replays (jti, expires_at)
                    VALUES (:jti, :expires_at)
                    ON CONFLICT (jti) DO NOTHING
                    """
                ),
                {"jti": jti, "expires_at": expires_at},
            )
            return result.rowcount == 1
    except SQLAlchemyError:
        raise
    finally:
        engine.dispose()
