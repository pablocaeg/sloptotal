"""A detector for Chinese text: Mike0307/ai-text-detector-zh-en.

XLM-RoBERTa-base fine-tuned on Chinese and English as a five-way classifier
(human, OpenAI, Anthropic, Google, other AI). The repo publishes only ONNX
weights, with a trimmed vocabulary, so it runs on onnxruntime: token ids are
mapped through the repo's `id_map.bin`, P(AI) is 1 - P(human), and the repo's
own `fusion.json` turns that into its calibrated probability.

It scores Chinese only. Every other language gets 0.5, which is neutral in the
calibration, and the model is never run on it. Measured on the Chinese texts
of the multilingual corpus (tests/eval/slopbench/FINDINGS.md), it moves Chinese
from AUC 0.76 to 0.98 held out.
"""

import json
import math

import numpy as np
import torch

from app.config import MODEL_REVISIONS
from app.engines.base import (
    LARGE_MODEL_MAX_WINDOWS,
    BaseEngine,
    FairLock,
    window_starts,
)
from app.language import detect_language
from app.model_pool import LOAD_LOCK as _load_lock
from app.schemas import EngineResult, score_to_engine_verdict

_MODEL_NAME = "Mike0307/ai-text-detector-zh-en"
_REVISION = MODEL_REVISIONS[_MODEL_NAME]
_LANGUAGE = "zh"
_CLS, _SEP = 0, 2
_MIN_TOKENS = 20

_session = None
_tokenizer = None
_id_map = None
_fusion = None
_max_len = 256
_lock = FairLock()


def _load_model():
    """Load the ONNX session, tokenizer, id map and fusion head, once."""
    global _session, _tokenizer, _id_map, _fusion, _max_len
    if _session is None:
        with _load_lock:
            if _session is None:
                import onnxruntime as ort
                from huggingface_hub import hf_hub_download
                from tokenizers import Tokenizer

                def fetch(filename: str) -> str:
                    return hf_hub_download(_MODEL_NAME, filename, revision=_REVISION)

                with open(fetch("aidetect.json"), encoding="utf-8") as f:
                    _max_len = int(json.load(f)["max_len"])
                with open(fetch("fusion.json"), encoding="utf-8") as f:
                    _fusion = json.load(f)
                _id_map = np.fromfile(fetch("id_map.bin"), dtype="<i4").astype(np.int64)
                _tokenizer = Tokenizer.from_file(fetch("tokenizer.json"))
                options = ort.SessionOptions()
                options.enable_cpu_mem_arena = False
                # Same thread budget as the torch engines (SLOPTOTAL_TORCH_THREADS):
                # onnxruntime would otherwise take every core for itself.
                options.intra_op_num_threads = torch.get_num_threads()
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(
                    fetch("onnx/model.onnx"),
                    options,
                    providers=["CPUExecutionProvider"],
                )
                # Publish the session last: readers test it, so everything it
                # needs must already be set when they see it.
                _session = session
    return _session


def _p_ai(ids: list[int]) -> float:
    """1 - P(human) for one window of token ids."""
    mapped = _id_map[np.array([_CLS, *ids, _SEP], dtype=np.int64)][None]
    feed = {"input_ids": mapped, "attention_mask": np.ones_like(mapped)}
    wanted = {i.name for i in _session.get_inputs()}
    logits = _session.run(None, {k: v for k, v in feed.items() if k in wanted})[0][0]
    exp = np.exp(logits - logits.max())
    return 1.0 - float(exp[0] / exp.sum())


def _fused(p_ai: float, chars: int) -> float:
    """The repo's calibration: logistic regression on [logit P(AI), is Chinese,
    log(1 + length)], standardised."""
    p_ai = min(max(p_ai, 1e-6), 1 - 1e-6)
    features = (math.log(p_ai / (1 - p_ai)), 1.0, math.log1p(chars))
    z = _fusion["intercept"] + sum(
        coef * (value - mean) / scale
        for coef, value, mean, scale in zip(
            _fusion["coef"], features, _fusion["mean"], _fusion["scale"], strict=True
        )
    )
    return 1 / (1 + math.exp(-z))


def score_text(text: str) -> float:
    """Calibrated P(AI) of a Chinese text: windows of the model's length,
    averaged by token count, then the repo's fusion head."""
    _load_model()
    window = _max_len - 2
    with _lock:
        ids = _tokenizer.encode(text, add_special_tokens=False).ids
    parts = [
        ids[start : start + window]
        for start in window_starts(
            max(len(ids), 1), window, window, LARGE_MODEL_MAX_WINDOWS
        )
    ]
    parts = [p for p in parts if len(p) >= _MIN_TOKENS] or [ids[:window]]
    total = 0.0
    for part in parts:
        with _lock:
            total += _p_ai(part) * len(part)
    return _fused(total / max(sum(len(p) for p in parts), 1), len(text))


class ClassifierChineseEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "Chinese Detector"

    @property
    def description(self) -> str:
        return (
            "XLM-RoBERTa fine-tuned on Chinese and English — scores Chinese text only"
        )

    @property
    def code(self) -> str:
        return "ZH"

    @property
    def url(self) -> str:
        return "https://huggingface.co/Mike0307/ai-text-detector-zh-en"

    def analyze(self, text: str) -> EngineResult:
        if detect_language(text) != _LANGUAGE:
            return EngineResult(
                engine_name=self.name,
                score=0.5,
                verdict=score_to_engine_verdict(0.5),
                details="Not run: this engine scores Chinese text only",
                description=self.description,
            )
        try:
            score = score_text(text)
        except Exception as e:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details=f"Model loading failed: {e}",
                description=self.description,
            )
        return EngineResult(
            engine_name=self.name,
            score=round(min(max(score, 0.0), 1.0), 3),
            verdict=score_to_engine_verdict(score),
            details=f"AI probability: {score:.1%} (XLM-RoBERTa, Chinese)",
            description=self.description,
        )
