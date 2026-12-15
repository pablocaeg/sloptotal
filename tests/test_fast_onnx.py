"""Tests for SlopTotal Multilingual Fast ONNX engine and fail-safe fast report path."""

import asyncio
from unittest.mock import patch

import pytest

from app.engines.classifier_sloptotal_fast import (
    ClassifierSlopTotalFastEngine,
    calibrate_logit,
    normalize_for_fast_detector,
)
from app.schemas import EngineResult, Verdict


def test_normalize_strips_zero_width_and_folds_latin_homoglyphs():
    # Zero-width spaces removed
    assert normalize_for_fast_detector("hello\u200bworld\ufeff!") == "helloworld!"
    # Cyrillic 'а', 'е', 'о' mixed into English sentence folded to Latin
    spoofed = "This is \u0430 t\u0435st s\u0435nt\u0435nc\u0435 with hom\u043eglyphs."
    assert normalize_for_fast_detector(spoofed) == "This is a test sentence with homoglyphs."
    # Pure Russian prose stays Cyrillic (no corruption of Russian script)
    russian = "Привет мир, это обычный текст на русском языке."
    assert normalize_for_fast_detector(russian) == russian


def test_calibrate_logit_monotonic_bounds():
    knots = [[-4.0, 0.0], [-1.0, 20.0], [0.0, 50.0], [2.0, 85.0], [5.0, 100.0]]
    assert calibrate_logit(-10.0, knots) == 0.0
    assert calibrate_logit(10.0, knots) == 100.0
    assert calibrate_logit(0.0, knots) == 50.0
    assert calibrate_logit(-1.0, knots) < calibrate_logit(2.0, knots)


def test_run_fast_onnx_report_persists_complete_7_engine_report_and_fallback(tmp_path, monkeypatch):
    import app.analyzer as analyzer
    import app.database as database

    db_file = tmp_path / "test_fast.db"
    monkeypatch.setattr(database, "DATABASE_PATH", str(db_file))
    database.cleanup_connections()

    fake_result = EngineResult(
        engine_name="SlopTotal Multilingual Fast",
        score=0.142,
        verdict=Verdict.CLEAN,
        details="307M multilingual ONNX model (0.992 SlopBench AUC, 14 languages) · 42 tokens",
        description="test",
    )

    sample_text = (
        "This is a genuine human written paragraph with enough characters and words "
        "to pass the minimum length check and trigger all six instant heuristic engines."
    )

    async def _run():
        await database.init_db()
        with patch.object(analyzer._fast_onnx_engine, "analyze", return_value=fake_result):
            out1 = await analyzer.run_fast_onnx_report(sample_text, source_type="text")
            assert out1 is not None
            rid1, cached1 = out1
            assert cached1 is False

            report = await database.get_report(rid1)
            assert report is not None
            assert report.engines_total == 7
            assert len(report.engine_results) == 7
            assert report.overall_score == pytest.approx(14.2, abs=0.1)
            assert any(r.engine_name == "SlopTotal Multilingual Fast" for r in report.engine_results)

            # Second call hits FAST_ONNX_TAG cache
            out2 = await analyzer.run_fast_onnx_report(sample_text, source_type="text")
            assert out2 == (rid1, True)

            # Full calibration cache must NOT return the fast report
            from app.cache import compute_text_hash

            full_cached = await database.get_report_by_hash(
                compute_text_hash(sample_text), analyzer.CALIBRATION_VERSION
            )
            assert full_cached is None

        # Fail-safe fallback: ONNX failure returns None cleanly instead of raising
        other_text = sample_text + " Extra sentence to avoid hitting previous cache."
        with patch.object(
            analyzer._fast_onnx_engine, "analyze", side_effect=RuntimeError("weights missing")
        ):
            out_fail = await analyzer.run_fast_onnx_report(other_text, source_type="text")
            assert out_fail is None

    asyncio.run(_run())
    database.cleanup_connections()
