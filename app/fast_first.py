"""Fast-first analysis for the web: a verdict at once, the engine table after it.

A full analysis costs minutes of CPU and, on a busy server, a wait in the
queue; the fast model answers in a second. With SLOPTOTAL_WEB_FAST_FIRST a web
scan that asks for mode="auto" therefore runs in three steps on one report:

1. **At once.** The fast model and the six instant checks (the existing fast
   report, app/analyzer.run_fast_onnx_report). Its score is the headline.
2. **Background.** The cheap engines (the two tiny classifiers and everything
   built on the shared GPT-2 pass) run one after another in a lane of their
   own, which only starts an engine while the full and short lanes have room.
   Their rows fill in; the headline does not move.
3. **The full analysis.** The three large models and the other classifiers run
   through the same queue as any full analysis, either when the visitor asks
   or, by itself and instead of step 2, when the fast score is one the fast
   model is not relied on for (`unsure`) and the report page is still open.
   When they are all in, the headline becomes the calibrated ensemble score,
   exactly the score a full analysis of the same text gives.

Every row of the table is what an engine produced on this text, or a state:
running, queued, on request, not available (the engine cannot score this
language or length), or error. Nothing is estimated from the fast score.

The database is the only record of what has run. What is queued or running is
kept in memory here, so after a restart the missing rows read "on request"
again instead of staying "queued" forever.
"""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from app import cpu_reservation
from app.analyzer import (
    _FAST_INSTANT_ENGINES,
    FAST_FIRST_FULL_TAG,
    _engines,
    _executors,
    _run_engine,
    engine_order,
    fit_to_limit,
    lane_for,
    run_fast_onnx_report,
)
from app.cache import compute_text_hash
from app.calibration import LANGUAGE_ONLY, calibrated_score
from app.config import (
    BACKGROUND_WORKERS,
    FAST_FIRST_ENABLED,
    FAST_FIRST_FULL_LANGS,
    FAST_FIRST_UNSURE,
    FAST_ONNX_ENABLED,
)
from app.database import (
    get_engine_rows_sync,
    get_report_engines,
    insert_engine_result_sync,
    update_report_counts_sync,
    update_report_score_sync,
)
from app.engines.classifier_sloptotal_fast import is_fast_onnx_available
from app.language import detect_language
from app.schemas import (
    AnalysisReport,
    EngineResult,
    score_to_engine_verdict,
    score_to_verdict_str,
)

log = logging.getLogger("sloptotal.fast_first")

FAST_KEY = "classifier_sloptotal_fast"

# The largest models, the costliest engines of a full analysis: never run
# without being asked for.
LARGE_ENGINES = frozenset(
    {
        "classifier_desklib",
        "classifier_gradient",
        "classifier_remodetect",
        "classifier_superannotate",
    }
)
# One GPT-2 Medium pass (and one DistilGPT-2 pass) serves all eight, so they
# run together or not at all.
GPT2_ENGINES = frozenset(
    {
        "binoculars",
        "burstiness",
        "cross_perplexity",
        "diveye",
        "fast_detectgpt",
        "gltr",
        "log_rank",
        "perplexity",
    }
)
# About a second of CPU between them, whatever the calibration weighs.
TINY_ENGINES = frozenset({"classifier_bert_raid", "classifier_e5"})

# The tag of a fast-first report whose full analysis has run. Kept apart from
# CALIBRATION_VERSION because the report also carries the fast model's row,
# which a report from /api/analyze never has.
FULL_TAG = FAST_FIRST_FULL_TAG

# A background run that could not start, or go on, for this long is dropped:
# whoever asked has most likely left, and its rows read "on request".
BACKGROUND_MAX_WAIT = 120.0
# Reports that may wait for the background lane; past this, new ones skip it.
BACKGROUND_MAX_WAITING = 40
# The background engines run for someone who is looking: the report page asks
# for progress every second or two, and a report nobody has asked about for
# this long stops after the engine it is on. It picks up where it left off if
# the page comes back (a phone that was locked, a tab that was asleep).
WATCH_TIMEOUT = 20.0
# The full analysis the server starts by itself for an unsure fast score is
# also for someone who is looking. It is asked for by the first progress poll
# of the report page that comes this long after the verdict, not by the scan
# itself: a script that sends one text after another and reads only the fast
# score then leaves nothing in the lane (one such visitor queued 40 full
# analyses in a quarter of an hour, half an hour of waiting for everyone else).
FULL_AFTER = 3.0
# And when its turn in the lane comes, it runs only if the page has asked
# within this long; otherwise the slot goes to the next one, and the page gets
# its analysis if it comes back. Longer than WATCH_TIMEOUT because the wait can
# be minutes and a browser lets a tab in the background ask once a minute.
FULL_WATCH_TIMEOUT = 75.0
# Unsure reports that may wait for their page; past this the oldest is dropped
# and offers the full analysis on request.
FULL_PENDING_MAX = 5000
# The longest a full analysis keeps its report "running" and its lane's slot:
# the limit analyzer.wait_until_done gives any full analysis.
FULL_MAX_SECS = 900.0

_UNAVAILABLE = (
    "not run:",
    "text too short",
    "not enough sentences",
    "could not compute enough",
    "empty text after normalization",
)
_FAILED = ("model loading failed", "model failed:", "engine error:")


def result_state(details: str | None) -> str:
    """What a stored engine result is: "done" (a score), "unavailable" (the
    engine had nothing to measure in this text) or "error"."""
    text = (details or "").strip().lower()
    if text.startswith(_UNAVAILABLE):
        return "unavailable"
    if any(marker in text for marker in _FAILED):
        return "error"
    return "done"


def is_fast_headline(tag: str | None) -> bool:
    """The report's score is the fast model's alone."""
    return bool(tag) and tag.endswith("+fast_onnx")


def is_staged(tag: str | None) -> bool:
    """A report built fast-first, whichever score it shows now."""
    return bool(tag) and tag.endswith(("+fast_onnx", "+fast_first_full"))


def wanted(text: str, explicit: bool = False) -> bool:
    """Whether a web scan starts fast-first: the switch is on and the fast
    model is there. A scan that leaves the choice to the server (mode="auto")
    also needs the text's language not to be one where the fast model measured
    clearly worse; one that asks for the fast result (`explicit`) does not."""
    if not (FAST_FIRST_ENABLED and FAST_ONNX_ENABLED and is_fast_onnx_available()):
        return False
    return explicit or detect_language(text) not in FAST_FIRST_FULL_LANGS


def unsure(fast_score: float | None) -> bool:
    """Whether a fast score (0-100) is in the range where the fast model's
    verdict is not relied on (SLOPTOTAL_FAST_FIRST_UNSURE)."""
    if FAST_FIRST_UNSURE is None or fast_score is None:
        return False
    low, high = FAST_FIRST_UNSURE
    return low <= fast_score < high


def _fast_score(rows: dict[str, tuple[float, str]]) -> float | None:
    """The fast model's score on the 0-100 scale, when it produced one."""
    row = rows.get(FAST_KEY)
    if row is None or result_state(row[1]) != "done":
        return None
    return round(row[0] * 100, 1)


def _applies(key: str, lang: str) -> bool:
    return LANGUAGE_ONLY.get(key, lang) == lang


def background_keys(text: str) -> list[str]:
    """The engines that run by themselves after the fast verdict, in order:
    the tiny classifiers, then the GPT-2 family. Between them about a sixth of
    a full analysis's CPU, for ten of its rows (docs/FAST_FIRST.md)."""
    keys = [
        key
        for key, _ in engine_order(text)
        if key in TINY_ENGINES or key in GPT2_ENGINES
    ]
    return sorted(keys, key=lambda key: key not in TINY_ENGINES)


def all_keys(text: str) -> list[str]:
    """Every engine of a full analysis that can score this text's language."""
    lang = detect_language(text)
    return [key for key, _ in _engines if _applies(key, lang)]


class _Job:
    """What is queued or running for one report, in memory only."""

    __slots__ = ("report_id", "text", "background", "full", "running", "full_state")

    def __init__(self, report_id: str, text: str):
        self.report_id = report_id
        self.text = text
        self.background: set[str] = set()  # waiting in the background lane
        self.full: set[str] = set()  # waiting in the full analysis
        self.running: set[str] = set()
        # "", "queued" (in the full/short queue) or "running"
        self.full_state = ""

    def idle(self) -> bool:
        return not (self.background or self.full or self.running or self.full_state)


_jobs: dict[str, _Job] = {}
_tickets: dict[str, str] = {}  # report_id -> queue ticket of its full analysis
_tasks: set[asyncio.Task] = set()
_starting: dict[str, asyncio.Future] = {}  # text hash -> its fast report being written
_waiting = 0  # reports waiting for the background lane
_watched: dict[str, float] = {}  # report_id -> when its page last asked (monotonic)
_paused: set[str] = set()  # background runs stopped because nobody was looking
# Unsure reports whose full analysis starts when the page asks again:
# report_id -> (since when, the queue manager to send it through)
_pending_full: dict[str, tuple[float, object]] = {}
_slots: asyncio.Semaphore | None = None
_queue_manager = None

_background_executor: ThreadPoolExecutor | None = (
    ThreadPoolExecutor(
        max_workers=BACKGROUND_WORKERS,
        thread_name_prefix="background",
        initializer=cpu_reservation.heavy_thread_init,
    )
    if BACKGROUND_WORKERS > 0
    else None
)
_ENGINES_BY_KEY = dict(_engines)


def _row_order() -> list[str]:
    """The rows of a fast-first table in the order they get their results:
    the fast model, the instant checks, the background engines, the rest. It
    does not depend on the text nor on what has run, so the table reads the
    same while it fills, when it is done and when the report is opened again."""
    instant = {key for key, _ in _FAST_INSTANT_ENGINES}
    keys = [key for key, _ in _engines]

    def stage(key: str) -> int:
        if key in instant:
            return 0
        if key in TINY_ENGINES:
            return 1
        return 2 if key in GPT2_ENGINES else 3

    return [FAST_KEY, *sorted(keys, key=stage)]


ROW_ORDER = _row_order()


def attach(queue_manager) -> None:
    """Give the background lane the queue manager, to see when the full and
    short lanes are busy. Without one it never waits."""
    global _queue_manager
    _queue_manager = queue_manager


def shutdown() -> None:
    if _background_executor is not None:
        _background_executor.shutdown(wait=False, cancel_futures=True)


def reset_state() -> None:
    """Forget everything queued or running (for tests)."""
    global _slots, _waiting
    _jobs.clear()
    _tickets.clear()
    _tasks.clear()
    _starting.clear()
    _watched.clear()
    _paused.clear()
    _pending_full.clear()
    _slots = None
    _waiting = 0


def _job(report_id: str, text: str) -> _Job:
    job = _jobs.get(report_id)
    if job is None:
        job = _jobs[report_id] = _Job(report_id, text)
    return job


def _release(job: _Job) -> None:
    if job.idle() and _jobs.get(job.report_id) is job:
        del _jobs[job.report_id]
        _tickets.pop(job.report_id, None)
        _watched.pop(job.report_id, None)


def _unwatched(report_id: str, timeout: float | None = None) -> bool:
    if timeout is None:
        timeout = WATCH_TIMEOUT
    return time.monotonic() - _watched.get(report_id, 0.0) > timeout


async def watching(report_id: str) -> None:
    """The report page has just asked how this report is doing. Keeps its
    background engines going, restarts them if they had stopped because nobody
    was looking, and starts the full analysis an unsure report waits for."""
    if report_id in _jobs:
        _watched[report_id] = time.monotonic()
    elif report_id in _pending_full:
        await _full_for_the_page(report_id)
    elif report_id in _paused:
        _paused.discard(report_id)
        await schedule_background(report_id)


def _wait_for_the_page(
    report_id: str, queue_manager, since: float | None = None
) -> None:
    """Leave an unsure report's full analysis to the page's next poll that
    comes FULL_AFTER after `since` (now, unless given)."""
    _pending_full.pop(report_id, None)
    while len(_pending_full) >= FULL_PENDING_MAX:
        del _pending_full[next(iter(_pending_full))]
    _pending_full[report_id] = (
        time.monotonic() if since is None else since,
        queue_manager,
    )


async def _full_for_the_page(report_id: str) -> None:
    """The page of an unsure report asked again: once it has been open for
    FULL_AFTER, its full analysis goes to the lane, or, when the lane does not
    take it, the background engines run instead."""
    since, queue_manager = _pending_full[report_id]
    if time.monotonic() - since < FULL_AFTER:
        return
    del _pending_full[report_id]
    try:
        out = await request_full(report_id, queue_manager, watched_only=True)
        if out["status"] != "error":
            return
        log.info(f"Full analysis of {report_id} not accepted: {out.get('error')}")
    except Exception as e:
        log.warning(f"Full analysis of {report_id} could not start: {e}")
    await schedule_background(report_id)


def _keep(task: asyncio.Task) -> None:
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _lanes_busy() -> bool:
    """A full or short analysis is waiting, or one of those lanes has no free
    slot: the background lane lets them have the CPUs."""
    if _queue_manager is None:
        return False
    status = _queue_manager.queue_status()
    return any(
        lane["queued"] > 0 or lane["active"] >= lane["max_concurrent"]
        for name, lane in status.items()
        if name in ("full", "short")
    )


async def _room(since: float) -> bool:
    """Wait until the full and short lanes have room; False when that took
    longer than BACKGROUND_MAX_WAIT."""
    while _lanes_busy():
        if time.monotonic() - since > BACKGROUND_MAX_WAIT:
            return False
        await asyncio.sleep(0.5)
    return True


def _failed(key: str, error: Exception) -> EngineResult:
    engine = _ENGINES_BY_KEY[key]
    return EngineResult(
        engine_name=engine.name,
        score=0.0,
        verdict=score_to_engine_verdict(0.0),
        details=f"Engine error: {type(error).__name__}",
        description=engine.description,
    )


def counts(rows: dict[str, tuple[float, str]]) -> tuple[int, int]:
    """(flagged, ran): the engines that produced a score, and how many of those
    put it at 0.4 or more, the same line a full report draws.

    Every row of the table counts, the fast model's too, and an engine with
    nothing to measure does not. A plain full analysis of the same text counts
    differently: it has no fast-model row, and its total is every engine it
    started, whether or not it could score."""
    scores = [
        score for score, details in rows.values() if result_state(details) == "done"
    ]
    return sum(score >= 0.4 for score in scores), len(scores)


def _store(report_id: str, key: str, result: EngineResult) -> None:
    """Save one engine's result and bring the report's counts up to date.
    Synchronous: runs on a worker thread, never on the event loop. An engine
    that already has a result keeps it: a report never gets two rows for one."""
    if key in get_engine_rows_sync(report_id):
        return
    insert_engine_result_sync(
        report_id=report_id,
        engine_key=key,
        engine_name=result.engine_name,
        score=result.score,
        verdict=result.verdict.value,
        details=result.details,
        description=result.description,
        elapsed_ms=result.elapsed_ms,
    )
    flagged, ran = counts(get_engine_rows_sync(report_id))
    update_report_counts_sync(report_id, flagged, ran)


def _free_gpt2(text: str) -> None:
    try:
        from app.engines.gpt2_cache import clear_caches

        clear_caches(text)
    except Exception:
        pass


def status() -> dict:
    """For /health: whether web scans that leave the choice to the server
    (mode="auto") start fast-first here, and the settings that decide which."""
    model = FAST_ONNX_ENABLED and is_fast_onnx_available()
    return {
        "active": FAST_FIRST_ENABLED and model,
        "switch": FAST_FIRST_ENABLED,
        "fast_model": model,
        "unsure_range": list(FAST_FIRST_UNSURE) if FAST_FIRST_UNSURE else None,
        "full_languages": sorted(FAST_FIRST_FULL_LANGS),
        "background_workers": BACKGROUND_WORKERS,
    }


async def mode_of(report_id: str) -> str:
    """What a fast-first scan was answered with: "fast_first", or "full" when
    the cache held a finished full analysis of the text."""
    state = await get_report_engines(report_id)
    if state is not None and not is_staged(state["calibration"]):
        return "full"
    return "fast_first"


async def fast_report(
    text: str, source_type: str = "text", source: str = ""
) -> tuple[str, bool] | None:
    """The fast report a fast-first scan starts from, written once per text.

    The same text sent again while its fast report is still being written
    (a double click, a retry, a page sent from two tabs) waits for that report
    and gets it, the way the full lane hands out one ticket per text. Without
    this each copy would get its own report and, on an unsure score, its own
    full analysis. Returns what analyzer.run_fast_onnx_report returns."""
    key = compute_text_hash(fit_to_limit(text))
    pending = _starting.get(key)
    if pending is not None:
        out = await asyncio.shield(pending)
        return (out[0], True) if out is not None else None
    pending = _starting[key] = asyncio.get_running_loop().create_future()
    out = None
    try:
        out = await run_fast_onnx_report(
            text, source_type=source_type, source=source, fast_first=True
        )
        return out
    finally:
        # Whoever waited gets the report, or None (and the caller's fallback)
        # when it could not be written.
        pending.set_result(out)
        if _starting.get(key) is pending:
            del _starting[key]


async def start(report_id: str, queue_manager=None, explicit: bool = False) -> None:
    """What follows the fast verdict of a fast-first scan.

    Normally the background engines. When the choice was left to the server
    (not `explicit`) and the fast score is one the fast model is unsure about,
    the full analysis instead, through the queue like any other: the visitor
    then waits for the ensemble score, as before fast-first, with the rows the
    fast pass already produced on screen. It is the report page that sets it
    off, by still asking for progress FULL_AFTER later (`watching`); a scan
    whose report nobody opens starts nothing."""
    state = await get_report_engines(report_id)
    if state is None or not is_fast_headline(state["calibration"]):
        return
    if not explicit and unsure(_fast_score(state["engines"])):
        _wait_for_the_page(report_id, queue_manager)
        return
    await schedule_background(report_id)


async def schedule_background(report_id: str) -> bool:
    """Queue the background engines a fast-first report still lacks.

    False when there is nothing to do: the report is not a fast-first one, the
    engines have run or are already queued, the lane is off or too many
    reports are waiting for it. The rows then stay "on request".
    """
    global _waiting
    if _background_executor is None:
        return False
    from app.database import get_report

    report = await get_report(report_id)
    if report is None:
        return False
    # What is queued or running is noted before the stored results are read:
    # an engine that finishes in between is then in one of the two, never in
    # neither, so it cannot be queued a second time.
    job = _jobs.get(report_id)
    taken = (job.background | job.full | job.running) if job else set()
    state = await get_report_engines(report_id)
    if state is None or not is_fast_headline(state["calibration"]):
        return False
    job = _jobs.get(report_id)
    if job:
        taken = taken | job.background | job.full | job.running
    keys = [
        key
        for key in background_keys(report.text_excerpt)
        if key not in state["engines"] and key not in taken
    ]
    if not keys or (job and job.full_state):
        return False
    if _waiting >= BACKGROUND_MAX_WAITING:
        log.info(f"Background lane full: {report_id} keeps its engines on request")
        return False
    job = _job(report_id, report.text_excerpt)
    job.background.update(keys)
    _watched[report_id] = time.monotonic()
    _paused.discard(report_id)
    _waiting += 1
    _keep(asyncio.create_task(_run_background(job, keys)))
    return True


async def _run_background(job: _Job, keys: list[str]) -> None:
    global _slots, _waiting
    loop = asyncio.get_running_loop()
    if _slots is None:
        _slots = asyncio.Semaphore(BACKGROUND_WORKERS)
    since = time.monotonic()
    counted = True
    try:
        async with _slots:
            _waiting -= 1
            counted = False
            if time.monotonic() - since > BACKGROUND_MAX_WAIT:
                log.info(f"Background run of {job.report_id} dropped: waited too long")
                return
            for key in keys:
                # A full analysis asked for meanwhile takes the rest over.
                if key not in job.background:
                    continue
                if not await _room(since):
                    log.info(f"Background run of {job.report_id} dropped: lanes busy")
                    return
                if key not in job.background:
                    continue
                if _unwatched(job.report_id) and not job.full_state:
                    log.info(
                        f"Background run of {job.report_id} paused: nobody watching"
                    )
                    if len(_paused) > 5000:
                        _paused.clear()
                    _paused.add(job.report_id)
                    return
                job.background.discard(key)
                job.running.add(key)
                try:
                    result = await loop.run_in_executor(
                        _background_executor,
                        _run_engine,
                        _ENGINES_BY_KEY[key],
                        job.text,
                    )
                except Exception as e:
                    log.warning(f"Background engine {key} failed: {e}")
                    result = _failed(key, e)
                try:
                    await loop.run_in_executor(None, _store, job.report_id, key, result)
                except Exception as e:
                    log.error(f"Could not store {key} for {job.report_id}: {e}")
                finally:
                    job.running.discard(key)
                since = time.monotonic()
    finally:
        if counted:
            _waiting -= 1
        job.background.difference_update(keys)
        if not job.full_state:
            _free_gpt2(job.text)
        _release(job)


async def request_full(
    report_id: str, queue_manager=None, watched_only: bool = False
) -> dict:
    """Run every engine a fast-first report still lacks, through the full or
    short lane's queue like any full analysis.

    `watched_only` is for the analysis nobody asked for (an unsure score): if
    its turn in the lane comes after the report page stopped asking
    (FULL_WATCH_TIMEOUT), it does not run and is left for the page's return.

    Returns {"status": "complete"} when there is nothing left to run,
    {"status": "running"} once the engines have started, {"status": "queued",
    ...position} while the lane is full, or {"status": "error", "error": ...}.
    Raises LookupError for an unknown report.
    """
    state = await get_report_engines(report_id)
    if state is None:
        raise LookupError(report_id)
    if not is_fast_headline(state["calibration"]):
        return {"status": "complete"}
    from app.database import get_report

    report = await get_report(report_id)
    if report is None:
        raise LookupError(report_id)
    text = report.text_excerpt
    job = _job(report_id, text)
    if job.full_state:
        return {"status": job.full_state, **_position(report_id)}

    lane = lane_for(text)
    job.full_state = "queued"
    # Whoever asks is there now; an analysis asked for supersedes one that
    # was waiting for the page.
    _watched[report_id] = time.monotonic()
    _pending_full.pop(report_id, None)

    async def _execute(_payload) -> dict:
        if watched_only and _unwatched(report_id, FULL_WATCH_TIMEOUT):
            log.info(f"Full analysis of {report_id} skipped: nobody watching")
            _give_up_full(job)
            _wait_for_the_page(report_id, queue_manager, since=0.0)
            return {"report_id": report_id}
        try:
            hold = await _start_full(job, lane)
        except Exception:
            # Nothing runs (the database was locked, the lane is shutting
            # down): the report goes back to "available" instead of reading
            # "running" until the next restart. The queue frees the slot.
            _give_up_full(job)
            raise
        return {"report_id": report_id, "_hold": hold}

    if queue_manager is None:
        await _execute(None)
        return {"status": "running"}
    try:
        resp = await queue_manager.submit(
            lane,
            {"report_id": report_id},
            f"{compute_text_hash(text)}:complete:{report_id}",
            _execute,
        )
    except Exception:
        _give_up_full(job)
        raise
    if resp["status"] == "completed":
        return {"status": job.full_state or "complete"}
    if resp["status"] == "queued":
        _tickets[report_id] = resp["ticket_id"]
        return {"status": "queued", **_position(report_id)}
    _give_up_full(job)
    return {
        "status": "error",
        "error": resp.get("error", "Analysis failed"),
        "retry_after": resp.get("retry_after", 5),
    }


def _give_up_full(job: _Job) -> None:
    """A full analysis that did not start, or was cut off: nothing of it is
    queued or running any more, so the report offers it again."""
    job.full.clear()
    job.full_state = ""
    _tickets.pop(job.report_id, None)
    _release(job)


def _position(report_id: str) -> dict:
    """Where a queued full analysis stands in its lane, when it is queued."""
    ticket = _tickets.get(report_id)
    if not ticket or _queue_manager is None:
        return {}
    status = _queue_manager.get_ticket_status(ticket)
    if not status or status.get("status") != "queued":
        return {}
    return {
        "position": status.get("position", 1),
        "estimated_wait_ms": status.get("estimated_wait_ms", 0),
    }


async def _start_full(job: _Job, lane: str) -> asyncio.Future:
    """Start every missing engine on the lane's executor. Returns the task that
    ends when they have all reported and the report carries the ensemble score:
    the queue keeps the lane's slot until then."""
    loop = asyncio.get_running_loop()
    job.full_state = "running"
    _tickets.pop(job.report_id, None)
    # The background lane starts nothing more, and keeps the engine it is on:
    # that one reports by itself. Noted before the stored results are read, so
    # an engine that finishes in between is not started again.
    job.background.clear()
    busy = set(job.running)
    state = await get_report_engines(job.report_id)
    have = set(state["engines"]) if state else set()
    keys = [
        key
        for key in all_keys(job.text)
        if key not in have and key not in busy and key not in job.running
    ]
    job.full = set(keys)
    wanted_keys = set(keys)
    runs = []
    for key, engine in engine_order(job.text):
        if key not in wanted_keys:
            continue
        future = loop.run_in_executor(
            _executors[lane], _run_announced, job, key, engine, loop
        )
        runs.append(_collect(job, key, future))
    task = asyncio.ensure_future(_finish_full(job, runs, keys))
    _keep(task)
    return task


def _run_announced(job: _Job, key: str, engine, loop) -> EngineResult:
    """Run one engine, first moving its row from "queued" to "running": on a
    busy lane it can wait a while for a worker thread."""

    def started() -> None:
        job.full.discard(key)
        job.running.add(key)

    loop.call_soon_threadsafe(started)
    return _run_engine(engine, job.text)


async def _collect(job: _Job, key: str, future) -> None:
    loop = asyncio.get_running_loop()
    try:
        result = await future
    except Exception as e:
        log.warning(f"Engine {key} failed for report {job.report_id}: {e}")
        result = _failed(key, e)
    try:
        await loop.run_in_executor(None, _store, job.report_id, key, result)
    except Exception as e:
        log.error(f"Could not store {key} for {job.report_id}: {e}")
    finally:
        job.full.discard(key)
        job.running.discard(key)


def _finalize(report_id: str, text: str) -> bool:
    """Give the report the calibrated ensemble score once every engine that can
    score this text has reported. Synchronous (worker thread). False when an
    engine is still missing, in which case the fast score stays."""
    rows = get_engine_rows_sync(report_id)
    if any(key not in rows for key in all_keys(text)):
        return False
    # The same inputs and the same function as a full analysis
    # (analyzer._update_report_score_sync), so the score is the same.
    score, _confidence, _lang = calibrated_score(
        {key: value for key, (value, _details) in rows.items()}, text
    )
    flagged, ran = counts(rows)
    update_report_score_sync(
        report_id, score, score_to_verdict_str(score), flagged, FULL_TAG
    )
    update_report_counts_sync(report_id, flagged, ran)
    return True


async def _finish_full(job: _Job, runs: list, keys: list[str]) -> None:
    """Wait for the engines of a full analysis and give the report its ensemble
    score. Never longer than FULL_MAX_SECS: an engine that hangs must not keep
    the report "running" and the lane's slot taken; the report then keeps its
    fast score and offers the full analysis again."""
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + FULL_MAX_SECS
    try:
        if runs:
            try:
                await asyncio.wait_for(asyncio.gather(*runs), timeout=FULL_MAX_SECS)
            except asyncio.TimeoutError:
                log.warning(
                    f"Full analysis of {job.report_id} still running after "
                    f"{FULL_MAX_SECS:.0f}s: giving its slot back"
                )
        # An engine the background lane was running when the full analysis
        # started reports through that lane; wait for it.
        while job.running and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        done = await loop.run_in_executor(None, _finalize, job.report_id, job.text)
        if done:
            log.info(f"Full analysis of fast-first report {job.report_id} complete")
        else:
            log.warning(f"Fast-first report {job.report_id} is still missing engines")
    except Exception as e:
        log.error(f"Full analysis of {job.report_id} failed: {e}", exc_info=True)
    finally:
        # Whatever was cut off no longer counts as running: its result, if it
        # ever comes, is not kept.
        job.running.difference_update(keys)
        _free_gpt2(job.text)
        _give_up_full(job)


async def view(report: AnalysisReport) -> dict | None:
    """The fast-first part of a report, for the web table, or None for any
    other report.

    `states` has one entry per engine without a score: "running", "queued",
    "on_demand", "unavailable" or "error". `ran` and `flagged` count only the
    engines that produced a score. `headline` says which score the report
    shows: "fast" (the fast model alone) or "ensemble" (the calibrated
    ensemble, once the full analysis has run). `order` is the order of the
    table's rows (ROW_ORDER).
    """
    state = await get_report_engines(report.id)
    if state is None or not is_staged(state["calibration"]):
        return None
    # Switched off, a fast report is the plain fast report it always was: the
    # answer and the page are the ones from before fast-first. One that was
    # completed while the switch was on keeps saying so; it is finished and
    # asks for nothing.
    if not FAST_FIRST_ENABLED and is_fast_headline(state["calibration"]):
        return None
    rows = state["engines"]
    text = report.text_excerpt
    lang = detect_language(text)
    job = _jobs.get(report.id)
    # An unsure report whose full analysis starts with the page's next polls.
    pending = report.id in _pending_full and is_fast_headline(state["calibration"])
    states: dict[str, str] = {}
    for key, _engine in _engines:
        if key in rows:
            kind = result_state(rows[key][1])
            if kind != "done":
                states[key] = kind
        elif not _applies(key, lang):
            states[key] = "unavailable"
        elif job and key in job.running:
            states[key] = "running"
        elif pending or (
            job and (key in job.background or key in job.full or job.full_state)
        ):
            # Also every missing engine of a full analysis that waits for a
            # slot in its lane: it will run without being asked again.
            states[key] = "queued"
        else:
            states[key] = "on_demand"
    if FAST_KEY in rows and result_state(rows[FAST_KEY][1]) != "done":
        states[FAST_KEY] = result_state(rows[FAST_KEY][1])
    flagged, ran = counts(rows)
    headline = "fast" if is_fast_headline(state["calibration"]) else "ensemble"
    if headline == "ensemble":
        full = "done"
    elif job and job.full_state:
        full = job.full_state
    elif pending:
        full = "queued"
    else:
        full = "available"
    fast_score = _fast_score(rows)
    out = {
        "headline": headline,
        "fast_score": fast_score,
        # The fast score is in the range where the fast model is not relied on
        # (see `unsure`): the page waits for the full analysis to give a verdict.
        "unsure": headline == "fast" and unsure(fast_score),
        "states": states,
        "order": ROW_ORDER,
        "ran": ran,
        "flagged": flagged,
        "full": full,
    }
    if full == "queued":
        out.update(_position(report.id))
    return out
