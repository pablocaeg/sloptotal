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


def test_load_model_never_downloads_and_cooldown_skips_disk(monkeypatch, tmp_path):
    reset_fast_onnx_state()
    monkeypatch.delenv("SLOPTOTAL_FAST_ONNX_DIR", raising=False)
    assert is_fast_onnx_available() is False

    with pytest.raises(FileNotFoundError, match="SLOPTOTAL_FAST_ONNX_DIR"):
        fast_mod._load_model()

    # Once the caller has counted enough failures, a call during the cooldown
    # fails immediately without touching disk
    for _ in range(fast_mod.FAILURES_TO_COOLDOWN):
        fast_mod.mark_fast_onnx_failed("load")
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
            analyzer._fast_onnx_engine, "analyze_timed", return_value=fake_result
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

        # Long text (> SHORT_LANE_WORDS) ALSO runs via fast ONNX (capped at 512 tokens inside engine)
        long_text = (
            " ".join(["procurement"] * (analyzer.SHORT_LANE_WORDS + 20)) + f" {nonce}"
        )
        with patch.object(
            analyzer._fast_onnx_engine, "analyze_timed", return_value=fake_result
        ) as mock_analyze:
            out_long = await analyzer.run_fast_onnx_report(
                long_text, source_type="text"
            )
            assert out_long is not None
            assert out_long[1] is False
            mock_analyze.assert_called_once()

        # A runtime error returns None cleanly (caller falls back) and counts as
        # one failure; the cooldown needs FAILURES_TO_COOLDOWN in a row
        reset_fast_onnx_state()
        other_text = sample_text + " Extra sentence to avoid hitting previous cache."
        with patch.object(
            analyzer._fast_onnx_engine,
            "analyze_timed",
            side_effect=RuntimeError("weights missing"),
        ):
            assert (
                await analyzer.run_fast_onnx_report(other_text, source_type="text")
                is None
            )
        assert fast_mod._consecutive_failures == 1
        assert fast_mod._load_failed_until < time.monotonic()

        # An inference over the limit falls back cleanly and counts as a failure
        reset_fast_onnx_state()
        monkeypatch.setattr(analyzer, "FAST_ONNX_TIMEOUT_SECS", 0.05)

        def _slow(_text: str, on_start=None):
            if on_start:
                on_start()
            time.sleep(0.25)
            return fake_result

        timeout_text = other_text + " One more sentence for timeout test."
        with patch.object(
            analyzer._fast_onnx_engine, "analyze_timed", side_effect=_slow
        ):
            assert (
                await analyzer.run_fast_onnx_report(timeout_text, source_type="text")
                is None
            )
        assert fast_mod._consecutive_failures == 1
        assert fast_mod._load_failed_until < time.monotonic()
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

            # Fast lane slot must be released immediately; standard lane holds the full scan!
            status = qm.queue_status()
            assert status["fast"]["active"] == 0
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


def _fake_fast(score: float = 0.2) -> EngineResult:
    return EngineResult(
        engine_name="SlopTotal Multilingual Fast",
        score=score,
        verdict=score_to_engine_verdict(score),
        details="test",
        description="test",
    )


def test_burst_waiting_for_the_model_never_times_out_or_disables(monkeypatch):
    """16 at once on one thread: each waits far longer than the timeout, but
    only the inference itself is timed, so none fails and fast mode stays on."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import app.analyzer as analyzer

    reset_fast_onnx_state()
    executor = ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(analyzer, "_fast_model_executor", executor)
    monkeypatch.setattr(analyzer, "FAST_ONNX_TIMEOUT_SECS", 0.2)
    model = threading.Lock()  # the model is used by one text at a time

    def _infer(_text, on_start=None):
        with model:
            if on_start:
                on_start()
            time.sleep(0.05)
        return _fake_fast()

    async def _run():
        with patch.object(
            analyzer._fast_onnx_engine, "analyze_timed", side_effect=_infer
        ):
            t0 = time.monotonic()
            results = await asyncio.gather(
                *(analyzer.fast_model_score(f"text {i}") for i in range(16))
            )
            return results, time.monotonic() - t0

    try:
        results, elapsed = asyncio.run(_run())
    finally:
        executor.shutdown(wait=True)
    assert elapsed > 0.2 * 2  # the last ones waited well past the timeout
    assert all(r is not None for r in results)
    assert fast_mod._consecutive_failures == 0
    assert fast_mod._load_failed_until == 0.0


def test_three_failures_in_a_row_disable_and_a_success_resets(monkeypatch):
    import app.analyzer as analyzer

    reset_fast_onnx_state()
    outcomes = iter(
        [RuntimeError("boom"), RuntimeError("boom"), "ok"]
        + [RuntimeError("boom")] * fast_mod.FAILURES_TO_COOLDOWN
    )

    def _infer(_text, on_start=None):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return _fake_fast()

    async def _run():
        with patch.object(
            analyzer._fast_onnx_engine, "analyze_timed", side_effect=_infer
        ):
            assert await analyzer.fast_model_score("a") is None
            assert await analyzer.fast_model_score("b") is None
            assert fast_mod._load_failed_until == 0.0
            assert await analyzer.fast_model_score("c") is not None  # resets
            for i in range(fast_mod.FAILURES_TO_COOLDOWN - 1):
                assert await analyzer.fast_model_score(f"d{i}") is None
                assert fast_mod._load_failed_until == 0.0
            assert await analyzer.fast_model_score("last") is None

    asyncio.run(_run())
    assert fast_mod._load_failed_until > time.monotonic()
    reset_fast_onnx_state()


def test_full_fast_lane_answers_202_then_429_and_never_uses_full_or_short(
    monkeypatch,
):
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(
            max_snippet=1,
            max_quick=1,
            max_full=1,
            max_short=1,
            max_fast=1,
            fast_queue=2,
        )
        await qm.start()
        gate = asyncio.Event()
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)

            async def _slow_fast(text, source_type="text", source=""):
                await gate.wait()
                return ("fastrep", False)

            async def _no_standard(*a, **k):
                raise AssertionError("fast burst must not use full/short")

            monkeypatch.setattr(web_routes, "run_fast_onnx_report", _slow_fast)
            monkeypatch.setattr(web_routes, "start_analysis", _no_standard)
            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )

            def body(i):
                return WebAnalyzeRequest(
                    text=f"Sample paragraph number {i} with well over fifty characters in it.",
                    fast=True,
                )

            running = asyncio.create_task(api_web_analyze(req, body(0)))
            await asyncio.sleep(0.05)
            queued = [await api_web_analyze(req, body(i)) for i in (1, 2)]
            assert [r.status_code for r in queued] == [202, 202]
            rejected = await api_web_analyze(req, body(3))
            assert rejected.status_code == 429
            assert b"retry_after" in rejected.body
            status = qm.queue_status()
            assert status["full"]["active"] == status["short"]["active"] == 0
            assert status["full"]["queued"] == status["short"]["queued"] == 0

            gate.set()
            assert await running == {"status": "started", "report_id": "fastrep"}
        finally:
            gate.set()
            await qm.stop()

    asyncio.run(_run())


def test_long_text_fast_jump_runs_on_fast_lane_and_cancels_full_ticket(monkeypatch):
    """A >SHORT_LANE_WORDS text queued in 'full' can jump to 'fast', get an instant
    result without touching 'full', and cancel its waiting 'full' ticket immediately
    so callers behind it move up and the heavy slot is never wasted."""
    import json

    import app.analyzer as analyzer
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(
            max_snippet=1,
            max_quick=1,
            max_full=1,
            max_short=1,
            max_fast=2,
            fast_queue=4,
        )
        await qm.start()
        full_gate = asyncio.Event()
        executed_full: list[str] = []
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)

            async def _fake_start(
                text,
                source_type="text",
                source="",
                _queue_managed=False,
                lane="full",
                fast=False,
            ):
                executed_full.append(text[:16])
                return f"fullrep-{len(executed_full)}", False

            async def _fake_wait(_rid: str):
                await full_gate.wait()

            monkeypatch.setattr(web_routes, "start_analysis", _fake_start)
            monkeypatch.setattr(web_routes, "wait_until_done", _fake_wait)
            monkeypatch.setattr(
                web_routes,
                "run_fast_onnx_report",
                AsyncMock(return_value=("fastlongrep1", False)),
            )

            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )

            def long_text(tag: str) -> str:
                return f"{tag} " + " ".join(
                    ["document"] * (analyzer.SHORT_LANE_WORDS + 40)
                )

            # 1) Occupy the single 'full' slot
            r0 = await api_web_analyze(
                req, WebAnalyzeRequest(text=long_text("JOB0"), fast=False)
            )
            assert r0 == {"status": "started", "report_id": "fullrep-1"}

            # 2) Queue two more long texts behind it: JOB1 (pos 1) and JOB2 (pos 2)
            r1 = await api_web_analyze(
                req, WebAnalyzeRequest(text=long_text("JOB1"), fast=False)
            )
            r2 = await api_web_analyze(
                req, WebAnalyzeRequest(text=long_text("JOB2"), fast=False)
            )
            assert r1.status_code == 202 and r2.status_code == 202
            d1 = json.loads(r1.body)
            d2 = json.loads(r2.body)
            t1, tok1 = d1["ticket_id"], d1["cancel_token"]
            t2, tok2 = d2["ticket_id"], d2["cancel_token"]
            assert qm.get_ticket_status(t2)["position"] == 2

            # 3) JOB1 jumps to fast passing cancel_ticket_id=t1 and cancel_token=tok1
            jump = await api_web_analyze(
                req,
                WebAnalyzeRequest(
                    text=long_text("JOB1"),
                    fast=True,
                    cancel_ticket_id=t1,
                    cancel_token=tok1,
                ),
            )
            assert jump == {"status": "started", "report_id": "fastlongrep1"}
            # t1 is cancelled immediately; JOB2 moves up to position 1
            assert qm.get_ticket_status(t1) is None
            assert qm.get_ticket_status(t2)["position"] == 1
            assert qm.queue_status()["full"]["queued"] == 1
            # Cancelling unknown, wrong-lane, empty-hash, or wrong-token ticket is a safe no-op
            assert (
                qm.cancel("does-not-exist", expected_text_hash="x", cancel_token="tok")
                is False
            )
            assert (
                qm.cancel(
                    t2,
                    expected_text_hash="",
                    cancel_token=tok2,
                    endpoints=("full",),
                )
                is False
            )
            assert (
                qm.cancel(
                    t2,
                    expected_text_hash=qm._tickets[t2].text_hash,
                    cancel_token="wrong-token",
                    endpoints=("full",),
                )
                is False
            )
            assert (
                qm.cancel(
                    t2,
                    expected_text_hash=qm._tickets[t2].text_hash,
                    cancel_token=tok2,
                    endpoints=("fast",),
                )
                is False
            )

            # 4) Release JOB0: worker must skip cancelled JOB1 and run ONLY JOB2
            full_gate.set()
            await asyncio.sleep(0.1)
            assert any(tag.startswith("JOB0") for tag in executed_full)
            assert any(tag.startswith("JOB2") for tag in executed_full)
            assert not any(tag.startswith("JOB1") for tag in executed_full)
            assert qm.queue_status()["full"]["queued"] == 0
        finally:
            full_gate.set()
            await qm.stop()

    asyncio.run(_run())


def test_failed_fast_jump_preserves_original_full_ticket(monkeypatch):
    """If the fast lane is full (429), the caller's original full ticket stays intact."""
    import json

    import app.analyzer as analyzer
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(
            max_snippet=1,
            max_quick=1,
            max_full=1,
            max_short=1,
            max_fast=1,
            fast_queue=0,
        )
        await qm.start()
        full_gate = asyncio.Event()
        fast_gate = asyncio.Event()
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)

            async def _fake_start(*a, **k):
                return "fullrep", False

            async def _fake_wait(_rid: str):
                await full_gate.wait()

            async def _slow_fast(*a, **k):
                await fast_gate.wait()
                return ("fastrep", False)

            monkeypatch.setattr(web_routes, "start_analysis", _fake_start)
            monkeypatch.setattr(web_routes, "wait_until_done", _fake_wait)
            monkeypatch.setattr(web_routes, "run_fast_onnx_report", _slow_fast)

            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            long_a = "A " + " ".join(["essay"] * (analyzer.SHORT_LANE_WORDS + 20))
            long_b = "B " + " ".join(["essay"] * (analyzer.SHORT_LANE_WORDS + 20))

            # Fill 'full' active slot and queue long_b
            await api_web_analyze(req, WebAnalyzeRequest(text=long_a, fast=False))
            queued_b = await api_web_analyze(
                req, WebAnalyzeRequest(text=long_b, fast=False)
            )
            assert queued_b.status_code == 202
            tb = json.loads(queued_b.body)["ticket_id"]

            # Saturate 'fast' lane (max_fast=1, fast_queue=0)
            fast_holder = asyncio.create_task(
                api_web_analyze(
                    req,
                    WebAnalyzeRequest(
                        text="Holding the only fast slot right now with enough characters.",
                        fast=True,
                    ),
                )
            )
            await asyncio.sleep(0.05)

            # Jump from tb gets 429; tb must remain queued!
            rejected = await api_web_analyze(
                req,
                WebAnalyzeRequest(text=long_b, fast=True, cancel_ticket_id=tb),
            )
            assert rejected.status_code == 429
            assert qm.get_ticket_status(tb)["status"] == "queued"

            fast_gate.set()
            await fast_holder
        finally:
            full_gate.set()
            fast_gate.set()
            await qm.stop()

    asyncio.run(_run())


def test_shared_dedup_ticket_keeps_other_subscriber_alive_and_requires_matching_text(
    monkeypatch,
):
    """BLOQUEA 1: When two users submit identical text (e.g. 'Try a sample') and
    share one queued ticket, one jumping to fast only unsubscribes itself and
    leaves the ticket alive for the second waiter. A wrong text cannot cancel it."""
    import json

    import app.analyzer as analyzer
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(
            max_snippet=1,
            max_quick=1,
            max_full=1,
            max_short=1,
            max_fast=2,
            fast_queue=4,
        )
        await qm.start()
        full_gate = asyncio.Event()
        executed_full: list[str] = []
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)

            async def _fake_start(text, **k):
                executed_full.append(text[:16])
                return f"fullrep-{len(executed_full)}", False

            async def _fake_wait(_rid: str):
                await full_gate.wait()

            monkeypatch.setattr(web_routes, "start_analysis", _fake_start)
            monkeypatch.setattr(web_routes, "wait_until_done", _fake_wait)
            monkeypatch.setattr(
                web_routes,
                "run_fast_onnx_report",
                AsyncMock(return_value=("fastshared1", False)),
            )

            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            blocker = "BLOCKER " + " ".join(
                ["sample"] * (analyzer.SHORT_LANE_WORDS + 30)
            )
            shared_text = "SHARED " + " ".join(
                ["sample"] * (analyzer.SHORT_LANE_WORDS + 30)
            )
            other_text = "OTHER " + " ".join(
                ["different"] * (analyzer.SHORT_LANE_WORDS + 30)
            )

            # Fill the single 'full' slot
            await api_web_analyze(req, WebAnalyzeRequest(text=blocker, fast=False))

            # Two users submit the exact same text and share one ticket with distinct cancel_tokens
            q1 = await api_web_analyze(
                req, WebAnalyzeRequest(text=shared_text, fast=False)
            )
            q2 = await api_web_analyze(
                req, WebAnalyzeRequest(text=shared_text, fast=False)
            )
            assert q1.status_code == 202 and q2.status_code == 202
            d1, d2 = json.loads(q1.body), json.loads(q2.body)
            shared_tid = d1["ticket_id"]
            tok1, tok2 = d1["cancel_token"], d2["cancel_token"]
            assert d2["ticket_id"] == shared_tid
            assert tok1 != tok2
            assert qm._tickets[shared_tid].cancel_tokens == {tok1, tok2}

            # A different text passing shared_tid+tok1 cannot cancel or consume tok1
            wrong_jump = await api_web_analyze(
                req,
                WebAnalyzeRequest(
                    text=other_text,
                    fast=True,
                    cancel_ticket_id=shared_tid,
                    cancel_token=tok1,
                ),
            )
            assert wrong_jump == {"status": "started", "report_id": "fastshared1"}
            assert qm._tickets[shared_tid].cancel_tokens == {tok1, tok2}

            # User 1 jumps with matching text + tok1: consumes ONLY tok1; ticket stays alive!
            jump1 = await api_web_analyze(
                req,
                WebAnalyzeRequest(
                    text=shared_text,
                    fast=True,
                    cancel_ticket_id=shared_tid,
                    cancel_token=tok1,
                ),
            )
            assert jump1 == {"status": "started", "report_id": "fastshared1"}
            assert qm.get_ticket_status(shared_tid)["status"] == "queued"
            assert qm._tickets[shared_tid].cancel_tokens == {tok2}

            # User 1 retries/double-clicks with the SAME tok1: single-use no-op, NEVER kills User 2!
            jump1_retry = await api_web_analyze(
                req,
                WebAnalyzeRequest(
                    text=shared_text,
                    fast=True,
                    cancel_ticket_id=shared_tid,
                    cancel_token=tok1,
                ),
            )
            assert jump1_retry == {"status": "started", "report_id": "fastshared1"}
            assert qm.get_ticket_status(shared_tid)["status"] == "queued"
            assert qm._tickets[shared_tid].cancel_tokens == {tok2}
            assert qm.queue_status()["full"]["queued"] == 1

            # Release blocker: User 2's shared ticket still runs and completes!
            full_gate.set()
            await asyncio.sleep(0.1)
            assert any(t.startswith("SHARED") for t in executed_full)
            done = qm.get_ticket_status(shared_tid)
            assert done is not None and done["status"] == "completed"
        finally:
            full_gate.set()
            await qm.stop()

    asyncio.run(_run())


def test_cancel_refuses_in_progress_ticket_and_keeps_it_pollable():
    """BLOQUEA 2: Once a worker starts executing a queued ticket, cancel() must
    return False and leave the ticket pollable ('processing' -> 'completed')."""

    async def _run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        first_gate = asyncio.Event()
        second_started = asyncio.Event()
        second_gate = asyncio.Event()
        try:

            async def _first_exec(_payload):
                return {"report_id": "r1", "_hold": first_gate.wait()}

            async def _second_exec(_payload):
                second_started.set()
                await second_gate.wait()
                return {"report_id": "r2"}

            r1 = await qm.submit("full", {}, "h1", _first_exec)
            assert r1["status"] == "completed"

            q2 = await qm.submit("full", {}, "h2", _second_exec)
            assert q2["status"] == "queued"
            t2, tok2 = q2["ticket_id"], q2["cancel_token"]

            # Release first so worker starts executing t2
            first_gate.set()
            await asyncio.wait_for(second_started.wait(), timeout=2.0)

            # t2 is now executing: cancel must return False and NOT drop it (no 404)
            assert (
                qm.cancel(
                    t2,
                    expected_text_hash="h2",
                    cancel_token=tok2,
                    endpoints=("full",),
                )
                is False
            )
            st = qm.get_ticket_status(t2)
            assert st == {"status": "processing"}

            # Finish t2 and confirm it reaches completed
            second_gate.set()
            await asyncio.sleep(0.05)
            done = qm.get_ticket_status(t2)
            assert done == {"status": "completed", "result": {"report_id": "r2"}}
        finally:
            first_gate.set()
            second_gate.set()
            await qm.stop()

    asyncio.run(_run())


def test_queued_fast_jump_cancels_only_on_success_and_keeps_spot_on_failure(
    monkeypatch,
):
    """DETALLE (a): When a jump to fast is queued (202), the old full ticket is
    NOT cancelled until fast finishes successfully; if fast fails, the caller keeps
    its original full ticket via redirect_ticket_id."""
    import json

    import app.analyzer as analyzer
    import app.routes.web as web_routes

    async def _run():
        qm = QueueManager(
            max_snippet=1,
            max_quick=1,
            max_full=1,
            max_short=1,
            max_fast=1,
            fast_queue=4,
        )
        await qm.start()
        full_gate = asyncio.Event()
        fast_gate = asyncio.Event()
        try:
            monkeypatch.setattr(web_routes, "FAST_ONNX_ENABLED", True)
            monkeypatch.setattr(web_routes, "is_fast_onnx_available", lambda: True)

            async def _fake_start(*a, **k):
                return "fullrep", False

            async def _fake_wait(_rid: str):
                await full_gate.wait()

            call_count = 0

            async def _fast_fn(text, source_type="text", source=""):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    await fast_gate.wait()
                    return ("fast_holder", False)
                # Second call (the queued jump) fails!
                return None

            monkeypatch.setattr(web_routes, "start_analysis", _fake_start)
            monkeypatch.setattr(web_routes, "wait_until_done", _fake_wait)
            monkeypatch.setattr(web_routes, "run_fast_onnx_report", _fast_fn)

            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            long_a = "A " + " ".join(["essay"] * (analyzer.SHORT_LANE_WORDS + 20))
            long_b = "B " + " ".join(["essay"] * (analyzer.SHORT_LANE_WORDS + 20))

            # Occupy full and queue long_b
            await api_web_analyze(req, WebAnalyzeRequest(text=long_a, fast=False))
            qb = await api_web_analyze(req, WebAnalyzeRequest(text=long_b, fast=False))
            tb = json.loads(qb.body)["ticket_id"]

            # Occupy the single fast slot so the jump gets queued (202)
            holder = asyncio.create_task(
                api_web_analyze(
                    req,
                    WebAnalyzeRequest(
                        text="Holding the single fast slot with over fifty characters.",
                        fast=True,
                    ),
                )
            )
            await asyncio.sleep(0.05)

            # Jump from tb -> queued (202) in fast; tb must NOT be cancelled yet!
            tb_tok = json.loads(qb.body)["cancel_token"]
            jump = await api_web_analyze(
                req,
                WebAnalyzeRequest(
                    text=long_b,
                    fast=True,
                    cancel_ticket_id=tb,
                    cancel_token=tb_tok,
                ),
            )
            assert jump.status_code == 202
            fast_tid = json.loads(jump.body)["ticket_id"]
            assert qm.get_ticket_status(tb)["status"] == "queued"

            # Release fast holder -> queued jump runs and fails (returns None)
            fast_gate.set()
            await holder
            await asyncio.sleep(0.1)

            # tb is STILL queued and fast_tid redirects back to tb!
            assert qm.get_ticket_status(tb)["status"] == "queued"
            ft = qm.get_ticket_status(fast_tid)
            assert ft == {"status": "completed", "result": {"redirect_ticket_id": tb}}
        finally:
            full_gate.set()
            fast_gate.set()
            await qm.stop()

    asyncio.run(_run())
