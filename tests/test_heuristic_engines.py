"""The regex/statistics engines need no model weights, so they can be pinned
down exactly. The neural engines are measured in tests/eval/ instead."""

import pytest

from app.engines.formulaic import FormulaicEngine
from app.engines.linguistic import LinguisticEngine
from app.engines.readability import ReadabilityEngine
from app.engines.sentiment import SentimentEngine
from app.engines.structural import StructuralEngine
from app.engines.vocabulary import VocabularyEngine
from tests.samples import AI_TEXT, HUMAN_TEXT

ENGINES = [
    LinguisticEngine,
    FormulaicEngine,
    StructuralEngine,
    VocabularyEngine,
    ReadabilityEngine,
    SentimentEngine,
]


@pytest.mark.parametrize("engine_cls", ENGINES)
@pytest.mark.parametrize("text", [AI_TEXT, HUMAN_TEXT, "Too short."])
def test_engine_returns_valid_result(engine_cls, text):
    engine = engine_cls()
    result = engine.analyze(text)
    assert 0.0 <= result.score <= 1.0
    assert result.engine_name == engine.name
    assert engine.engine_type in {
        "neural",
        "statistical",
        "linguistic",
        "embedding",
        "classifier",
    }


@pytest.mark.parametrize("engine_cls", [LinguisticEngine, FormulaicEngine])
def test_stock_phrases_score_higher_than_plain_prose(engine_cls):
    engine = engine_cls()
    assert engine.analyze(AI_TEXT).score > engine.analyze(HUMAN_TEXT).score


def test_the_chinese_engine_does_not_run_on_other_languages(monkeypatch):
    """Outside Chinese it reports a neutral 0.5 and never loads its model."""
    from app.engines import classifier_zh

    def boom():
        raise AssertionError("model loaded for a non-Chinese text")

    monkeypatch.setattr(classifier_zh, "_load_model", boom)
    result = classifier_zh.ClassifierChineseEngine().analyze(
        "The council approved the plan after months of debate, and residents "
        "said nobody had asked them about it."
    )
    assert result.score == 0.5
    assert "Chinese text only" in result.details
