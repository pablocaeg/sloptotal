import math
from types import SimpleNamespace

import torch

from app.engines import classifier_gradient as gradient


class _FakeTokenizer:
    def __call__(self, text, **kwargs):
        return {
            "input_ids": torch.tensor([[1]]),
            "attention_mask": torch.tensor([[1]]),
        }


class _FakeModel:
    def __init__(self, logit=0.0):
        self.logit = logit
        self.parameter = torch.nn.Parameter(torch.zeros(1))
        self.calls = []

    def parameters(self):
        return iter((self.parameter,))

    def __call__(self, **kwargs):
        return SimpleNamespace(logits=torch.tensor([[self.logit]], dtype=torch.float32))

    def float(self):
        self.calls.append("float")
        return self

    def eval(self):
        self.calls.append("eval")
        return self

    def to(self, device):
        self.calls.append(("to", device))
        return self


def test_score_chunk_uses_the_single_logit_as_ai_probability():
    model = _FakeModel(logit=2.0)
    score = gradient._score_chunk("text", model, _FakeTokenizer())
    assert math.isclose(score, torch.sigmoid(torch.tensor(2.0)).item())


def test_load_model_pins_the_revision_and_uses_float32(monkeypatch):
    model = _FakeModel()
    tokenizer = _FakeTokenizer()
    calls = []

    monkeypatch.setattr(gradient, "_model", None)
    monkeypatch.setattr(gradient, "_tokenizer", None)
    monkeypatch.setattr(gradient, "get_device", lambda: "cpu")
    monkeypatch.setattr(
        gradient.AutoTokenizer,
        "from_pretrained",
        lambda name, revision: tokenizer,
    )

    def from_pretrained(name, **kwargs):
        calls.append((name, kwargs))
        return model

    monkeypatch.setattr(
        gradient.AutoModelForSequenceClassification,
        "from_pretrained",
        from_pretrained,
    )

    loaded_model, loaded_tokenizer = gradient._load_model()

    assert loaded_model is model
    assert loaded_tokenizer is tokenizer
    assert calls == [
        (
            gradient._MODEL_NAME,
            {"revision": gradient._REVISION, "torch_dtype": torch.float32},
        )
    ]
    assert model.calls == ["float", "eval", ("to", "cpu")]


def test_gradient_is_registered_and_present_in_both_calibration_fits():
    from app.analyzer import _engines
    from app.calibration import _CALIBRATION

    assert "classifier_gradient" in dict(_engines)
    for section in ("english", "multilingual"):
        assert "classifier_gradient" in _CALIBRATION[section]["weights"]
