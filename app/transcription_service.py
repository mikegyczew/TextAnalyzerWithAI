import json
import logging
import math
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import HTTPException
import requests
from groq import APIConnectionError, APIStatusError, Groq
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError
from youtube_transcript_api import (
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
    YouTubeRequestFailed,
    YouTubeTranscriptApi,
    YouTubeTranscriptApiException,
    VideoUnavailable,
)
from youtube_transcript_api.proxies import GenericProxyConfig

from .config import (
    GROQ_API_KEY,
    SUPADATA_API_KEY,
    TRANSCRIPTION_LANGUAGE,
    TRANSCRIPTION_MODEL,
    YOUTUBE_PROXY_URL,
)


logger = logging.getLogger("textanalyzerwithai.transcription")
MAX_SOURCE_SIZE = 500 * 1024 * 1024
AUDIO_CHUNK_SECONDS = 300
AUDIO_CHUNK_OVERLAP_SECONDS = 2
MAX_AUDIO_API_BYTES = 25 * 1024 * 1024
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}
YOUTUBE_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")

client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None


@dataclass(frozen=True)
class AudioChunk:
    path: Path
    start: float
    duration: float


def is_youtube_url(url: str) -> bool:
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return False

    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname in YOUTUBE_HOSTS
        and parsed.username is None
        and parsed.password is None
        and port in {None, 80 if parsed.scheme == "http" else 443}
    )


def _youtube_video_id(url: str) -> str:
    if not is_youtube_url(url):
        raise HTTPException(
            status_code=400,
            detail="Podaj poprawny link z domeny YouTube.",
        )

    parsed = urlsplit(url.strip())
    if parsed.hostname in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif parsed.path.rstrip("/") == "/watch":
        video_id = next(iter(parse_qs(parsed.query).get("v", [])), "")
    else:
        path_parts = [part for part in parsed.path.split("/") if part]
        video_id = (
            path_parts[1]
            if len(path_parts) > 1
            and path_parts[0] in {"embed", "live", "shorts", "v"}
            else ""
        )

    if not YOUTUBE_VIDEO_ID_PATTERN.fullmatch(video_id):
        raise HTTPException(
            status_code=400,
            detail="Link YouTube nie zawiera prawidłowego identyfikatora filmu.",
        )
    return video_id


def _supadata_request(path: str, params: dict[str, str] | None = None) -> dict:
    try:
        response = requests.get(
            f"https://api.supadata.ai/v1/{path.lstrip('/')}",
            headers={"x-api-key": SUPADATA_API_KEY or ""},
            params=params,
            timeout=30,
        )
    except requests.RequestException as error:
        logger.warning(
            "Błąd połączenia z Supadata (%s)",
            type(error).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="Nie udało się połączyć z usługą pobierania napisów.",
        ) from error

    try:
        data = response.json()
    except ValueError as error:
        logger.warning(
            "Supadata zwróciła nieprawidłową odpowiedź JSON (HTTP %d)",
            response.status_code,
        )
        raise HTTPException(
            status_code=502,
            detail="Usługa pobierania napisów zwróciła nieprawidłową odpowiedź.",
        ) from error

    if response.status_code not in {200, 202}:
        error_code = data.get("error") if isinstance(data, dict) else None
        logger.warning(
            "Supadata nie pobrała napisów: HTTP %d, błąd=%s",
            response.status_code,
            error_code or "unknown",
        )
        if response.status_code == 206:
            detail = "Film nie ma dostępnych napisów w YouTube."
        elif response.status_code in {401, 403}:
            detail = "Supadata odrzuciła klucz API. Sprawdź SUPADATA_API_KEY."
        else:
            detail = (
                "Supadata nie pobrała napisów "
                f"(HTTP {response.status_code}, {error_code or 'unknown'})."
            )
        raise HTTPException(status_code=422, detail=detail)
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=502,
            detail="Usługa pobierania napisów zwróciła nieprawidłową odpowiedź.",
        )
    return data


def _download_supadata_transcript(url: str) -> str:
    result = _supadata_request(
        "transcript",
        params={
            "url": url,
            "lang": TRANSCRIPTION_LANGUAGE,
            "text": "true",
            "mode": "native",
        },
    )

    if "jobId" in result:
        job_id = result["jobId"]
        if not isinstance(job_id, str) or not re.fullmatch(
            r"[A-Za-z0-9-]{1,128}",
            job_id,
        ):
            raise HTTPException(
                status_code=502,
                detail="Usługa pobierania napisów zwróciła nieprawidłowy identyfikator zadania.",
            )

        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            time.sleep(1)
            result = _supadata_request(f"transcript/{quote(job_id, safe='')}")
            job_status = result.get("status")
            if job_status == "completed":
                break
            if job_status == "failed":
                logger.warning("Supadata nie ukończyła transkrypcji filmu")
                raise HTTPException(
                    status_code=422,
                    detail="Supadata nie zdołała pobrać napisów do filmu.",
                )
            if job_status not in {"queued", "active"}:
                raise HTTPException(
                    status_code=502,
                    detail="Supadata zwróciła nieznany stan pobierania napisów.",
                )
        else:
            raise HTTPException(
                status_code=504,
                detail="Przekroczono czas oczekiwania na napisy z YouTube.",
            )

    transcript = result.get("content")
    if not isinstance(transcript, str) or not transcript.strip():
        raise HTTPException(
            status_code=422,
            detail="Supadata nie zwróciła tekstu napisów dla tego filmu.",
        )

    logger.info(
        "Pobrano napisy przez Supadata: język=%s, znaków=%d",
        result.get("lang", "unknown"),
        len(transcript),
    )
    return transcript.strip()


def _download_youtube_transcript(url: str) -> str:
    video_id = _youtube_video_id(url)
    if SUPADATA_API_KEY:
        return _download_supadata_transcript(url)

    proxy_config = (
        GenericProxyConfig(
            http_url=YOUTUBE_PROXY_URL,
            https_url=YOUTUBE_PROXY_URL,
        )
        if YOUTUBE_PROXY_URL
        else None
    )
    transcript_api = YouTubeTranscriptApi(proxy_config=proxy_config)
    try:
        fetched_transcript = transcript_api.fetch(
            video_id,
            languages=[TRANSCRIPTION_LANGUAGE, "en"],
        )
    except (NoTranscriptFound, TranscriptsDisabled):
        raise
    except YouTubeRequestFailed as error:
        reason = re.sub(r"https?://\S+", "[URL]", error.reason)[:300]
        logger.warning(
            "Żądanie pobrania napisów z YouTube nie powiodło się: %s",
            reason,
        )
        raise HTTPException(
            status_code=422,
            detail=(
                "YouTube odrzucił żądanie pobrania napisów. "
                f"Szczegóły: {reason}. Jeśli odpowiedź wskazuje blokadę "
                "serwera, skonfiguruj YOUTUBE_PROXY_URL."
            ),
        ) from error
    except YouTubeTranscriptApiException as error:
        error_type = type(error).__name__
        logger.warning("Nie udało się pobrać napisów z YouTube (%s)", error_type)
        if isinstance(error, RequestBlocked):
            detail = (
                "YouTube blokuje adres IP serwera. Skonfiguruj YOUTUBE_PROXY_URL "
                "z proxy mającym dostęp do YouTube."
            )
        elif isinstance(error, VideoUnavailable):
            detail = (
                "YouTube nie udostępnia tego filmu serwerowi. Sprawdź, czy film jest "
                "publiczny i dostępny w regionie serwera."
            )
        else:
            detail = (
                "Nie udało się pobrać napisów z YouTube "
                f"({error_type}). Sprawdź dostępność filmu i spróbuj ponownie."
            )
        raise HTTPException(status_code=422, detail=detail) from error
    except requests.RequestException as error:
        logger.warning(
            "Błąd połączenia podczas pobierania napisów z YouTube (%s)",
            type(error).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="Nie udało się połączyć z YouTube, aby pobrać napisy.",
        ) from error

    transcript = " ".join(
        snippet.text.strip()
        for snippet in fetched_transcript
        if snippet.text.strip()
    )
    if not transcript:
        raise HTTPException(
            status_code=422,
            detail="YouTube nie zwrócił tekstu napisów dla tego filmu.",
        )

    logger.info(
        "Pobrano napisy YouTube: film=%s, język=%s, automatyczne=%s",
        video_id,
        fetched_transcript.language_code,
        fetched_transcript.is_generated,
    )
    return transcript


def _download_youtube_audio(url: str, working_dir: Path) -> Path:
    if not is_youtube_url(url):
        raise HTTPException(
            status_code=400,
            detail="Podaj poprawny link z domeny YouTube.",
        )

    options = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": str(working_dir / "youtube.%(ext)s"),
        "noplaylist": True,
        "max_filesize": MAX_SOURCE_SIZE,
        "js_runtimes": {"deno": {}, "node": {}},
        "quiet": True,
        "no_warnings": True,
        "ignoreconfig": True,
        "socket_timeout": 15,
    }
    if YOUTUBE_PROXY_URL:
        options["proxy"] = YOUTUBE_PROXY_URL
    try:
        with YoutubeDL(options) as downloader:
            video_info = downloader.extract_info(url, download=True)
            source_path = Path(downloader.prepare_filename(video_info))
    except DownloadError as error:
        error_detail = re.sub(r"https?://\S+", "[URL]", str(error))[:500]
        logger.warning(
            "Nie udało się pobrać źródła YouTube przez yt-dlp (%s): %s",
            type(error).__name__,
            error_detail,
        )
        raise HTTPException(
            status_code=422,
            detail=(
                "Nie udało się pobrać filmu z YouTube. "
                f"Szczegóły: {error_detail}"
            ),
        ) from error

    if not source_path.is_file():
        raise HTTPException(
            status_code=422,
            detail="Nie udało się pobrać filmu z YouTube.",
        )
    if source_path.stat().st_size > MAX_SOURCE_SIZE:
        raise HTTPException(status_code=413, detail="Film przekracza limit 500 MB.")
    return source_path


def _get_audio_duration(source_path: Path) -> float:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type,duration:format=duration",
                "-of",
                "json",
                str(source_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError as error:
        logger.exception("Nie znaleziono ffprobe")
        raise HTTPException(
            status_code=500,
            detail="Serwer nie ma zainstalowanego ffmpeg/ffprobe.",
        ) from error
    except subprocess.TimeoutExpired as error:
        logger.exception("Przekroczono czas odczytu metadanych audio")
        raise HTTPException(
            status_code=504,
            detail="Przetwarzanie pliku trwało zbyt długo.",
        ) from error

    if result.returncode != 0:
        logger.error("ffprobe nie odczytał pliku: %s", result.stderr[-2000:])
        raise HTTPException(
            status_code=422,
            detail="Nie udało się odczytać długości nagrania.",
        )

    try:
        probe_data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise HTTPException(
            status_code=422,
            detail="Nie udało się odczytać metadanych ścieżki audio.",
        ) from error

    streams = probe_data.get("streams", [])
    if not streams:
        raise HTTPException(
            status_code=422,
            detail="Plik nie zawiera rozpoznawalnej ścieżki audio.",
        )

    duration_values = [stream.get("duration") for stream in streams]
    duration_values.append(probe_data.get("format", {}).get("duration"))
    for value in duration_values:
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return duration

    raise HTTPException(
        status_code=422,
        detail="Nie udało się ustalić długości ścieżki audio.",
    )


def _extract_audio_chunks(source_path: Path, working_dir: Path) -> list[AudioChunk]:
    duration = _get_audio_duration(source_path)
    chunks = []
    start = 0.0
    index = 0

    while start < duration:
        chunk_duration = min(AUDIO_CHUNK_SECONDS, duration - start)
        output_path = working_dir / f"audio-{index:03d}.wav"
        command = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(source_path),
            "-t",
            f"{chunk_duration:.3f}",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(output_path),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=3600,
                check=False,
            )
        except FileNotFoundError as error:
            logger.exception("Nie znaleziono ffmpeg")
            raise HTTPException(
                status_code=500,
                detail="Serwer nie ma zainstalowanego ffmpeg.",
            ) from error
        except subprocess.TimeoutExpired as error:
            logger.exception("Przekroczono czas ekstrakcji audio")
            raise HTTPException(
                status_code=504,
                detail="Przetwarzanie pliku trwało zbyt długo.",
            ) from error

        if result.returncode != 0 or not output_path.is_file():
            logger.error("ffmpeg nie odczytał fragmentu audio: %s", result.stderr[-2000:])
            raise HTTPException(
                status_code=422,
                detail="Nie udało się odczytać ścieżki audio z pliku.",
            )
        if output_path.stat().st_size > MAX_AUDIO_API_BYTES:
            raise HTTPException(
                status_code=500,
                detail="Wewnętrzny fragment audio przekracza limit transkrypcji.",
            )

        chunks.append(AudioChunk(output_path, start, chunk_duration))
        index += 1
        if start + chunk_duration >= duration:
            break
        start += chunk_duration - AUDIO_CHUNK_OVERLAP_SECONDS

    return chunks


def _word_texts(transcription) -> list[tuple[str, float]]:
    words = transcription.model_dump().get("words")
    if not isinstance(words, list):
        raise HTTPException(
            status_code=502,
            detail="Usługa transkrypcji nie zwróciła znaczników czasu słów.",
        )
    if not words:
        return []

    result = []
    for word in words:
        if not isinstance(word, dict):
            continue
        text = word.get("word")
        start = word.get("start")
        if (
            isinstance(text, str)
            and isinstance(start, (int, float))
            and math.isfinite(start)
        ):
            result.append((text, float(start)))
    if not result:
        raise HTTPException(
            status_code=502,
            detail="Usługa transkrypcji nie zwróciła znaczników czasu słów.",
        )
    return result


def transcribe_media_file(
    source_path: Path | None,
    working_dir: Path,
    youtube_url: str | None = None,
) -> str:
    if youtube_url is not None:
        try:
            return _download_youtube_transcript(youtube_url)
        except (NoTranscriptFound, TranscriptsDisabled):
            logger.info(
                "Film nie ma napisów w obsługiwanym języku; używam transkrypcji audio"
            )
            if client is None:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Film nie ma dostępnych napisów. Transkrypcja audio wymaga "
                        "konfiguracji GROQ_API_KEY."
                    ),
                )
            source_path = _download_youtube_audio(youtube_url, working_dir)
    if source_path is None:
        raise ValueError("A media file or YouTube URL is required.")
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Transkrypcja audio wymaga konfiguracji GROQ_API_KEY.",
        )

    chunks = _extract_audio_chunks(source_path, working_dir)
    transcript_words = []
    for index, chunk in enumerate(chunks):
        try:
            with chunk.path.open("rb") as audio_file:
                transcription = client.audio.transcriptions.create(
                    model=TRANSCRIPTION_MODEL,
                    file=audio_file,
                    response_format="verbose_json",
                    timestamp_granularities=["word"],
                    language=TRANSCRIPTION_LANGUAGE,
                )
        except (APIConnectionError, APIStatusError) as error:
            logger.exception("Usługa Groq nie mogła wykonać transkrypcji")
            raise HTTPException(
                status_code=502,
                detail="Usługa transkrypcji chwilowo nie mogła przetworzyć nagrania.",
            ) from error

        if len(chunks) == 1:
            return transcription.text.strip()

        words = _word_texts(transcription)
        keep_after = 0 if index == 0 else AUDIO_CHUNK_OVERLAP_SECONDS / 2
        keep_before = (
            chunk.duration
            if index == len(chunks) - 1
            else chunk.duration - AUDIO_CHUNK_OVERLAP_SECONDS / 2
        )
        transcript_words.extend(
            text
            for text, word_start in words
            if keep_after <= word_start < keep_before
        )

    transcript = ""
    for word in transcript_words:
        if (
            transcript
            and not transcript.endswith((" ", "\n"))
            and word
            and not word[0].isspace()
            and word[0] not in ".,!?;:…)]}"
        ):
            transcript += " "
        transcript += word
    return transcript.strip()
