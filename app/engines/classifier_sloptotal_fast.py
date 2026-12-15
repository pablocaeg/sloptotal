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

from app import cpu_reservation
from app.engines.base import BaseEngine, FairLock
from app.schemas import EngineResult, score_to_engine_verdict

log = logging.getLogger("sloptotal.fast_onnx")

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")
_HOMOGLYPHS = str.maketrans(
    {
        "\u0410": "A",
        "\u0412": "B",
        "\u0421": "C",
        "\u0415": "E",
        "\u041d": "H",
        "\u0406": "I",
        "\u0408": "J",
        "\u041a": "K",
        "\u041c": "M",
        "\u041e": "O",
        "\u0420": "P",
        "\u0405": "S",
        "\u0422": "T",
        "\u0425": "X",
        "\u0423": "Y",
        "\u0430": "a",
        "\u0441": "c",
        "\u0435": "e",
        "\u0456": "i",
        "\u0458": "j",
        "\u043e": "o",
        "\u0440": "p",
        "\u0455": "s",
        "\u0445": "x",
        "\u0443": "y",
        "\u0391": "A",
        "\u0392": "B",
        "\u0395": "E",
        "\u0396": "Z",
        "\u0397": "H",
        "\u0399": "I",
        "\u039a": "K",
        "\u039c": "M",
        "\u039d": "N",
        "\u039f": "O",
        "\u03a1": "P",
        "\u03a4": "T",
        "\u03a5": "Y",
        "\u03a7": "X",
        "\u03bf": "o",
        "\u03b1": "a",
        "\u03c1": "p",
        "\u03c7": "x",
    }
)

FAST_MAX_TOKENS = 512
_LOAD_RETRY_SECS = 300.0
# Real model failures (load error, inference exception, one inference over the
# timeout) in a row before fast mode is switched off for _LOAD_RETRY_SECS. Time
# spent waiting for a turn never counts: that is the fast lane's queue.
FAILURES_TO_COOLDOWN = 3
_REQUIRED_META = ("calibration.json", "tokenizer.json")
_ONNX_CANDIDATES = ("onnx/model.onnx", "onnx/model_int8.onnx")

_session = None
_tokenizer = None
_band_knots: list[list[float]] | None = None
_max_tokens = FAST_MAX_TOKENS
_model_load_lock = threading.Lock()
_load_failed_until = 0.0
_load_last_error = ""
_consecutive_failures = 0
_failure_lock = threading.Lock()
_lock = FairLock()


def _resolve_onnx_path(base: Path) -> Path | None:
    for rel in _ONNX_CANDIDATES:
        candidate = base / rel
        if candidate.is_file():
            return candidate
    return None


def mark_fast_onnx_failed(reason: str) -> bool:
    """Count one real model failure; after FAILURES_TO_COOLDOWN in a row, switch
    fast mode off for _LOAD_RETRY_SECS. Returns True when that cooldown starts."""
    global _load_failed_until, _load_last_error, _consecutive_failures
    with _failure_lock:
        _consecutive_failures += 1
        _load_last_error = reason[:200]
        failures = _consecutive_failures
        if failures < FAILURES_TO_COOLDOWN:
            log.warning(
                f"Fast ONNX failure {failures}/{FAILURES_TO_COOLDOWN}: {_load_last_error}"
            )
            return False
        _consecutive_failures = 0
        _load_failed_until = time.monotonic() + _LOAD_RETRY_SECS
    log.warning(
        f"Fast ONNX marked unavailable for {int(_LOAD_RETRY_SECS)}s after "
        f"{failures} failures in a row: {_load_last_error}"
    )
    return True


def mark_fast_onnx_ok() -> None:
    """A successful inference resets the run of failures."""
    global _consecutive_failures
    _consecutive_failures = 0


def reset_fast_onnx_state() -> None:
    """Reset cached session and failure cooldown (for tests)."""
    global \
        _session, \
        _tokenizer, \
        _band_knots, \
        _max_tokens, \
        _load_failed_until, \
        _load_last_error, \
        _consecutive_failures
    with _model_load_lock:
        _consecutive_failures = 0
        _session = None
        _tokenizer = None
        _band_knots = None
        _max_tokens = FAST_MAX_TOKENS
        _load_failed_until = 0.0
        _load_last_error = ""


def is_fast_onnx_available() -> bool:
    """Fast O(1) pre-check: True if not in failure cooldown and loaded or configured on disk."""
    if time.monotonic() < _load_failed_until:
        return False
    if _session is not None:
        return True
    local_dir = os.getenv("SLOPTOTAL_FAST_ONNX_DIR", "").strip()
    if not local_dir:
        return False
    base = Path(local_dir)
    return (
        base.is_dir()
        and all((base / rel).is_file() for rel in _REQUIRED_META)
        and _resolve_onnx_path(base) is not None
    )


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
    global \
        _session, \
        _tokenizer, \
        _band_knots, \
        _max_tokens, \
        _load_failed_until, \
        _load_last_error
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
            paths = {rel: base / rel for rel in _REQUIRED_META}
            missing = [rel for rel, p in paths.items() if not p.is_file()]
            onnx_path = _resolve_onnx_path(base)
            if onnx_path is None:
                missing.append("onnx/model.onnx (or onnx/model_int8.onnx)")
            if missing:
                raise FileNotFoundError(
                    f"Missing fast ONNX files in {local_dir}: {', '.join(missing)}"
                )

            import onnxruntime as ort
            from tokenizers import Tokenizer

            with open(paths["calibration.json"], encoding="utf-8") as f:
                cal = json.load(f)
            band_knots = cal["band_knots"]
            max_tokens = min(
                int(cal.get("max_tokens", FAST_MAX_TOKENS)), FAST_MAX_TOKENS
            )

            tok = Tokenizer.from_file(str(paths["tokenizer.json"]))
            tok.no_truncation()

            options = ort.SessionOptions()
            options.enable_cpu_mem_arena = False
            # With a CPU reservation the session is created on a fast thread
            # (app/cpu_reservation.py), so its intra-op threads inherit the
            # fast CPUs; use all of them.
            fast_cpus = cpu_reservation.fast_cpus()
            options.intra_op_num_threads = (
                len(fast_cpus) if fast_cpus else max(1, torch.get_num_threads())
            )
            options.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(onnx_path),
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
            # The caller counts it (mark_fast_onnx_failed); three in a row start
            # the cooldown.
            log.warning(f"Fast ONNX load failed: {type(exc).__name__}: {exc}")
            raise


def _score_ids(ids: list[int], mask: list[int]) -> float:
    feed = {
        "input_ids": np.array([ids], dtype=np.int64),
        "attention_mask": np.array([mask], dtype=np.int64),
    }
    wanted = {i.name for i in _session.get_inputs()}
    return float(
        _session.run(None, {k: v for k, v in feed.items() if k in wanted})[0][0]
    )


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
            "SlopTotal 140M multilingual fast neural detector (ONNX FP32, "
            "0.985 SlopBench EN AUC, 0.944 across 14 languages, MIT license)."
        )

    @property
    def url(self) -> str:
        return "https://huggingface.co/sloptotal/multilingual-fast-ai-detector-small"

    def analyze(self, text: str) -> EngineResult:
        return self.analyze_timed(text)

    def analyze_timed(self, text: str, on_start=None) -> EngineResult:
        """analyze(), calling on_start() once the model is loaded and this text
        has the model to itself, so a caller can time the inference alone."""
        _load_model()
        clean = normalize_for_fast_detector(text)
        with _lock:
            if on_start is not None:
                on_start()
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
        score_100 = max(0.0, min(100.0, calibrate_logit(logit, _band_knots)))
        score = round(score_100 / 100.0, 4)
        raw_prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))
        window_note = (
            f"; trimmed to first {_max_tokens} of {raw_tokens} tokens"
            if trimmed
            else ""
        )
        return EngineResult(
            engine_name=self.name,
            score=score,
            verdict=score_to_engine_verdict(score),
            details=(
                f"140M multilingual fast ONNX model (0.985 EN / 0.944 14-lang AUC) "
                f"· {len(ids)} tokens (raw p={raw_prob:.2f}){window_note}"
            ),
            description=self.description,
        )
