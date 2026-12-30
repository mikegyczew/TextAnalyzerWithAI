import json
import logging
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException
from groq import APIConnectionError, APIStatusError, Groq
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from .config import (
    GROQ_API_KEY,
    TRANSCRIPTION_LANGUAGE,
    TRANSCRIPTION_MODEL,
    YOUTUBE_COOKIES_FILE,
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


def _download_youtube_audio(url: str, working_dir: Path) -> Path:
    _youtube_video_id(url)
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
    if YOUTUBE_COOKIES_FILE:
        cookie_path = Path(YOUTUBE_COOKIES_FILE)
        if not cookie_path.is_file():
            raise HTTPException(
                status_code=503,
                detail="Skonfigurowany plik cookies YouTube nie jest dostępny na serwerze.",
            )
        options["cookiefile"] = str(cookie_path)

    try:
        with YoutubeDL(options) as downloader:
            video_info = downloader.extract_info(url, download=True)
            source_path = Path(downloader.prepare_filename(video_info))
    except DownloadError as error:
        error_text = str(error)
        error_detail = re.sub(r"https?://\S+", "[URL]", error_text)[:500]
        logger.warning(
            "Nie udało się pobrać źródła YouTube przez yt-dlp (%s): %s",
            type(error).__name__,
            error_detail,
        )
        normalized_error = error_text.replace("’", "'").casefold()
        if "sign in to confirm you're not a bot" in normalized_error:
            if YOUTUBE_COOKIES_FILE:
                detail = (
                    "YouTube nadal blokuje pobieranie mimo przekazania pliku "
                    "cookies. Sprawdź, czy eksport jest aktualny i czy konto ma "
                    "dostęp do filmu; blokada adresu IP Rendera może nadal "
                    "występować."
                )
            else:
                detail = (
                    "YouTube blokuje pobieranie z adresu serwera. Nie wykryto "
                    "skonfigurowanego pliku cookies. Dodaj go w Renderze i ustaw "
                    "YOUTUBE_COOKIES_FILE albo wgraj MP4/MP3 bezpośrednio."
                )
            raise HTTPException(
                status_code=422,
                detail=detail,
            ) from error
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
        if client is None:
            raise HTTPException(
                status_code=503,
                detail="Transkrypcja audio wymaga konfiguracji GROQ_API_KEY.",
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
