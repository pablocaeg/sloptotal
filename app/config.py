import logging
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
TEMPLATES_DIR = PROJECT_ROOT / "web" / "templates"
STATIC_DIR = PROJECT_ROOT / "web" / "static"

# Database settings (configurable via environment)
DATA_DIR = Path(os.getenv("SLOPTOTAL_DATA_DIR", str(BASE_DIR.parent / "data")))
DATABASE_PATH = DATA_DIR / os.getenv("SLOPTOTAL_DB_NAME", "sloptotal.db")
CACHE_ENABLED = os.getenv("SLOPTOTAL_CACHE_ENABLED", "true").lower() in (
    "true",
    "1",
    "yes",
)

# Database connection settings
DB_TIMEOUT = float(os.getenv("SLOPTOTAL_DB_TIMEOUT", "30.0"))  # seconds
DB_BUSY_TIMEOUT = int(os.getenv("SLOPTOTAL_DB_BUSY_TIMEOUT", "5000"))  # milliseconds

# Browser origins of the site and the extension: CORS, and calls that the direct
# API quota does not count.
FIRST_PARTY_ORIGINS = os.getenv(
    "SLOPTOTAL_FIRST_PARTY_ORIGINS",
    r"^(chrome-extension://.*|http://localhost(:\d+)?|https://sloptotal\.com|https://pablocaeg\.github\.io)$",
)
# Analyses per client IP per UTC day for calls from anywhere else (0 = no limit).
# See app/direct_quota.py.
DIRECT_DAILY_LIMIT = int(os.getenv("SLOPTOTAL_DIRECT_DAILY_LIMIT", "0"))

# GPT-2 model name for perplexity engines
GPT2_MODEL = "gpt2-medium"

# Every Hugging Face model an engine loads, pinned to the exact commit the
# calibration in app/calibration.json was fitted on. Without a pin a cold start
# resolves `main` to whatever the author last pushed, and new weights would move
# scores with no code change and no recalibration. To update a model, change its
# SHA here and re-run the SlopBench corpora (tests/eval/slopbench/README.md);
# scripts/check_model_updates.py reports pins that upstream has moved past.
MODEL_REVISIONS = {
    "gpt2-medium": "6dcaa7a952f72f9298047fd5137cd6e4f05f41da",
    "distilgpt2": "2290a62682d06624634c1f46a6ad5be0f47f38aa",
    "roberta-base-openai-detector": "6cba99c003b711c7fe94f8a3aa2be35a792cb6fa",
    "FacebookAI/roberta-large": "722cf37b1afa9454edce342e7895e588b6ff1d59",
    "fakespot-ai/roberta-base-ai-text-detection-v1": "f9cdb14d1f8b105f597d80fa7b56f20c6ea0e9db",
    "Oxidane/tmr-ai-text-detector": "0ceddea903015ef99cbaa040a4d8a216aed9c683",
    "ShantanuT01/BERT-tiny-RAID": "cbc7e63d4749e8a84f2f07d23576639ef979d6fa",
    "MayZhou/e5-small-lora-ai-generated-detector": "483fc4969592dc20e00e5130e7187b5dd25dbcc7",
    "SuperAnnotate/ai-detector-low-fpr": "bd9e8d715c10c93399647fee65a1100f9e6e0f54",
    "desklib/ai-text-detector-v1.01": "5fdea974cd4287c61674951ec78803aa274e2fb7",
    "ShantanuT01/gradient-ai-text-detector": "c2e8b6df87f8a211cbffb713fa9873a0c3a9713f",
    "hyunseoki/ReMoDetect-deberta": "82bd1c9151352cf1f3221d491c63f138bfa319af",
    "Hello-SimpleAI/chatgpt-detector-roberta": "d2b342c61775d5dd0221808a79983ed3b86ffd86",
    "Mike0307/ai-text-detector-zh-en": "dacee250b0f45b2aaed394bb20ca36da34f1f2e3",
    "sloptotal/multilingual-fast-ai-detector-small": "78d023455db804c9a6e04fccbec6a41e259f8350",
}

# Opt-in fast ONNX path for web fast=True scans and /api/quick-score.
# Set SLOPTOTAL_WEB_FAST_ONNX=1 after deploying frontend support for the
# SlopTotal Multilingual Fast engine key.
FAST_ONNX_ENABLED = os.getenv("SLOPTOTAL_WEB_FAST_ONNX", "0").lower() in (
    "1",
    "true",
    "yes",
)


def _flag(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in ("1", "true", "yes")


# Fast-first analysis for the web (app/fast_first.py): a web scan that asks for
# mode="auto" gets the fast model's verdict at once, the cheap engines fill
# the table in a background lane, and the rest run on request. Off by
# default: a home instance has no queue to cut, and the fast model is not part
# of the default download. Needs SLOPTOTAL_WEB_FAST_ONNX. /api/analyze and
# every other endpoint are not affected either way.
FAST_FIRST_ENABLED = _flag("SLOPTOTAL_WEB_FAST_FIRST")
# Languages (codes of app/language.py) whose web default stays the full
# analysis: on Multilingual-14 fast-first left clearly more of their AI text
# under 30 than the full analysis does, or (Hindi) neither separates it
# (docs/FAST_FIRST.md, "Languages"). An empty value drops the list.
FAST_FIRST_FULL_LANGS = frozenset(
    code.strip().lower()
    for code in os.getenv(
        "SLOPTOTAL_FAST_FIRST_FULL_LANGS", "ar,de,hi,it,ko,nl,pl,tr"
    ).split(",")
    if code.strip()
)


def _score_range(raw: str) -> tuple[float, float] | None:
    """ "24-55" -> (24.0, 55.0); anything that is not a range -> None."""
    try:
        low, high = (float(part) for part in raw.strip().split("-", 1))
    except ValueError:
        return None
    return (low, high) if 0 <= low < high <= 100 else None


_UNSURE_DEFAULT = "24-55"


def _unsure_range(raw: str | None) -> tuple[float, float] | None:
    """SLOPTOTAL_FAST_FIRST_UNSURE: a range, or "off" for none. A value that
    is neither (a dash typed as "–", "24,55", an empty string) keeps the
    default and says so in the log: a typo must not switch the rule off."""
    if raw is None:
        return _score_range(_UNSURE_DEFAULT)
    if raw.strip().lower() == "off":
        return None
    parsed = _score_range(raw)
    if parsed is None:
        logging.getLogger("sloptotal.config").warning(
            "SLOPTOTAL_FAST_FIRST_UNSURE=%r is not a range like 24-55 nor 'off': "
            "using %s",
            raw,
            _UNSURE_DEFAULT,
        )
        return _score_range(_UNSURE_DEFAULT)
    return parsed


# The fast model's scores where its verdict is not relied on: a scan left to
# the server (mode="auto") whose fast score falls in [low, high) gets the full
# analysis at once, through the normal queue, instead of waiting to be asked.
# Measured on SlopBench and Multilingual-14 (docs/FAST_FIRST.md): from 55 up
# the fast model is almost never looking at human text, under 24 rarely at AI
# text the ensemble would flag, and about half of all AI text lands in between.
# "off" turns this off.
FAST_FIRST_UNSURE = _unsure_range(os.getenv("SLOPTOTAL_FAST_FIRST_UNSURE"))
# Reports whose background engines run at the same time (one thread each).
# 0 turns the background lane off: everything past the instant checks waits for
# "run the full analysis".
BACKGROUND_WORKERS = max(0, int(os.getenv("SLOPTOTAL_BACKGROUND_WORKERS", "2")))

# Verdict band boundaries, set from the measured score distributions rather than
# round numbers. See tests/eval/FINDINGS.md (2026-07-25).
#
# These constants were previously dead: score_to_verdict_str() in schemas.py had
# its own hardcoded copy (20/40/60/80) and nothing imported these. schemas.py now
# reads them, so there is one source of truth.
#
# Observed distributions after the reweighting, n=70 AI / 40 modern human /
# 26 literary human:
#
#                        p50    p75    p90    p95    max
#   modern human        19.7   25.5   36.6   49.2   59.9
#   literary 1532-1915   9.8   13.0   16.0   18.8   24.5
#   AI                  65.8   85.2   90.8   91.7   96.6
#
# Chosen so that:
#   - 90% of human text (both corpora) reads Clean:      < 30
#   - 90% of AI text reaches Suspicious or above:       >= 45
#   - "Likely AI-generated" is reserved for high confidence: >= 55
#     which measures 63% sensitivity at 98% specificity, with 0 of 26 literary
#     samples flagged at any threshold.
#
# Youden's J peaks at 40 (100% sensitivity, 94% specificity), but a false
# accusation costs a student or job applicant far more than a missed detection
# costs the checker, so the "Likely AI" line sits deliberately above the
# J-optimal point. The Suspicious band carries the difference: it alerts without
# asserting.
SCORE_CLEAN = 30
SCORE_LOW_RISK = 45
SCORE_SUSPICIOUS = 55
SCORE_LIKELY_AI = 80

# The quick scan and the paragraph scan report clean / mixed / ai rather than the
# five report bands, because the Chrome extension shows three states. These are
# their edges, kept here so they cannot drift from the bands above without a test
# noticing. A paragraph is counted as AI only when it is strictly above QUICK_AI_MIN,
# matching the previous `p["score"] > 65` in paragraph_analyze.
QUICK_CLEAN_MAX = 35
QUICK_AI_MIN = 65

# Minimum text length for analysis
MIN_TEXT_LENGTH = 50

# Longer submissions are accepted and cut at a word boundary. The classifiers
# already sample at most MAX_WINDOWS windows, so text beyond this adds cost
# without changing the classifier scores.
MAX_ANALYSED_CHARS = 100_000
