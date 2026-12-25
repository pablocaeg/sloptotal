"""The shared GPT-2 forward-pass cache is freed one text at a time.

Several analyses run at once. When one finished, the cache used to be emptied
whole, so an analysis whose GPT-2 engines had not all run yet paid for the same
forward pass again.
"""

import asyncio
import math
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import torch

from app import analyzer
from app.engines import cross_perplexity, gpt2_cache, perplexity
from app.engines.base import MAX_WINDOWS, fast_windows


def _fill(*texts: str) -> None:
    for text in texts:
        gpt2_cache._cache[hash(text), False] = {"n_tokens": len(text)}
        gpt2_cache._distil_cache[hash(text), False] = {"n_tokens": len(text)}


def test_clearing_one_text_keeps_the_others():
    gpt2_cache.clear_caches()
    _fill("first text", "second text")

    gpt2_cache.clear_caches("first text")

    assert (hash("first text"), False) not in gpt2_cache._cache
    assert (hash("first text"), False) not in gpt2_cache._distil_cache
    assert gpt2_cache._cache[hash("second text"), False] == {"n_tokens": 11}
    assert gpt2_cache._distil_cache[hash("second text"), False] == {"n_tokens": 11}
    gpt2_cache.clear_caches()


def test_clearing_without_a_text_empties_everything():
    _fill("first text", "second text")
    gpt2_cache.clear_caches()
    assert not gpt2_cache._cache and not gpt2_cache._distil_cache


def test_a_cached_pass_is_returned_without_running_the_model(monkeypatch):
    """The entry of a text still being analysed is what its next GPT-2 engine
    gets: no second forward pass."""
    gpt2_cache.clear_caches()
    _fill("still running")

    def no_model():
        raise AssertionError("the forward pass ran again")

    monkeypatch.setattr("app.engines.perplexity._load_model", no_model)
    assert gpt2_cache.get_gpt2_outputs("still running") == {"n_tokens": 13}
    gpt2_cache.clear_caches()


def test_finishing_an_analysis_frees_only_its_own_text(monkeypatch):
    gpt2_cache.clear_caches()
    _fill("finished text", "text of another analysis")

    async def no_db(report_id: str) -> None:
        return None

    monkeypatch.setattr(analyzer, "mark_report_complete", no_db)
    analyzer._texts["report-a"] = "finished text"

    asyncio.run(analyzer._finish_analysis("report-a"))

    assert (hash("finished text"), False) not in gpt2_cache._cache
    assert (hash("text of another analysis"), False) in gpt2_cache._cache
    assert (hash("text of another analysis"), False) in gpt2_cache._distil_cache
    assert "report-a" not in analyzer._texts
    gpt2_cache.clear_caches()


@pytest.fixture
def models(monkeypatch):
    """Use the fraction of scored ones as the loss, so an ignored tail is visible."""
    calls = {"main": [], "distil": []}

    def tokenize(text, **kwargs):
        ids = torch.tensor([[int(c) for c in text]])
        if kwargs.get("truncation"):
            ids = ids[:, : kwargs["max_length"]]
        offsets = torch.arange(ids.size(1))
        return SimpleNamespace(
            input_ids=ids,
            offset_mapping=torch.stack([offsets, offsets + 1], dim=1).unsqueeze(0),
        )

    class Model:
        def __init__(self, name):
            self.name = name

        def parameters(self):
            yield torch.empty(0)

        def __call__(self, ids, labels):
            assert 2 <= ids.size(1) <= 1024
            targets = labels[0, 1:]
            targets = targets[targets != -100]
            assert torch.equal(ids[0, -len(targets) :], targets)
            calls[self.name].append(targets.tolist())
            # Token zero ranks first, token one second.
            logits = torch.tensor([1.0, 0.0]).expand(1, ids.size(1), 2)
            return SimpleNamespace(loss=targets.float().mean(), logits=logits)

    monkeypatch.setattr(perplexity, "_load_model", lambda: (Model("main"), tokenize))
    monkeypatch.setattr(
        cross_perplexity, "_load_distil_model", lambda: (Model("distil"), tokenize)
    )
    gpt2_cache.clear_caches()
    yield calls
    gpt2_cache.clear_caches()


@pytest.mark.parametrize("length", [1024, 1025, 2047, 2099])
def test_pool_only_new_predictions_and_weight_loss_by_token(models, length):
    text = "0" * 1024 + "1" * (length - 1024)
    for name, get in [
        ("main", gpt2_cache.get_gpt2_outputs),
        ("distil", gpt2_cache.get_distil_outputs),
    ]:
        result = get(text)
        assert result["n_tokens"] == length - 1
        assert result["loss"] == pytest.approx((length - 1024) / (length - 1))
        assert [x for part in models[name] for x in part] == list(map(int, text[1:]))
        assert get(text) is result
        assert len(models[name]) == (length - 2) // 1023 + 1


def test_pooled_token_statistics_include_the_tail(models):
    text = "0" * 1024 + "1" * 100
    result = gpt2_cache.get_gpt2_outputs(text)
    assert result["ranks"].tolist() == [0] * 1023 + [1] * 100
    assert result["token_losses"][-1] > result["token_losses"][0]
    assert result["curvature"][-1] < result["curvature"][0]
    assert analyzer.compute_gpt2_signals(text)["perplexity"] == round(
        math.exp(100 / 1123), 2
    )
    assert len(models["main"]) == 2


def test_fast_and_full_samples_include_both_ends_and_have_separate_caches(models):
    text = "01" * 6000
    for fast, limit in [(True, MAX_WINDOWS // 2), (False, MAX_WINDOWS)]:
        with fast_windows(fast):
            result = gpt2_cache.get_gpt2_outputs(text)
            other = gpt2_cache.get_distil_outputs(text)
            ends = result["token_ends"]
            assert ends[0] == 2 and ends[-1] == len(text)
            assert len(ends) == result["n_tokens"] == other["n_tokens"] == limit * 1023
            assert ends == sorted(set(ends))
            starts = ends[::1023]
            gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
            assert max(gaps) - min(gaps) <= 1
            assert len(models["main"]) == len(models["distil"]) == limit
            assert models["main"] == models["distil"]
            models["main"].clear()
            models["distil"].clear()
    gpt2_cache.clear_caches(text)
    assert not gpt2_cache._cache and not gpt2_cache._distil_cache


def test_concurrent_engines_share_all_windows(models):
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(gpt2_cache.get_gpt2_outputs, ["0" * 2048] * 4))
    assert all(result is results[0] for result in results)
    assert len(models["main"]) == 3


def test_failed_pass_can_be_retried(models, monkeypatch):
    text = "1" * 1025

    def unavailable():
        raise RuntimeError("model unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(perplexity, "_load_model", unavailable)
        with pytest.raises(RuntimeError, match="model unavailable"):
            gpt2_cache.get_gpt2_outputs(text)
    assert gpt2_cache.get_gpt2_outputs(text)["n_tokens"] == 1024
