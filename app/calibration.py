"""The overall score: a logistic model over the engine scores, fitted on SlopBench.

calibration.json has two sections, both written by tests/eval/slopbench:
"english" (fit.py) and "multilingual" (fit_multilingual.py), the second with
an offset and a support status per language. The fits' reports, with every
number measured on data the model never saw, are in
tests/eval/slopbench/FINDINGS.md. Change them by re-running the fits, never by
hand.
"""

import hashlib
import json
import math
from pathlib import Path

from app.language import count_words, detect_language, is_unspaced

_HERE = Path(__file__).parent
_CALIBRATION = json.loads((_HERE / "calibration.json").read_text(encoding="utf-8"))
# Invalidate reports when calibration changes or when the GPT-2 engines
# sample different parts of the text (including old prefix-only scores).
CALIBRATION_VERSION = hashlib.sha256(
    b"".join(
        (_HERE / name).read_bytes()
        for name in (
            "calibration.json",
            "calibration.py",
            "language.py",
            "engines/gpt2_cache.py",
        )
    )
).hexdigest()[:16]
SHORT_TEXT_WORDS = 80
UNCERTAIN = (35.0, 65.0)
CONFIDENT = (15.0, 80.0)
# Engines that only score one language. On any other language their score is
# ignored (counted as 0.5, which adds nothing), so they never move the score of
# a text they were not run on and the report never waits for them.
LANGUAGE_ONLY = {"classifier_zh": "zh"}


def _applies(key: str, lang: str) -> bool:
    return LANGUAGE_ONLY.get(key, lang) == lang


def _logit(p: float) -> float:
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1 - p))


def _weighted(section: dict, engine_scores: dict[str, float]) -> float:
    return section["intercept"] + sum(
        weight * _logit(engine_scores.get(key, 0.5))
        for key, weight in section["weights"].items()
    )


def _interpolate(z: float, knots: list[list[float]]) -> float:
    """Piecewise-linear map from the model's log-odds to the 0-100 scale, whose
    knots put each band edge where a measured share of human text begins."""
    if z <= knots[0][0]:
        return knots[0][1]
    for (z0, s0), (z1, s1) in zip(knots, knots[1:], strict=False):
        if z <= z1:
            return s0 + (s1 - s0) * (z - z0) / (z1 - z0)
    return knots[-1][1]


def scoring_engines(text: str) -> frozenset[str]:
    """The engines whose scores move calibrated_score for this text.

    Every other engine has a weight of 0 in the fit, so once these have
    reported the overall score is final.
    """
    lang = detect_language(text)
    section = "english" if lang == "en" else "multilingual"
    weights = _CALIBRATION[section]["weights"]
    return frozenset(
        key for key, weight in weights.items() if weight > 0 and _applies(key, lang)
    )


def score_range(engine_scores: dict[str, float], text: str) -> tuple[float, float]:
    """The lowest and highest overall score still possible while some of the
    engines the score depends on have not reported.

    Every weight is non-negative and every later step is monotonic, so the
    score is lowest with the missing engines at 0 and highest with them at 1.
    Once they have all reported, both ends equal the overall score.
    """
    missing = scoring_engines(text) - engine_scores.keys()
    low, _, _ = calibrated_score({**engine_scores, **dict.fromkeys(missing, 0.0)}, text)
    high, _, _ = calibrated_score(
        {**engine_scores, **dict.fromkeys(missing, 1.0)}, text
    )
    return low, high


def language_support(lang: str) -> str:
    """How far detection is trusted in a language: supported, experimental or unsupported."""
    if lang == "en":
        return "supported"
    return (
        _CALIBRATION["multilingual"]["languages"]
        .get(lang, {})
        .get("status", "unsupported")
    )


def calibrated_score(
    engine_scores: dict[str, float], text: str
) -> tuple[float, str, str]:
    """0-100 score, a confidence label and the detected language.

    `engine_scores` maps engine keys (`classifier_tmr`, `perplexity`...) to
    their 0-1 scores; an engine that did not run counts as undecided (0.5).
    Short English texts are pulled toward a neutral score by
    `words / (words + k)`, in proportion to how unreliable they measured, and
    the band edges (30, 45, 55, 80) sit where a measured share of human text
    begins. Other languages written with spaces between words subtract
    `short_alpha * (1/words - 1/short_ref_words)` from the log-odds below
    `short_ref_words`. Confidence is never above "low" for a short text, a
    score in the uncertain middle, or a language whose detection is not
    supported.
    """
    lang = detect_language(text)
    words = count_words(text)
    engine_scores = {k: v for k, v in engine_scores.items() if _applies(k, lang)}
    if lang == "en":
        english = _CALIBRATION["english"]
        z = _weighted(english, engine_scores)
        k = english["length_k"]
        reliability = words / (words + k) if k else 1.0
        z = reliability * z + (1 - reliability) * english["length_neutral"]
        score = _interpolate(z, english["band_knots"])
    else:
        multilingual = _CALIBRATION["multilingual"]
        offset = (
            multilingual["languages"]
            .get(lang, {})
            .get("offset", multilingual["default_offset"])
        )
        z = _weighted(multilingual, engine_scores) + offset
        reference = multilingual["short_ref_words"]
        if not is_unspaced(text) and 0 < words < reference:
            z -= multilingual["short_alpha"] * (1 / words - 1 / reference)
        score = 100 / (1 + math.exp(-z))

    return round(score, 1), _confidence(score, words, language_support(lang)), lang


def _confidence(score: float, words: int, support: str) -> str:
    """Never above "low" for a short text, a score in the uncertain middle, or a
    language whose detection is not supported."""
    if (
        words < SHORT_TEXT_WORDS
        or support == "unsupported"
        or UNCERTAIN[0] <= score <= UNCERTAIN[1]
    ):
        return "low"
    if support == "experimental" or not (score < CONFIDENT[0] or score >= CONFIDENT[1]):
        return "medium"
    return "high"


def quick_score(engine_scores: dict[str, float], text: str) -> tuple[float, str]:
    """0-100 score and confidence for the quick path (/api/quick-score and
    /api/paragraph-score), from its four classifiers and two heuristics.

    The same model as the full report, fitted on SlopBench over only the engines
    the quick path runs (tests/eval/slopbench/fit_quick.py): short texts are
    pulled toward a neutral score and the band edges sit where a measured share
    of human text begins. There is no separate non-English fit for this path,
    so its confidence follows the language's support like the full report's.
    """
    quick = _CALIBRATION["quick"]
    words = count_words(text)
    z = _weighted(quick, engine_scores)
    k = quick["length_k"]
    reliability = words / (words + k) if k else 1.0
    z = reliability * z + (1 - reliability) * quick["length_neutral"]
    score = _interpolate(z, quick["band_knots"])
    support = language_support(detect_language(text))
    return round(score, 1), _confidence(score, words, support)
