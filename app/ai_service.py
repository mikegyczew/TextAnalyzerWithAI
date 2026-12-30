import json
import logging

from fastapi import HTTPException
from google import genai
from google.genai.errors import APIError

from .config import GEMINI_API_KEY, GEMINI_MODEL, GEMINI_VIDEO_MODEL


logger = logging.getLogger("textanalyzerwithai.ai")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def transcribe_youtube_video(url: str) -> str:
    gemini_client = client
    if gemini_client is None:
        raise HTTPException(
            status_code=503,
            detail="Transkrypcja YouTube przez Gemini wymaga GEMINI_API_KEY.",
        )

    prompt = """
Wykonaj możliwie wierną transkrypcję całej słyszalnej mowy z tego filmu.
Nie streszczaj, nie analizuj i nie pomijaj fragmentów.
Zachowaj język oryginalnej wypowiedzi, interpunkcję i podział na akapity.
Jeśli fragmentu nie da się zrozumieć, oznacz go jako [niezrozumiałe].
Zwróć wyłącznie tekst transkrypcji, bez wstępu i komentarzy.
"""
    logger.info("Wysyłanie filmu YouTube do Gemini (%s)", GEMINI_VIDEO_MODEL)
    try:
        response = gemini_client.interactions.create(
            model=GEMINI_VIDEO_MODEL,
            input=[
                {"type": "text", "text": prompt},
                {"type": "video", "uri": url},
            ],
            max_output_tokens=32768,
        )
    except APIError as error:
        logger.exception("Gemini nie mogło utworzyć transkrypcji YouTube")
        raise HTTPException(
            status_code=502,
            detail=(
                "Gemini nie mogło odczytać tego filmu. Sprawdź, czy link jest "
                "publicznie dostępny, a model obsługuje wejście wideo."
            ),
        ) from error

    transcript = response.output_text
    if not isinstance(transcript, str) or not transcript.strip():
        logger.error("Gemini nie zwróciło tekstowej transkrypcji")
        raise HTTPException(
            status_code=502,
            detail="Gemini nie zwróciło tekstowej transkrypcji filmu.",
        )
    return transcript.strip()


def ask_gemini(questions: list[str], context: str) -> dict:
    gemini_client = client
    if gemini_client is None:
        raise HTTPException(
            status_code=503,
            detail="Analiza Gemini jest niedostępna. Skonfiguruj GEMINI_API_KEY.",
        )

    questions_text = "\n".join(
        f"{index}. {question}"
        for index, question in enumerate(questions, start=1)
    )
    prompt = f"""
Jesteś ekspertem analizującym dokumenty przetargowe.

Odpowiadaj WYŁĄCZNIE na podstawie dostarczonych
fragmentów dokumentu.

Jeżeli informacji potrzebnej do odpowiedzi nie ma
w dostarczonych fragmentach, napisz:

"Brak informacji w dostarczonych fragmentach dokumentu."

Nie wymyślaj informacji.

Odpowiedzi powinny być konkretne i możliwie krótkie.

PYTANIA:

{questions_text}

FRAGMENTY DOKUMENTU:

{context}

Zwróć WYŁĄCZNIE poprawny JSON:

{{
  "answers": [
    {{
      "question": "oryginalne pytanie",
      "answer": "odpowiedź"
    }}
  ]
}}

Zachowaj dokładną kolejność pytań.
"""

    logger.info(
        "Wysyłanie zapytania do modelu %s dla %d pytań",
        GEMINI_MODEL,
        len(questions),
    )
    try:
        response = gemini_client.interactions.create(
            model=GEMINI_MODEL,
            input=prompt,
        )
    except APIError as error:
        logger.exception("Usługa Gemini nie mogła wykonać analizy")
        if error.code == 413:
            raise HTTPException(
                status_code=413,
                detail="Dokument lub liczba pytań jest za duża dla wybranego modelu.",
            ) from error
        raise HTTPException(
            status_code=502,
            detail="Usługa AI chwilowo nie mogła przetworzyć analizy.",
        ) from error

    response_text = response.output_text
    if not isinstance(response_text, str) or not response_text.strip():
        logger.error("Gemini nie zwróciło tekstowej odpowiedzi")
        raise HTTPException(
            status_code=502,
            detail="Gemini nie zwróciło odpowiedzi do analizy.",
        )

    try:
        result = json.loads(response_text)
    except json.JSONDecodeError as error:
        logger.exception("Gemini zwróciło niepoprawny JSON")
        raise HTTPException(
            status_code=502,
            detail="Gemini zwróciło niepoprawny JSON.",
        ) from error

    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, list) or any(
        not isinstance(answer, dict)
        or not isinstance(answer.get("question"), str)
        or not isinstance(answer.get("answer"), str)
        for answer in answers
    ):
        logger.error("Gemini zwróciło odpowiedź w nieprawidłowym formacie")
        raise HTTPException(
            status_code=502,
            detail="Gemini zwróciło odpowiedź w nieprawidłowym formacie.",
        )
    return result
