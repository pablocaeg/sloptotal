"""SlopTotal Multilingual Fast AI Detector (307M mmBERT-base, MIT, ONNX INT8).

Distilled from ~45k real multilingual SlopTotal scans + Smaug-E4B with 0% overlap
against SlopBench, Multilingual-14, HC3, MAGE, and RAID. Runs in ~367 ms on a
4-core CPU via onnxruntime (294 MB INT8 weights) with human-anchored band_knots
calibration (0.9918 SlopBench EN AUC, 0.9527 across 14 languages, 0/87 classics FP).
"""

import json
import math
import os
import re
import unicodedata
from pathlib import Path

import numpy as np
import torch

from app.config import MODEL_REVISIONS
from app.engines.base import BaseEngine, FairLock
from app.model_pool import LOAD_LOCK as _load_lock
from app.schemas import EngineResult, score_to_engine_verdict

_MODEL_NAME = "sloptotal/multilingual-fast-ai-detector"
_REVISION = MODEL_REVISIONS[_MODEL_NAME]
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

_session = None
_tokenizer = None
_band_knots: list[list[float]] | None = None
_max_tokens = 2048
_lock = FairLock()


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
    """Load the INT8 ONNX session, tokenizer, and calibration knots once."""
    global _session, _tokenizer, _band_knots, _max_tokens
    if _session is None:
        with _load_lock:
            if _session is None:
                import onnxruntime as ort
                from huggingface_hub import hf_hub_download
                from tokenizers import Tokenizer

                local_dir = os.getenv("SLOPTOTAL_FAST_ONNX_DIR", "").strip()

                def fetch(filename: str) -> str:
                    if local_dir:
                        candidate = Path(local_dir) / filename
                        if candidate.exists():
                            return str(candidate)
                    return hf_hub_download(_MODEL_NAME, filename, revision=_REVISION)

                with open(fetch("calibration.json"), encoding="utf-8") as f:
                    cal = json.load(f)
                _band_knots = cal["band_knots"]
                _max_tokens = int(cal.get("max_tokens", 2048))

                tok = Tokenizer.from_file(fetch("tokenizer.json"))
                tok.enable_truncation(max_length=_max_tokens)
                _tokenizer = tok

                options = ort.SessionOptions()
                options.enable_cpu_mem_arena = False
                options.intra_op_num_threads = max(1, torch.get_num_threads())
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(
                    fetch("onnx/model_int8.onnx"),
                    options,
                    providers=["CPUExecutionProvider"],
                )
                _session = session
    return _session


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
            n_tokens = len(enc.ids)
            if n_tokens == 0:
                return EngineResult(
                    engine_name=self.name,
                    score=0.0,
                    verdict=score_to_engine_verdict(0.0),
                    details="Empty text after normalization",
                    description=self.description,
                )
            logit = _score_ids(enc.ids, enc.attention_mask)

        # Average with tail window on very long documents (> ~12,000 chars)
        if len(clean) > 12_000:
            tail = clean[-8_000:]
            with _lock:
                enc_tail = _tokenizer.encode(tail)
                if len(enc_tail.ids) >= 64:
                    logit = 0.5 * (logit + _score_ids(enc_tail.ids, enc_tail.attention_mask))

        score_100 = max(0.0, min(100.0, calibrate_logit(logit, _band_knots)))
        score = round(score_100 / 100.0, 4)
        raw_prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))
        return EngineResult(
            engine_name=self.name,
            score=score,
            verdict=score_to_engine_verdict(score),
            details=(
                f"307M multilingual ONNX model (0.992 SlopBench AUC, 14 languages) "
                f"· {n_tokens} tokens (raw p={raw_prob:.2f})"
            ),
            description=self.description,
        )
