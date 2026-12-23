"""Fast-first web analysis: the fast verdict at once, the cheaper engines in a
background lane, the large models on request (app/fast_first.py).

No model runs here: `_run_engine` is replaced by a stand-in that gives every
engine a fixed score, so what is under test is which engines run when, what
the report says about the ones that have not, and that the final score is the
one a full analysis gives."""

import asyncio
import logging
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.fast_first as ff
from app import analyzer, config
from app.analyzer import FAST_FIRST_FULL_TAG, FAST_ONNX_TAG, FAST_TAG, _engines
from app.cache import compute_text_hash
from app.calibration import CALIBRATION_VERSION, calibrated_score
from app.database import (
    create_report,
    get_report,
    get_report_engines,
    get_report_summary,
    init_database,
    insert_engine_result_sync,
    mark_report_complete,
    update_report_score,
)
from app.queue_manager import QueueManager
from app.routes.api import api_report as api_get_report
from app.routes.web import (
    _report_notes,
    api_web_analyze,
    api_web_report_full,
    api_web_report_progress,
)
from app.schemas import EngineResult, WebAnalyzeRequest, score_to_engine_verdict

ENGLISH = (
    "The committee met on Tuesday to review the budget for the coming year, and "
    "it was clear from the start that nobody in the room agreed on anything. "
) * 30
CHINESE = (
    "委员会星期二开会审议来年的预算，从一开始就很清楚，会议室里没有人同意任何事情。"
    * 30
)
INSTANT = (
    "linguistic",
    "vocabulary",
    "structural",
    "sentiment",
    "readability",
    "formulaic",
)
SCORES = {
    key: min(0.99, round(0.05 + 0.04 * i, 2)) for i, (key, _e) in enumerate(_engines)
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    asyncio.run(init_database())
    ff.reset_state()
    monkeypatch.setattr(ff, "_queue_manager", None)
    # The switch (SLOPTOTAL_WEB_FAST_FIRST) is on unless a test turns it off.
    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", True)
    yield
    ff.reset_state()


def _result(key: str, text: str = "") -> EngineResult:
    engine = dict(_engines)[key]
    score = SCORES[key]
    return EngineResult(
        engine_name=engine.name,
        score=score,
        verdict=score_to_engine_verdict(score),
        details="stand-in",
        description=engine.description,
    )


@pytest.fixture
def ran(monkeypatch):
    """Replace the engines by stand-ins; the list records what ran, in order."""
    calls: list[str] = []

    def fake(engine, text, fast=False):
        key = next(k for k, e in _engines if e is engine)
        calls.append(key)
        return _result(key)

    monkeypatch.setattr(ff, "_run_engine", fake)
    return calls


async def _fast_report(
    text: str = ENGLISH,
    tag: str = FAST_ONNX_TAG,
    fast: float = 0.91,
    text_hash: str | None = None,
) -> str:
    """A report as run_fast_onnx_report leaves it: the fast model and the six
    instant checks, complete, scored by the fast model alone."""
    report_id = uuid.uuid4().hex[:12]
    await create_report(
        report_id, text_hash or uuid.uuid4().hex, "text", "s", text, 900, 7
    )
    insert_engine_result_sync(
        report_id, ff.FAST_KEY, "SlopTotal Multilingual Fast", fast, "slop", "d", ""
    )
    for key in INSTANT:
        r = _result(key)
        insert_engine_result_sync(
            report_id, key, r.engine_name, r.score, r.verdict.value, r.details, ""
        )
    await update_report_score(report_id, round(fast * 100, 1), "Slop", 1, tag)
    await mark_report_complete(report_id)
    return report_id


async def _settle():
    while ff._tasks:
        await asyncio.gather(*list(ff._tasks), return_exceptions=True)


def test_result_state_tells_scores_from_engines_with_nothing_to_measure():
    assert ff.result_state("92% AI across 3 windows") == "done"
    assert ff.result_state("Text too short for GLTR analysis.") == "unavailable"
    assert ff.result_state("Not enough sentences for burstiness analysis.") == (
        "unavailable"
    )
    assert ff.result_state("Not run: this engine scores Chinese text only") == (
        "unavailable"
    )
    assert ff.result_state("Model loading failed: boom") == "error"
    assert ff.result_state("Engine error: RuntimeError") == "error"
    assert ff.result_state(None) == "done"


def test_background_engines_are_the_cheap_ones():
    for text in (ENGLISH, CHINESE):
        keys = ff.background_keys(text)
        assert set(keys) == ff.TINY_ENGINES | ff.GPT2_ENGINES
        assert len(keys) == len(set(keys))
        assert not set(INSTANT) & set(keys)  # already in the fast report
        # The tiny classifiers first, then the GPT-2 family together.
        assert set(keys[:2]) == ff.TINY_ENGINES
    # Every other model waits for the full analysis.
    assert "classifier_fakespot" not in ff.background_keys(ENGLISH)
    assert "classifier_zh" not in ff.background_keys(CHINESE)


def test_fast_report_fills_in_the_background_and_keeps_its_fast_score(ran):
    async def run():
        report_id = await _fast_report()
        before = await ff.view(await get_report(report_id))
        assert before["headline"] == "fast" and before["full"] == "available"
        assert before["fast_score"] == 91.0
        assert before["ran"] == 7
        assert before["states"]["binoculars"] == "on_demand"
        assert before["states"]["classifier_zh"] == "unavailable"

        assert await ff.schedule_background(report_id) is True
        queued = await ff.view(await get_report(report_id))
        assert queued["states"].get("binoculars") != "on_demand"
        assert queued["states"]["classifier_desklib"] == "on_demand"
        # Asking twice queues nothing twice.
        assert await ff.schedule_background(report_id) is False
        await _settle()

        report = await get_report(report_id)
        after = await ff.view(report)
        expected = ff.background_keys(ENGLISH)
        assert ran == expected
        assert after["headline"] == "fast" and after["full"] == "available"
        assert report.overall_score == 91.0  # the headline did not move
        assert after["ran"] == 7 + len(expected) == report.engines_total
        for key in expected:
            assert key not in after["states"]
        for key in ff.LARGE_ENGINES:
            assert after["states"][key] == "on_demand"
        assert after["flagged"] == report.engines_flagged
        assert (await get_report_engines(report_id))["calibration"] == FAST_ONNX_TAG
        assert report_id not in ff._jobs

    asyncio.run(run())


def test_full_analysis_runs_the_rest_and_gives_the_ensemble_score(ran):
    async def run():
        report_id = await _fast_report()
        await ff.schedule_background(report_id)
        await _settle()
        ran.clear()

        assert await ff.request_full(report_id) == {"status": "running"}
        await _settle()

        report = await get_report(report_id)
        state = await ff.view(report)
        background = set(ff.background_keys(ENGLISH))
        everything = {key for key, _e in _engines if key != "classifier_zh"}
        assert set(ran) == everything - background - set(INSTANT)
        assert state["headline"] == "ensemble" and state["full"] == "done"
        assert state["states"] == {"classifier_zh": "unavailable"}
        assert state["ran"] == len(everything) + 1  # and the fast model

        # The score a full analysis gives the same engine scores.
        full = {key: SCORES[key] for key in everything}
        assert report.overall_score == calibrated_score(full, ENGLISH)[0]
        assert report.overall_score != 91.0
        tag = (await get_report_engines(report_id))["calibration"]
        assert tag == FAST_FIRST_FULL_TAG != CALIBRATION_VERSION
        assert (await get_report_summary(report_id))["single_model"] is False
        assert await ff.request_full(report_id) == {"status": "complete"}

    asyncio.run(run())


def test_full_analysis_takes_over_what_the_background_had_not_started(ran, monkeypatch):
    async def run():
        report_id = await _fast_report()
        qm = SimpleNamespace(
            queue_status=lambda: {
                "full": {"queued": 1, "active": 1, "max_concurrent": 1},
                "short": {"queued": 0, "active": 0, "max_concurrent": 1},
            }
        )
        monkeypatch.setattr(ff, "_queue_manager", qm)
        assert await ff.schedule_background(report_id) is True
        await asyncio.sleep(0.05)
        # The lanes are busy: nothing has run, everything waits its turn.
        assert ran == []
        waiting = await ff.view(await get_report(report_id))
        assert waiting["states"]["binoculars"] == "queued"

        monkeypatch.setattr(ff, "_queue_manager", None)
        assert (await ff.request_full(report_id))["status"] == "running"
        await _settle()
        state = await ff.view(await get_report(report_id))
        assert state["headline"] == "ensemble"
        assert sorted(ran) == sorted(set(ran))  # no engine ran twice

    asyncio.run(run())


def test_background_gives_up_when_the_lanes_stay_busy(ran, monkeypatch):
    async def run():
        report_id = await _fast_report()
        busy = {"queued": 3, "active": 2, "max_concurrent": 2}
        monkeypatch.setattr(
            ff,
            "_queue_manager",
            SimpleNamespace(queue_status=lambda: {"full": busy, "short": busy}),
        )
        monkeypatch.setattr(ff, "BACKGROUND_MAX_WAIT", 0.05)
        await ff.schedule_background(report_id)
        await _settle()
        state = await ff.view(await get_report(report_id))
        assert ran == []
        assert state["states"]["binoculars"] == "on_demand"
        assert state["full"] == "available"
        assert report_id not in ff._jobs

    asyncio.run(run())


def test_background_stops_when_nobody_watches_and_resumes_on_the_next_poll(
    ran, monkeypatch
):
    async def run():
        report_id = await _fast_report()
        expected = ff.background_keys(ENGLISH)
        # Nobody has asked about the report for longer than the timeout.
        monkeypatch.setattr(ff, "WATCH_TIMEOUT", -1.0)
        assert await ff.schedule_background(report_id) is True
        await _settle()
        assert ran == []
        state = await ff.view(await get_report(report_id))
        assert state["states"][expected[0]] == "on_demand"
        assert report_id in ff._paused and report_id not in ff._jobs

        # The page asks again: the engines start where they had stopped.
        monkeypatch.setattr(ff, "WATCH_TIMEOUT", 20.0)
        progress = await api_web_report_progress(report_id)
        # Queued, running or, with these instant stand-ins, already done.
        assert progress["staged"]["states"].get(expected[0]) != "on_demand"
        await _settle()
        assert ran == expected
        # A report that was never paused is not restarted by a poll.
        ran.clear()
        other = await _fast_report()
        await api_web_report_progress(other)
        await _settle()
        assert ran == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("fast", "explicit", "zone", "full"),
    [
        (0.27, False, (20.0, 55.0), True),  # unsure: the full analysis, unasked
        (0.27, True, (20.0, 55.0), False),  # the visitor asked for the fast result
        (0.91, False, (20.0, 55.0), False),  # the fast model says AI
        (0.12, False, (20.0, 55.0), False),  # the fast model says human
        (0.55, False, (20.0, 55.0), False),  # the range ends before its upper edge
        (0.27, False, None, False),  # the rule is switched off
    ],
)
def test_an_unsure_fast_score_gets_the_full_analysis(
    ran, monkeypatch, fast, explicit, zone, full
):
    monkeypatch.setattr(ff, "FAST_FIRST_UNSURE", zone)

    async def run():
        report_id = await _fast_report(fast=fast)
        before = await ff.view(await get_report(report_id))
        assert before["unsure"] is (zone is not None and 20 <= fast * 100 < 55)
        await ff.start(report_id, explicit=explicit)
        await _settle()
        if full:
            # The scan itself starts nothing: the analysis is for someone who
            # is reading the report, and waits for the page to ask.
            assert ran == []
            waiting = await ff.view(await get_report(report_id))
            assert waiting["full"] == "queued" and waiting["unsure"] is True
            assert waiting["states"]["classifier_desklib"] == "queued"
            # A poll right after the verdict is too early (a script reads the
            # fast score once and leaves); a page still open later sets it off.
            await api_web_report_progress(report_id)
            await _settle()
            assert ran == []
            monkeypatch.setattr(ff, "FULL_AFTER", 0.0)
            await api_web_report_progress(report_id)
            await _settle()
        report = await get_report(report_id)
        state = await ff.view(report)
        if full:
            assert state["headline"] == "ensemble" and state["unsure"] is False
            assert sorted(ran) == sorted(set(ran))
            assert ff.LARGE_ENGINES <= set(ran)
        else:
            assert state["headline"] == "fast" and state["full"] == "available"
            assert ran == ff.background_keys(ENGLISH)
            assert report.overall_score == round(fast * 100, 1)

    asyncio.run(run())


def test_scans_whose_report_nobody_opens_leave_nothing_in_the_lane(ran, monkeypatch):
    monkeypatch.setattr(ff, "FAST_FIRST_UNSURE", (20.0, 55.0))

    async def run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        try:
            lane = ff.lane_for(ENGLISH)
            # One text after another, each read once, straight after the verdict.
            for _ in range(5):
                report_id = await _fast_report(fast=0.27)
                await ff.start(report_id, qm)
                await api_web_report_progress(report_id)
            await _settle()
            assert ran == []
            assert qm.queue_status()[lane]["queued"] == 0
            assert qm.queue_status()[lane]["active"] == 0
            # The visitor's own request does not wait for anything.
            assert (await ff.request_full(report_id, qm))["status"] == "running"
            assert report_id not in ff._pending_full
            await _settle()
            state = await ff.view(await get_report(report_id))
            assert state["headline"] == "ensemble"
        finally:
            await qm.stop()

    asyncio.run(run())


def test_unsure_full_analysis_whose_page_left_gives_up_its_turn(ran, monkeypatch):
    monkeypatch.setattr(ff, "FAST_FIRST_UNSURE", (20.0, 55.0))
    monkeypatch.setattr(ff, "FULL_AFTER", 0.0)

    async def run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        gate = asyncio.Event()
        try:
            lane = ff.lane_for(ENGLISH)

            async def blocker(_payload):
                return {"_hold": gate.wait()}

            assert (await qm.submit(lane, {}, "blocker", blocker))["status"] == (
                "completed"
            )
            gone = await _fast_report(fast=0.27)
            stays = await _fast_report(fast=0.27)
            for report_id in (gone, stays):
                await ff.start(report_id, qm)
                progress = await api_web_report_progress(report_id)
                assert progress["staged"]["full"] == "queued"
            assert ran == []
            # The first page stopped asking long ago when its turn comes.
            ff._watched[gone] -= ff.FULL_WATCH_TIMEOUT + 1
            gate.set()
            for _ in range(200):
                await asyncio.sleep(0.02)
                if not ff._jobs:
                    break
            assert (await ff.view(await get_report(stays)))["headline"] == "ensemble"
            left = await ff.view(await get_report(gone))
            assert left["headline"] == "fast" and gone in ff._pending_full
            assert qm.queue_status()[lane]["active"] == 0
            ran.clear()
            # It comes back: the analysis starts with its first poll.
            await api_web_report_progress(gone)
            await _settle()
            assert (await ff.view(await get_report(gone)))["headline"] == "ensemble"
            assert ff.LARGE_ENGINES <= set(ran)
        finally:
            gate.set()
            await qm.stop()

    asyncio.run(run())


def test_reports_waiting_for_their_page_are_bounded(monkeypatch):
    monkeypatch.setattr(ff, "FULL_PENDING_MAX", 3)
    for i in range(5):
        ff._wait_for_the_page(f"report{i}", None)
    assert list(ff._pending_full) == ["report2", "report3", "report4"]


def test_an_engine_that_breaks_is_an_error_row_not_a_score(monkeypatch):
    def fake(engine, text, fast=False):
        key = next(k for k, e in _engines if e is engine)
        if key == "gltr":
            raise RuntimeError("boom")
        return _result(key)

    monkeypatch.setattr(ff, "_run_engine", fake)

    async def run():
        report_id = await _fast_report()
        await ff.schedule_background(report_id)
        await _settle()
        state = await ff.view(await get_report(report_id))
        assert state["states"]["gltr"] == "error"
        assert state["ran"] == 7 + len(ff.background_keys(ENGLISH)) - 1

    asyncio.run(run())


def test_other_reports_have_no_fast_first_part(ran):
    async def run():
        report_id = await _fast_report(tag=CALIBRATION_VERSION)
        assert await ff.view(await get_report(report_id)) is None
        assert await ff.schedule_background(report_id) is False
        assert await ff.request_full(report_id) == {"status": "complete"}
        assert "staged" not in await api_get_report(report_id)
        assert (await api_web_report_progress(report_id))["staged"] is None
        with pytest.raises(LookupError):
            await ff.request_full("nope00000000")

    asyncio.run(run())


def test_report_endpoints_carry_the_states_and_the_notes_follow_the_score(ran):
    async def run():
        report_id = await _fast_report()
        data = await api_get_report(report_id)
        assert data["staged"]["headline"] == "fast"
        progress = await api_web_report_progress(report_id)
        assert "text_excerpt" not in progress
        assert progress["staged"]["states"]["classifier_desklib"] == "on_demand"
        report = await get_report(report_id)
        assert any("fast" in n.lower() for n in _report_notes(report, FAST_ONNX_TAG))

        req = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(queue_manager=None))
        )
        resp = await api_web_report_full(req, report_id)
        assert resp.status_code == 200 and b"running" in resp.body
        await _settle()
        report = await get_report(report_id)
        fast_notes = _report_notes(report, FAST_ONNX_TAG)
        full_notes = _report_notes(report, FAST_FIRST_FULL_TAG)
        assert len(full_notes) < len(fast_notes)

    asyncio.run(run())


def test_full_analysis_waits_in_the_lane_queue_and_holds_its_slot(ran, monkeypatch):
    async def run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        gate = asyncio.Event()
        try:
            monkeypatch.setattr(ff, "_queue_manager", qm)
            first = await _fast_report()
            second = await _fast_report()

            async def blocker(_payload):
                return {"_hold": gate.wait()}

            lane = ff.lane_for(ENGLISH)
            assert (await qm.submit(lane, {}, "blocker", blocker))["status"] == (
                "completed"
            )
            queued = await ff.request_full(first, qm)
            assert queued["status"] == "queued" and queued["position"] == 1
            state = await ff.view(await get_report(first))
            assert state["full"] == "queued" and state["position"] == 1
            # Its engines will run without being asked again: queued, not on request.
            assert state["states"]["classifier_desklib"] == "queued"
            # Asking again while it waits starts nothing new.
            assert (await ff.request_full(first, qm))["status"] == "queued"
            assert (await ff.request_full(second, qm))["position"] == 2
            assert ran == []

            gate.set()
            for _ in range(200):
                await asyncio.sleep(0.02)
                if not ff._jobs:
                    break
            for report_id in (first, second):
                state = await ff.view(await get_report(report_id))
                assert state["headline"] == "ensemble"
            assert qm.queue_status()[lane]["active"] == 0
        finally:
            gate.set()
            await qm.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("enabled", "full_langs", "mode", "fast", "expected"),
    [
        (True, frozenset(), "auto", False, "fast_first"),
        (False, frozenset(), "auto", False, "full"),
        (True, frozenset({"en"}), "auto", False, "full"),
        (True, frozenset(), "full", True, "full"),
        # Asking for the fast result is fast-first whatever the language.
        (True, frozenset({"en"}), "fast", False, "fast_first"),
        (False, frozenset(), "fast", False, "fast"),
        (True, frozenset(), None, True, None),  # the old flag, as before
        (True, frozenset(), None, False, None),
    ],
)
def test_web_scan_mode(monkeypatch, enabled, full_langs, mode, fast, expected):
    import app.routes.web as web

    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", enabled)
    monkeypatch.setattr(ff, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(ff, "is_fast_onnx_available", lambda: True)
    monkeypatch.setattr(ff, "FAST_FIRST_FULL_LANGS", full_langs)
    monkeypatch.setattr(web, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(web, "is_fast_onnx_available", lambda: True)
    fast_report = AsyncMock(return_value=("fastrep00000", False))
    full_report = AsyncMock(return_value=("fullrep00000", False))
    background = AsyncMock(return_value=True)
    monkeypatch.setattr(web, "run_fast_onnx_report", fast_report)
    monkeypatch.setattr(ff, "run_fast_onnx_report", fast_report)
    monkeypatch.setattr(web, "start_analysis", full_report)
    monkeypatch.setattr(ff, "start", background)

    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(queue_manager=None))
    )
    body = WebAnalyzeRequest(text=ENGLISH, fast=fast, mode=mode)
    resp = asyncio.run(api_web_analyze(req, body))

    went_fast = expected in ("fast_first", "fast") or (mode is None and fast)
    assert resp["report_id"] == ("fastrep00000" if went_fast else "fullrep00000")
    assert resp.get("mode") == expected
    assert background.await_count == (1 if expected == "fast_first" else 0)
    if not went_fast:
        assert full_report.await_args.kwargs["fast"] is False


def test_auto_scan_falls_back_to_the_full_analysis_not_the_half_windows(monkeypatch):
    import app.routes.web as web

    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", True)
    monkeypatch.setattr(ff, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(ff, "is_fast_onnx_available", lambda: True)
    monkeypatch.setattr(web, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(web, "is_fast_onnx_available", lambda: True)
    monkeypatch.setattr(ff, "run_fast_onnx_report", AsyncMock(return_value=None))
    full_report = AsyncMock(return_value=("fullrep00000", False))
    monkeypatch.setattr(web, "start_analysis", full_report)

    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(queue_manager=None))
    )
    resp = asyncio.run(
        api_web_analyze(req, WebAnalyzeRequest(text=ENGLISH, mode="auto"))
    )
    assert resp == {"status": "started", "report_id": "fullrep00000", "mode": "full"}
    assert full_report.await_args.kwargs["fast"] is False


def _no_queue() -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(queue_manager=None))
    )


def _web_fast_on(monkeypatch):
    import app.routes.web as web

    monkeypatch.setattr(ff, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(ff, "is_fast_onnx_available", lambda: True)
    monkeypatch.setattr(ff, "FAST_FIRST_FULL_LANGS", frozenset())
    monkeypatch.setattr(web, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(web, "is_fast_onnx_available", lambda: True)
    return web


def test_full_analysis_that_cannot_start_leaves_the_report_available(ran, monkeypatch):
    """Its turn in the lane comes and starting it fails (the database is
    locked): the report must not read "running" until the next restart."""

    async def run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        gate = asyncio.Event()
        try:
            monkeypatch.setattr(ff, "_queue_manager", qm)
            report_id = await _fast_report(fast=0.40)

            async def blocker(_payload):
                return {"_hold": gate.wait()}

            lane = ff.lane_for(ENGLISH)
            await qm.submit(lane, {}, "blocker", blocker)
            assert (await ff.request_full(report_id, qm))["status"] == "queued"

            real = ff.get_report_engines
            failed = []

            async def locked_once(rid):
                if not failed:
                    failed.append(rid)
                    raise RuntimeError("database is locked")
                return await real(rid)

            monkeypatch.setattr(ff, "get_report_engines", locked_once)
            gate.set()
            for _ in range(100):
                await asyncio.sleep(0.02)
                if failed and qm.queue_status()[lane]["active"] == 0:
                    break
            assert failed == [report_id] and ran == []
            state = await ff.view(await get_report(report_id))
            assert state["full"] == "available"
            assert "queued" not in state["states"].values()
            assert "running" not in state["states"].values()
            assert qm.queue_status()[lane]["active"] == 0
            assert report_id not in ff._jobs

            # Asking again runs it.
            assert (await ff.request_full(report_id, qm))["status"] == "running"
            for _ in range(200):
                await asyncio.sleep(0.02)
                if not ff._jobs:
                    break
            state = await ff.view(await get_report(report_id))
            assert state["headline"] == "ensemble"
            assert qm.queue_status()[lane]["active"] == 0
        finally:
            gate.set()
            await qm.stop()

    asyncio.run(run())


def test_full_analysis_gives_its_slot_back_after_the_time_limit(monkeypatch):
    """An engine that hangs does not keep the report "running" nor the lane's
    slot for good: the same limit any full analysis has."""
    stuck = threading.Event()

    def fake(engine, text, fast=False):
        key = next(k for k, e in _engines if e is engine)
        if key == "classifier_desklib":
            stuck.wait(10)
        return _result(key)

    monkeypatch.setattr(ff, "_run_engine", fake)
    monkeypatch.setattr(ff, "FULL_MAX_SECS", 0.3)

    async def run():
        qm = QueueManager(max_snippet=1, max_quick=1, max_full=1, max_short=1)
        await qm.start()
        try:
            monkeypatch.setattr(ff, "_queue_manager", qm)
            report_id = await _fast_report(fast=0.40)
            lane = ff.lane_for(ENGLISH)
            assert (await ff.request_full(report_id, qm))["status"] == "running"
            for _ in range(150):
                await asyncio.sleep(0.02)
                if report_id not in ff._jobs:
                    break
            state = await ff.view(await get_report(report_id))
            assert state["headline"] == "fast" and state["full"] == "available"
            assert state["states"]["classifier_desklib"] == "on_demand"
            assert qm.queue_status()[lane]["active"] == 0
        finally:
            stuck.set()
            await qm.stop()

    asyncio.run(run())


def test_fast_first_scan_is_never_served_a_half_window_report(monkeypatch):
    """A cached half-window report has no fast-model row and cannot be
    completed: the page would show its trimmed score as a full analysis."""
    monkeypatch.setattr(analyzer, "CACHE_ENABLED", True)
    monkeypatch.setattr(analyzer, "is_fast_onnx_available", lambda: False)

    async def run():
        text = analyzer.fit_to_limit(ENGLISH)
        old = await _fast_report(text, tag=FAST_TAG, text_hash=compute_text_hash(text))
        # The half-window mode itself still reuses it, as it always has.
        assert await analyzer.run_fast_onnx_report(ENGLISH) == (old, True)
        assert await analyzer.run_fast_onnx_report(ENGLISH, fast_first=True) is None
        assert await ff.fast_report(ENGLISH) is None

    asyncio.run(run())


def test_auto_scan_of_a_text_with_an_old_half_window_report_is_analysed_anew(
    monkeypatch,
):
    web = _web_fast_on(monkeypatch)
    monkeypatch.setattr(analyzer, "CACHE_ENABLED", True)
    monkeypatch.setattr(analyzer, "is_fast_onnx_available", lambda: False)
    full_report = AsyncMock(return_value=("fullrep00000", False))
    monkeypatch.setattr(web, "start_analysis", full_report)

    async def run():
        text = analyzer.fit_to_limit(ENGLISH)
        old = await _fast_report(text, tag=FAST_TAG, text_hash=compute_text_hash(text))
        resp = await api_web_analyze(
            _no_queue(), WebAnalyzeRequest(text=ENGLISH, mode="auto")
        )
        assert resp["report_id"] != old
        assert resp == {
            "status": "started",
            "report_id": "fullrep00000",
            "mode": "full",
        }

    asyncio.run(run())


def test_the_same_text_sent_at_once_gets_one_report(monkeypatch):
    """Three copies of one text before its fast report exists: one report and
    one follow-up, not three reports and (on an unsure score) three full
    analyses."""
    _web_fast_on(monkeypatch)
    written = []

    async def slow_report(text, source_type="text", source="", fast_first=False):
        await asyncio.sleep(0.05)
        written.append(await _fast_report(text, fast=0.40))
        return written[-1], False

    monkeypatch.setattr(ff, "run_fast_onnx_report", slow_report)
    started = AsyncMock()
    monkeypatch.setattr(ff, "start", started)

    async def run():
        qm = QueueManager(
            max_snippet=1, max_quick=1, max_full=1, max_short=1, max_fast=3
        )
        await qm.start()
        try:
            req = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(queue_manager=qm))
            )
            body = WebAnalyzeRequest(text=ENGLISH, mode="auto")
            answers = await asyncio.gather(
                *(api_web_analyze(req, body) for _ in range(3))
            )
            assert len(written) == 1
            assert [a["report_id"] for a in answers] == written * 3
            assert not ff._starting
            # Another text is not held back by it.
            other = await ff.fast_report(ENGLISH + " And one more sentence.")
            assert other[0] != written[0] and len(written) == 2
        finally:
            await qm.stop()

    asyncio.run(run())


def test_copies_of_a_text_fall_back_together_when_the_fast_model_fails(monkeypatch):
    calls = []

    async def broken(text, source_type="text", source="", fast_first=False):
        calls.append(text)
        await asyncio.sleep(0.02)
        return None

    monkeypatch.setattr(ff, "run_fast_onnx_report", broken)

    async def run():
        out = await asyncio.gather(*(ff.fast_report(ENGLISH) for _ in range(3)))
        assert out == [None, None, None] and len(calls) == 1
        assert not ff._starting

    asyncio.run(run())


def test_auto_scan_served_a_cached_full_analysis_says_so(monkeypatch):
    _web_fast_on(monkeypatch)
    started = AsyncMock()
    monkeypatch.setattr(ff, "start", started)

    async def run():
        full = await _fast_report(tag=CALIBRATION_VERSION)
        staged = await _fast_report(tag=FAST_FIRST_FULL_TAG)
        fresh = await _fast_report()
        for report_id, mode in (
            (full, "full"),
            (staged, "fast_first"),
            (fresh, "fast_first"),
        ):
            cached = AsyncMock(return_value=(report_id, True))
            monkeypatch.setattr(ff, "run_fast_onnx_report", cached)
            resp = await api_web_analyze(
                _no_queue(), WebAnalyzeRequest(text=ENGLISH, mode="auto")
            )
            assert resp == {"status": "started", "report_id": report_id, "mode": mode}
            assert cached.await_args.kwargs["fast_first"] is True

    asyncio.run(run())


@pytest.mark.parametrize(("mode", "status"), [("auto", 200), ("fast", 429)])
def test_a_full_fast_lane_turns_away_only_those_who_asked_for_fast(
    monkeypatch, mode, status
):
    """SLOPTOTAL_FAST_QUEUE caps the fast lane's queue. A scan that left the
    choice to the server then waits for a full analysis, as before fast-first."""
    _web_fast_on(monkeypatch)
    lanes = []

    async def submit(lane, payload, text_hash, execute):
        lanes.append(lane)
        if lane == "fast":
            return {"status": "rejected", "error": "Queue full", "retry_after": 7}
        return {"status": "completed", "result": {"report_id": "fullrep00000"}}

    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(queue_manager=SimpleNamespace(submit=submit))
        )
    )
    resp = asyncio.run(api_web_analyze(req, WebAnalyzeRequest(text=ENGLISH, mode=mode)))
    if status == 429:
        assert resp.status_code == 429 and lanes == ["fast"]
    else:
        assert resp == {
            "status": "started",
            "report_id": "fullrep00000",
            "mode": "full",
        }
        assert lanes == ["fast", ff.lane_for(ENGLISH)]


def test_switched_off_a_fast_report_is_the_plain_fast_report(ran, monkeypatch):
    """With SLOPTOTAL_WEB_FAST_FIRST off the answers are the ones from before
    fast-first: no `staged`, and the two fast-first routes do not exist."""
    from fastapi import HTTPException

    async def run():
        fast = await _fast_report(fast=0.40)
        completed = await _fast_report(tag=FAST_FIRST_FULL_TAG)
        monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", False)

        assert await ff.view(await get_report(fast)) is None
        assert "staged" not in await api_get_report(fast)
        for call in (
            api_web_report_full(_no_queue(), fast),
            api_web_report_progress(fast),
        ):
            with pytest.raises(HTTPException) as e:
                await call
            assert e.value.status_code == 404
        assert ran == [] and not ff._jobs
        # One completed while the switch was on still says it is complete.
        state = await ff.view(await get_report(completed))
        assert state["headline"] == "ensemble" and state["full"] == "done"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        (None, (24.0, 55.0), False),
        ("24-55", (24.0, 55.0), False),
        (" 30-60 ", (30.0, 60.0), False),
        ("off", None, False),
        ("OFF", None, False),
        # A typo keeps the default and is reported, it does not switch it off.
        ("24\u201355", (24.0, 55.0), True),
        ("24,55", (24.0, 55.0), True),
        ("55-24", (24.0, 55.0), True),
        ("24-155", (24.0, 55.0), True),
        ("", (24.0, 55.0), True),
        ("on", (24.0, 55.0), True),
    ],
)
def test_unsure_range_setting(caplog, raw, expected, warns):
    with caplog.at_level(logging.WARNING, logger="sloptotal.config"):
        assert config._unsure_range(raw) == expected
    assert bool(caplog.records) is warns
    if warns:
        assert "SLOPTOTAL_FAST_FIRST_UNSURE" in caplog.text


def test_health_says_whether_fast_first_is_on(monkeypatch):
    monkeypatch.setattr(ff, "FAST_ONNX_ENABLED", True)
    monkeypatch.setattr(ff, "is_fast_onnx_available", lambda: True)
    status = ff.status()
    assert status["active"] is True and status["switch"] is True
    assert status["unsure_range"] == list(ff.FAST_FIRST_UNSURE)
    # The switch alone is not enough: the fast model has to be there.
    monkeypatch.setattr(ff, "is_fast_onnx_available", lambda: False)
    assert ff.status()["active"] is False and ff.status()["switch"] is True
    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", False)
    assert ff.status()["active"] is False and ff.status()["switch"] is False


def test_link_preview_gives_no_verdict_where_the_page_gives_none(monkeypatch):
    """A fast report in the unsure range shows its score without a verdict on
    the page; its link preview and card must not add one."""
    import io

    from PIL import Image

    from app.og import preview_html, render_card
    from app.routes import og

    async def run():
        unsure = await _fast_report(fast=0.473)
        sure = await _fast_report(fast=0.91)
        completed = await _fast_report(tag=FAST_FIRST_FULL_TAG, fast=0.473)
        return (
            await og._preview(unsure),
            await og._preview(sure),
            await og._preview(completed),
            unsure,
        )

    unsure, sure, completed, unsure_id = asyncio.run(run())
    assert unsure.verdict is False and sure.verdict is True
    assert completed.verdict is True
    page = preview_html(unsure, "en")
    assert "<title>47.3/100 | SlopTotal</title>" in page
    assert 'property="og:image:alt" content="47.3/100"' in page
    assert "Suspicious" not in page
    assert "91.0/100 – Slop detected | SlopTotal" in preview_html(sure, "en")
    for locale in ("en", "ar", "ja"):
        img = Image.open(io.BytesIO(render_card(unsure, locale)))
        assert img.size == (1200, 630)

    # Switched off, a fast report previews as it did before fast-first.
    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", False)
    assert asyncio.run(og._preview(unsure_id)).verdict is True


def test_rows_have_one_order_whatever_has_run(ran):
    """The table is drawn in the order the server gives: the same while it
    fills, once it is complete and when the report is opened again."""

    async def run():
        report_id = await _fast_report()
        before = (await ff.view(await get_report(report_id)))["order"]
        assert before[0] == ff.FAST_KEY and set(before[1:7]) == set(INSTANT)
        assert set(before[7:9]) == ff.TINY_ENGINES
        assert set(before[9:17]) == ff.GPT2_ENGINES
        assert sorted(before[1:]) == sorted(key for key, _ in _engines)
        await ff.request_full(report_id)
        await _settle()
        after = await ff.view(await get_report(report_id))
        assert after["headline"] == "ensemble" and after["order"] == before
        other = await _fast_report(CHINESE)
        assert (await ff.view(await get_report(other)))["order"] == before

    asyncio.run(run())
