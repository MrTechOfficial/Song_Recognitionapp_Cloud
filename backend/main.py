import os
import time
import base64
import hashlib
import hmac
import math
import re
import shutil
import tempfile
import threading
import unicodedata
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from functools import wraps
from collections import OrderedDict
from copy import deepcopy
from uuid import uuid4
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from groq import Groq


# =====================================================================
# CONFIGURATION
# =====================================================================

ACR_HOST = os.getenv("ACR_HOST", "identify-us-west-2.acrcloud.com").strip()
ACR_ACCESS_KEY = os.getenv("ACR_ACCESS_KEY", "").strip()
ACR_ACCESS_SECRET = os.getenv("ACR_ACCESS_SECRET", "").strip()
ACR_TIMEOUT_SECONDS = float(os.getenv("ACR_TIMEOUT_SECONDS", "9"))

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_TURBO_MODEL = os.getenv("GROQ_TURBO_MODEL", "whisper-large-v3-turbo").strip()
GROQ_ACCURACY_MODEL = os.getenv("GROQ_ACCURACY_MODEL", "whisper-large-v3").strip()
GROQ_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS = float(
    os.getenv("GROQ_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS", "5")
)
GROQ_TIMEOUT_SECONDS = float(os.getenv("GROQ_TIMEOUT_SECONDS", "10"))
groq_client = Groq(api_key=GROQ_API_KEY, timeout=GROQ_TIMEOUT_SECONDS, max_retries=0) if GROQ_API_KEY else None

# A 429 on one Whisper model should not make Reczt repeatedly hammer that same
# model while its quota is still cooling down. The other Whisper model can still
# be tried because Groq publishes separate model limits.
_groq_rate_limit_lock = threading.Lock()
_groq_rate_limit_until: Dict[str, float] = {}

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
GENIUS_ACCESS_TOKEN = os.getenv("GENIUS_ACCESS_TOKEN", "").strip()

# Optional comma-separated browser origins. Native iOS/Android requests do not
# require CORS, but this keeps a Flutter web build usable as well.
_cors_env = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
CORS_ALLOW_ORIGINS = ["*"] if _cors_env == "*" else [
    item.strip() for item in _cors_env.split(",") if item.strip()
]

LANGUAGE_TO_MARKET = {
    "en": {"spotify": "US", "apple": "us"},
    "es": {"spotify": "ES", "apple": "es"},
    "fr": {"spotify": "FR", "apple": "fr"},
    "de": {"spotify": "DE", "apple": "de"},
    "it": {"spotify": "IT", "apple": "it"},
    "pt": {"spotify": "BR", "apple": "br"},
    "ja": {"spotify": "JP", "apple": "jp"},
    "ko": {"spotify": "KR", "apple": "kr"},
    "zh": {"spotify": "TW", "apple": "tw"},
    "hi": {"spotify": "IN", "apple": "in"},
    "ru": {"spotify": "US", "apple": "us"},
    "tr": {"spotify": "TR", "apple": "tr"},
    "ar": {"spotify": "SA", "apple": "sa"},
    "nl": {"spotify": "NL", "apple": "nl"},
    "pl": {"spotify": "PL", "apple": "pl"},
}

LANGUAGE_ALIASES = {
    "english": "en", "eng": "en",
    "spanish": "es", "español": "es", "spa": "es",
    "french": "fr", "français": "fr", "fra": "fr", "fre": "fr",
    "german": "de", "deutsch": "de", "deu": "de", "ger": "de",
    "italian": "it", "italiano": "it", "ita": "it",
    "portuguese": "pt", "português": "pt", "por": "pt",
    "japanese": "ja", "日本語": "ja", "jpn": "ja",
    "korean": "ko", "한국어": "ko", "kor": "ko",
    "chinese": "zh", "中文": "zh", "zho": "zh", "chi": "zh",
    "hindi": "hi", "हिन्दी": "hi", "hin": "hi",
    "russian": "ru", "русский": "ru", "rus": "ru",
    "turkish": "tr", "türkçe": "tr", "tur": "tr",
    "arabic": "ar", "العربية": "ar", "ara": "ar",
    "dutch": "nl", "nederlands": "nl", "nld": "nl", "dut": "nl",
    "polish": "pl", "polski": "pl", "pol": "pl",
}

# Short prompts in the same language as the expected audio. Groq recommends
# supplying ISO-639-1 language codes; matching-language prompts help avoid
# steering multilingual transcription back toward English.
GROQ_PROMPTS = {
    "en": "Popular song lyrics being sung. Transcribe the sung words accurately.",
    "es": "Letra de una canción popular cantada. Transcribe con precisión las palabras cantadas.",
    "fr": "Paroles d'une chanson populaire chantée. Transcris précisément les paroles chantées.",
    "de": "Gesungener Text eines bekannten Liedes. Transkribiere die gesungenen Wörter genau.",
    "it": "Testo cantato di una canzone popolare. Trascrivi accuratamente le parole cantate.",
    "pt": "Letra cantada de uma música popular. Transcreva com precisão as palavras cantadas.",
    "ja": "よく知られた曲の歌詞を歌っています。歌われた言葉を正確に文字起こししてください。",
    "ko": "잘 알려진 노래의 가사를 부르고 있습니다. 부른 가사를 정확하게 받아쓰세요.",
    "zh": "正在演唱一首流行歌曲的歌词。请准确转写唱出的歌词。",
    "hi": "एक लोकप्रिय गीत के बोल गाए जा रहे हैं। गाए गए शब्दों को सटीक रूप से लिखें।",
    "ru": "Поются слова популярной песни. Точно расшифруй спетые слова.",
    "tr": "Popüler bir şarkının sözleri söyleniyor. Söylenen sözleri doğru şekilde yazıya dök.",
    "ar": "يتم غناء كلمات أغنية معروفة. انسخ الكلمات المغناة بدقة.",
    "nl": "Er worden songteksten van een bekend lied gezongen. Transcribeer de gezongen woorden nauwkeurig.",
    "pl": "Śpiewany jest tekst popularnej piosenki. Dokładnie przepisz śpiewane słowa.",
}

# Reczt is intentionally conservative about alternate releases. A user who
# sings or hums a familiar song usually wants the canonical/original recording,
# not a karaoke cut, tribute, cover, club mix, workout version, or novelty edit.
# Explicit covers/imitation products are rejected outright; official remixes and
# alternate mixes remain technically eligible but receive a large ranking penalty
# unless we can safely canonicalize them back to the original catalog recording.
BLOCKED_VERSION_PHRASES = (
    "karaoke",
    "karaoke version",
    "sing along",
    "sing-along",
    "tribute",
    "tribute to",
    "tribute band",
    "in the style of",
    "made famous by",
    "as made famous by",
    "originally performed by",
    "sound alike",
    "sound-alike",
    "soundalike",
    "backing track",
    "backing vocals",
    "instrumental version",
    "instrumental cover",
    "cover version",
    "acoustic cover",
    "piano cover",
    "guitar cover",
    "orchestral cover",
    "cover by",
    "workout mix",
    "fitness version",
    "nightcore",
    "8d audio",
)

# Balanced policy: keep obvious karaoke/tribute/imitation products hard-blocked,
# but let ordinary covers/remakes survive as recognition evidence. They can then
# be canonicalized to the original when catalog evidence is strong.
HARD_BLOCKED_VERSION_PHRASES = tuple(
    phrase for phrase in BLOCKED_VERSION_PHRASES
    if "cover" not in phrase and phrase not in {"originally performed by"}
)

SOFT_COVER_PHRASES = (
    "instrumental cover",
    "cover version",
    "acoustic cover",
    "piano cover",
    "guitar cover",
    "orchestral cover",
    "cover by",
    "originally performed by",
)


# These are not hard-blocked because a major artist can legitimately release an
# official remix or alternate version. They are, however, strongly disfavored.
STRONG_DERIVATIVE_PHRASES = (
    "club mix",
    "club remix",
    "dance mix",
    "dance remix",
    "extended mix",
    "extended remix",
    "extended version",
    "dj mix",
    "dj remix",
    "dub mix",
    "dub remix",
    "house mix",
    "house remix",
    "techno mix",
    "techno remix",
    "festival mix",
    "festival remix",
    "vip mix",
    "bootleg",
    "mashup",
    "mash-up",
    "rework",
    "re-edit",
    "re edit",
    "workout mix",
    "fitness version",
    "sped up",
    "speed up",
    "slowed",
    "slowed down",
    "reverb",
    "reverbed",
    "nightcore",
    "8d audio",
)

LOW_PREFERENCE_VERSION_PHRASES = (
    "radio edit",
    "single edit",
    "edit",
    "live",
    "acoustic",
    "demo",
    "alternate take",
    "alternate version",
)

# Version descriptors are removed only for catalog lookup / same-song matching.
# The recognized title itself is preserved until a strong Spotify/Apple catalog
# result confirms that it is safe to map the result back to the canonical track.
_VERSION_WORDS_RE = re.compile(
    r"\b(?:remix|mix|edit|rework|re-edit|version|club|dance|extended|dj|dub|"
    r"house|techno|festival|vip|bootleg|mashup|mash-up|sped\s+up|slowed|"
    r"reverb|nightcore|8d\s+audio|live|acoustic|demo|cover|karaoke)\b",
    re.IGNORECASE,
)

app = FastAPI(title="Reczt Song Recognition Engine", version="3.3")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# =====================================================================
# SMALL HELPERS
# =====================================================================

def normalize_language(value: str) -> str:
    cleaned = (value or "en").strip().casefold()
    if cleaned in LANGUAGE_TO_MARKET:
        return cleaned
    if cleaned in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[cleaned]
    if "-" in cleaned:
        prefix = cleaned.split("-", 1)[0]
        if prefix in LANGUAGE_TO_MARKET:
            return prefix
    return "en"


def parse_bool(value: str) -> bool:
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


def normalize_environment(value: str) -> str:
    cleaned = (value or "quiet").strip().casefold()
    if cleaned in {"outdoor", "outdoors"}:
        return "outdoors"
    if cleaned == "loud":
        return "loud"
    return "quiet"


def normalize_score(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return default
    if score > 1.0:
        score /= 100.0
    return max(0.0, min(score, 1.0))


def positive_cache(maxsize: int, ttl: float = 600.0):
    """Thread-safe bounded TTL cache; never retain empty/failed searches."""
    def decorate(fn):
        cache = OrderedDict()
        lock = threading.Lock()
        @wraps(fn)
        def wrapped(*args):
            now = time.monotonic()
            with lock:
                entry = cache.get(args)
                if entry and entry[0] > now:
                    cache.move_to_end(args)
                    return deepcopy(entry[1])
                cache.pop(args, None)
            result = fn(*args)
            if result and (not isinstance(result, dict) or result.get("title")):
                with lock:
                    cache[args] = (time.monotonic() + ttl, deepcopy(result))
                    cache.move_to_end(args)
                    while len(cache) > maxsize:
                        cache.popitem(last=False)
            return result
        return wrapped
    return decorate


# UTF-8 bytes wrongly decoded as Latin-1/Windows-1252, before normalization.
_MOJIBAKE = re.compile(r"[\u0080-\u009f\ufffd]|[ÃÂÅÐÑ][\u0080-\u00bf]|[ãåæçéè][\u0080-\u00bf\u2010-\u203a]")


def repair_metadata(value: Any) -> str:
    raw = str(value or "")
    for _ in range(2):
        if not _MOJIBAKE.search(raw):
            break
        for codec in ("latin-1", "cp1252"):
            try:
                repaired = raw.encode(codec).decode("utf-8")
            except UnicodeError:
                continue
            if repaired != raw and len(_MOJIBAKE.findall(repaired)) < len(_MOJIBAKE.findall(raw)):
                raw = repaired
                break
        else:
            break
    return raw.strip()


def clean_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", repair_metadata(value)).casefold()
    normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
    return re.sub(r"\s+", " ", normalized).strip()



def sanitize_artist_name(value: Any) -> str:
    """Return a display-safe artist name without damaging legitimate scripts.

    Catalogs occasionally return control characters, replacement glyphs, or
    line-drawing garbage. Preserve real punctuation and all Unicode letters,
    marks, and numbers, but reject values that are mostly non-name symbols.
    """
    raw = repair_metadata(value)
    if not raw or _MOJIBAKE.search(raw) or re.search(r"[a-z][ÃÂ][a-z]", raw):
        return ""

    raw = unicodedata.normalize("NFKC", raw)
    cleaned_chars: List[str] = []
    for ch in raw:
        category = unicodedata.category(ch)
        codepoint = ord(ch)

        if ch == "\ufffd":
            continue
        if 0x2500 <= codepoint <= 0x259F:
            # Box drawing/block characters are a strong corruption signal.
            continue
        if category.startswith("C"):
            # Control/format/surrogate/private-use/unassigned.
            continue
        cleaned_chars.append(ch)

    cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip()
    cleaned = cleaned.strip(" \t\r\n|=_~-–—•·…")
    if not cleaned:
        return ""

    # "!!!" is a legitimate artist name and should not be erased.
    if cleaned == "!!!":
        return cleaned

    visible = [ch for ch in cleaned if not ch.isspace()]
    if not visible:
        return ""

    meaningful = [
        ch for ch in visible
        if unicodedata.category(ch)[:1] in {"L", "M", "N"}
    ]
    if not meaningful:
        return ""

    if len(visible) >= 4 and (len(meaningful) / len(visible)) < 0.35:
        return ""

    # Common UTF-8/Latin-1 mojibake markers. A single Ñ/Ð can be legitimate;
    # repeated markers are much more likely to be broken catalog text.

    return cleaned


def artist_name_is_suspicious(value: Any) -> bool:
    """Return True when an artist string looks corrupted rather than like a name.

    This is intentionally more conservative than ``sanitize_artist_name``.  It
    preserves legitimate punctuation-heavy artist names (P!nk, AC/DC, will.i.am,
    Ke$ha, !!!) and non-Latin scripts, while flagging control/mojibake-heavy or
    mostly-symbol strings so catalog metadata can repair them.
    """
    raw = repair_metadata(value)
    if not raw:
        return True
    if raw == "!!!":
        return False

    # Explicit corruption signals seen in malformed provider metadata.
    if _MOJIBAKE.search(raw) or re.search(r"[a-z][ÃÂ][a-z]", raw):
        return True
    if any(0x2500 <= ord(ch) <= 0x259F for ch in raw):
        return True
    if any(unicodedata.category(ch).startswith("C") for ch in raw):
        return True

    cleaned = sanitize_artist_name(raw)
    if not cleaned:
        return True

    visible = [ch for ch in cleaned if not ch.isspace()]
    if not visible:
        return True
    meaningful = [
        ch for ch in visible
        if unicodedata.category(ch)[:1] in {"L", "M", "N"}
    ]
    punctuation_or_symbols = [
        ch for ch in visible
        if unicodedata.category(ch)[:1] in {"P", "S"}
    ]

    # Normal artist punctuation is fine.  A longer value in which symbols rival
    # letters/numbers is much more likely to be provider garbage.
    if len(visible) >= 5:
        meaningful_ratio = len(meaningful) / len(visible)
        symbol_ratio = len(punctuation_or_symbols) / len(visible)
        if meaningful_ratio < 0.40 or symbol_ratio > 0.60:
            return True

    # Repeated unusual glyph runs are another strong corruption signal.
    if re.search(r"[^\w\s.'’&+!/$-]{4,}", cleaned, flags=re.UNICODE):
        return True

    return False


def title_name_is_suspicious(value: Any) -> bool:
    """Flag obviously corrupted display titles without over-policing punctuation."""
    raw = repair_metadata(value)
    if not raw:
        return True
    if _MOJIBAKE.search(raw) or re.search(r"[a-z][ÃÂ][a-z]", raw):
        return True
    if any(0x2500 <= ord(ch) <= 0x259F for ch in raw):
        return True
    if any(unicodedata.category(ch).startswith("C") for ch in raw):
        return True

    visible = [ch for ch in raw if not ch.isspace()]
    meaningful = [
        ch for ch in visible
        if unicodedata.category(ch)[:1] in {"L", "M", "N"}
    ]
    if not visible or not meaningful:
        return True
    if len(visible) >= 5 and (len(meaningful) / len(visible)) < 0.35:
        return True
    if re.search(r"[^\w\s.'’&+!/$()\[\]-]{5,}", raw, flags=re.UNICODE):
        return True
    return False


def fallback_artist_for_title(title: str) -> str:
    normalized = clean_text(title)
    if normalized in {"happy birthday", "happy birthday to you"}:
        return "Traditional"
    return ""


def similarity(a: str, b: str) -> float:
    a_clean, b_clean = clean_text(a), clean_text(b)
    if not a_clean or not b_clean:
        return 0.0
    return SequenceMatcher(None, a_clean, b_clean).ratio()


def candidate_key(title: str, artist: str) -> str:
    return f"{clean_text(title)}|{clean_text(artist)}"


def _combined_version_text(title: str, artist: str = "") -> str:
    return f"{title or ''} {artist or ''}".casefold().strip()


def version_kind(title: str, artist: str = "") -> str:
    """Classify release/version text for ranking and canonicalization."""
    title_text = repair_metadata(title).casefold().strip()
    # Track-level compilation/medley labels, NOT an ordinary compilation album.
    if re.search(r"\b(?:medley|megamix|mega mix|mash[ -]?up)\b|^best of (?:19|20)\d{2}\b|^(?:top|greatest) (?:pop |dance )?hits(?: of (?:19|20)\d{2})?$", title_text):
        return "blocked_cover_or_novelty"
    combined = _combined_version_text(title, artist)

    # Tribute/cover branding is often placed in the artist field, so the hard
    # reject scans title + artist. Remix/live descriptors, however, are evaluated
    # on the title only so an artist name cannot accidentally trigger them.
    if any(phrase in combined for phrase in HARD_BLOCKED_VERSION_PHRASES):
        return "blocked_cover_or_novelty"

    if any(phrase in combined for phrase in SOFT_COVER_PHRASES) or re.search(
        r"(?:\(|\[|\-|–|—|:)\s*(?:cover|remake)(?:\s+version)?\b|"
        r"\b(?:cover|remake)\s+version\b",
        title_text,
        flags=re.IGNORECASE,
    ):
        return "cover"

    if any(phrase in title_text for phrase in STRONG_DERIVATIVE_PHRASES):
        if re.search(r"\b(?:club|dance|extended|dj|dub|house|techno|festival|vip)\b", title_text):
            return "club_or_extended_mix"
        if re.search(r"\b(?:bootleg|mashup|mash-up|rework|re-edit|re edit)\b", title_text):
            return "bootleg_or_rework"
        return "novelty_edit"

    if re.search(r"(?:\[|\()\s*mixed\b|\bmixed\s*$", title_text):
        return "alternate_mix_or_edit"
    if re.search(r"\bremix\b", title_text):
        return "remix"

    # Avoid treating an ordinary word such as "mix" as a derivative unless it
    # appears in a common release-descriptor position or next to a qualifier.
    if re.search(
        r"(?:\(|\[|\-|–|—|:)\s*[^\]\)]{0,35}\b(?:mix|edit)\b|"
        r"\b(?:radio|single|original|album)\s+(?:mix|edit)\b",
        title_text,
        flags=re.IGNORECASE,
    ):
        return "alternate_mix_or_edit"

    if re.search(r"(?:[\[(]|\s[-–—:]\s)\s*live\b|\blive (?:at|from|version)\b|\blive\s*$", title_text):
        return "live"
    if re.search(r"(?:[\[(]|\s[-–—:]\s)\s*acoustic\b|\bacoustic version\b|\bacoustic\s*$", title_text):
        return "acoustic"
    if re.search(r"\bdemo\b|\balternate\s+(?:take|version)\b", title_text):
        return "alternate"

    return "canonical"


def strip_version_descriptors(title: str) -> str:
    """Return a conservative base title for canonical catalog lookup.

    Parenthetical/bracketed/trailing segments are removed only when they contain
    obvious version words. This keeps legitimate punctuation and subtitles that
    are part of the actual song title.
    """
    value = (title or "").strip()
    if not value:
        return value

    def remove_bracketed(match: re.Match) -> str:
        content = match.group(0)
        return "" if _VERSION_WORDS_RE.search(content) else content

    value = re.sub(r"\([^)]*\)|\[[^\]]*\]", remove_bracketed, value)
    value = re.sub(r"\s*[\[(]\s*mixed\b[^\])]*[\])]?$", "", value, flags=re.I)

    # Remove a trailing release descriptor after a separator, but only when that
    # suffix actually contains a version keyword.
    parts = re.split(r"\s+[\-–—:]\s+", value)
    while len(parts) > 1 and _VERSION_WORDS_RE.search(parts[-1] or ""):
        parts.pop()
    value = " - ".join(parts)

    # Handle simple suffixes such as "Song Remix" or "Song Club Mix" when no
    # punctuation separates the descriptor.
    value = re.sub(
        r"\s+(?:club\s+mix|club\s+remix|dance\s+mix|dance\s+remix|"
        r"extended\s+mix|extended\s+remix|dj\s+mix|dj\s+remix|dub\s+mix|"
        r"house\s+mix|festival\s+mix|radio\s+edit|single\s+edit|remix)\s*$",
        "",
        value,
        flags=re.IGNORECASE,
    )

    value = re.sub(r"\s+", " ", value).strip(" -–—:()[]")
    return value or (title or "").strip()


def is_unwanted_version(title: str, artist: str) -> bool:
    return version_kind(title, artist) == "blocked_cover_or_novelty"


def version_preference_penalty(
    title: str,
    artist: str,
    *,
    popularity: float = 0.0,
) -> float:
    """Strongly prefer canonical studio releases.

    Popularity can soften a penalty slightly for a major official alternate
    release, but it no longer lets a club/remix version nearly tie the original.
    """
    kind = version_kind(title, artist)
    popularity = max(0.0, min(float(popularity or 0.0), 1.0))

    if kind == "blocked_cover_or_novelty":
        return 1.0
    if kind == "cover":
        # Prefer a confirmed original, but do not throw away a useful recognition
        # result just because a provider labels it as a cover.
        return 0.06 if popularity >= 0.70 else 0.09
    if kind == "club_or_extended_mix":
        return 0.30 if popularity >= 0.75 else 0.36 if popularity >= 0.50 else 0.42
    if kind == "bootleg_or_rework":
        return 0.34 if popularity >= 0.70 else 0.43
    if kind == "novelty_edit":
        return 0.36 if popularity >= 0.70 else 0.44
    if kind == "remix":
        return 0.24 if popularity >= 0.75 else 0.31 if popularity >= 0.50 else 0.38
    if kind == "alternate_mix_or_edit":
        return 0.16 if popularity >= 0.70 else 0.23
    if kind == "live":
        return 0.08 if popularity >= 0.70 else 0.14
    if kind == "acoustic":
        return 0.06 if popularity >= 0.70 else 0.11
    if kind == "alternate":
        return 0.10 if popularity >= 0.70 else 0.16
    return 0.0


def _song_identity_title(title: str) -> str:
    """Normalize title text only for deciding whether two candidates are the same song.

    Featured-artist credits are metadata rather than song identity. Keep the original
    displayed/catalog title untouched, but ignore forms such as "(feat. Artist)",
    "[ft. Artist]", and trailing "feat. Artist" during same-title comparison.
    """
    value = strip_version_descriptors(title)
    if not value:
        return value

    # ``strip_version_descriptors`` intentionally preserves feature credits, but
    # its final punctuation cleanup may remove only the closing bracket. Match
    # both normal bracketed forms and that harmless half-bracketed intermediate.
    value = re.sub(
        r"\s*(?:[-–—:]\s*)?(?:[\(\[]\s*)?"
        r"(?:feat(?:uring)?\.?|ft\.?)\s+.+$",
        "",
        value,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", value).strip(" -–—:()[]") or value.strip()


def _same_song_base_title(first_title: str, second_title: str) -> float:
    """Similarity of underlying song titles for same-song disambiguation."""
    return similarity(
        _song_identity_title(first_title),
        _song_identity_title(second_title),
    )


def _artist_similarity(first_artist: str, second_artist: str) -> float:
    if not first_artist or not second_artist:
        return 0.0
    return similarity(first_artist, second_artist)

def extract_artist(item: Dict[str, Any]) -> str:
    artist = sanitize_artist_name(item.get("artist"))
    if artist:
        return artist
    artists = item.get("artists")
    if isinstance(artists, list) and artists:
        first = artists[0]
        if isinstance(first, dict):
            return sanitize_artist_name(first.get("name"))
        return sanitize_artist_name(first)
    return ""


def extract_language(item: Dict[str, Any]) -> str:
    language = item.get("language")
    if isinstance(language, list) and language:
        language = language[0]
    if not language:
        return ""
    value = str(language).strip()
    lowered = value.casefold()
    if lowered in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[lowered]
    if lowered in LANGUAGE_TO_MARKET:
        return lowered
    return value


# =====================================================================
# AUDIO PREPROCESSING
# =====================================================================

def _silence_threshold_db(environment: str) -> float:
    return {"quiet": -46.0, "loud": -36.0, "outdoors": -38.0}.get(environment, -42.0)


def trim_pcm_wav_silence(input_path: str, output_path: str, environment: str) -> None:
    """Trim leading/trailing silence from the mono PCM WAV produced by Reczt.

    This intentionally uses only Python's standard library so Render does not
    need pydub/ffmpeg. If the upload is not 16-bit PCM WAV, it falls back to an
    unchanged copy rather than risking destructive conversion.
    """
    try:
        with wave.open(input_path, "rb") as source:
            channels = source.getnchannels()
            sample_width = source.getsampwidth()
            frame_rate = source.getframerate()
            frame_count = source.getnframes()
            compression = source.getcomptype()
            frames = source.readframes(frame_count)

        if compression != "NONE" or sample_width != 2 or channels < 1 or frame_rate <= 0:
            shutil.copyfile(input_path, output_path)
            return

        samples = array("h")
        samples.frombytes(frames)
        if not samples:
            shutil.copyfile(input_path, output_path)
            return

        chunk_frames = max(1, int(frame_rate * 0.02))  # 20 ms
        threshold_amplitude = 32767.0 * (10.0 ** (_silence_threshold_db(environment) / 20.0))
        total_frames = len(samples) // channels
        active_ranges: List[Tuple[int, int]] = []

        for start_frame in range(0, total_frames, chunk_frames):
            end_frame = min(total_frames, start_frame + chunk_frames)
            start_sample = start_frame * channels
            end_sample = end_frame * channels
            chunk = samples[start_sample:end_sample]
            if not chunk:
                continue
            rms = math.sqrt(sum(int(v) * int(v) for v in chunk) / len(chunk))
            if rms >= threshold_amplitude:
                active_ranges.append((start_frame, end_frame))

        if not active_ranges:
            shutil.copyfile(input_path, output_path)
            return

        padding_frames = int(frame_rate * 0.22)
        start_frame = max(0, active_ranges[0][0] - padding_frames)
        end_frame = min(total_frames, active_ranges[-1][1] + padding_frames)

        # Keep at least one second. Very short clips are less useful to either
        # ACRCloud or Whisper, so do not over-trim them.
        if end_frame - start_frame < frame_rate:
            shutil.copyfile(input_path, output_path)
            return

        trimmed = samples[start_frame * channels:end_frame * channels]
        with wave.open(output_path, "wb") as target:
            target.setnchannels(channels)
            target.setsampwidth(sample_width)
            target.setframerate(frame_rate)
            target.setcomptype("NONE", "not compressed")
            target.writeframes(trimmed.tobytes())
    except Exception as exc:
        print(f"[AUDIO TRIM WARNING] {exc}; using original audio")
        shutil.copyfile(input_path, output_path)


def wav_duration_seconds(path: str) -> float:
    """Return PCM WAV duration, or 0.0 when the file cannot be inspected."""
    try:
        with wave.open(path, "rb") as source:
            rate = source.getframerate()
            frames = source.getnframes()
        if rate <= 0:
            return 0.0
        return max(0.0, frames / float(rate))
    except Exception:
        return 0.0


def extract_pcm_wav_segment(
    input_path: str,
    output_path: str,
    start_seconds: float,
    duration_seconds: float,
) -> bool:
    """Write a time slice of a PCM WAV without introducing another codec/DSP.

    Recognition windows are intentionally cut losslessly from the uploaded WAV.
    If the file is not a readable PCM WAV, return False and keep the full-file
    recognition path available.
    """
    try:
        with wave.open(input_path, "rb") as source:
            channels = source.getnchannels()
            sample_width = source.getsampwidth()
            frame_rate = source.getframerate()
            frame_count = source.getnframes()
            compression = source.getcomptype()

            if (
                compression != "NONE"
                or channels < 1
                or sample_width < 1
                or frame_rate <= 0
                or frame_count <= 0
            ):
                return False

            start_frame = max(0, min(frame_count, int(start_seconds * frame_rate)))
            wanted_frames = max(1, int(duration_seconds * frame_rate))
            end_frame = min(frame_count, start_frame + wanted_frames)
            if end_frame <= start_frame:
                return False

            source.setpos(start_frame)
            frames = source.readframes(end_frame - start_frame)

        if not frames:
            return False

        with wave.open(output_path, "wb") as target:
            target.setnchannels(channels)
            target.setsampwidth(sample_width)
            target.setframerate(frame_rate)
            target.setcomptype("NONE", "not compressed")
            target.writeframes(frames)
        return True
    except Exception as exc:
        print(f"[AUDIO WINDOW WARNING] {type(exc).__name__}")
        return False


def _meaningfully_different_files(first: str, second: str) -> bool:
    """Avoid duplicate ACR calls when silence trimming did not change the clip."""
    try:
        first_size = os.path.getsize(first)
        second_size = os.path.getsize(second)
        if first_size <= 0 or second_size <= 0:
            return False
        size_delta = abs(first_size - second_size) / max(first_size, second_size)
        return size_delta >= 0.025
    except OSError:
        return False


def build_acr_audio_passes(
    raw_path: str,
    processed_path: str,
    temp_dir: str,
) -> List[Tuple[str, str]]:
    """Build complementary full-clip and overlapping-window ACR inputs.

    The same singing attempt is examined several ways:
    - silence-trimmed full clip
    - raw full clip when trimming materially changed it
    - overlapping 8-second slices for 10-12 second recordings

    This gives Reczt consensus evidence without making the user sing repeatedly.
    """
    passes: List[Tuple[str, str]] = [("trimmed_full", processed_path)]

    if _meaningfully_different_files(raw_path, processed_path):
        passes.append(("raw_full", raw_path))

    duration = wav_duration_seconds(processed_path)

    # Even an 8-second Quiet clip gets two complementary 6-second windows.
    # Longer Loud/Outdoor clips use 8-second windows.
    if duration >= 7.25:
        window = 6.0 if duration < 9.25 else 8.0
        last_start = max(0.0, duration - window)
        starts = [0.0, last_start]

        # Add a center view only when the raw-vs-trimmed comparison did not
        # already consume our fourth provider call.
        if len(passes) < 2 and last_start >= 1.5:
            starts.insert(1, last_start / 2.0)

        unique_starts: List[float] = []
        for start in starts:
            rounded = round(start, 2)
            if all(abs(rounded - prior) >= 0.35 for prior in unique_starts):
                unique_starts.append(rounded)

        for index, start in enumerate(unique_starts):
            if len(passes) >= 4:
                break
            segment_path = os.path.join(
                temp_dir,
                f"acr_window_{index}_{int(start * 1000)}.wav",
            )
            if extract_pcm_wav_segment(
                processed_path,
                segment_path,
                start,
                window,
            ):
                passes.append((f"window_{start:.2f}", segment_path))

    # Four concurrent ACR calls is a deliberate quality/latency/cost ceiling.
    return passes[:4]


def _source_family(source: str) -> str:
    source = (source or "").casefold()
    if "acrcloud" in source:
        return "acrcloud"
    if "genius" in source or "groq" in source:
        return "lyrics"
    return source or "unknown"


def _candidate_match_strength(
    first: Dict[str, Any],
    second: Dict[str, Any],
) -> float:
    """Fuzzy same-song matching across providers and release variants.

    ACRCloud may name a remix while Genius/Spotify names the canonical track.
    If the base title and primary artist strongly agree, treat those as evidence
    for the same underlying song; merge logic will keep the cleaner release name.
    Covers by a different artist remain separate.
    """
    first_title = str(first.get("title") or "")
    second_title = str(second.get("title") or "")
    if not _playback_title_matches(first_title, second_title):
        return 0.0
    first_artist = str(first.get("artist") or "") or fallback_artist_for_title(first_title)
    second_artist = str(second.get("artist") or "") or fallback_artist_for_title(second_title)
    if not first_artist or not second_artist:
        return 0.0
    return 1.0 if _playback_artist_matches(first_artist, [second_artist]) else 0.0

# =====================================================================
# ACRCLOUD
# =====================================================================

def acrcloud_configured() -> bool:
    return bool(ACR_HOST and ACR_ACCESS_KEY and ACR_ACCESS_SECRET)


def generate_acr_signature() -> Dict[str, str]:
    http_method = "POST"
    http_uri = "/v1/identify"
    data_type = "audio"
    signature_version = "1"
    timestamp = str(int(time.time()))
    string_to_sign = (
        f"{http_method}\n{http_uri}\n{ACR_ACCESS_KEY}\n"
        f"{data_type}\n{signature_version}\n{timestamp}"
    )
    signature = base64.b64encode(
        hmac.new(
            ACR_ACCESS_SECRET.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha1,
        ).digest()
    ).decode("utf-8")
    return {
        "access_key": ACR_ACCESS_KEY,
        "data_type": data_type,
        "signature": signature,
        "signature_version": signature_version,
        "timestamp": timestamp,
    }


def recognize_with_acrcloud(audio_path: str) -> Tuple[str, List[Dict[str, Any]]]:
    if not acrcloud_configured():
        return "unavailable", []

    request_data = generate_acr_signature()
    request_data["sample_bytes"] = str(os.path.getsize(audio_path))
    identify_url = f"https://{ACR_HOST}/v1/identify"

    try:
        with open(audio_path, "rb") as audio_file:
            response = requests.post(
                identify_url,
                data=request_data,
                files={"sample": ("reczt.wav", audio_file, "audio/wav")},
                timeout=(4, ACR_TIMEOUT_SECONDS),
            )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        print(f"[ACRCLOUD ERROR] type={type(exc).__name__} status={getattr(getattr(exc, 'response', None), 'status_code', None)}")
        return "error", []

    status_code = payload.get("status", {}).get("code", -1)
    if status_code == 3003:
        print("[ACRCLOUD QUOTA] requests limit exceeded")
        return "quota_exceeded", []
    if status_code != 0:
        print(f"[ACRCLOUD STATUS] code={status_code}")
        if status_code == 1001:
            return "no_match", []
        if status_code in (3001, 3014):
            return "auth_error", []
        if status_code == 3015:
            return "rate_limited", []
        return "error", []

    metadata = payload.get("metadata") or {}
    if metadata.get("humming"):
        kind = "humming"
        raw_items = metadata.get("humming") or []
    else:
        kind = "music"
        raw_items = metadata.get("music") or []

    candidates: List[Dict[str, Any]] = []
    for index, item in enumerate(raw_items[:5]):
        if not isinstance(item, dict):
            continue
        title = repair_metadata(item.get("title") or item.get("name"))
        artist = extract_artist(item)
        if not title or title_name_is_suspicious(title) or is_unwanted_version(title, artist):
            continue

        default_score = 0.55 if kind == "humming" else 0.88
        confidence = normalize_score(item.get("score"), default=default_score)
        candidate = {
            "title": title,
            "artist": artist,
            "confidence": confidence,
            "score": confidence,
            "language": extract_language(item),
            "source": f"acrcloud_{kind}",
            "recognition_type": kind,
            "acrcloud_rank": index + 1,
        }

        for optional_key in ("genres", "album", "external_metadata", "acrid", "release_date"):
            if optional_key in item:
                candidate[optional_key] = item[optional_key]
        candidates.append(candidate)

    candidates.sort(key=lambda c: c.get("confidence") or 0.0, reverse=True)
    return kind, candidates


def _aggregate_acr_pass_results(
    pass_results: List[Tuple[str, str, List[Dict[str, Any]]]],
) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
    """Aggregate ACR pass evidence using the existing confidence/vote formulas."""
    aggregated: List[Dict[str, Any]] = []
    kinds: Dict[str, int] = {}

    for label, kind, candidates in pass_results:
        if candidates:
            kinds[kind] = kinds.get(kind, 0) + 1

        # A lower-ranked result can still be useful consensus evidence, but cap
        # each pass so one noisy response cannot overwhelm the vote.
        for candidate in candidates[:4]:
            incoming = dict(candidate)
            incoming_conf = float(incoming.get("confidence") or 0.0)

            matched: Optional[Dict[str, Any]] = None
            best_strength = 0.0
            for current in aggregated:
                strength = _candidate_match_strength(current, incoming)
                if strength > best_strength:
                    best_strength = strength
                    matched = current

            if matched is None or best_strength <= 0.0:
                incoming["acr_pass_votes"] = 1
                incoming["acr_pass_labels"] = [label]
                incoming["acr_confidence_sum"] = incoming_conf
                incoming["acr_max_confidence"] = incoming_conf
                aggregated.append(incoming)
                continue

            labels = list(matched.get("acr_pass_labels") or [])
            if label not in labels:
                labels.append(label)
                matched["acr_pass_votes"] = int(
                    matched.get("acr_pass_votes") or 1
                ) + 1
                matched["acr_confidence_sum"] = float(
                    matched.get("acr_confidence_sum") or 0.0
                ) + incoming_conf

            matched["acr_pass_labels"] = labels
            matched["acr_max_confidence"] = max(
                float(matched.get("acr_max_confidence") or 0.0),
                incoming_conf,
            )

            # Preserve metadata from the strongest pass.
            if incoming_conf > float(matched.get("confidence") or 0.0):
                protected = {
                    "acr_pass_votes": matched.get("acr_pass_votes"),
                    "acr_pass_labels": matched.get("acr_pass_labels"),
                    "acr_confidence_sum": matched.get("acr_confidence_sum"),
                    "acr_max_confidence": matched.get("acr_max_confidence"),
                }
                matched.update(incoming)
                matched.update(protected)
            else:
                for key, value in incoming.items():
                    if not matched.get(key) and value:
                        matched[key] = value

    passes_attempted = len(pass_results)
    for candidate in aggregated:
        votes = int(candidate.get("acr_pass_votes") or 1)
        max_conf = float(
            candidate.get("acr_max_confidence")
            or candidate.get("confidence")
            or 0.0
        )
        mean_conf = float(candidate.get("acr_confidence_sum") or max_conf) / max(
            1,
            votes,
        )

        # Repeatability is evidence, but the provider's actual confidence remains
        # dominant. This avoids turning several mediocre guesses into certainty.
        vote_bonus = min(0.11, 0.035 * max(0, votes - 1))
        consistency_bonus = 0.02 if votes >= 2 and mean_conf >= 0.55 else 0.0
        confidence = min(0.98, max_conf + vote_bonus + consistency_bonus)
        candidate["confidence"] = round(confidence, 4)
        candidate["score"] = candidate["confidence"]
        candidate["acr_mean_confidence"] = round(mean_conf, 4)
        candidate["acr_passes_attempted"] = passes_attempted
        candidate["source"] = f"{candidate.get('source', 'acrcloud')}+multipass"

    aggregated.sort(
        key=lambda c: (
            float(c.get("confidence") or 0.0),
            int(c.get("acr_pass_votes") or 1),
        ),
        reverse=True,
    )

    dominant_kind = "no_match"
    if kinds:
        dominant_kind = max(kinds, key=kinds.get)
    if aggregated:
        dominant_kind = str(
            aggregated[0].get("recognition_type")
            or dominant_kind
        )

    meta = {
        "passes_attempted": passes_attempted,
        "passes_with_candidates": sum(1 for _, _, c in pass_results if c),
        "top_votes": int(aggregated[0].get("acr_pass_votes") or 0)
        if aggregated
        else 0,
        "top_mean_confidence": float(
            aggregated[0].get("acr_mean_confidence") or 0.0
        )
        if aggregated
        else 0.0,
    }
    return dominant_kind, aggregated, meta


def recognize_with_acrcloud_consensus(
    raw_path: str,
    processed_path: str,
    temp_dir: str,
    environment: str,
) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
    """Run ACR passes adaptively, stopping as soon as existing rules are decisive.

    The confidence thresholds, vote bonuses, and candidate scoring are unchanged.
    Strong results commonly use one provider request; harder cases can use up to
    the existing four-call ceiling. ACR quota exhaustion stops additional calls.
    """
    passes = build_acr_audio_passes(raw_path, processed_path, temp_dir)
    pass_results: List[Tuple[str, str, List[Dict[str, Any]]]] = []

    if not acrcloud_configured():
        return "unavailable", [], {
            "passes_attempted": 0,
            "passes_with_candidates": 0,
            "top_votes": 0,
            "quota_exceeded": False,
        }

    stop_reason = "exhausted"
    quota_exceeded = False

    for label, path in passes:
        try:
            kind, candidates = recognize_with_acrcloud(path)
        except Exception as exc:
            print(f"[ACR PASS ERROR] label={label} type={type(exc).__name__}")
            continue

        for candidate in candidates:
            candidate["acr_pass_label"] = label
        pass_results.append((label, kind, candidates))

        if kind in {"quota_exceeded", "auth_error", "rate_limited", "error"}:
            quota_exceeded = kind == "quota_exceeded"
            stop_reason = kind
            break

        dominant_kind, aggregated, meta = _aggregate_acr_pass_results(pass_results)
        if acr_result_is_decisive(dominant_kind, aggregated, environment):
            stop_reason = "decisive"
            break

    dominant_kind, aggregated, meta = _aggregate_acr_pass_results(pass_results)
    meta["provider_statuses"] = [kind for _, kind, _ in pass_results]
    meta["quota_exceeded"] = quota_exceeded
    meta["adaptive_stop_reason"] = stop_reason
    print(
        f"[ACR MULTIPASS] passes={meta['passes_attempted']} "
        f"candidate_passes={meta['passes_with_candidates']} "
        f"top_votes={meta['top_votes']} environment={environment} "
        f"stop={stop_reason}"
    )
    return dominant_kind, aggregated, meta


def acr_result_is_decisive(
    kind: str,
    candidates: List[Dict[str, Any]],
    environment: str,
) -> bool:
    if not candidates:
        return False

    top_candidate = candidates[0]
    top = float(top_candidate.get("confidence") or 0.0)
    second = (
        float(candidates[1].get("confidence") or 0.0)
        if len(candidates) > 1
        else None
    )
    votes = int(top_candidate.get("acr_pass_votes") or 1)
    passes = int(top_candidate.get("acr_passes_attempted") or 1)
    noise_adjustment = 0.025 if environment in {"loud", "outdoors"} else 0.0

    top_title = str(top_candidate.get("title") or "")
    top_artist = str(top_candidate.get("artist") or "")
    top_variant_penalty = version_preference_penalty(
        top_title,
        top_artist,
        popularity=0.0,
    )

    if title_name_is_suspicious(top_title) or artist_name_is_suspicious(top_artist):
        return False
    if top_variant_penalty >= 0.045:
        return False

    # Multi-pass agreement is more important than a single provider score.
    if passes >= 2 and votes < 2 and top < 0.93:
        return False

    if kind == "music":
        threshold = 0.84 + noise_adjustment
    else:
        threshold = 0.73 + noise_adjustment

    if top < threshold:
        return False

    if second is None:
        return votes >= 2 or top >= 0.91

    gap = top - second
    return gap >= 0.075 or top >= 0.93


# =====================================================================
# GROQ + GENIUS LYRIC FALLBACK
# =====================================================================

def _groq_exception_status_code(exc: Exception) -> Optional[int]:
    """Best-effort HTTP status extraction without depending on one SDK version."""
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code

    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None)
    if isinstance(response_status, int):
        return response_status

    # Last-resort compatibility for older/newer SDK exception text.
    match = re.search(r"\b(4\d\d|5\d\d)\b", str(exc))
    return int(match.group(1)) if match else None


def _groq_retry_after_seconds(exc: Exception) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    raw = None
    try:
        raw = headers.get("retry-after")
    except Exception:
        raw = None

    if raw is not None:
        try:
            return max(0.5, float(raw))
        except (TypeError, ValueError):
            pass

    return max(0.5, GROQ_RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS)


def _groq_model_in_cooldown(model: str) -> Tuple[bool, float]:
    now = time.time()
    with _groq_rate_limit_lock:
        until = float(_groq_rate_limit_until.get(model, 0.0) or 0.0)
        if until <= now:
            _groq_rate_limit_until.pop(model, None)
            return False, 0.0
        return True, max(0.0, until - now)


def _mark_groq_model_rate_limited(model: str, retry_after: float) -> None:
    until = time.time() + max(0.5, retry_after)
    with _groq_rate_limit_lock:
        previous = float(_groq_rate_limit_until.get(model, 0.0) or 0.0)
        _groq_rate_limit_until[model] = max(previous, until)


def transcribe_with_groq(
    audio_path: str,
    language: str,
    model: str,
) -> Dict[str, Any]:
    """Transcribe once and return status metadata instead of hiding 429s.

    The old function returned an empty string for every Groq failure, which made
    a quota error indistinguishable from a genuinely unusable transcription.
    Reczt can now immediately fall through to the other Whisper model when one
    model is rate-limited.
    """
    if not groq_client:
        return {
            "text": "",
            "status": "unavailable",
            "model": model,
            "retry_after": 0.0,
        }

    cooling_down, seconds_left = _groq_model_in_cooldown(model)
    if cooling_down:
        print(
            f"[GROQ COOLDOWN {model}] remaining_seconds={seconds_left:.1f}"
        )
        return {
            "text": "",
            "status": "rate_limited",
            "model": model,
            "retry_after": seconds_left,
        }

    try:
        with open(audio_path, "rb") as audio_file:
            transcript = groq_client.audio.transcriptions.create(
                model=model,
                file=audio_file,
                language=language,
                prompt=GROQ_PROMPTS.get(language),
                response_format="json",
                temperature=0.0,
            )

        text = str(getattr(transcript, "text", "") or "").strip()

        # Never log recognized lyrics/user speech.
        print(
            f"[GROQ {model} {language}] "
            f"status=ok transcript_chars={len(text)}"
        )
        return {
            "text": text,
            "status": "ok",
            "model": model,
            "retry_after": 0.0,
        }

    except Exception as exc:
        status_code = _groq_exception_status_code(exc)

        if status_code == 429:
            retry_after = _groq_retry_after_seconds(exc)
            _mark_groq_model_rate_limited(model, retry_after)
            print(
                f"[GROQ RATE LIMIT {model}] "
                f"retry_after_seconds={retry_after:.1f}"
            )
            return {
                "text": "",
                "status": "rate_limited",
                "model": model,
                "retry_after": retry_after,
            }

        # Keep logs content-free, but preserve enough metadata to diagnose
        # provider/server failures.
        print(
            f"[GROQ ERROR {model}] "
            f"status_code={status_code or 'unknown'} "
            f"type={type(exc).__name__}"
        )
        return {
            "text": "",
            "status": "error",
            "model": model,
            "retry_after": 0.0,
        }


def transcript_looks_useful(text: str) -> bool:
    # Whisper may return an unsegmented Japanese/Chinese phrase. Do not require
    # whitespace tokens for scripts in which spaces are not normally used.
    normalized = clean_text(text)
    cjk = re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", normalized)
    if len(cjk) >= 6 and len(cjk) >= len(normalized.replace(" ", "")) * 0.65:
        return len(set(cjk)) / len(cjk) >= 0.30
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    if len(words) < 2 or len(normalized) < 7:
        return False
    normalized_words = [clean_text(w) for w in words if clean_text(w)]
    unique_ratio = len(set(normalized_words)) / max(1, len(normalized_words))
    return unique_ratio >= (0.50 if len(words) <= 3 else 0.28)


def build_lyric_queries(lyrics: str) -> List[str]:
    words = [w for w in lyrics.strip().split() if w]
    if not words:
        return []
    if len(words) == 1 and re.search(r"[\u3040-\u30ff\u3400-\u9fff]", words[0]):
        # Search a bounded full phrase and distinct snippets without splitting
        # combining characters or logging any of the transcript.
        text = words[0]
        return list(dict.fromkeys([text[:32], text[:12], text[-12:]]))[:4]
    if len(words) <= 7:
        return [" ".join(words)]
    # Start with a distinctive longer phrase, then complementary snippets.
    # A four-query ceiling keeps Genius traffic within the existing budget.
    window = 6
    queries = [" ".join(words[:min(11, len(words))]), " ".join(words[-window:])]
    if len(words) >= 12:
        middle = max(0, len(words) // 2 - window // 2)
        queries.append(" ".join(words[middle:middle + window]))
    queries.append(" ".join(words[:window]))
    return list(dict.fromkeys(q for q in queries if q))[:4]


def genius_candidates_from_lyrics(
    lyrics: str,
    language: str,
) -> List[Dict[str, Any]]:
    if not GENIUS_ACCESS_TOKEN or not lyrics.strip():
        return []

    headers = {"Authorization": f"Bearer {GENIUS_ACCESS_TOKEN}"}
    aggregated: Dict[str, Dict[str, Any]] = {}

    queries = build_lyric_queries(lyrics)

    def search_query(
        query_index: int,
        query: str,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        try:
            response = requests.get(
                "https://api.genius.com/search",
                params={"q": query},
                headers=headers,
                timeout=(2.5, 5),
            )
            if response.status_code != 200:
                print(f"[GENIUS SEARCH] status={response.status_code} index={query_index}")
                return query_index, []
            hits = response.json().get("response", {}).get("hits", [])[:7]
            print(f"[GENIUS SEARCH] status=200 index={query_index} hits={len(hits)}")
            return query_index, hits if isinstance(hits, list) else []
        except Exception as exc:
            print(f"[GENIUS ERROR] type={type(exc).__name__}")
            return query_index, []

    query_results: List[Tuple[int, List[Dict[str, Any]]]] = []
    with ThreadPoolExecutor(
        max_workers=min(4, max(1, len(queries)))
    ) as executor:
        futures = [
            executor.submit(search_query, i, q)
            for i, q in enumerate(queries)
        ]
        for future in as_completed(futures):
            query_results.append(future.result())

    for query_index, hits in sorted(query_results):
        seen_hits = set()
        for rank, hit in enumerate(hits):
            result = hit.get("result") or {}
            title = repair_metadata(result.get("title"))
            artist = sanitize_artist_name(
                (result.get("primary_artist") or {}).get("name")
            )
            if not title or title_name_is_suspicious(title) or is_unwanted_version(title, artist):
                continue

            key = str(result.get("id") or candidate_key(title, artist))
            if key in seen_hits:
                continue
            seen_hits.add(key)
            rank_score = 0.66 - (rank * 0.045) - (query_index * 0.015)
            current = aggregated.get(key)
            if current is None:
                aggregated[key] = {
                    "title": title,
                    "artist": artist,
                    "confidence": max(0.44, rank_score),
                    "score": max(0.44, rank_score),
                    "language": language,
                    "source": "groq_genius",
                    "genius_hits": 1,
                }
            else:
                current["genius_hits"] = (
                    int(current.get("genius_hits", 1)) + 1
                )
                # Appearing for more than one independent lyric snippet is much
                # stronger evidence than a single Genius search ranking.
                boosted = (
                    max(current.get("confidence") or 0.0, rank_score) + 0.055
                )
                current["confidence"] = min(0.84, boosted)
                current["score"] = current["confidence"]

    results = list(aggregated.values())
    results.sort(key=lambda c: c.get("confidence") or 0.0, reverse=True)
    return results[:5]


def _lyric_candidates_are_strong(
    candidates: List[Dict[str, Any]],
) -> bool:
    """Decide whether Turbo evidence is good enough to avoid full V3.

    Turbo remains the fast path. Full V3 is used only for weak/ambiguous Turbo
    evidence, which improves accuracy without doubling Groq traffic on every
    recognition.
    """
    if not candidates:
        return False

    top = candidates[0]
    top_score = float(top.get("confidence") or 0.0)
    top_hits = int(top.get("genius_hits") or 1)

    second_score = (
        float(candidates[1].get("confidence") or 0.0)
        if len(candidates) > 1
        else 0.0
    )
    gap = top_score - second_score

    if top_score >= 0.78:
        return True

    return (
        top_score >= 0.70
        and top_hits >= 2
        and (len(candidates) == 1 or gap >= 0.06)
    )


def _merge_groq_candidate_sets(
    first: List[Dict[str, Any]],
    second: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merge Turbo and full-V3 Genius evidence.

    Agreement between the two independent Whisper passes receives a small
    confidence boost while keeping the existing `groq_genius` source name so
    the rest of Reczt's enrichment/ranking code remains backward compatible.
    """
    merged: Dict[str, Dict[str, Any]] = {}

    for model_index, group in enumerate((first, second)):
        for candidate in group:
            title = str(candidate.get("title") or "").strip()
            artist = str(candidate.get("artist") or "").strip()
            if not title:
                continue

            key = candidate_key(title, artist)
            incoming = dict(candidate)

            if key not in merged:
                incoming["groq_model_votes"] = 1
                merged[key] = incoming
                continue

            current = merged[key]
            current_score = float(current.get("confidence") or 0.0)
            incoming_score = float(incoming.get("confidence") or 0.0)
            votes = int(current.get("groq_model_votes") or 1) + 1

            current["groq_model_votes"] = votes
            current["genius_hits"] = max(
                int(current.get("genius_hits") or 1),
                int(incoming.get("genius_hits") or 1),
            )

            # If Turbo and full V3 independently point to the same song, that
            # agreement is more meaningful than either pass alone.
            consensus_score = min(
                0.90,
                max(current_score, incoming_score) + 0.05,
            )
            current["confidence"] = consensus_score
            current["score"] = consensus_score

    results = list(merged.values())
    results.sort(key=lambda c: c.get("confidence") or 0.0, reverse=True)
    return results[:5]


def lyric_fallback_candidates(
    audio_path: str,
    language: str,
    secondary_audio_path: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Turbo-first, accuracy-on-demand, quota-aware lyric evidence.

    The fast transcription uses the silence-trimmed clip. When its evidence is
    weak, full V3 gets a second view of the *raw* upload (when available). This
    is a lightweight A/B check that can recover lyrics altered by trimming or
    device-side processing without exposing transcript text in logs/responses.
    """
    meta: Dict[str, Any] = {
        "attempted_models": [],
        "rate_limited_models": [],
        "all_models_rate_limited": False,
        "used_secondary_audio": False,
        "turbo_useful": False,
        "accuracy_useful": False,
    }

    if not groq_client or not GENIUS_ACCESS_TOKEN:
        return [], meta

    turbo_candidates: List[Dict[str, Any]] = []
    accuracy_candidates: List[Dict[str, Any]] = []

    turbo_result = transcribe_with_groq(
        audio_path,
        language,
        GROQ_TURBO_MODEL,
    )
    meta["attempted_models"].append(GROQ_TURBO_MODEL)

    if turbo_result["status"] == "rate_limited":
        meta["rate_limited_models"].append(GROQ_TURBO_MODEL)
    else:
        turbo_text = str(turbo_result.get("text") or "")
        if transcript_looks_useful(turbo_text):
            meta["turbo_useful"] = True
            turbo_candidates = genius_candidates_from_lyrics(
                turbo_text,
                language,
            )

    if _lyric_candidates_are_strong(turbo_candidates):
        return turbo_candidates, meta

    accuracy_audio_path = audio_path
    if (
        secondary_audio_path
        and secondary_audio_path != audio_path
        and os.path.exists(secondary_audio_path)
        and os.path.getsize(secondary_audio_path) > 0
    ):
        accuracy_audio_path = secondary_audio_path
        meta["used_secondary_audio"] = True

    if GROQ_ACCURACY_MODEL and GROQ_ACCURACY_MODEL != GROQ_TURBO_MODEL:
        accuracy_result = transcribe_with_groq(
            accuracy_audio_path,
            language,
            GROQ_ACCURACY_MODEL,
        )
        meta["attempted_models"].append(GROQ_ACCURACY_MODEL)

        if accuracy_result["status"] == "rate_limited":
            meta["rate_limited_models"].append(GROQ_ACCURACY_MODEL)
        else:
            accuracy_text = str(accuracy_result.get("text") or "")
            if transcript_looks_useful(accuracy_text):
                meta["accuracy_useful"] = True
                accuracy_candidates = genius_candidates_from_lyrics(
                    accuracy_text,
                    language,
                )

    attempted = set(meta["attempted_models"])
    limited = set(meta["rate_limited_models"])
    meta["all_models_rate_limited"] = bool(attempted) and attempted == limited

    if turbo_candidates and accuracy_candidates:
        return (
            _merge_groq_candidate_sets(
                turbo_candidates,
                accuracy_candidates,
            ),
            meta,
        )

    if accuracy_candidates:
        return accuracy_candidates, meta

    return turbo_candidates, meta


# =====================================================================
# SPOTIFY + APPLE MUSIC ENRICHMENT
# =====================================================================

_spotify_token_lock = threading.Lock()
_spotify_token: Optional[str] = None
_spotify_token_expires_at = 0.0


def get_spotify_access_token() -> Optional[str]:
    global _spotify_token, _spotify_token_expires_at
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return None

    with _spotify_token_lock:
        if _spotify_token and time.time() < _spotify_token_expires_at - 60:
            return _spotify_token

        try:
            response = requests.post(
                "https://accounts.spotify.com/api/token",
                auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
                data={"grant_type": "client_credentials"},
                timeout=(2.5, 5),
            )
            if response.status_code != 200:
                print(f"[SPOTIFY AUTH] HTTP {response.status_code}")
                return None
            payload = response.json()
            _spotify_token = payload.get("access_token")
            expires_in = int(payload.get("expires_in") or 3600)
            _spotify_token_expires_at = time.time() + expires_in
            return _spotify_token
        except Exception as exc:
            print(f"[SPOTIFY AUTH ERROR] {exc}")
            return None


def _spotify_track_quality(track: Dict[str, Any], title: str, artist: str) -> float:
    track_title = str(track.get("name") or "")
    track_artist = ""
    artists = track.get("artists") or []
    if artists:
        track_artist = str((artists[0] or {}).get("name") or "")

    requested_base = strip_version_descriptors(title)
    track_base = strip_version_descriptors(track_title)
    title_similarity = similarity(track_base, requested_base)
    artist_similarity = similarity(track_artist, artist) if artist else 0.0
    if artist:
        quality = (
            0.67 * title_similarity
            + 0.33 * artist_similarity
        )
    else:
        quality = title_similarity

    if (title_name_is_suspicious(track_title) or artist_name_is_suspicious(track_artist)
            or not _playback_title_matches(title, track_title)
            or (artist and not _playback_artist_matches(artist, [str(a.get("name") or "") for a in artists if isinstance(a, dict)]))):
        return -1.0
    kind = version_kind(track_title, track_artist)
    penalty = version_preference_penalty(
        track_title,
        track_artist,
        popularity=0.0,
    )
    if penalty >= 1.0:
        return -1.0

    # A clean canonical track gets an explicit bonus when the recognition result
    # contained a derivative suffix. This lets the original beat a club/remix
    # result even when the derivative title is textually closer to the query.
    input_kind = version_kind(title, artist)
    canonical_bonus = 0.0
    if kind == "canonical":
        canonical_bonus += 0.055
        if input_kind != "canonical":
            canonical_bonus += 0.055

    return quality + canonical_bonus - penalty


@positive_cache(maxsize=512)
def spotify_lookup(title: str, artist: str, language: str) -> Dict[str, Any]:
    token = get_spotify_access_token()
    base_title = strip_version_descriptors(title)
    query = f"{base_title} {artist}".strip()
    if not query:
        return {}
    if not token:
        return {
            "spotify_url": f"https://open.spotify.com/search/{requests.utils.quote(query)}",
            "catalog_query_title": base_title,
        }

    market = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["spotify"]
    try:
        response = requests.get(
            "https://api.spotify.com/v1/search",
            params={"q": query, "type": "track", "limit": 10, "market": market},
            headers={"Authorization": f"Bearer {token}"},
            timeout=(2.5, 5),
        )
        if response.status_code != 200:
            print(f"[SPOTIFY SEARCH] status={response.status_code}")
            return {
                "spotify_url": f"https://open.spotify.com/search/{requests.utils.quote(query)}",
                "catalog_query_title": base_title,
            }
        tracks = response.json().get("tracks", {}).get("items", [])
        print(f"[SPOTIFY SEARCH] status=200 hits={len(tracks)}")
    except Exception as exc:
        print(f"[SPOTIFY SEARCH ERROR] type={type(exc).__name__}")
        return {
            "spotify_url": f"https://open.spotify.com/search/{requests.utils.quote(query)}",
            "catalog_query_title": base_title,
        }

    ranked = sorted(
        ((track, _spotify_track_quality(track, title, artist)) for track in tracks),
        key=lambda pair: pair[1],
        reverse=True,
    )
    if not ranked or ranked[0][1] < 0.58:
        return {
            "spotify_url": f"https://open.spotify.com/search/{requests.utils.quote(query)}",
            "catalog_query_title": base_title,
        }

    track, quality = ranked[0]
    artists = track.get("artists") or []
    track_artist = str((artists[0] or {}).get("name") or artist) if artists else artist
    track_title = str(track.get("name") or title)
    external_urls = track.get("external_urls") or {}
    track_id = track.get("id")
    spotify_url = external_urls.get("spotify") or (
        f"spotify:track:{track_id}" if track_id else f"https://open.spotify.com/search/{requests.utils.quote(query)}"
    )
    kind = version_kind(track_title, track_artist)
    return {
        "title": track_title,
        "artist": track_artist,
        "spotify_url": spotify_url,
        "spotify_match_quality": round(quality, 4),
        "spotify_popularity": int(track.get("popularity") or 0),
        "spotify_version_kind": kind,
        "spotify_is_canonical": kind == "canonical",
        "catalog_query_title": base_title,
    }


@positive_cache(maxsize=512)
def apple_lookup(title: str, artist: str, language: str) -> Dict[str, Any]:
    base_title = strip_version_descriptors(title)
    query = f"{base_title} {artist}".strip()
    if not query:
        return {}
    country = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["apple"]

    try:
        response = requests.get(
            "https://itunes.apple.com/search",
            params={"term": query, "entity": "song", "limit": 12, "country": country},
            timeout=(2.5, 5),
        )
        if response.status_code != 200:
            return {}
        results = response.json().get("results", [])
    except Exception as exc:
        print(f"[APPLE LOOKUP ERROR] type={type(exc).__name__}")
        return {}

    def quality(item: Dict[str, Any]) -> float:
        track_title = str(item.get("trackName") or "")
        track_artist = str(item.get("artistName") or "")
        if (is_unwanted_version(track_title, track_artist) or title_name_is_suspicious(track_title)
                or artist_name_is_suspicious(track_artist) or not _playback_title_matches(title, track_title)
                or (artist and not _playback_artist_matches(artist, [track_artist]))):
            return -1.0

        title_score = similarity(
            strip_version_descriptors(track_title),
            base_title,
        )
        artist_score = similarity(track_artist, artist) if artist else 0.0
        base = 0.68 * title_score + 0.32 * artist_score if artist else title_score
        penalty = version_preference_penalty(
            track_title,
            track_artist,
            popularity=0.0,
        )
        canonical_bonus = 0.05 if version_kind(track_title, track_artist) == "canonical" else 0.0
        if version_kind(title, artist) != "canonical" and version_kind(track_title, track_artist) == "canonical":
            canonical_bonus += 0.04
        return base + canonical_bonus - penalty

    ranked = sorted(
        ((item, quality(item)) for item in results),
        key=lambda pair: pair[1],
        reverse=True,
    )
    if not ranked or ranked[0][1] < 0.56:
        return {}

    item, item_quality = ranked[0]
    artwork = str(item.get("artworkUrl100") or "")
    if artwork:
        artwork = artwork.replace("100x100bb", "600x600bb")
    track_title = str(item.get("trackName") or title)
    track_artist = str(item.get("artistName") or artist)
    kind = version_kind(track_title, track_artist)
    return {
        "title": track_title,
        "artist": track_artist,
        "apple_music_url": str(item.get("trackViewUrl") or ""),
        "cover_url": artwork,
        "genre": str(item.get("primaryGenreName") or ""),
        "apple_match_quality": round(item_quality, 4),
        "apple_version_kind": kind,
        "apple_is_canonical": kind == "canonical",
        "catalog_query_title": base_title,
    }


@positive_cache(maxsize=256)
def _spotify_title_only_candidates(title: str, language: str) -> List[Dict[str, Any]]:
    """Exact-title canonical Spotify candidates for vocal disambiguation."""
    token = get_spotify_access_token()
    base_title = strip_version_descriptors(title)
    if not token or not base_title:
        return []
    market = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["spotify"]
    try:
        response = requests.get(
            "https://api.spotify.com/v1/search",
            params={"q": base_title, "type": "track", "limit": 10, "market": market},
            headers={"Authorization": f"Bearer {token}"},
            timeout=(2.5, 5),
        )
        if response.status_code != 200:
            return []
        tracks = response.json().get("tracks", {}).get("items", [])
    except Exception as exc:
        print(f"[SPOTIFY TITLE-ONLY ERROR] {type(exc).__name__}")
        return []

    results: List[Dict[str, Any]] = []
    for rank, track in enumerate(tracks):
        track_title = str(track.get("name") or "").strip()
        artists = track.get("artists") or []
        track_artist = sanitize_artist_name(
            (artists[0] or {}).get("name") if artists else ""
        )
        if not track_title or not track_artist:
            continue
        title_score = _same_song_base_title(track_title, base_title)
        if not _playback_title_matches(base_title, track_title) or artist_name_is_suspicious(track_artist):
            continue
        if version_kind(track_title, track_artist) != "canonical":
            continue
        track_id = str(track.get("id") or "").strip()
        url = str((track.get("external_urls") or {}).get("spotify") or "")
        if not url and track_id:
            url = f"https://open.spotify.com/track/{track_id}"
        album = track.get("album") or {}
        results.append({
            "title": track_title,
            "artist": track_artist,
            "spotify_url": url,
            "spotify_popularity": int(track.get("popularity") or 0),
            "spotify_title_rank": rank,
            "spotify_title_score": round(title_score, 4),
            "release_date": str(album.get("release_date") or ""),
        })
    return results


@positive_cache(maxsize=256)
def _apple_title_only_candidates(title: str, language: str) -> List[Dict[str, Any]]:
    """Exact-title canonical Apple catalog candidates for cross-checking."""
    base_title = strip_version_descriptors(title)
    if not base_title:
        return []
    country = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["apple"]
    try:
        response = requests.get(
            "https://itunes.apple.com/search",
            params={"term": base_title, "entity": "song", "limit": 25, "country": country},
            timeout=(2.5, 5),
        )
        if response.status_code != 200:
            return []
        items = response.json().get("results", [])
    except Exception as exc:
        print(f"[APPLE TITLE-ONLY ERROR] {type(exc).__name__}")
        return []

    results: List[Dict[str, Any]] = []
    for rank, item in enumerate(items):
        track_title = str(item.get("trackName") or "").strip()
        track_artist = sanitize_artist_name(item.get("artistName"))
        if not track_title or not track_artist:
            continue
        title_score = _same_song_base_title(track_title, base_title)
        if not _playback_title_matches(base_title, track_title) or artist_name_is_suspicious(track_artist):
            continue
        if version_kind(track_title, track_artist) != "canonical":
            continue
        artwork = str(item.get("artworkUrl100") or "")
        if artwork:
            artwork = artwork.replace("100x100bb", "600x600bb")
        results.append({
            "title": track_title,
            "artist": track_artist,
            "apple_music_url": str(item.get("trackViewUrl") or ""),
            "cover_url": artwork,
            "genre": str(item.get("primaryGenreName") or ""),
            "apple_title_rank": rank,
            "apple_title_score": round(title_score, 4),
            "release_date": str(item.get("releaseDate") or ""),
        })
    return results


def title_only_catalog_consensus(title: str, language: str) -> Dict[str, Any]:
    """Return a canonical exact-title identity only when Spotify + Apple agree.

    This is intentionally stricter than ordinary enrichment.  It is used to repair
    corrupted artist metadata and to disambiguate singing/humming, where the user
    normally wants the canonical recording rather than an obscure cover.
    """
    if not title:
        return {}
    with ThreadPoolExecutor(max_workers=2) as executor:
        spotify_future = executor.submit(_spotify_title_only_candidates, title, language)
        apple_future = executor.submit(_apple_title_only_candidates, title, language)
        spotify_candidates = spotify_future.result()
        apple_candidates = apple_future.result()

    agreements: List[Dict[str, Any]] = []
    for spotify in spotify_candidates:
        s_artist = str(spotify.get("artist") or "")
        s_title = str(spotify.get("title") or "")
        best_apple: Optional[Dict[str, Any]] = None
        best_artist_score = 0.0
        for apple in apple_candidates:
            a_artist = str(apple.get("artist") or "")
            a_title = str(apple.get("title") or "")
            if not _playback_title_matches(s_title, a_title):
                continue
            artist_score = _artist_similarity(s_artist, a_artist)
            if _playback_artist_matches(s_artist, [a_artist]) and artist_score > best_artist_score:
                best_artist_score = artist_score
                best_apple = apple
        if best_apple is None:
            continue

        popularity = int(spotify.get("spotify_popularity") or 0)
        spotify_rank = int(spotify.get("spotify_title_rank") or 0)
        apple_rank = int(best_apple.get("apple_title_rank") or 0)
        # Popularity is useful for distinguishing an established canonical track
        # from an obscure same-title cover, but cross-catalog rank agreement also
        # matters so popularity never acts alone.
        consensus_score = (
            max(0, 12 - spotify_rank)
            + max(0, 10 - apple_rank)
        )
        merged = dict(spotify)
        merged.update({
            "apple_music_url": best_apple.get("apple_music_url", ""),
            "cover_url": best_apple.get("cover_url", ""),
            "genre": best_apple.get("genre", ""),
            "apple_title_rank": apple_rank,
            "catalog_artist_agreement": round(best_artist_score, 4),
            "catalog_consensus_score": consensus_score,
        })
        agreements.append(merged)

    if not agreements:
        return {}
    agreements.sort(
        key=lambda item: (
            int(item.get("catalog_consensus_score") or 0),
            0,
        ),
        reverse=True,
    )
    unique_artists = {clean_text(a.get("artist", "")) for a in spotify_candidates + apple_candidates}
    return dict(agreements[0], unique_artist_agreement=len(unique_artists) == 1)


def _playback_artist_matches(recognized_artist: str, catalog_artists: List[str]) -> bool:
    """Playback-only artist identity check; never affects recognition scoring."""
    target = clean_text(recognized_artist)
    if not target:
        return False
    for raw_artist in catalog_artists:
        candidate = clean_text(raw_artist)
        if not candidate:
            continue
        if candidate == target:
            return True
        # Allow normal multi-artist credit strings while still rejecting a
        # completely different performer/karaoke artist.
        # Accept explicit collaboration separators, not arbitrary name prefixes.
        for name, full in ((recognized_artist, raw_artist), (raw_artist, recognized_artist)):
            parts = re.split(r"\s+(?:feat\.?|ft\.?|featuring|with|&|and)\s+|,\s*", name, flags=re.I)
            if len(parts) > 1 and clean_text(parts[0]) == clean_text(full):
                return True
    return False


def _playback_title_matches(recognized_title: str, catalog_title: str) -> bool:
    """Playback-only title identity check; never affects recognition scoring."""
    requested = clean_text(_song_identity_title(recognized_title))
    returned = clean_text(_song_identity_title(catalog_title))
    if not requested or not returned:
        return False
    return requested == returned or {requested, returned} == {"happy birthday", "happy birthday to you"}


def _playback_context_is_derivative(
    track_title: str,
    track_artist: str,
    collection_name: str = "",
) -> bool:
    """Reject remix/live/cover context when choosing the final playback URL."""
    if (version_kind(track_title, track_artist) != "canonical"
            or title_name_is_suspicious(track_title) or artist_name_is_suspicious(track_artist)):
        return True
    context = f"{track_title} {collection_name}".casefold()
    derivative_terms = (
        "remix", "club mix", "club remix", "extended mix", "extended remix",
        "dance mix", "dance remix", "dj mix", "dub mix", "bootleg",
        "mashup", "rework", "sped up", "slowed", "reverb", "nightcore",
        "karaoke", "tribute", "cover version", "live lounge", "live at",
        "live from", "acoustic version", "instrumental version",
    )
    return any(term in context for term in derivative_terms)


@positive_cache(maxsize=512)
def spotify_direct_canonical_lookup(
    title: str,
    artist: str,
    language: str,
) -> Dict[str, Any]:
    """Resolve a direct canonical Spotify URL from recognized title + artist.

    This runs after recognition/ranking and never contributes to confidence or
    selection scores. Only successful direct-link resolutions are cached so a
    temporary Spotify/API failure cannot make later attempts reuse an empty result.
    """
    token = get_spotify_access_token()
    base_title = strip_version_descriptors(title).strip()
    artist = (artist or "").strip()
    if not token or not base_title or not artist or title_name_is_suspicious(base_title) or artist_name_is_suspicious(artist):
        return {}

    market = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["spotify"]
    queries = []
    if artist:
        queries.append(f'track:"{base_title}" artist:"{artist}"')
    queries.append(f"{base_title} {artist}".strip())

    seen_ids = set()
    matches: List[Tuple[int, Dict[str, Any]]] = []
    for query in queries:
        try:
            response = requests.get(
                "https://api.spotify.com/v1/search",
                params={"q": query, "type": "track", "limit": 10, "market": market},
                headers={"Authorization": f"Bearer {token}"},
                timeout=(2.5, 5),
            )
            if response.status_code != 200:
                print(f"[SPOTIFY DIRECT LINK] status={response.status_code} market={market}")
                continue
            tracks = response.json().get("tracks", {}).get("items", [])
        except Exception as exc:
            print(f"[SPOTIFY DIRECT LINK ERROR] type={type(exc).__name__}")
            continue

        for track in tracks:
            track_id = str(track.get("id") or "").strip()
            if track_id and track_id in seen_ids:
                continue
            if track_id:
                seen_ids.add(track_id)

            track_title = str(track.get("name") or "").strip()
            artists = track.get("artists") or []
            artist_names = [
                str((item or {}).get("name") or "").strip()
                for item in artists
                if isinstance(item, dict)
            ]
            primary_artist = artist_names[0] if artist_names else artist
            album_name = str((track.get("album") or {}).get("name") or "").strip()

            if _playback_context_is_derivative(track_title, primary_artist, album_name):
                continue
            if not _playback_title_matches(base_title, track_title):
                continue
            if artist and not _playback_artist_matches(artist, artist_names or [primary_artist]):
                continue

            external_urls = track.get("external_urls") or {}
            direct_url = str(external_urls.get("spotify") or "").strip()
            if not direct_url and track_id:
                direct_url = f"https://open.spotify.com/track/{track_id}"
            if not direct_url:
                continue

            popularity = int(track.get("popularity") or 0)
            matches.append((0, {
                "title": track_title,
                "artist": primary_artist,
                "spotify_url": direct_url,
                "spotify_popularity": popularity,
            }))

        if matches:
            break

    if not matches:
        print(
            f"[SPOTIFY DIRECT LINK NO VERIFIED MATCH] "
            f"title={base_title!r} artist={artist!r} market={market}"
        )
        return {}

    matches.sort(key=lambda pair: pair[0], reverse=True)
    result = matches[0][1]
    return result


@positive_cache(maxsize=512)
def apple_direct_canonical_lookup(
    title: str,
    artist: str,
    language: str,
) -> Dict[str, Any]:
    """Resolve a direct canonical Apple Music/iTunes URL from title + artist."""
    base_title = strip_version_descriptors(title).strip()
    artist = (artist or "").strip()
    query = f"{base_title} {artist}".strip()
    if not query or not artist or title_name_is_suspicious(base_title) or artist_name_is_suspicious(artist):
        return {}

    country = LANGUAGE_TO_MARKET.get(language, LANGUAGE_TO_MARKET["en"])["apple"]
    try:
        response = requests.get(
            "https://itunes.apple.com/search",
            params={"term": query, "entity": "song", "limit": 25, "country": country},
            timeout=(2.5, 5),
        )
        if response.status_code != 200:
            return {}
        items = response.json().get("results", [])
    except Exception as exc:
        print(f"[APPLE DIRECT LINK ERROR] {type(exc).__name__}")
        return {}

    matches: List[Dict[str, Any]] = []
    for item in items:
        track_title = str(item.get("trackName") or "").strip()
        track_artist = str(item.get("artistName") or "").strip()
        collection_name = str(item.get("collectionName") or "").strip()
        if _playback_context_is_derivative(track_title, track_artist, collection_name):
            continue
        if not _playback_title_matches(base_title, track_title):
            continue
        if artist and not _playback_artist_matches(artist, [track_artist]):
            continue
        direct_url = str(item.get("trackViewUrl") or "").strip()
        if not direct_url:
            continue
        matches.append({
            "title": track_title,
            "artist": track_artist,
            "apple_music_url": direct_url,
        })

    return matches[0] if matches else {}


def attach_direct_canonical_playback_links(
    candidate: Dict[str, Any],
    language: str,
) -> None:
    """Replace stale provider links with verified title+artist hard links only."""
    title = str(candidate.get("title") or "").strip()
    artist = str(candidate.get("artist") or "").strip()

    # Critical: ACRCloud may expose the exact heard remix ID. Never let that stale
    # URL survive into Auto Play after Reczt has selected a clean title/artist.
    candidate.pop("spotify_url", None)
    candidate.pop("apple_music_url", None)
    candidate["spotify_direct_verified"] = False
    candidate["apple_direct_verified"] = False
    candidate["playback_link_verified"] = False

    if not title:
        return

    with ThreadPoolExecutor(max_workers=2) as executor:
        spotify_future = executor.submit(
            spotify_direct_canonical_lookup, title, artist, language
        )
        apple_future = executor.submit(
            apple_direct_canonical_lookup, title, artist, language
        )
        spotify = spotify_future.result()
        apple = apple_future.result()

    if spotify.get("spotify_url"):
        candidate["spotify_url"] = spotify["spotify_url"]
        candidate["spotify_direct_verified"] = True
        candidate["spotify_direct_popularity"] = int(
            spotify.get("spotify_popularity") or 0
        )
    if apple.get("apple_music_url"):
        candidate["apple_music_url"] = apple["apple_music_url"]
        candidate["apple_direct_verified"] = True

    # If a provider cannot safely resolve a direct canonical track, still give the
    # existing UI a useful provider button by pointing it to a title+artist search.
    # These fallbacks are added ONLY when the verified hard link for that provider
    # is unavailable; they never replace a verified direct track URL.
    search_query = f"{strip_version_descriptors(title)} {artist}".strip()
    if search_query and not candidate.get("spotify_direct_verified"):
        candidate["spotify_url"] = (
            "https://open.spotify.com/search/"
            f"{requests.utils.quote(search_query)}"
        )
        candidate["spotify_search_fallback"] = True
    if search_query and not candidate.get("apple_direct_verified"):
        country = LANGUAGE_TO_MARKET.get(
            language, LANGUAGE_TO_MARKET["en"]
        )["apple"].lower()
        candidate["apple_music_url"] = (
            f"https://music.apple.com/{country}/search?term="
            f"{requests.utils.quote(search_query)}"
        )
        candidate["apple_search_fallback"] = True

    candidate["playback_link_verified"] = bool(
        candidate.get("spotify_direct_verified")
        or candidate.get("apple_direct_verified")
    )

    # Link resolution is intentionally not allowed to rewrite recognized identity.
    if (spotify or apple) and version_kind(title, artist) != "canonical":
        # Do not mark the original as confirmed without updating the identity.
        candidate["playback_link_verified"] = False


def _autoplay_same_title_priority(candidate: Dict[str, Any]) -> Tuple[Any, ...]:
    """Tie-break close same-title Auto Play choices without changing scores.

    Strong recognition evidence remains decisive. When candidates do not have
    strong multipass/cross-provider support separating them, prefer a clean
    canonical Spotify catalog match and its popularity before falling back to
    the existing confidence/selection scores. This helps common originals win
    over obscure same-title lyric-search candidates without hard-coding songs.
    """
    acr_votes = int(candidate.get("acr_pass_votes") or 0)
    evidence_count = int(candidate.get("evidence_count") or 1)
    strong_acr = int(acr_votes >= 2)
    multi_source = int(evidence_count >= 2)
    strong_recognition = int(bool(strong_acr or multi_source))

    spotify_popularity = max(
        int(candidate.get("spotify_direct_popularity") or 0),
        int(candidate.get("spotify_popularity") or 0),
    )
    spotify_quality = float(candidate.get("spotify_match_quality") or 0.0)
    canonical_catalog_match = int(
        version_kind(
            str(candidate.get("title") or ""),
            str(candidate.get("artist") or ""),
        ) == "canonical"
        and spotify_quality >= 0.72
    )

    confidence = float(candidate.get("confidence") or 0.0)
    selection_score = float(
        candidate.get("selection_score")
        if candidate.get("selection_score") is not None
        else confidence
    )
    verified = int(bool(candidate.get("playback_link_verified")))
    return (
        strong_recognition,
        multi_source,
        strong_acr,
        canonical_catalog_match,
        0,
        confidence,
        selection_score,
        verified,
    )



def _is_lyric_only_candidate(candidate: Dict[str, Any]) -> bool:
    """True only when a candidate has lyric/Genius evidence and no ACR evidence."""
    source = str(candidate.get("source") or "").casefold()
    evidence_sources = {
        str(value).casefold()
        for value in (candidate.get("evidence_sources") or [])
        if value
    }
    has_acr = (
        "acrcloud" in source
        or "acrcloud" in evidence_sources
        or int(candidate.get("acr_pass_votes") or 0) > 0
    )
    has_lyrics = (
        "groq" in source
        or "genius" in source
        or "lyrics" in evidence_sources
    )
    return bool(has_lyrics and not has_acr)


def _lyric_original_catalog_priority(candidate: Dict[str, Any]) -> Tuple[Any, ...]:
    """Catalog tiebreaker for same-title lyric-only alternatives.

    This never changes confidence. It is used only when several lyric/Genius
    candidates appear to name the same song and none has fingerprint evidence.
    A strong exact catalog match and the popularity of that specific track are
    better clues to the canonical/original commercial recording than artist fame.
    """
    spotify_quality = float(candidate.get("spotify_match_quality") or 0.0)
    apple_quality = float(candidate.get("apple_match_quality") or 0.0)
    spotify_popularity = int(candidate.get("spotify_popularity") or 0)
    spotify_canonical = int(bool(candidate.get("spotify_is_canonical")))
    apple_canonical = int(bool(candidate.get("apple_is_canonical")))
    exact_catalog = int(
        (spotify_canonical and spotify_quality >= 0.76)
        or (apple_canonical and apple_quality >= 0.76)
    )
    catalog_quality = max(spotify_quality, apple_quality)
    confidence = float(candidate.get("confidence") or 0.0)
    selection_score = float(
        candidate.get("selection_score")
        if candidate.get("selection_score") is not None
        else confidence
    )
    return (
        exact_catalog,
        int(spotify_canonical and apple_canonical),
        catalog_quality,
        int(candidate.get("groq_model_votes") or 0),
        int(candidate.get("genius_hits") or 0),
        confidence,
        selection_score,
    )


def prefer_canonical_lyric_same_title_result(
    candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Promote a canonical/original result for ambiguous lyric-only same-title hits.

    This is deliberately narrow: it only considers alternatives that share the
    same normalized title, are close enough in the existing recognition score to
    be plausible competitors, and have no ACRCloud evidence at all. Any actual
    fingerprint evidence therefore keeps precedence over this catalog tiebreak.
    """
    if len(candidates) < 2:
        return list(candidates)

    ordered = list(candidates)
    top = ordered[0]
    if not _is_lyric_only_candidate(top):
        return ordered

    top_score = float(
        top.get("selection_score")
        if top.get("selection_score") is not None
        else (top.get("confidence") or 0.0)
    )
    group: List[Tuple[int, Dict[str, Any]]] = [(0, top)]

    for index, candidate in enumerate(ordered[1:], start=1):
        if not _is_lyric_only_candidate(candidate) or not _playback_artist_matches(str(top.get("artist") or ""), [str(candidate.get("artist") or "")]):
            continue
        if _same_song_base_title(
            str(top.get("title") or ""),
            str(candidate.get("title") or ""),
        ) < 0.98:
            continue
        candidate_score = float(
            candidate.get("selection_score")
            if candidate.get("selection_score") is not None
            else (candidate.get("confidence") or 0.0)
        )
        # Wider than the normal Auto Play near-tie window because lyric search
        # rankings can vary with which chorus/verse fragment Genius sees first,
        # while still preventing a weak same-title catalog hit from taking over.
        if abs(top_score - candidate_score) <= 0.18:
            group.append((index, candidate))

    if len(group) < 2:
        return ordered

    winner_index, winner = max(
        group,
        key=lambda pair: _lyric_original_catalog_priority(pair[1]),
    )
    if winner_index == 0:
        return ordered

    top_priority = _lyric_original_catalog_priority(top)
    winner_priority = _lyric_original_catalog_priority(winner)
    top_exact, top_pop, top_quality = top_priority[:3]
    win_exact, win_pop, win_quality = winner_priority[:3]

    # Require materially better catalog evidence before overriding the existing
    # lyric ranking. This avoids turning popularity into a general recognition rule.
    materially_better = (
        (win_exact > top_exact)
        or (
            win_exact == top_exact == 1
            and (
                win_pop > top_pop
                or win_quality >= top_quality + 0.08
            )
        )
    )
    if not materially_better:
        return ordered

    ordered.insert(0, ordered.pop(winner_index))
    print(
        "[LYRIC CANONICAL TIEBREAK] "
        f"title={_song_identity_title(str(winner.get('title') or ''))!r} "
        f"artist={str(winner.get('artist') or '')!r}"
    )
    return ordered

def prefer_independently_supported_original(candidates, acr_decisive):
    """For uncertain vocal matches, use actual lyric evidence rather than popularity.

    Never override a decisive clean music fingerprint solely from catalog rankings.
    A same-title alternative needs repeated lyric evidence and both exact catalogs.
    """
    if not candidates:
        return candidates
    top = candidates[0]
    sources = set(top.get("evidence_sources") or [])
    if "lyrics" in sources or int(top.get("acr_pass_votes") or 0) >= 2:
        return candidates
    kind = top.get("version_kind") or version_kind(top.get("title", ""), top.get("artist", ""))
    if acr_decisive and kind == "canonical" and top.get("recognition_type") != "humming":
        return candidates
    for i, c in enumerate(candidates[1:], 1):
        if not _playback_title_matches(top.get("title", ""), c.get("title", "")):
            continue
        if _playback_artist_matches(top.get("artist", ""), [c.get("artist", "")]):
            continue
        if c.get("version_kind") != "canonical" or "lyrics" not in (c.get("evidence_sources") or []):
            continue
        hits = int(c.get("genius_hits") or 0)
        models = int(c.get("groq_model_votes") or 0)
        if hits < 2 or (models < 2 and hits < 3) or float(c.get("confidence") or 0) < 0.76:
            continue
        if not (c.get("spotify_is_canonical") and c.get("apple_is_canonical")):
            continue
        if float(top.get("selection_score") or 0) - float(c.get("selection_score") or 0) > 0.15:
            continue
        print("[ORIGINAL IDENTITY] promoted independently supported lyric candidate")
        return [c] + candidates[:i] + candidates[i+1:]
    return candidates


def collapse_same_title_autoplay_choices(
    candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Collapse close same-title artist alternatives to one Auto Play choice.

    This is presentation/playback disambiguation only. It never rewrites
    confidence or selection_score. Different-song alternatives remain available
    for the existing first/second voice fallback when genuinely ambiguous.
    """
    if len(candidates) < 2:
        return list(candidates)

    remaining = list(candidates)
    output: List[Dict[str, Any]] = []

    while remaining:
        anchor = remaining.pop(0)
        anchor_score = float(
            anchor.get("selection_score")
            if anchor.get("selection_score") is not None
            else (anchor.get("confidence") or 0.0)
        )
        group = [anchor]
        keep: List[Dict[str, Any]] = []

        for candidate in remaining:
            candidate_score = float(
                candidate.get("selection_score")
                if candidate.get("selection_score") is not None
                else (candidate.get("confidence") or 0.0)
            )
            same_base_title = _same_song_base_title(
                str(anchor.get("title") or ""),
                str(candidate.get("title") or ""),
            ) >= 0.98
            close_enough_to_compete = abs(anchor_score - candidate_score) <= 0.10

            if same_base_title and close_enough_to_compete and _playback_artist_matches(str(anchor.get("artist") or ""), [str(candidate.get("artist") or "")]):
                group.append(candidate)
            else:
                keep.append(candidate)

        if len(group) == 1:
            output.append(anchor)
        else:
            winner = max(group, key=_autoplay_same_title_priority)
            output.append(winner)
            print(
                f"[AUTOPLAY SAME TITLE] collapsed={len(group)} "
                f"title={strip_version_descriptors(str(winner.get('title') or ''))!r}"
            )

        remaining = keep

    return output


def enrich_candidate(candidate: Dict[str, Any], language: str) -> Dict[str, Any]:
    enriched = dict(candidate)
    original_title = repair_metadata(enriched.get("title"))
    enriched["title"] = original_title
    original_artist = sanitize_artist_name(enriched.get("artist")) or fallback_artist_for_title(original_title)
    enriched["artist"] = original_artist
    original_kind = version_kind(original_title, original_artist)
    original_penalty = version_preference_penalty(
        original_title,
        original_artist,
        popularity=0.0,
    )

    enriched["recognized_version_kind"] = original_kind
    enriched["recognized_base_title"] = strip_version_descriptors(original_title)

    # Keep ACRCloud's direct Spotify link only as a fallback. It can point to the
    # exact club/remix recording that ACRCloud heard, which is precisely what Reczt
    # should avoid auto-playing when a canonical release can be confirmed.
    acr_spotify_url: Optional[str] = None
    external_metadata = enriched.get("external_metadata")
    if isinstance(external_metadata, dict):
        spotify_meta = external_metadata.get("spotify")
        if isinstance(spotify_meta, dict):
            track = spotify_meta.get("track")
            spotify_id = track.get("id") if isinstance(track, dict) else spotify_meta.get("id")
            if spotify_id:
                acr_spotify_url = f"https://open.spotify.com/track/{spotify_id}"
                enriched["acr_spotify_url"] = acr_spotify_url

    # Search the canonicalized base title in both catalogs. If the provider artist
    # looks corrupted, let the title drive the lookup so clean catalog metadata
    # has a chance to repair the artist instead of searching for the garbage text.
    suspicious_artist = artist_name_is_suspicious(original_artist)
    catalog_lookup_artist = "" if suspicious_artist else original_artist
    with ThreadPoolExecutor(max_workers=2) as executor:
        spotify_future = executor.submit(
            spotify_lookup,
            original_title,
            catalog_lookup_artist,
            language,
        )
        apple_future = executor.submit(
            apple_lookup,
            original_title,
            catalog_lookup_artist,
            language,
        )
        spotify = spotify_future.result()
        apple = apple_future.result()

    spotify_quality = float(spotify.get("spotify_match_quality") or 0.0)
    spotify_popularity = max(
        0.0,
        min(float(spotify.get("spotify_popularity") or 0) / 100.0, 1.0),
    )
    apple_quality = float(apple.get("apple_match_quality") or 0.0)

    # Artist repair / vocal canonicalization uses a separate title-only lookup and
    # requires Spotify + Apple to agree.  Ambient/fingerprint recognition is never
    # rewritten merely because another performer is more popular.
    source_text = str(enriched.get("source") or "").casefold()
    recognition_type = str(enriched.get("recognition_type") or "").casefold()
    vocal_or_lyric_result = (
        recognition_type == "humming"
        or "groq" in source_text
        or "genius" in source_text
        or "lyrics" in source_text
    )
    catalog_consensus: Dict[str, Any] = {}
    if suspicious_artist:
        catalog_consensus = title_only_catalog_consensus(original_title, language)

    if catalog_consensus:
        consensus_artist = sanitize_artist_name(catalog_consensus.get("artist"))
        consensus_title = str(catalog_consensus.get("title") or original_title).strip()
        consensus_popularity = int(catalog_consensus.get("spotify_popularity") or 0)
        current_popularity = int(spotify.get("spotify_popularity") or 0)
        current_artist_matches = bool(
            original_artist
            and consensus_artist
            and _artist_similarity(original_artist, consensus_artist) >= 0.82
        )

        repair_corrupt_artist = bool(
            suspicious_artist
            and consensus_artist
            and _playback_title_matches(original_title, consensus_title)
            and catalog_consensus.get("unique_artist_agreement")
        )
        prefer_vocal_canonical = False  # Catalog rank cannot identify a different performer.

        if repair_corrupt_artist or prefer_vocal_canonical:
            enriched["title"] = consensus_title or original_title
            enriched["artist"] = consensus_artist or original_artist
            original_artist = enriched["artist"]
            if catalog_consensus.get("spotify_url"):
                enriched["spotify_url"] = catalog_consensus["spotify_url"]
            if catalog_consensus.get("apple_music_url"):
                enriched["apple_music_url"] = catalog_consensus["apple_music_url"]
            if catalog_consensus.get("cover_url"):
                enriched["cover_url"] = catalog_consensus["cover_url"]
            if catalog_consensus.get("genre"):
                enriched["genre"] = catalog_consensus["genre"]
            enriched["artist_repaired_from_catalog"] = repair_corrupt_artist
            enriched["vocal_canonicalized_from_catalog"] = prefer_vocal_canonical
            enriched["catalog_consensus_artist"] = consensus_artist
            enriched["catalog_consensus_popularity"] = consensus_popularity
            print(
                "[CATALOG IDENTITY REPAIR] "
                f"corrupt_artist={repair_corrupt_artist} "
                f"vocal_canonical={prefer_vocal_canonical} "
                f"title={_song_identity_title(consensus_title)!r} "
                f"artist={consensus_artist!r}"
            )

    if spotify.get("spotify_popularity") is not None:
        enriched["spotify_popularity"] = int(spotify.get("spotify_popularity") or 0)
    if spotify.get("spotify_match_quality") is not None:
        enriched["spotify_match_quality"] = spotify_quality
    if apple.get("apple_match_quality") is not None:
        enriched["apple_match_quality"] = apple_quality

    # Canonicalization guard: require a strong catalog match and strong base-title
    # + artist agreement before replacing an identified alternate release.
    # If title-only consensus repaired the identity, refresh the lookup reference
    # values so later guards do not restore the corrupted/cover artist.
    if enriched.get("artist_repaired_from_catalog") or enriched.get("vocal_canonicalized_from_catalog"):
        repaired_title = str(enriched.get("title") or original_title).strip()
        repaired_artist = sanitize_artist_name(enriched.get("artist"))
        if repaired_title:
            original_title = repaired_title
        if repaired_artist:
            original_artist = repaired_artist
        original_kind = version_kind(original_title, original_artist)
        # Refresh normal title+artist catalog lookups for the repaired identity.
        with ThreadPoolExecutor(max_workers=2) as executor:
            spotify_future = executor.submit(spotify_lookup, original_title, original_artist, language)
            apple_future = executor.submit(apple_lookup, original_title, original_artist, language)
            spotify = spotify_future.result()
            apple = apple_future.result()
        spotify_quality = float(spotify.get("spotify_match_quality") or 0.0)
        spotify_popularity = max(
            0.0,
            min(float(spotify.get("spotify_popularity") or 0) / 100.0, 1.0),
        )
        apple_quality = float(apple.get("apple_match_quality") or 0.0)
        if spotify.get("spotify_popularity") is not None:
            enriched["spotify_popularity"] = int(spotify.get("spotify_popularity") or 0)
        if spotify.get("spotify_match_quality") is not None:
            enriched["spotify_match_quality"] = spotify_quality
        if apple.get("apple_match_quality") is not None:
            enriched["apple_match_quality"] = apple_quality

    spotify_title = str(spotify.get("title") or "")
    spotify_artist = sanitize_artist_name(spotify.get("artist"))
    spotify_same_work = bool(original_artist and spotify_artist and _playback_title_matches(original_title, spotify_title) and _playback_artist_matches(original_artist, [spotify_artist]))
    spotify_can_canonicalize = (
        spotify_quality >= 0.72
        and bool(spotify.get("spotify_is_canonical"))
        and spotify_same_work
    )

    apple_title = str(apple.get("title") or "")
    apple_artist = sanitize_artist_name(apple.get("artist"))
    apple_same_work = bool(original_artist and apple_artist and _playback_title_matches(original_title, apple_title) and _playback_artist_matches(original_artist, [apple_artist]))
    apple_can_canonicalize = (
        apple_quality >= 0.72
        and bool(apple.get("apple_is_canonical"))
        and apple_same_work
    )

    canonicalized = False

    # Spotify is the primary playback catalog. If it strongly confirms the clean
    # studio release, overwrite ACRCloud's derivative direct-ID URL as well as the
    # title/artist. This specifically prevents "recognized correctly, played club
    # remix" failures.
    if spotify_can_canonicalize:
        enriched["title"] = spotify_title or original_title
        enriched["artist"] = spotify_artist or original_artist
        if spotify.get("spotify_url"):
            enriched["spotify_url"] = spotify["spotify_url"]
        canonicalized = original_kind != "canonical"
    else:
        # For an already-canonical result, a strong Spotify lookup is still the
        # best playback URL. For unresolved derivatives, prefer no exact remix URL
        # over automatically launching the wrong version.
        if original_kind == "canonical" and spotify_same_work and spotify_quality >= 0.66 and spotify.get("spotify_url"):
            enriched["spotify_url"] = spotify["spotify_url"]
        elif original_kind == "canonical" and acr_spotify_url:
            enriched["spotify_url"] = acr_spotify_url
        elif spotify_same_work and spotify.get("spotify_url") and spotify_quality >= 0.78:
            enriched["spotify_url"] = spotify["spotify_url"]

    # Apple Music gets the same canonical-release preference.
    if apple_can_canonicalize:
        if not canonicalized and original_kind != "canonical" and not spotify_can_canonicalize:
            enriched["title"] = apple_title or enriched.get("title") or original_title
            enriched["artist"] = apple_artist or enriched.get("artist") or original_artist
            canonicalized = True
        if apple.get("apple_music_url"):
            enriched["apple_music_url"] = apple["apple_music_url"]
    elif original_kind == "canonical" and apple_same_work and apple_quality >= 0.64 and apple.get("apple_music_url"):
        enriched["apple_music_url"] = apple["apple_music_url"]

    # Artwork/genre can safely come from the best catalog result even when URL
    # canonicalization was not strong enough to overwrite playback identity.
    if apple_same_work and apple.get("cover_url"):
        enriched["cover_url"] = apple["cover_url"]
    if apple_same_work and apple.get("genre"):
        enriched["genre"] = apple["genre"]

    # Lyric/Genius candidates benefit from strong canonical catalog formatting.
    if (
        "groq_genius" in str(enriched.get("source") or "")
        and spotify_quality >= 0.72
        and spotify_same_work
    ):
        enriched["title"] = spotify_title or enriched.get("title") or original_title
        enriched["artist"] = spotify_artist or enriched.get("artist") or original_artist

    final_title = str(enriched.get("title") or original_title)
    final_artist = sanitize_artist_name(
        enriched.get("artist") or original_artist
    )

    traditional_fallback = (
        fallback_artist_for_title(final_title)
        if not original_artist
        else ""
    )
    if traditional_fallback:
        final_artist = traditional_fallback

    if artist_name_is_suspicious(final_artist):
        final_artist = ""

    if not final_artist:
        final_artist = fallback_artist_for_title(final_title)

    enriched["artist"] = final_artist
    final_kind = version_kind(final_title, final_artist)

    # If a derivative was safely mapped to a clean catalog track, do not continue
    # penalizing the final original. Otherwise retain the strict penalty associated
    # with the recognized version even if minor metadata normalization changed it.
    if canonicalized and final_kind == "canonical":
        version_penalty = 0.0
    else:
        version_penalty = max(
            original_penalty,
            version_preference_penalty(
                final_title,
                final_artist,
                popularity=0.0,
            ),
        )

    base_confidence = float(enriched.get("confidence") or 0.0)
    spotify_quality = spotify_quality if spotify_same_work else 0.0
    apple_quality = apple_quality if apple_same_work else 0.0
    enriched["spotify_match_quality"] = spotify_quality
    enriched["apple_match_quality"] = apple_quality
    enriched["spotify_is_canonical"] = bool(spotify_can_canonicalize)
    enriched["apple_is_canonical"] = bool(apple_can_canonicalize)
    catalog_confirmation = max(0.0, spotify_quality, apple_quality)

    # Recognition evidence dominates; verified catalog identity contributes 12%.
    # Spotify popularity is intentionally not required or used for ranking.
    selection_score = (
        0.88 * base_confidence
        + 0.12 * min(catalog_confirmation, 1.0)
        - version_penalty
    )

    # Tiny bonus for a safe derivative->canonical mapping. It breaks near-ties
    # without overpowering recognition evidence.
    if canonicalized:
        selection_score += 0.025

    enriched["canonicalized_from_version"] = canonicalized
    enriched["version_kind"] = final_kind
    enriched["version_penalty"] = round(version_penalty, 4)
    enriched["selection_score"] = round(
        max(0.0, min(selection_score, 1.0)),
        4,
    )

    return enriched


def enrich_candidates(candidates: List[Dict[str, Any]], language: str) -> List[Dict[str, Any]]:
    if not candidates:
        return []
    enriched_by_index: Dict[int, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(3, len(candidates))) as executor:
        future_to_index = {
            executor.submit(enrich_candidate, candidate, language): index
            for index, candidate in enumerate(candidates)
        }
        for future in as_completed(future_to_index):
            index = future_to_index[future]
            try:
                enriched_by_index[index] = future.result()
            except Exception as exc:
                print(f"[CATALOG ENRICHMENT WARNING] {exc}")
                enriched_by_index[index] = dict(candidates[index])
    return [enriched_by_index[i] for i in range(len(candidates))]


# =====================================================================
# CANDIDATE FUSION
# =====================================================================

def merge_candidates(*groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fuse melodic and lyric evidence, including fuzzy provider agreement."""
    merged: List[Dict[str, Any]] = []

    for group in groups:
        for candidate in group:
            title = repair_metadata(candidate.get("title"))
            artist = sanitize_artist_name(candidate.get("artist"))
            if not title or title_name_is_suspicious(title) or is_unwanted_version(title, artist):
                continue

            incoming = dict(candidate, title=title, artist=artist)
            incoming_source = str(incoming.get("source") or "unknown")
            incoming_family = _source_family(incoming_source)

            best_match: Optional[Dict[str, Any]] = None
            best_strength = 0.0
            for current in merged:
                strength = _candidate_match_strength(current, incoming)
                if strength > best_strength:
                    best_strength = strength
                    best_match = current

            if best_match is None or best_strength <= 0.0:
                incoming["evidence_sources"] = [incoming_family]
                incoming["evidence_count"] = 1
                merged.append(incoming)
                continue

            current = best_match
            current_source = str(current.get("source") or "unknown")
            current_family = _source_family(current_source)
            sources = set(current.get("evidence_sources") or [current_family])
            before_source_count = len(sources)
            sources.add(incoming_family)

            current_score = float(current.get("confidence") or 0.0)
            incoming_score = float(incoming.get("confidence") or 0.0)
            best_score = max(current_score, incoming_score)

            # Independent provider agreement (melody + lyric) is the strongest
            # signal. Same-family duplicate evidence still earns a smaller boost.
            cross_provider = len(sources) > before_source_count
            agreement_boost = 0.075 if cross_provider else 0.018

            # ACR multipass votes are already reflected in its confidence. Keep
            # them visible as evidence rather than double-counting the full bonus.
            if (
                incoming_family == "acrcloud"
                and int(incoming.get("acr_pass_votes") or 1) >= 2
            ):
                agreement_boost += 0.012

            fused_score = min(0.99, best_score + agreement_boost)
            current["confidence"] = round(fused_score, 4)
            current["score"] = current["confidence"]
            current["evidence_sources"] = sorted(sources)
            current["evidence_count"] = len(sources)

            if cross_provider and incoming_source not in current_source:
                current["source"] = f"{current_source}+{incoming_source}"

            # Prefer the cleaner release representation when two providers agree
            # on the same underlying song. Example: ACRCloud says "Song (Club
            # Mix)" while Genius says "Song" by the same artist. Keep the shared
            # evidence/confidence, but carry the canonical title/artist forward.
            current_penalty = version_preference_penalty(
                str(current.get("title") or ""),
                str(current.get("artist") or ""),
                popularity=0.0,
            )
            incoming_penalty = version_preference_penalty(
                str(incoming.get("title") or ""),
                str(incoming.get("artist") or ""),
                popularity=0.0,
            )
            incoming_is_cleaner = incoming_penalty + 0.03 < current_penalty

            if incoming_is_cleaner or (
                abs(incoming_penalty - current_penalty) < 0.03
                and incoming_score > current_score
            ):
                for key in (
                    "title",
                    "artist",
                    "language",
                    "recognition_type",
                    "genres",
                    "album",
                    "acrid",
                    "release_date",
                ):
                    if incoming.get(key):
                        current[key] = incoming[key]

                # Metadata IDs from the dirtier representation may point directly
                # to a remix/club version. Let catalog enrichment rebuild them.
                if incoming_is_cleaner:
                    current.pop("external_metadata", None)
                    current.pop("spotify_url", None)
                    current.pop("apple_music_url", None)
            elif incoming_score > current_score and incoming.get("external_metadata"):
                current["external_metadata"] = incoming["external_metadata"]

            for key, value in incoming.items():
                if key in {"confidence", "score", "source"}:
                    continue
                if not current.get(key) and value:
                    current[key] = value

            current["acr_pass_votes"] = max(
                int(current.get("acr_pass_votes") or 0),
                int(incoming.get("acr_pass_votes") or 0),
            )
            current["genius_hits"] = max(
                int(current.get("genius_hits") or 0),
                int(incoming.get("genius_hits") or 0),
            )

    merged.sort(
        key=lambda c: (
            float(c.get("confidence") or 0.0),
            int(c.get("evidence_count") or 1),
            int(c.get("acr_pass_votes") or 0),
        ),
        reverse=True,
    )
    return merged


# =====================================================================
# API
# =====================================================================

@app.get("/")
def read_root() -> Dict[str, Any]:
    return {
        "status": "Reczt recognition backend online",
        "version": "3.3",
        "pipeline": "ACRCloud multi-pass consensus + Groq/Genius cross-check + balanced canonical-release selection + Spotify + Apple Music",
    }


@app.get("/health")
def health_check() -> Dict[str, Any]:
    # Never expose secret values. This is intentionally only a configured/not
    # configured diagnostic so you can verify Render environment variables.
    return {
        "status": "ok",
        "services": {
            "acrcloud": acrcloud_configured(),
            "groq": bool(GROQ_API_KEY),
            "genius": bool(GENIUS_ACCESS_TOKEN),
            "spotify": bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET),
            "apple_music_lookup": True,
        },
    }


@app.post("/recognize")
def recognize_audio(
    file: UploadFile = File(...),
    language: str = Form("en"),
    vocal_isolation: str = Form("true"),
    environment: str = Form("quiet"),
    auto_play: str = Form("true"),
    background_queue: str = Form("false"),
) -> Dict[str, Any]:
    request_id = uuid4().hex[:12]
    started = time.monotonic()
    timings = {}
    language = normalize_language(language)
    environment = normalize_environment(environment)
    vocal_isolation_requested = parse_bool(vocal_isolation)
    auto_play_requested = parse_bool(auto_play)
    background_queue_requested = parse_bool(background_queue)

    if not acrcloud_configured() and not (groq_client and GENIUS_ACCESS_TOKEN):
        raise HTTPException(
            status_code=503,
            detail="Recognition services are not configured on the server.",
        )

    with tempfile.TemporaryDirectory(prefix="reczt_") as temp_dir:
        raw_path = os.path.join(temp_dir, "raw.wav")
        processed_path = os.path.join(temp_dir, "processed.wav")

        try:
            with open(raw_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)

            if not os.path.exists(raw_path) or os.path.getsize(raw_path) == 0:
                return {"success": False, "message": "Empty audio upload."}

            # Preserve melody. Server preprocessing is deliberately limited to
            # silence trimming; recognition then compares full/raw/windowed views.
            trim_pcm_wav_silence(raw_path, processed_path, environment)
            stage = time.monotonic()
            timings["preprocess_ms"] = round((stage-started)*1000)

            acr_kind, acr_candidates, acr_meta = recognize_with_acrcloud_consensus(
                raw_path,
                processed_path,
                temp_dir,
                environment,
            )

            timings["acr_ms"] = round((time.monotonic()-stage)*1000)
            stage = time.monotonic()
            lyric_candidates: List[Dict[str, Any]] = []
            groq_meta: Dict[str, Any] = {
                "attempted_models": [],
                "rate_limited_models": [],
                "all_models_rate_limited": False,
                "used_secondary_audio": False,
            }

            acr_decisive = acr_result_is_decisive(
                acr_kind,
                acr_candidates,
                environment,
            )

            # Cross-check all but genuinely strong, repeated ACR consensus.
            # This keeps the common path fast while using lyric evidence when it
            # can materially resolve a close or one-off melodic guess.
            top_acr_votes = (
                int(acr_candidates[0].get("acr_pass_votes") or 1)
                if acr_candidates
                else 0
            )
            top_acr_confidence = (
                float(acr_candidates[0].get("confidence") or 0.0)
                if acr_candidates
                else 0.0
            )
            top_acr_title = str(acr_candidates[0].get("title") or "") if acr_candidates else ""
            top_acr_artist = str(acr_candidates[0].get("artist") or "") if acr_candidates else ""
            should_crosscheck_lyrics = (
                acr_kind == "humming"
                or title_name_is_suspicious(top_acr_title)
                or artist_name_is_suspicious(top_acr_artist)
                or not acr_decisive
                or top_acr_votes < 2
                or top_acr_confidence < 0.88
            )

            if should_crosscheck_lyrics:
                lyric_candidates, groq_meta = lyric_fallback_candidates(
                    processed_path,
                    language,
                    secondary_audio_path=raw_path,
                )

            timings["lyrics_ms"] = round((time.monotonic()-stage)*1000)
            stage = time.monotonic()
            combined = merge_candidates(acr_candidates, lyric_candidates)
            print(f"[RECOGNITION {request_id}] acr_candidates={len(acr_candidates)} lyric_candidates={len(lyric_candidates)} stop={acr_meta.get('adaptive_stop_reason')} crosscheck={should_crosscheck_lyrics}")

            if not combined:
                if groq_meta.get("all_models_rate_limited"):
                    raise HTTPException(
                        status_code=429,
                        detail=(
                            "Recognition is temporarily rate-limited. "
                            "Please retry shortly."
                        ),
                    )

                return {
                    "success": False,
                    "message": (
                        "Could not confidently recognize this song yet. "
                        "Try another clear 8–12 second section."
                    ),
                    "retryable": True,
                }

            # Enrich enough choices for robust ranking, but cap catalog traffic.
            results = enrich_candidates(combined[:5], language)
            results = [c for c in results if not title_name_is_suspicious(c.get("title"))
                       and not artist_name_is_suspicious(c.get("artist"))
                       and not is_unwanted_version(c.get("title"), c.get("artist"))]
            timings["catalog_ms"] = round((time.monotonic()-stage)*1000)
            stage = time.monotonic()
            results.sort(
                key=lambda c: (
                    c.get("selection_score")
                    if c.get("selection_score") is not None
                    else (c.get("confidence") or 0.0)
                ),
                reverse=True,
            )

            # If a clean canonical candidate and an alternate version represent
            # the same song/artist, prefer the clean release whenever it is even
            # reasonably close. The heavier selection-score penalty usually does
            # this already; this guard makes the policy explicit and deterministic.
            if len(results) > 1:
                first = results[0]
                first_kind = str(first.get("version_kind") or version_kind(
                    str(first.get("title") or ""),
                    str(first.get("artist") or ""),
                ))
                if first_kind != "canonical":
                    first_score = float(first.get("selection_score") or 0.0)
                    for idx, candidate in enumerate(results[1:], start=1):
                        candidate_kind = str(candidate.get("version_kind") or version_kind(
                            str(candidate.get("title") or ""),
                            str(candidate.get("artist") or ""),
                        ))
                        if candidate_kind != "canonical":
                            continue
                        same_title = _same_song_base_title(
                            str(first.get("title") or ""),
                            str(candidate.get("title") or ""),
                        ) >= 0.94
                        same_artist = (
                            not str(first.get("artist") or "")
                            or not str(candidate.get("artist") or "")
                            or _artist_similarity(
                                str(first.get("artist") or ""),
                                str(candidate.get("artist") or ""),
                            ) >= 0.72
                        )
                        candidate_score = float(candidate.get("selection_score") or 0.0)
                        if same_title and same_artist and candidate_score >= first_score - 0.16:
                            results.insert(0, results.pop(idx))
                            break

            if not results:
                return {
                    "success": False,
                    "message": "No usable recognition candidates remained.",
                    "retryable": True,
                }

            # If lyric/Genius produced multiple close same-title performers and
            # none has ACR fingerprint evidence, prefer the candidate with the
            # materially stronger canonical catalog signal. This is the narrow
            # cover-vs-original refinement; it does not alter any confidence.
            results = prefer_canonical_lyric_same_title_result(results)
            results = prefer_independently_supported_original(results, acr_decisive)
            print(f"[RECOGNITION {request_id}] ranked=" + repr([(c.get("title"), c.get("artist"), c.get("confidence"), c.get("selection_score"), c.get("evidence_sources")) for c in results[:3]]))

            # Recognition/ranking is finished. Rebuild playback links from each
            # candidate's final title + artist. This does not change confidence,
            # ranking, thresholds, ACR/Groq/Genius evidence, or result order.
            for playback_candidate in results[:3]:
                attach_direct_canonical_playback_links(
                    playback_candidate,
                    language,
                )

            results = [c for c in results if not is_unwanted_version(c.get("title"), c.get("artist"))]
            if not results:
                return {"success": False, "message": "No verified song identity. Try another section.", "retryable": True}
            top = results[0]
            top_selection = float(
                top.get("selection_score")
                if top.get("selection_score") is not None
                else (top.get("confidence") or 0.0)
            )
            top_raw_confidence = float(top.get("confidence") or 0.0)
            evidence_count = int(top.get("evidence_count") or 1)
            acr_votes = int(top.get("acr_pass_votes") or 0)
            top_version_kind = str(top.get("version_kind") or version_kind(
                str(top.get("title") or ""),
                str(top.get("artist") or ""),
            ))
            top_canonicalized = bool(top.get("canonicalized_from_version"))

            # Reczt would rather ask for another attempt than confidently launch a
            # club/remix/novelty recording. A derivative may pass only if it was
            # safely canonicalized to the clean catalog track, or if evidence is
            # exceptionally strong and Auto Play is off (so the user can choose).
            unresolved_strong_derivative = top_version_kind in {
                "club_or_extended_mix",
                "bootleg_or_rework",
                "novelty_edit",
                "remix",
            } and not top_canonicalized

            if unresolved_strong_derivative:
                derivative_can_be_shown_manually = (
                    not auto_play_requested
                    and top_selection >= 0.78
                    and top_raw_confidence >= 0.80
                    and (evidence_count >= 2 or acr_votes >= 2)
                )
                if not derivative_can_be_shown_manually:
                    return {
                        "success": False,
                        "message": (
                            "Reczt found only an alternate/remix version and could "
                            "not safely confirm the original recording. Try singing "
                            "another clear section of the song."
                        ),
                        "retryable": True,
                    }

            second_selection: Optional[float] = None
            if len(results) > 1:
                second = results[1]
                second_selection = float(
                    second.get("selection_score")
                    if second.get("selection_score") is not None
                    else (second.get("confidence") or 0.0)
                )

            if background_queue_requested:
                environment_floor = {
                    "quiet": 0.54,
                    "loud": 0.57,
                    "outdoors": 0.59,
                }.get(environment, 0.59)

                # Independent agreement lets a queued result clear the floor with
                # slightly less raw provider confidence, but unattended matching
                # remains deliberately conservative.
                if evidence_count >= 2 or acr_votes >= 2:
                    environment_floor -= 0.025

                background_is_ambiguous = (
                    second_selection is not None
                    and second_selection >= 0.31
                    and top_selection < 0.84
                    and (top_selection - second_selection) < 0.11
                )

                if (
                    top_raw_confidence < 0.46
                    or top_selection < environment_floor
                    or background_is_ambiguous
                ):
                    return {
                        "success": False,
                        "message": (
                            "Queued recording is not yet strong enough for "
                            "unattended recognition."
                        ),
                        "retryable": True,
                        "background_queue": True,
                    }
            else:
                # Avoid the worst user experience: confidently auto-playing one
                # weak, unsupported guess. If there are two plausible choices,
                # return them so Flutter can ask "first or second" / show Top Guesses.
                base_floor = {
                    "quiet": 0.37 if auto_play_requested else 0.32,
                    "loud": 0.40 if auto_play_requested else 0.34,
                    "outdoors": 0.42 if auto_play_requested else 0.36,
                }.get(environment, 0.40)

                if evidence_count >= 2 or acr_votes >= 2:
                    base_floor -= 0.035

                has_plausible_alternative = (
                    second_selection is not None and second_selection >= 0.28
                )

                if top_selection < base_floor and not has_plausible_alternative:
                    return {
                        "success": False,
                        "message": (
                            "Recognition confidence was too low. Try the same "
                            "melody again a little more clearly."
                        ),
                        "retryable": True,
                    }

            # Conservative guard against unsupported single-pass/lyric-only guesses.
            # A strong single ACR match still works; catalog presence alone is not evidence.
            if auto_play_requested or background_queue_requested:
                family = set(top.get("evidence_sources") or [])
                top_matches_acr = bool(acr_candidates and _candidate_match_strength(top, acr_candidates[0]) > 0)
                top_acr_decisive = bool(acr_decisive and top_matches_acr)
                strong_evidence = (evidence_count >= 2 or acr_votes >= 2 or
                    ("acrcloud" in family and top_raw_confidence >= 0.88 and top_acr_decisive) or
                    ("acrcloud" in family and top_raw_confidence >= 0.93 and top_canonicalized and top.get("spotify_is_canonical") and top.get("apple_is_canonical")) or
                    ("lyrics" in family and int(top.get("genius_hits") or 0) >= 2 and
                     int(top.get("groq_model_votes") or 0) >= 2 and top_raw_confidence >= 0.76))
                if not strong_evidence and (top_raw_confidence < 0.80 or ("acrcloud" in family and not top_acr_decisive and acr_votes < 2)):
                    print(f"[RECOGNITION {request_id}] rejected=weak_evidence confidence={top_raw_confidence:.3f}")
                    return {"success": False, "message": "Could not confidently recognize this song yet. Try another clear section.", "retryable": True}

            # Auto Play should speak "first or second" only when the secondary
            # candidate is itself playable as a verified canonical track. The top
            # recognized result is never removed, and no score/order is changed.
            client_results = results
            if auto_play_requested and results:
                # Every candidate offered to the hands-free chooser must be
                # independently playable. If at least one verified direct link
                # exists, omit unverified choices rather than asking the user to
                # select a song that cannot then Auto Play. If none can be
                # verified, preserve the top recognition result for display.
                # Collapse close same-title alternatives before requiring a
                # verified playback URL. This lets a candidate from the expanded
                # enrichment pool win the same-title tiebreak even if it was not
                # initially in the top three playback-link lookups.
                collapsed_results = collapse_same_title_autoplay_choices(results)

                # Resolve playback for the actual choices we may return. Existing
                # top-three resolutions are reused; only a newly promoted choice
                # needs an additional lookup.
                for candidate in collapsed_results[:3]:
                    if "playback_link_verified" not in candidate:
                        attach_direct_canonical_playback_links(candidate, language)

                verified_results = [
                    candidate
                    for candidate in collapsed_results
                    if candidate.get("playback_link_verified") and float(candidate.get("confidence") or 0) >= 0.55
                ]
                # Preserve top identity even if another result has a direct link.
                # Do not replace recognition with a lower-scoring playable song.
                client_results = [top] + [c for c in verified_results if c is not top and candidate_key(c.get("title", ""), c.get("artist", "")) != candidate_key(top.get("title", ""), top.get("artist", ""))]
                if not top.get("playback_link_verified"):
                    client_results = [top]
                    print(f"[RECOGNITION {request_id}] no_verified_direct_link; keeping recognized identity and search fallbacks")

            # Backward-compatible top-level fields plus a scored candidate list.
            # recognition_meta intentionally contains no transcript/audio content.
            response: Dict[str, Any] = {
                "success": True,
                "title": top.get("title", ""),
                "artist": top.get("artist", ""),
                "spotify_url": top.get("spotify_url", ""),
                "apple_music_url": top.get("apple_music_url", ""),
                "confidence": top.get("confidence"),
                "selection_score": top.get("selection_score"),
                "genre": top.get("genre", ""),
                "cover_url": top.get("cover_url", ""),
                "source": top.get("source", ""),
                "recognition_type": top.get("recognition_type", acr_kind),
                "results": client_results[:3],
                "recognition_meta": {
                    "pipeline_version": "3.3",
                    "environment": environment,
                    "acr_passes_attempted": acr_meta.get("passes_attempted", 0),
                    "acr_passes_with_candidates": acr_meta.get(
                        "passes_with_candidates",
                        0,
                    ),
                    "acr_top_votes": acr_meta.get("top_votes", 0),
                    "acr_provider_statuses": acr_meta.get("provider_statuses", []),
                    "lyric_crosscheck_used": should_crosscheck_lyrics,
                    "groq_models_attempted": len(
                        groq_meta.get("attempted_models") or []
                    ),
                    "groq_secondary_audio_used": bool(
                        groq_meta.get("used_secondary_audio")
                    ),
                    "vocal_isolation_requested": vocal_isolation_requested,
                },
            }
            timings["playback_decision_ms"] = round((time.monotonic()-stage)*1000)
            response["recognition_meta"]["timings_ms"] = timings.copy()
            response["recognition_meta"]["request_id"] = request_id
            print(f"[RECOGNITION {request_id}] success title={top.get('title')!r} artist={top.get('artist')!r} confidence={top_raw_confidence:.3f} score={top_selection:.3f} sources={top.get('evidence_sources')} spotify_verified={top.get('spotify_direct_verified')} apple_verified={top.get('apple_direct_verified')}")
            return response

        except HTTPException:
            raise
        except Exception as exc:
            print(f"[SERVER ERROR {request_id}] type={type(exc).__name__}")
            raise HTTPException(
                status_code=500,
                detail="Recognition server error",
            ) from exc
        finally:
            print(f"[RECOGNITION {request_id}] total_ms={round((time.monotonic()-started)*1000)} stages={timings}")

