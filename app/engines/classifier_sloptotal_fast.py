"""SlopTotal Multilingual Fast AI Detector (307M mmBERT-base, MIT, ONNX INT8).

Distilled from ~45k real multilingual SlopTotal scans + Smaug-E4B with 0% overlap
against SlopBench, Multilingual-14, HC3, MAGE, and RAID. Runs on CPU via
onnxruntime (294 MB INT8 weights) with human-anchored band_knots calibration
(0.992 SlopBench EN AUC, 0.953 across 14 languages, 0/87 classics FP).

Loads strictly from local disk (SLOPTOTAL_FAST_ONNX_DIR); never triggers network
downloads inside request paths. Caches load failures for a cooldown window so
missing or corrupt weights fall back immediately without lock contention.
"""

import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np
import torch

from app.engines.base import BaseEngine, FairLock
from app.schemas import EngineResult, score_to_engine_verdict

log = logging.getLogger("sloptotal.fast_onnx")

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")
_HOMOGLYPHS = str.maketrans(
    {
        "\u0410": "A", "\u0412": "B", "\u0421": "C", "\u0415": "E",
        "\u041d": "H", "\u0406": "I", "\u0408": "J", "\u041a": "K",
        "\u041c": "M", "\u041e": "O", "\u0420": "P", "\u0405": "S",
        "\u0422": "T", "\u0425": "X", "\u0423": "Y",
        "\u0430": "a", "\u0441": "c", "\u0435": "e", "\u0456": "i",
        "\u0458": "j", "\u043e": "o", "\u0440": "p", "\u0455": "s",
        "\u0445": "x", "\u0443": "y",
        "\u0391": "A", "\u0392": "B", "\u0395": "E", "\u0396": "Z",
        "\u0397": "H", "\u0399": "I", "\u039a": "K", "\u039c": "M",
        "\u039d": "N", "\u039f": "O", "\u03a1": "P", "\u03a4": "T",
        "\u03a5": "Y", "\u03a7": "X", "\u03bf": "o", "\u03b1": "a",
        "\u03c1": "p", "\u03c7": "x",
    }
)

FAST_LONG_CHAR_THRESHOLD = 12_000
FAST_TAIL_CHARS = 8_000
_LOAD_RETRY_SECS = 300.0
_REQUIRED_FILES = ("calibration.json", "tokenizer.json", "onnx/model_int8.onnx")

_session = None
_tokenizer = None
_band_knots: list[list[float]] | None = None
_max_tokens = 2048
_model_load_lock = threading.Lock()
_load_failed_until = 0.0
_load_last_error = ""
_lock = FairLock()


def reset_fast_onnx_state() -> None:
    """Reset cached session and failure cooldown (for tests)."""
    global _session, _tokenizer, _band_knots, _max_tokens, _load_failed_until, _load_last_error
    with _model_load_lock:
        _session = None
        _tokenizer = None
        _band_knots = None
        _max_tokens = 2048
        _load_failed_until = 0.0
        _load_last_error = ""


def is_fast_onnx_available() -> bool:
    """Fast O(1) pre-check: True if already loaded or configured on disk and not in failure cooldown."""
    if _session is not None:
        return True
    if time.monotonic() < _load_failed_until:
        return False
    local_dir = os.getenv("SLOPTOTAL_FAST_ONNX_DIR", "").strip()
    if not local_dir:
        return False
    base = Path(local_dir)
    return base.is_dir() and all((base / rel).is_file() for rel in _REQUIRED_FILES)


def normalize_for_fast_detector(text: str) -> str:
    """Normalize NFKC, strip zero-width invisibles, and fold Latin-mixed homoglyphs."""
    t = unicodedata.normalize("NFKC", text or "")
    t = _ZERO_WIDTH_RE.sub("", t)
    if sum(1 for c in t if "a" <= c.lower() <= "z") > len(t) * 0.25:
        t = t.translate(_HOMOGLYPHS)
    return t


def calibrate_logit(logit: float, band_knots: list[list[float]]) -> float:
    """Map raw logit to calibrated 0-100 score via piecewise-linear band knots."""
    xs = [float(k[0]) for k in band_knots]
    ys = [float(k[1]) for k in band_knots]
    return float(np.interp(logit, xs, ys))


def _load_model():
    """Load the INT8 ONNX session, tokenizer, and calibration knots from SLOPTOTAL_FAST_ONNX_DIR.

    Never downloads from Hugging Face Hub during requests. Uses its own load lock
    (never app.model_pool.LOAD_LOCK) and caches failures for _LOAD_RETRY_SECS.
    """
    global _session, _tokenizer, _band_knots, _max_tokens, _load_failed_until, _load_last_error
    if _session is not None:
        return _session

    now = time.monotonic()
    if now < _load_failed_until:
        raise RuntimeError(f"Fast ONNX unavailable (cooldown): {_load_last_error}")

    with _model_load_lock:
        if _session is not None:
            return _session
        now = time.monotonic()
        if now < _load_failed_until:
            raise RuntimeError(f"Fast ONNX unavailable (cooldown): {_load_last_error}")

        try:
            local_dir = os.getenv("SLOPTOTAL_FAST_ONNX_DIR", "").strip()
            if not local_dir:
                raise FileNotFoundError(
                    "SLOPTOTAL_FAST_ONNX_DIR is not set (network downloads disabled in request path)"
                )
            base = Path(local_dir)
            paths = {rel: base / rel for rel in _REQUIRED_FILES}
            missing = [rel for rel, p in paths.items() if not p.is_file()]
            if missing:
                raise FileNotFoundError(
                    f"Missing fast ONNX files in {local_dir}: {', '.join(missing)}"
                )

            import onnxruntime as ort
            from tokenizers import Tokenizer

            with open(paths["calibration.json"], encoding="utf-8") as f:
                cal = json.load(f)
            band_knots = cal["band_knots"]
            max_tokens = int(cal.get("max_tokens", 2048))

            tok = Tokenizer.from_file(str(paths["tokenizer.json"]))
            tok.no_truncation()

            options = ort.SessionOptions()
            options.enable_cpu_mem_arena = False
            options.intra_op_num_threads = max(1, torch.get_num_threads())
            options.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(paths["onnx/model_int8.onnx"]),
                options,
                providers=["CPUExecutionProvider"],
            )

            _band_knots = band_knots
            _max_tokens = max_tokens
            _tokenizer = tok
            _session = session
            _load_failed_until = 0.0
            _load_last_error = ""
            log.info(f"Loaded SlopTotal Multilingual Fast ONNX from {local_dir}")
            return _session
        except Exception as exc:
            _load_failed_until = time.monotonic() + _LOAD_RETRY_SECS
            _load_last_error = f"{type(exc).__name__}: {exc}"
            log.warning(
                f"Fast ONNX load failed (cooldown {int(_LOAD_RETRY_SECS)}s): {_load_last_error}"
            )
            raise


def _score_ids(ids: list[int], mask: list[int]) -> float:
    feed = {
        "input_ids": np.array([ids], dtype=np.int64),
        "attention_mask": np.array([mask], dtype=np.int64),
    }
    wanted = {i.name for i in _session.get_inputs()}
    return float(_session.run(None, {k: v for k, v in feed.items() if k in wanted})[0][0])


class ClassifierSlopTotalFastEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "SlopTotal Multilingual Fast"

    @property
    def code(self) -> str:
        return "SF"

    @property
    def engine_type(self) -> str:
        return "neural"

    @property
    def description(self) -> str:
        return (
            "SlopTotal 307M multilingual distilled neural detector (ONNX INT8, "
            "0.992 SlopBench EN AUC, 0.953 across 14 languages, MIT license)."
        )

    @property
    def url(self) -> str:
        return "https://huggingface.co/sloptotal/multilingual-fast-ai-detector"

    def analyze(self, text: str) -> EngineResult:
        _load_model()
        clean = normalize_for_fast_detector(text)
        with _lock:
            enc = _tokenizer.encode(clean)
            raw_tokens = len(enc.ids)
            if raw_tokens == 0:
                return EngineResult(
                    engine_name=self.name,
                    score=0.0,
                    verdict=score_to_engine_verdict(0.0),
                    details="Empty text after normalization",
                    description=self.description,
                )
            ids = enc.ids[:_max_tokens]
            mask = enc.attention_mask[:_max_tokens]
            logit = _score_ids(ids, mask)

        trimmed = raw_tokens > _max_tokens
        sampled_tail = False
        # Average with tail window on very long documents (> 12,000 chars)
        if len(clean) > FAST_LONG_CHAR_THRESHOLD:
            tail = clean[-FAST_TAIL_CHARS:]
            with _lock:
                enc_tail = _tokenizer.encode(tail)
                tail_ids = enc_tail.ids[:_max_tokens]
                tail_mask = enc_tail.attention_mask[:_max_tokens]
                if len(tail_ids) >= 64:
                    logit = 0.5 * (logit + _score_ids(tail_ids, tail_mask))
                    sampled_tail = True
                    trimmed = True

        score_100 = max(0.0, min(100.0, calibrate_logit(logit, _band_knots)))
        score = round(score_100 / 100.0, 4)
        raw_prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))
        window_note = ""
        if sampled_tail:
            window_note = f"; long text trimmed: head+tail sampled ({raw_tokens} tokens, middle omitted)"
        elif trimmed:
            window_note = f"; long text trimmed to first {_max_tokens} of {raw_tokens} tokens"
        return EngineResult(
            engine_name=self.name,
            score=score,
            verdict=score_to_engine_verdict(score),
            details=(
                f"307M multilingual ONNX model (0.992 EN / 0.953 14-lang AUC) "
                f"· {len(ids)} tokens (raw p={raw_prob:.2f}){window_note}"
            ),
            description=self.description,
        )
