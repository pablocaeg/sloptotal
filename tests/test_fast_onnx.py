"""Tests for SlopTotal Multilingual Fast ONNX engine, fail-safe fallback, and queue limits."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.engines import classifier_sloptotal_fast as fast_mod
from app.engines.classifier_sloptotal_fast import (
    calibrate_logit,
    is_fast_onnx_available,
    normalize_for_fast_detector,
    reset_fast_onnx_state,
)
from app.queue_manager import QueueManager
from app.routes.web import _report_notes, api_web_analyze
from app.schemas import EngineResult, WebAnalyzeRequest, score_to_engine_verdict


def test_normalize_strips_zero_width_and_folds_latin_homoglyphs():
    assert normalize_for_fast_detector("hello\u200bworld\ufeff!") == "helloworld!"
    spoofed = "This is \u0430 t\u0435st s\u0435nt\u0435nc\u0435 with hom\u043eglyphs."
    assert (
        normalize_for_fast_detector(spoofed)
        == "This is a test sentence with homoglyphs."
    )
    russian = "Привет мир, это обычный текст на русском языке."
    assert normalize_for_fast_detector(russian) == russian


def test_calibrate_logit_monotonic_bounds():
    knots = [[-4.0, 0.0], [-1.0, 20.0], [0.0, 50.0], [2.0, 85.0], [5.0, 100.0]]
    assert calibrate_logit(-10.0, knots) == 0.0
    assert calibrate_logit(10.0, knots) == 100.0
    assert calibrate_logit(0.0, knots) == 50.0
    assert calibrate_logit(-1.0, knots) < calibrate_logit(2.0, knots)


def test_load_model_never_downloads_and_caches_failure_cooldown(monkeypatch, tmp_path):
    reset_fast_onnx_state()
    monkeypatch.delenv("SLOPTOTAL_FAST_ONNX_DIR", raising=False)
    assert is_fast_onnx_available() is False

    with pytest.raises(FileNotFoundError, match="SLOPTOTAL_FAST_ONNX_DIR"):
        fast_mod._load_model()

    # Subsequent call during cooldown fails immediately without touching disk
    assert is_fast_onnx_available() is False
    with pytest.raises(RuntimeError, match="cooldown"):
        fast_mod._load_model()

    # Missing files inside configured dir also fail cleanly
    reset_fast_onnx_state()
    monkeypatch.setenv("SLOPTOTAL_FAST_ONNX_DIR", str(tmp_path))
    assert is_fast_onnx_available() is False
    with pytest.raises(FileNotFoundError, match="Missing fast ONNX files"):
        fast_mod._load_model()
    reset_fast_onnx_state()


def test_run_fast_onnx_report_persists_flag_threshold_notes_timeout_and_fallback(
    monkeypatch,
):
    import uuid

    import app.analyzer as analyzer
    import app.database as database

    fake_result = EngineResult(
        engine_name="SlopTotal Multilingual Fast",
        score=0.42,  # >= 0.4 full-pipeline threshold, < 0.5
        verdict=score_to_engine_verdict(0.42),
        details="307M multilingual ONNX model (0.992 EN / 0.953 14-lang AUC) · 2048 tokens; long text trimmed: head+tail sampled (2500 tokens, middle omitted)",
        description="test",
    )

    nonce = uuid.uuid4().hex
    sample_text = (
        f"This is a genuine human written paragraph ({nonce}) with enough characters and words "
        "to pass the minimum length check and trigger all six instant heuristic engines."
    )

    async def _run():
        await database.init_database()
        monkeypatch.setattr(analyzer, "is_fast_onnx_available", lambda: True)
        with patch.object(
            analyzer._fast_onnx_engine, "analyze", return_value=fake_result
        ):
            out1 = await analyzer.run_fast_onnx_report(sample_text, source_type="text")
            assert out1 is not None
            rid1, cached1 = out1
            assert cached1 is False

            report = await database.get_report(rid1)
            assert report is not None
            assert report.engines_total == 7
            assert len(report.engine_results) == 7
            assert report.overall_score == pytest.approx(42.0, abs=0.1)
            # Flagging threshold matches full pipeline (>= 0.4)
            assert report.engines_flagged >= 1
            assert any(
                r.engine_name == "SlopTotal Multilingual Fast"
                for r in report.engine_results
            )

            # Report notes disclose fast mode + long-text trimming (512 tokens)
            notes = _report_notes(report)
            assert any("informational only" in n for n in notes)
            assert any("512 tokens" in n for n in notes)

            # Second call hits FAST_ONNX_TAG cache
            out2 = await analyzer.run_fast_onnx_report(sample_text, source_type="text")
            assert out2 == (rid1, True)

            # Full calibration cache must NOT return the fast report
            from app.cache import compute_text_hash

            full_cached = await database.get_report_by_hash(
                compute_text_hash(sample_text), analyzer.CALIBRATION_VERSION
            )
            assert full_cached is None

        # Long text (> SHORT_LANE_WORDS) skips ONNX completely without touching engine
        long_text = " ".join(["procurement"] * (analyzer.SHORT_LANE_WORDS + 20))
        with patch.object(analyzer._fast_onnx_engine, "analyze") as mock_analyze:
            assert (
                await analyzer.run_fast_onnx_report(long_text, source_type="text")
                is None
            )
            mock_analyze.assert_not_called()

        # Fail-safe fallback on runtime error returns None cleanly and triggers 300s cooldown
        reset_fast_onnx_state()
        other_text = sample_text + " Extra sentence to avoid hitting previous cache."
        with patch.object(
            analyzer._fast_onnx_engine,
            "analyze",
            side_effect=RuntimeError("weights missing"),
        ):
            assert (
                await analyzer.run_fast_onnx_report(other_text, source_type="text")
                is None
            )
        assert fast_mod._load_failed_until > time.monotonic()

        # Timeout falls back cleanly AND activates the 300s cooldown
        reset_fast_onnx_state()
        monkeypatch.setattr(analyzer, "FAST_ONNX_TIMEOUT_SECS", 0.05)

        def _slow(_text: str):
            time.sleep(0.25)
            return fake_result

        timeout_text = other_text + " One more sentence for timeout test."
        with patch.object(analyzer._fast_onnx_engine, "analyze", side_effect=_slow):
            assert (
                await analyzer.run_fast_onnx_report(timeout_text, source_type="text")
                is None
            )
        assert fast_mod._load_failed_until > time.monotonic()
        reset_fast_onnx_state()

    asyncio.run(_run())


def test_web_fallback_reenqueues_into_standard_lane_without_holding_quick_slot(
    monkeypatch,
):
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(max_snippet=2, max_quick=2, max_full=1, max_short=1)
        await qm.start()
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)
            monkeypatch.setattr(
                web_routes, "run_fast_onnx_report", AsyncMock(return_value=None)
            )

            hold_gate = asyncio.Event()

            async def _fake_start(
                text,
                source_type="text",
                source="",
                _queue_managed=False,
                lane="full",
                fast=False,
            ):
                assert _queue_managed is True
                assert lane in ("short", "full")
                return "stdrep123456", False

            async def _fake_wait(_rid: str):
                await hold_gate.wait()

            monkeypatch.setattr(web_routes, "start_analysis", _fake_start)
            monkeypatch.setattr(web_routes, "wait_until_done", _fake_wait)

            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            body = WebAnalyzeRequest(
                text="This is a valid sample paragraph with well over fifty characters for fallback testing.",
                fast=True,
            )
            resp = await api_web_analyze(req, body)
            assert resp == {"status": "started", "report_id": "stdrep123456"}

            # Quick lane slot must be released immediately; standard lane holds the full scan!
            status = qm.queue_status()
            assert status["quick"]["active"] == 0
            assert status["short"]["active"] == 1

            hold_gate.set()
            await asyncio.sleep(0.05)
            assert qm.queue_status()["short"]["active"] == 0
        finally:
            await qm.stop()

    asyncio.run(_run())


def test_queue_ticket_returns_http_error_when_fallback_rejected():
    from fastapi.responses import JSONResponse

    from app.routes.queue import api_queue_ticket

    async def _run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        try:
            qm._results["t_err_429"] = {
                "result": {
                    "error": "Server overloaded — short queue full",
                    "retry_after": 5,
                },
                "expires": time.monotonic() + 60,
            }
            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            resp = await api_queue_ticket(req, "t_err_429")
            assert isinstance(resp, JSONResponse)
            assert resp.status_code == 429
        finally:
            await qm.stop()

    asyncio.run(_run())
