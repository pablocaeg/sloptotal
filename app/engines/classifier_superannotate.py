import torch
import torch.nn as nn
from transformers import (
    AutoConfig,
    AutoModel,
    AutoTokenizer,
    PreTrainedModel,
)

from app.autoconfig import get_device
from app.config import MODEL_REVISIONS
from app.engines.base import (
    LARGE_MODEL_MAX_WINDOWS,
    BaseEngine,
    FairLock,
    score_in_windows,
)
from app.model_pool import LOAD_LOCK as _load_lock
from app.schemas import EngineResult, score_to_engine_verdict

_MODEL_NAME = "SuperAnnotate/ai-detector-low-fpr"
_BASE_NAME = "FacebookAI/roberta-large"
_REVISION = MODEL_REVISIONS[_MODEL_NAME]
_BASE_REVISION = MODEL_REVISIONS[_BASE_NAME]
_model = None
_tokenizer = None
_lock = FairLock()


class _SuperAnnotateDetector(PreTrainedModel):
    """Matches the checkpoint's real layout: RoBERTa-large + a `dense` head.

    The 391 tensors are `roberta.*` (389) plus `dense.weight` (1, 1024) and
    `dense.bias` — a single-logit classifier over the <s> token, named `dense`
    at the top level.

    This must NOT be loaded with RobertaForSequenceClassification, which is what
    this engine did. That class looks for `classifier.dense.*` and
    `classifier.out_proj.*`, so the checkpoint's trained head was silently
    discarded as UNEXPECTED and a fresh head randomly initialised in its place.

    The consequence was worse than noise. Measured on 110 RAID samples across
    news/books/poetry/abstracts, the engine scored AUC 0.037 -- almost perfectly
    *inverted*, rating human text above AI -- while holding 6% of the ensemble
    weight and being described as "optimized for low false-positive rate".

    An abstracts-only corpus had shown AUC 1.000 for this engine, which is how
    the fault stayed hidden; a random projection can rank one narrow domain well
    by luck. Always evaluate across domains.

    Loaded correctly it is one of the strongest engines, and it carries no bias
    against archaic prose: AI slop 0.9995, Austen (1813) 0.0009,
    Melville (1851) 0.0029.
    """

    config_class = AutoConfig

    def __init__(self, config):
        super().__init__(config)
        # No pooler: the head reads the <s> hidden state directly.
        self.roberta = AutoModel.from_config(config, add_pooling_layer=False)
        self.dense = nn.Linear(config.hidden_size, 1)
        self.post_init()

    def forward(self, input_ids, attention_mask=None, **kwargs):
        outputs = self.roberta(input_ids=input_ids, attention_mask=attention_mask)
        cls = outputs.last_hidden_state[:, 0]  # <s>, RoBERTa's sequence summary
        return self.dense(cls)


def _load_model():
    global _model, _tokenizer
    if _model is None:
        with _load_lock:
            if _model is None:
                # The repo's config.json has no model_type, so the architecture cannot be
                # inferred from it; take the base config and load the weights over it.
                config = AutoConfig.from_pretrained(_BASE_NAME, revision=_BASE_REVISION)
                _tokenizer = AutoTokenizer.from_pretrained(
                    _BASE_NAME, revision=_BASE_REVISION
                )
                model = _SuperAnnotateDetector.from_pretrained(
                    _MODEL_NAME, config=config, revision=_REVISION
                )
                model.eval().to(get_device())
                # Publish the model last: readers test it, so the tokenizer must
                # already be set and the model already in eval mode when they see it.
                _model = model
    return _model, _tokenizer


def _score_chunk(text: str, model, tokenizer) -> float:
    device = next(model.parameters()).device
    inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512)
    inputs = {k: v.to(device) for k, v in inputs.items()}
    with torch.no_grad():
        logits = model(
            input_ids=inputs["input_ids"],
            attention_mask=inputs["attention_mask"],
        )
    # Single logit; config id2label is {0: "GENERATED"}, so sigmoid is P(AI).
    return torch.sigmoid(logits[0, 0]).item()


class ClassifierSuperAnnotateEngine(BaseEngine):
    @property
    def name(self) -> str:
        return "SuperAnnotate"

    @property
    def description(self) -> str:
        return "RoBERTa-large optimized for low false-positive rate — RAID benchmark"

    @property
    def code(self) -> str:
        return "SN"

    @property
    def url(self) -> str:
        return "https://huggingface.co/SuperAnnotate/ai-detector"

    def analyze(self, text: str) -> EngineResult:
        try:
            model, tokenizer = _load_model()
        except Exception as e:
            return EngineResult(
                engine_name=self.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details=f"Model loading failed: {e}",
                description=self.description,
            )

        score = score_in_windows(
            text,
            tokenizer,
            lambda chunk: _score_chunk(chunk, model, tokenizer),
            _lock,
            stride=510,
            max_windows=LARGE_MODEL_MAX_WINDOWS,
        )

        return EngineResult(
            engine_name=self.name,
            score=round(min(max(score, 0.0), 1.0), 3),
            verdict=score_to_engine_verdict(score),
            details=f"AI probability: {score:.1%} (SuperAnnotate RoBERTa-large, low FPR)",
            description=self.description,
        )
