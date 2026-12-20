"""The shared GPT-2 forward-pass cache is freed one text at a time.

Several analyses run at once. When one finished, the cache used to be emptied
whole, so an analysis whose GPT-2 engines had not all run yet paid for the same
forward pass again.
"""

import asyncio

from app import analyzer
from app.engines import gpt2_cache


def _fill(*texts: str) -> None:
    for text in texts:
        gpt2_cache._cache[hash(text)] = {"n_tokens": len(text)}
        gpt2_cache._distil_cache[hash(text)] = {"n_tokens": len(text)}


def test_clearing_one_text_keeps_the_others():
    gpt2_cache.clear_caches()
    _fill("first text", "second text")

    gpt2_cache.clear_caches("first text")

    assert hash("first text") not in gpt2_cache._cache
    assert hash("first text") not in gpt2_cache._distil_cache
    assert gpt2_cache._cache[hash("second text")] == {"n_tokens": 11}
    assert gpt2_cache._distil_cache[hash("second text")] == {"n_tokens": 11}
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

    assert hash("finished text") not in gpt2_cache._cache
    assert hash("text of another analysis") in gpt2_cache._cache
    assert hash("text of another analysis") in gpt2_cache._distil_cache
    assert "report-a" not in analyzer._texts
    gpt2_cache.clear_caches()
