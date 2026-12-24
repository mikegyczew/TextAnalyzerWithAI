import asyncio
import logging
import os
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from .ai_service import ask_groq
from .auth import (
    COOKIE_NAME,
    is_configured_account,
    is_valid_session,
    login,
    require_authentication,
    secure_cookie_for,
    set_session_cookie,
)
from .document_service import extract_pdf_text
from .search_service import build_context, split_into_chunks
from .sso import InvalidSSOTicket, SSOConfigurationError, claim_ticket_id, validate_ticket
from .transcription_service import (
    MAX_SOURCE_SIZE,
    is_youtube_url,
    transcribe_media_file,
)


router = APIRouter()
logger = logging.getLogger("textanalyzerwithai.routes")


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
async def authenticate(credentials: LoginRequest, request: Request):
    return login(
        credentials.username,
        credentials.password,
        secure_cookie=secure_cookie_for(request),
    )


@router.post("/sso/consume")
async def consume_sso_ticket(request: Request, ticket: str = Form(...)):
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0]
    is_https = (
        request.url.scheme == "https"
        or forwarded_proto.strip().lower() == "https"
    )
    if os.getenv("RENDER", "").lower() == "true" and not is_https:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Wymagane jest bezpieczne połączenie.",
        )

    try:
        verified_ticket = validate_ticket(ticket)
    except SSOConfigurationError:
        logger.error("Logowanie SSO niedostępne: nieprawidłowa konfiguracja.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logowanie SSO jest niedostępne.",
        ) from None
    except InvalidSSOTicket:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Nieprawidłowy bilet SSO.",
        ) from None

    allowed_username = os.getenv("PORTFOLIO_HUB_SSO_USERNAME", "TestUser")
    if (
        verified_ticket.subject != allowed_username
        or not is_configured_account(verified_ticket.subject)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Konto nie jest dozwolone dla logowania SSO.",
        )

    try:
        was_claimed = claim_ticket_id(verified_ticket.jti, verified_ticket.expires_at)
    except SSOConfigurationError:
        logger.error("Logowanie SSO niedostępne: nieprawidłowa konfiguracja.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logowanie SSO jest niedostępne.",
        ) from None
    except SQLAlchemyError:
        logger.error("Logowanie SSO niedostępne: magazyn biletów jest niedostępny.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logowanie SSO jest niedostępne.",
        ) from None

    if not was_claimed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bilet SSO został już użyty.",
        )

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, secure=secure_cookie_for(request))
    logger.info("Logowanie SSO zakończone powodzeniem.")
    return response


@router.post("/logout")
async def logout():
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(COOKIE_NAME)
    return response


@router.get("/auth/status")
async def auth_status(request: Request):
    return {"authenticated": is_valid_session(request.cookies.get(COOKIE_NAME))}


@router.post("/analyze")
async def analyze(
    request: Request,
    file: UploadFile | None = File(None),
    questions: str = Form(...),
    document_text: str = Form(""),
):
    require_authentication(request)
    started_at = time.perf_counter()

    questions_list = [
        question.strip()
        for question in questions.splitlines()
        if question.strip()
    ]
    if not questions_list:
        raise HTTPException(status_code=400, detail="Podaj przynajmniej jedno pytanie.")

    if file is not None and file.filename:
        filename = file.filename
        logger.info("Rozpoczęto analizę pliku %s", filename)
        if not filename.lower().endswith(".pdf"):
            logger.warning("Odrzucono plik z niedozwolonym rozszerzeniem: %s", filename)
            raise HTTPException(status_code=400, detail="Dozwolone są tylko pliki PDF.")
        file_bytes = await file.read()
        document_text = extract_pdf_text(file_bytes)
    else:
        filename = "wklejony-tekst"
        logger.info("Rozpoczęto analizę wklejonego tekstu")

    if not document_text:
        raise HTTPException(
            status_code=400,
            detail="Wybierz plik PDF albo wklej treść dokumentu.",
        )

    chunks = split_into_chunks(document_text)
    context = build_context(questions_list, chunks)
    result = ask_groq(questions_list, context)
    duration = time.perf_counter() - started_at
    logger.info(
        "Zakończono analizę pliku %s: pytań=%d, chunków=%d, czas=%.2fs",
        filename,
        len(questions_list),
        len(chunks),
        duration,
    )

    return {
        "filename": filename,
        "document_characters": len(document_text),
        "document_words": len(document_text.split()),
        "chunks": len(chunks),
        "questions": len(questions_list),
        "result": result,
    }


@router.post("/transcribe")
async def transcribe(
    request: Request,
    file: UploadFile | None = File(None),
    youtube_url: str | None = Form(None),
):
    require_authentication(request)
    has_file = file is not None and bool(file.filename)
    has_url = bool(youtube_url and youtube_url.strip())
    if has_file == has_url:
        raise HTTPException(
            status_code=400,
            detail="Prześlij plik MP4/MP3 albo podaj link YouTube (tylko jedno źródło).",
        )

    with tempfile.TemporaryDirectory(prefix="textanalyzerwithai-transcription-") as directory:
        working_dir = Path(directory)
        if has_file:
            if file is None or not file.filename:
                raise HTTPException(status_code=400, detail="Nieprawidłowy plik audio/wideo.")
            extension = Path(file.filename).suffix.lower()
            if extension not in {".mp4", ".mp3"}:
                raise HTTPException(
                    status_code=400,
                    detail="Dozwolone są pliki MP4 i MP3.",
                )

            source_path = working_dir / f"upload{extension}"
            uploaded_size = 0
            try:
                with source_path.open("wb") as destination:
                    while chunk := await file.read(1024 * 1024):
                        uploaded_size += len(chunk)
                        if uploaded_size > MAX_SOURCE_SIZE:
                            raise HTTPException(
                                status_code=413,
                                detail="Plik przekracza limit 500 MB.",
                            )
                        destination.write(chunk)
            finally:
                await file.close()

            source = "upload"
            logger.info("Rozpoczęto transkrypcję przesłanego pliku MP4/MP3")
        else:
            if not youtube_url:
                raise HTTPException(status_code=400, detail="Podaj źródło nagrania.")
            youtube_url = youtube_url.strip()
            if not is_youtube_url(youtube_url):
                raise HTTPException(
                    status_code=400,
                    detail="Podaj poprawny link z domeny YouTube.",
                )
            source_path = None
            source = "youtube"
            logger.info("Rozpoczęto transkrypcję nagrania z YouTube")

        transcript = await asyncio.to_thread(
            transcribe_media_file,
            source_path,
            working_dir,
            youtube_url,
        )

    return {
        "source": source,
        "transcript": transcript,
        "transcript_characters": len(transcript),
        "transcript_words": len(transcript.split()),
    }
