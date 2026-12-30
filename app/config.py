import os

from dotenv import load_dotenv


load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
SUPADATA_API_KEY = os.getenv("SUPADATA_API_KEY", "").strip() or None
YOUTUBE_PROXY_URL = os.getenv("YOUTUBE_PROXY_URL", "").strip() or None
TRANSCRIPTION_MODEL = os.getenv(
    "TRANSCRIPTION_MODEL",
    "whisper-large-v3",
)
TRANSCRIPTION_LANGUAGE = os.getenv("TRANSCRIPTION_LANGUAGE", "pl").strip() or "pl"
CHUNK_WORDS = 500
TOP_CHUNKS_PER_QUESTION = 3
MAX_CONTEXT_CHARACTERS = 18000

STOPWORDS = {
    "i", "a", "oraz", "lub", "czy", "jest", "są", "być",
    "do", "od", "na", "w", "we", "z", "ze", "za", "dla",
    "po", "przy", "o", "u", "nad", "pod", "przez",
    "jaki", "jaka", "jakie", "jakich", "jakim", "jaką",
    "co", "czego", "który", "która", "które", "których",
    "ten", "ta", "to", "te", "tych",
    "się", "nie", "tak", "ma", "mieć",
    "wynosi", "dotyczy", "należy", "może",
}
