"""Burstiness early returns and sampled sentence alignment, without a model."""

import math

import pytest
import torch

from app.engines.burstiness import BurstinessEngine, sentence_perplexities
from app.schemas import Verdict

# Five words per sentence, so each counts towards the five-sentence minimum.
FIVE_SENTENCES = " ".join(["The quick brown fox jumps."] * 5)
THREE_SENTENCES = " ".join(["The quick brown fox jumps."] * 3)


def stub_gpt2(monkeypatch, outputs=None, error=None):
    """Replace the cached GPT-2 forward pass the engine imports inside analyze()."""

    def fake_get_gpt2_outputs(text):
        if error is not None:
            raise error
        return outputs

    monkeypatch.setattr(
        "app.engines.gpt2_cache.get_gpt2_outputs", fake_get_gpt2_outputs
    )


def assert_zero_score(result, details):
    assert result.engine_name == "Burstiness"
    assert result.score == 0.0
    assert result.verdict == Verdict.CLEAN
    assert result.details == details


def test_model_failure_gives_zero_score(monkeypatch):
    stub_gpt2(monkeypatch, error=RuntimeError("weights missing"))

    result = BurstinessEngine().analyze(FIVE_SENTENCES)

    assert_zero_score(result, "Model failed: weights missing")


def test_no_predictions_is_too_short(monkeypatch):
    stub_gpt2(monkeypatch, outputs={"loss": None, "n_tokens": 0})

    result = BurstinessEngine().analyze(FIVE_SENTENCES)

    assert_zero_score(result, "Text too short for burstiness analysis.")


@pytest.mark.parametrize("n_tokens", [5, 19])
def test_fewer_than_twenty_tokens_is_too_short(monkeypatch, n_tokens):
    stub_gpt2(monkeypatch, outputs={"n_tokens": n_tokens})

    result = BurstinessEngine().analyze(FIVE_SENTENCES)

    assert_zero_score(result, "Text too short for burstiness analysis.")


def test_fewer_than_five_sentences_is_not_enough(monkeypatch):
    stub_gpt2(monkeypatch, outputs={"n_tokens": 20})

    result = BurstinessEngine().analyze(THREE_SENTENCES)

    assert_zero_score(result, "Not enough sentences for burstiness analysis.")


def test_sentences_under_five_words_do_not_count(monkeypatch):
    stub_gpt2(monkeypatch, outputs={"n_tokens": 20})
    text = " ".join(["Too short here."] * 8) + " " + THREE_SENTENCES

    result = BurstinessEngine().analyze(text)

    assert_zero_score(result, "Not enough sentences for burstiness analysis.")


def test_skipped_sentences_do_not_take_losses_from_a_later_window():
    text = FIVE_SENTENCES
    width = len("The quick brown fox jumps. ")
    # Only four of the five sentences have sampled tokens. The fourth has
    # just three, below the minimum for a sentence perplexity.
    ends = [
        offset * width + i
        for offset, count in [(0, 5), (1, 5), (3, 3), (4, 5)]
        for i in range(1, count + 1)
    ]
    outputs = {
        "token_ends": ends,
        "token_losses": torch.tensor([1.0] * 5 + [2.0] * 5 + [3.0] * 3 + [4.0] * 5),
    }
    assert sentence_perplexities(text, outputs, minimum=5) == pytest.approx(
        [math.exp(x) for x in (1, 2, 4)]
    )
