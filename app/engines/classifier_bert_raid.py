import os
import threading

import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

from app.autoconfig import get_device
from app.config import MODEL_REVISIONS
from app.engines.base import BaseEngine, window_starts
from app.model_pool import LOAD_LOCK as _load_lock
from app.model_pool import ModelPool
from app.schemas import EngineResult, score_to_engine_verdict

_MODEL_NAME = "ShantanuT01/BERT-tiny-RAID"
_REVISION = MODEL_REVISIONS[_MODEL_NAME]
_model = None
_tokenizer = None
_lock = threading.Lock()

_pool_size = int(os.getenv("SLOPTOTAL_POOL_BERT_RAID", "1"))


def _load_one_replica():
    """Create a fresh, independent (model, tokenizer) pair."""
    device = get_device()
    t = AutoTokenizer.from_pretrained(_MODEL_NAME, revision=_REVISION)
    m = AutoModelForSequenceClassification.from_pretrained(
        _MODEL_NAME, revision=_REVISION
    )
    m.eval().to(device)
    return m, t


# Created at import so requests that arrive while the preloader is still filling
# it block on acquire() instead of falling through to the unpooled path.
_pool: ModelPool | None = (
    ModelPool(_load_one_replica, pool_size=_pool_size, name="BERT-RAID")
    if _pool_size > 1
    else None
)


def _init_pool():
    """Called by preloader to eagerly load replicas."""
    if _pool_size <= 1:
        _load_model()
        return
    _pool.initialize()


def _load_model():
    """Legacy singleton loader — skipped when pooling is active."""
    global _model, _tokenizer
    if _pool_size > 1:
        return None, None
    if _model is None:
        with _load_lock:
            if _model is None:
                model, tokenizer = _load_one_replica()
                _tokenizer = tokenizer
                _model = model
    return _model, _tokenizer


def _score_chunk(text: str, model, tokenizer) -> float:
    device = next(model.parameters()).device
    inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512)
    inputs = {k: v.to(device) for k, v in inputs.items()}
    with torch.inference_mode():
        logits = model(**inputs).logits
    human_prob = torch.sigmoid(logits[0, 0]).item()
    return 1.0 - human_prob


def _score_batch(texts: list[str], model, tokenizer) -> list[float]:
    """Batch inference — single forward pass for N texts."""
    device = next(model.parameters()).device
    inputs = tokenizer(
        texts, return_tensors="pt", truncation=True, max_length=512, padding=True
    )
    inputs = {k: v.to(device) for k, v in inputs.items()}
    with torch.inference_mode():
        logits = model(**inputs).logits
    human_probs = torch.sigmoid(logits[:, 0])
    return [(1.0 - p.item()) for p in human_probs]


def _run_inference(text: str, model, tokenizer) -> float:
    """Run chunked inference on text, return AI probability score."""
    tokens = tokenizer.encode(text, add_special_tokens=False)

    if len(tokens) <= 510:
        return _score_chunk(text, model, tokenizer)

    stride = 256
    window = 510
    chunk_scores = []
    for start in window_starts(len(tokens), window, stride):
        chunk_ids = tokens[start : start + window]
        if len(chunk_ids) < 20:
            break
        chunk_text = tokenizer.decode(chunk_ids, skip_special_tokens=True)
        chunk_scores.append(_score_chunk(chunk_text, model, tokenizer))
    return sum(chunk_scores) / len(chunk_scores) if chunk_scores else 0.0


class ClassifierBERTRaidEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "BERT-tiny RAID"

    @property
    def description(self) -> str:
        return "BERT-tiny (4.4M params) trained on RAID dataset — ultra-fast inference"

    @property
    def code(self) -> str:
        return "BT"

    @property
    def url(self) -> str:
        return "https://huggingface.co/ShantanuT01/BERT-tiny-RAID"

    def analyze_batch(self, texts: list[str]) -> list[float]:
        """Batch score multiple short texts. Returns raw AI probability scores."""
        if _pool is not None:
            with _pool.acquire() as (model, tokenizer):
                return _score_batch(texts, model, tokenizer)
        else:
            model, tokenizer = _load_model()
            with _lock:
                return _score_batch(texts, model, tokenizer)

    def analyze(self, text: str) -> EngineResult:
        try:
            if _pool is not None:
                with _pool.acquire() as (model, tokenizer):
                    score = _run_inference(text, model, tokenizer)
            else:
                model, tokenizer = _load_model()
                with _lock:
                    score = _run_inference(text, model, tokenizer)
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
            details=f"AI probability: {score:.1%} (BERT-tiny, RAID dataset)",
            description=self.description,
        )
