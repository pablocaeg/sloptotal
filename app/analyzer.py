import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor

from app import cpu_reservation
from app.cache import compute_text_hash, is_cacheable_report
from app.calibration import (
    CALIBRATION_VERSION,
    calibrated_score,
    quick_score,
    score_range,
    scoring_engines,
)
from app.config import (
    CACHE_ENABLED,
    FAST_ONNX_ENABLED,
    MAX_ANALYSED_CHARS,
    QUICK_AI_MIN,
    QUICK_CLEAN_MAX,
)
from app.database import (
    cleanup_connections,
    create_report,
    get_pending_report_by_hash,
    get_report_by_hash,
    insert_engine_result_sync,
    log_scan_sync,
    mark_report_complete,
    update_report_score_sync,
)
from app.database import (
    get_recent_reports as db_get_recent_reports,
)
from app.database import (
    get_report as db_get_report,
)
from app.engine_status import mark_failed, mark_loaded
from app.engines.base import fast_windows
from app.engines.binoculars import BinocularsEngine
from app.engines.burstiness import BurstinessEngine
from app.engines.classifier_bert_raid import ClassifierBERTRaidEngine
from app.engines.classifier_chatgpt import ClassifierChatGPTEngine
from app.engines.classifier_desklib import ClassifierDesklibEngine
from app.engines.classifier_e5 import ClassifierE5Engine
from app.engines.classifier_fakespot import ClassifierFakespotEngine
from app.engines.classifier_gradient import ClassifierGradientEngine
from app.engines.classifier_openai import ClassifierOpenAIEngine
from app.engines.classifier_remodetect import ClassifierReMoDetectEngine
from app.engines.classifier_sloptotal_fast import (
    ClassifierSlopTotalFastEngine,
    is_fast_onnx_available,
    mark_fast_onnx_failed,
    mark_fast_onnx_ok,
)
from app.engines.classifier_superannotate import ClassifierSuperAnnotateEngine
from app.engines.classifier_tmr import ClassifierTMREngine
from app.engines.classifier_zh import ClassifierChineseEngine
from app.engines.cross_perplexity import CrossPerplexityEngine
from app.engines.diveye import DivEyeEngine
from app.engines.fast_detectgpt import FastDetectGPTEngine
from app.engines.formulaic import FormulaicEngine
from app.engines.gltr import GLTREngine
from app.engines.linguistic import LinguisticEngine
from app.engines.log_rank import LogRankEngine
from app.engines.perplexity import PerplexityEngine
from app.engines.readability import ReadabilityEngine
from app.engines.sentiment import SentimentEngine
from app.engines.structural import StructuralEngine
from app.engines.vocabulary import VocabularyEngine
from app.language import count_words
from app.schemas import (
    AnalysisReport,
    EngineResult,
    score_to_engine_verdict,
    score_to_verdict_str,
)

log = logging.getLogger("sloptotal.analyzer")

# Pending analyses: report_id -> asyncio.Queue of (key, EngineResult) tuples
_pending: dict[str, asyncio.Queue] = {}

# Track received results count per report for score calculation
_result_counts: dict[str, int] = {}

# report_id -> set once every engine has reported (see _finish_analysis)
_done_events: dict[str, asyncio.Event] = {}

# report_id -> engines still to report before the overall score is final
_scoring_left: dict[str, set[str]] = {}
# report_id -> the analysed text, to free its GPT-2 passes when it finishes
_texts: dict[str, str] = {}
# Reports being scored in fast mode, and the cache tag their results are stored
# under, so a full request never reuses one.
_fast_reports: set[str] = set()
FAST_TAG = f"{CALIBRATION_VERSION}+fast"
FAST_ONNX_TAG = f"{CALIBRATION_VERSION}+fast_onnx"
# A fast report whose remaining engines have since run (app/fast_first.py): it
# carries the ensemble score, so a fast request is happy to reuse it.
FAST_FIRST_FULL_TAG = f"{CALIBRATION_VERSION}+fast_first_full"
FAST_ONNX_TIMEOUT_SECS = 10.0
# Waiting for a turn on the model is queueing, not failure; only a wait this
# long (an earlier inference stuck holding the model) counts as one.
FAST_ONNX_TURN_SECS = 60.0

# Lock for pending dict modifications
_pending_lock = asyncio.Lock()

# --- Shared engine instances (deduplicated across snippet/quick/full lists) ---
_fast_onnx_engine = ClassifierSlopTotalFastEngine()
_bert_raid_engine = ClassifierBERTRaidEngine()
_e5_engine = ClassifierE5Engine()
_fakespot_engine = ClassifierFakespotEngine()
_tmr_engine = ClassifierTMREngine()
_linguistic_engine = LinguisticEngine()
_formulaic_engine = FormulaicEngine()
_structural_engine = StructuralEngine()
_vocabulary_engine = VocabularyEngine()
_readability_engine = ReadabilityEngine()
_sentiment_engine = SentimentEngine()

# Instant (<1ms) heuristic engines paired with SlopTotal Multilingual Fast in fast ONNX reports
_FAST_INSTANT_ENGINES = [
    ("linguistic", _linguistic_engine),
    ("formulaic", _formulaic_engine),
    ("structural", _structural_engine),
    ("vocabulary", _vocabulary_engine),
    ("readability", _readability_engine),
    ("sentiment", _sentiment_engine),
]

# Snippet engines - Fakespot only (sole ML engine with genuine discriminative power)
# BERT/E5/TMR removed: they detect formality, not AI authorship (gap <10%)
# Fakespot has AI-vs-human gap of 0.229 — the only reliable signal
_snippet_engines = [
    ("classifier_fakespot", _fakespot_engine),  # 125M params, ~113ms (AI gap=0.229)
]

# Quick engines - ML classifiers + fast heuristic engines for scoring
_quick_engines = [
    ("classifier_bert_raid", _bert_raid_engine),  # 4.4M params, ultra-fast
    ("classifier_e5", _e5_engine),  # 33M params, RAID #2
    ("classifier_tmr", _tmr_engine),  # 125M params, 97.3% accuracy
    ("classifier_fakespot", _fakespot_engine),  # 125M params, high signal
    ("linguistic", _linguistic_engine),  # Pure regex, <1ms — AI phrase detection
    ("formulaic", _formulaic_engine),  # Pure regex, <1ms — structural patterns
]

# Quick engine weights (normalized)
_quick_weights = {
    "classifier_bert_raid": 0.15,  # Fast but less accurate
    "classifier_e5": 0.25,  # Good balance
    "classifier_tmr": 0.35,  # Best accuracy
    "classifier_fakespot": 0.25,  # High signal
}

_engines = [
    # Tier A — High-accuracy RAID-trained classifiers
    ("classifier_tmr", _tmr_engine),
    ("classifier_remodetect", ClassifierReMoDetectEngine()),
    # Tier B — Zero-shot / model-based methods
    ("binoculars", BinocularsEngine()),
    ("fast_detectgpt", FastDetectGPTEngine()),
    ("perplexity", PerplexityEngine()),
    ("cross_perplexity", CrossPerplexityEngine()),
    # Tier C — Other classifiers
    ("classifier_fakespot", _fakespot_engine),
    ("classifier_e5", _e5_engine),
    ("classifier_bert_raid", _bert_raid_engine),
    ("classifier_openai", ClassifierOpenAIEngine()),
    ("classifier_chatgpt", ClassifierChatGPTEngine()),
    (
        "classifier_desklib",
        ClassifierDesklibEngine(),
    ),  # DeBERTa-v3, trained on GPT-4/Claude
    (
        "classifier_gradient",
        ClassifierGradientEngine(),
    ),  # DeBERTa-v3-large, strong out-of-distribution results
    (
        "classifier_superannotate",
        ClassifierSuperAnnotateEngine(),
    ),  # RoBERTa-large, low FPR
    ("classifier_zh", ClassifierChineseEngine()),  # XLM-R, Chinese text only
    # Tier D — GPT-2 derived statistics
    ("gltr", GLTREngine()),
    ("log_rank", LogRankEngine()),
    ("diveye", DivEyeEngine()),
    ("burstiness", BurstinessEngine()),
    # Tier E — Heuristic engines
    ("linguistic", _linguistic_engine),
    ("structural", _structural_engine),
    ("vocabulary", _vocabulary_engine),
    ("formulaic", _formulaic_engine),
    ("readability", _readability_engine),
    ("sentiment", _sentiment_engine),
]

# Regex and counting engines: they finish in milliseconds, so they go first and
# the report shows activity at once instead of waiting behind the models.
_CHEAP_ENGINES = frozenset(
    {"linguistic", "structural", "vocabulary", "formulaic", "readability", "sentiment"}
)


# Rough relative CPU cost of the model engines, slowest first within a tier,
# so the longest job starts first and the tier ends as early as it can.
_ENGINE_COST = {
    "classifier_desklib": 5,
    "classifier_gradient": 5,
    "classifier_superannotate": 4,
    "classifier_remodetect": 4,
    "binoculars": 3,
    "fast_detectgpt": 3,
    "classifier_tmr": 2,
    "classifier_fakespot": 2,
    "classifier_openai": 2,
    "classifier_chatgpt": 2,
    "classifier_zh": 1,
    "perplexity": 2,
    "cross_perplexity": 2,
}


def engine_order(text: str) -> list[tuple[str, object]]:
    """_engines in the order they are queued: the cheap ones, then the models
    the overall score depends on for this text, then the rest, the slowest
    first within each group. The executors are FIFO, so this decides when the
    score is final, not only when it shows."""
    scoring = scoring_engines(text)

    def rank(item: tuple[str, object]) -> tuple[int, int]:
        key = item[0]
        tier = 0 if key in _CHEAP_ENGINES else 1 if key in scoring else 2
        return tier, -_ENGINE_COST.get(key, 1)

    return sorted(_engines, key=rank)


# --- CPU-aware executor splitting (Phase 2) ---
_cpu_count = os.cpu_count() or 6
_reserved = int(os.getenv("SLOPTOTAL_RESERVED_CORES", "2"))
_usable = max(_cpu_count - _reserved, 2)

# Heavy executors keep their threads (and the torch threads those start) on the
# heavy CPUs at a lower priority when SLOPTOTAL_FAST_RESERVED_CPUS is set; no-op
# otherwise (app/cpu_reservation.py).
_heavy_init = cpu_reservation.heavy_thread_init

_snippet_executor = ThreadPoolExecutor(
    max_workers=int(os.getenv("SLOPTOTAL_SNIPPET_WORKERS", str(min(6, _usable)))),
    thread_name_prefix="snippet",
    initializer=_heavy_init,
)
_full_executor = ThreadPoolExecutor(
    max_workers=int(os.getenv("SLOPTOTAL_FULL_WORKERS", str(_usable))),
    thread_name_prefix="full",
    initializer=_heavy_init,
)
# Texts that fit in one window of the large models run in their own lane, so
# they never wait behind the windows of a long text (benchmarks/perf/replay.py).
SHORT_LANE_WORDS = int(os.getenv("SLOPTOTAL_SHORT_LANE_WORDS", "350"))
_short_executor = ThreadPoolExecutor(
    max_workers=int(os.getenv("SLOPTOTAL_SHORT_WORKERS", "4")),
    thread_name_prefix="short",
    initializer=_heavy_init,
)
_executors = {"full": _full_executor, "short": _short_executor}
# The cheap engines get their own threads, so the first results of a report
# show at once even while other analyses fill the model lanes.
_cheap_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="cheap", initializer=_heavy_init
)
# Fast mode (the ONNX model and its 6 instant checks) gets its own threads on
# the reserved CPUs, so heavy analyses can never hold it up. Only fast-mode work
# is ever submitted here. Without a reservation it shares the snippet/cheap
# executors as before.
_fast_cpus = cpu_reservation.fast_cpus()
_fast_executor: ThreadPoolExecutor | None = (
    ThreadPoolExecutor(
        max_workers=len(_fast_cpus),
        thread_name_prefix="fast",
        initializer=cpu_reservation.fast_thread_init,
    )
    if _fast_cpus
    else None
)
_fast_model_executor = _fast_executor or _snippet_executor
_fast_instant_executor = _fast_executor or _cheap_executor
# Fast-mode web scans run in their own queue lane: as many at once as the fast
# executor has threads. SLOPTOTAL_FAST_QUEUE caps how many may wait (then 429);
# unset or 0 = no cap: every fast scan waits its turn.
FAST_QUEUE = int(os.getenv("SLOPTOTAL_FAST_QUEUE", "0")) or None

# --- HTTP-level concurrency guards (Phase 4) ---
_max_full = int(os.getenv("SLOPTOTAL_MAX_CONCURRENT_FULL", "2"))
_max_short = int(os.getenv("SLOPTOTAL_MAX_CONCURRENT_SHORT", "2"))
_max_snippet = int(os.getenv("SLOPTOTAL_MAX_CONCURRENT_SNIPPET", "4"))
_max_fast = len(_fast_cpus) if _fast_cpus else _max_snippet
_full_semaphore = asyncio.Semaphore(_max_full)
_snippet_semaphore = asyncio.Semaphore(_max_snippet)

# Track in-flight fire-and-forget analyses for start_analysis backpressure
_inflight_full_count = 0
_inflight_full_lock = asyncio.Lock()

_shutdown_event = asyncio.Event()


def shutdown_analyzer() -> None:
    """Shutdown the analyzer gracefully."""
    log.info("Shutting down analyzer...")
    _shutdown_event.set()
    _snippet_executor.shutdown(wait=True, cancel_futures=False)
    _full_executor.shutdown(wait=True, cancel_futures=False)
    _short_executor.shutdown(wait=True, cancel_futures=False)
    _cheap_executor.shutdown(wait=True, cancel_futures=False)
    if _fast_executor is not None:
        _fast_executor.shutdown(wait=True, cancel_futures=False)
    cleanup_connections()
    log.info("Analyzer shutdown complete")


async def fast_model_score(text: str) -> EngineResult | None:
    """Score text with the fast ONNX model, or None if the model failed.

    The FAST_ONNX_TIMEOUT_SECS limit covers the inference alone, from the moment
    this text has the model to itself: waiting for an executor thread or for the
    model lock is queueing, not failure. Only real failures (load error,
    inference exception, one inference over the limit) are counted, and fast
    mode turns off only after several in a row (mark_fast_onnx_failed).
    """
    loop = asyncio.get_running_loop()
    started = loop.create_future()

    def _on_start() -> None:
        loop.call_soon_threadsafe(lambda: started.done() or started.set_result(None))

    fut = loop.run_in_executor(
        _fast_model_executor, _fast_onnx_engine.analyze_timed, text, _on_start
    )
    try:
        await asyncio.wait(
            {fut, started},
            timeout=FAST_ONNX_TURN_SECS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not fut.done() and not started.done():
            # The model never came free: an earlier inference is stuck on it.
            raise RuntimeError(f"no turn on the model in {FAST_ONNX_TURN_SECS:g}s")
        result = await asyncio.wait_for(asyncio.shield(fut), FAST_ONNX_TIMEOUT_SECS)
    except Exception as e:
        if isinstance(e, asyncio.TimeoutError):
            reason = f"inference over {FAST_ONNX_TIMEOUT_SECS:g}s"
        else:
            reason = f"{type(e).__name__}: {e}"
        mark_fast_onnx_failed(reason)
        return None
    finally:
        if not started.done():
            started.cancel()
    mark_fast_onnx_ok()
    return result


def warm_fast_onnx() -> None:
    """Load the fast ONNX session in the background on a fast-executor thread,
    so its intra-op threads start on the reserved CPUs and the first fast scan
    does not pay the load. Only with a CPU reservation and fast mode on."""
    if _fast_executor is None or not FAST_ONNX_ENABLED or not is_fast_onnx_available():
        return

    def _warm() -> None:
        try:
            _fast_onnx_engine.analyze("Warm-up text for the fast model.")
        except Exception as e:
            log.warning(f"Fast ONNX warm-up failed: {type(e).__name__}: {e}")

    _fast_executor.submit(_warm)


def _run_engine(engine, text: str, fast: bool = False) -> EngineResult:
    started = time.perf_counter()
    with fast_windows(fast):
        result = engine.analyze(text)
    result.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    engine_key = next((key for key, candidate in _engines if candidate is engine), None)
    if engine_key is None:
        return result

    if result.details and result.details.startswith("Model loading failed:"):
        mark_failed(engine_key, result.details)
    else:
        mark_loaded(engine_key)

    return result


def get_engine_list() -> list[tuple[str, str, str]]:
    """Return (key, name, description) for all engines in order."""
    return [(key, eng.name, eng.description) for key, eng in _engines]


def get_engine_list_rich() -> list[dict]:
    """Return full engine metadata for API and template rendering."""
    return [
        {
            "key": key,
            "name": eng.name,
            "description": eng.description,
            "code": eng.code,
            "engine_type": eng.engine_type,
            "url": eng.url,
        }
        for key, eng in _engines
    ]


def lane_for(text: str) -> str:
    """The full-analysis lane a text runs in: "short" or "full"."""
    return "short" if count_words(fit_to_limit(text)) <= SHORT_LANE_WORDS else "full"


def fit_to_limit(text: str, limit: int = MAX_ANALYSED_CHARS) -> str:
    """Cut text longer than limit at the last whitespace before it."""
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[: cut if cut > limit // 2 else limit].rstrip()


async def run_fast_onnx_report(
    text: str,
    source_type: str = "text",
    source: str = "",
    fast_first: bool = False,
) -> tuple[str, bool] | None:
    """Run SlopTotal Multilingual Fast (ONNX INT8) + 6 instant heuristic engines
    and persist a complete 7-engine report (~0.4s on CPU, zero full-lane load).

    Returns (report_id, is_cached), or None on any ONNX load/inference failure
    so callers transparently fall back to the existing full/fast pipeline.

    A fast-first scan (`fast_first`, app/fast_first.py) is never handed a
    cached half-window report (FAST_TAG): that one has no fast-model row and
    cannot be completed, so the page would present its trimmed score as a
    full analysis.
    """
    input_chars = len(text)
    text = fit_to_limit(text)
    text_hash = compute_text_hash(text)

    if CACHE_ENABLED:
        tags = (CALIBRATION_VERSION, FAST_FIRST_FULL_TAG, FAST_ONNX_TAG)
        for tag in tags if fast_first else (*tags, FAST_TAG):
            cached = await get_report_by_hash(text_hash, tag)
            if cached and is_cacheable_report(cached):
                log.debug(f"Fast ONNX cache hit ({tag}) for {text_hash[:16]}...")
                return cached.id, True

    if not is_fast_onnx_available():
        return None

    loop = asyncio.get_event_loop()
    fast_result = await fast_model_score(text)
    if fast_result is None:
        return None

    instant_results: list[tuple[str, EngineResult]] = [
        ("classifier_sloptotal_fast", fast_result)
    ]
    for key, engine in _FAST_INSTANT_ENGINES:
        try:
            res = await loop.run_in_executor(
                _fast_instant_executor, _run_engine, engine, text, True
            )
        except Exception as e:
            log.warning(f"Fast instant engine {key} failed: {e}")
            res = EngineResult(
                engine_name=engine.name,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details=f"Engine error: {type(e).__name__}",
                description=engine.description,
            )
        instant_results.append((key, res))

    report_id = uuid.uuid4().hex[:12]
    word_count = count_words(text)
    overall_score = round(max(0.0, min(100.0, fast_result.score * 100.0)), 1)
    overall_verdict = score_to_verdict_str(overall_score)
    # Match full-pipeline flagging threshold (>= 0.4)
    engines_flagged = sum(1 for _, r in instant_results if r.score >= 0.4)

    await create_report(
        report_id=report_id,
        text_hash=text_hash,
        source_type=source_type,
        source=source if source else text[:100],
        text_excerpt=text,
        word_count=word_count,
        engines_total=len(instant_results),
        input_chars=input_chars,
    )

    def _persist_fast_results() -> None:
        for key, r in instant_results:
            insert_engine_result_sync(
                report_id=report_id,
                engine_key=key,
                engine_name=r.engine_name,
                score=r.score,
                verdict=r.verdict.value,
                details=r.details,
                description=r.description,
                elapsed_ms=r.elapsed_ms,
            )
        update_report_score_sync(
            report_id=report_id,
            overall_score=overall_score,
            overall_verdict=overall_verdict,
            engines_flagged=engines_flagged,
            calibration=FAST_ONNX_TAG,
        )

    await loop.run_in_executor(None, _persist_fast_results)
    await mark_report_complete(report_id)
    log.info(
        f"Fast ONNX report {report_id} complete ({word_count}w, score={overall_score})"
    )
    return report_id, False


async def start_analysis(
    text: str,
    source_type: str = "text",
    source: str = "",
    _queue_managed: bool = False,
    lane: str = "full",
    fast: bool = False,
) -> tuple[str, bool]:
    """Start analysis and return (report_id, is_cached). Results stream via queue.

    fast=True scores half as many windows per classifier (see fast_windows).
    Fast reports are cached apart from full ones, so a full request never gets
    a fast result; a fast request is happy to reuse a full one.

    When _queue_managed=True the caller (QueueManager) already tracks concurrency,
    so the internal _inflight_full_count gate is skipped.
    """
    global _inflight_full_count

    input_chars = len(text)
    text = fit_to_limit(text)
    text_hash = compute_text_hash(text)

    # Check cache first
    if CACHE_ENABLED:
        for tag in (CALIBRATION_VERSION, FAST_TAG) if fast else (CALIBRATION_VERSION,):
            cached_report = await get_report_by_hash(text_hash, tag)
            if cached_report and is_cacheable_report(cached_report):
                log.debug(f"Cache hit for hash {text_hash[:16]}...")
                return cached_report.id, True

        # Check if there's already a pending analysis for this text
        pending_id = await get_pending_report_by_hash(text_hash)
        if pending_id:
            async with _pending_lock:
                if pending_id in _pending and (fast or pending_id not in _fast_reports):
                    log.debug(f"Joining pending analysis {pending_id}")
                    return pending_id, False

    # Backpressure: reject if too many full analyses in flight
    # Skipped when queue manager handles concurrency externally
    if not _queue_managed:
        async with _inflight_full_lock:
            if _inflight_full_count >= _max_full:
                raise ValueError(
                    "Server busy — too many concurrent full analyses. Please retry shortly."
                )
            _inflight_full_count += 1
    else:
        async with _inflight_full_lock:
            _inflight_full_count += 1

    report_id = uuid.uuid4().hex[:12]
    word_count = count_words(text)

    # Create report in database
    try:
        await create_report(
            report_id=report_id,
            text_hash=text_hash,
            source_type=source_type,
            source=source if source else text[:100],
            text_excerpt=text,
            word_count=word_count,
            engines_total=len(_engines),
            input_chars=input_chars,
        )
    except Exception as e:
        async with _inflight_full_lock:
            _inflight_full_count -= 1
        log.error(f"Failed to create report: {e}")
        raise

    # Create a queue for streaming results
    queue: asyncio.Queue = asyncio.Queue()
    async with _pending_lock:
        _pending[report_id] = queue
        _result_counts[report_id] = 0
        _done_events[report_id] = asyncio.Event()
        _scoring_left[report_id] = set(scoring_engines(text))
        _texts[report_id] = text
        if fast:
            _fast_reports.add(report_id)

    log.info(
        f"Starting analysis {report_id} ({word_count} words{', fast' if fast else ''})"
    )

    loop = asyncio.get_event_loop()
    for key, engine in engine_order(text):
        if key in _CHEAP_ENGINES:
            future = loop.run_in_executor(
                _cheap_executor, _run_engine, engine, text, fast
            )
        else:
            future = loop.run_in_executor(
                _executors[lane], _run_announced, engine, text, key, loop, queue, fast
            )
        future.add_done_callback(
            lambda f, k=key, q=queue, rid=report_id: _on_engine_done(f, k, q, rid)
        )

    return report_id, False


def _run_announced(
    engine, text: str, key: str, loop, queue: asyncio.Queue, fast: bool = False
):
    """Run a model engine, first telling the stream it has started: under load
    a model can wait its turn for a while, and the report shows which ones are
    running meanwhile. A start is (key, None, False, None) on the queue."""
    loop.call_soon_threadsafe(queue.put_nowait, (key, None, False, None))
    return _run_engine(engine, text, fast)


def _on_engine_done(future, key: str, queue: asyncio.Queue, report_id: str):
    """Callback when a single engine finishes — push result to the queue."""
    try:
        result = future.result()
    except Exception as e:
        log.warning(f"Engine {key} failed for report {report_id}: {e}")
        result = EngineResult(
            engine_name=key,
            score=0.0,
            verdict=score_to_engine_verdict(0.0),
            details=f"Engine error: {type(e).__name__}",
            description="",
        )

    # Insert engine result into database
    try:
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
    except Exception as e:
        log.error(f"Failed to insert engine result: {e}")

    # Update result count and calculate scores
    _result_counts[report_id] = _result_counts.get(report_id, 0) + 1
    current_range = None
    try:
        current_range = _update_report_score_sync(report_id)
    except Exception as e:
        log.error(f"Failed to update report score: {e}")

    left = _scoring_left.get(report_id)
    if left is not None:
        left.discard(key)
    score_final = not left

    # Push to queue (thread-safe)
    try:
        queue.put_nowait((key, result, score_final, current_range))
    except Exception:
        pass

    if _result_counts[report_id] >= len(_engines):
        asyncio.ensure_future(_finish_analysis(report_id))


async def _finish_analysis(report_id: str) -> None:
    """Close out an analysis once every engine has reported.

    This used to happen at the end of stream_results, so it only ran while a
    browser was watching the stream: a visitor who closed the tab left the
    report incomplete and its in-flight slot held forever.
    """
    global _inflight_full_count
    async with _pending_lock:
        _pending.pop(report_id, None)
        _result_counts.pop(report_id, None)
        _scoring_left.pop(report_id, None)
        _fast_reports.discard(report_id)
        text = _texts.pop(report_id, None)
        done = _done_events.pop(report_id, None)

    async with _inflight_full_lock:
        _inflight_full_count = max(0, _inflight_full_count - 1)

    try:
        await mark_report_complete(report_id)
        log.info(f"Analysis {report_id} complete")
    except Exception as e:
        log.error(f"Failed to mark report complete: {e}")

    # Only this text's passes: other analyses may still need theirs.
    if text is not None:
        try:
            from app.engines.gpt2_cache import clear_caches

            clear_caches(text)
        except Exception:
            pass

    if done is not None:
        done.set()


async def wait_until_done(report_id: str, timeout: float = 900) -> None:
    """Wait for every engine of an analysis to finish (no-op if it already has)."""
    async with _pending_lock:
        done = _done_events.get(report_id)
    if done is None:
        return
    try:
        await asyncio.wait_for(done.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        log.warning(f"Analysis {report_id} still running after {timeout:.0f}s")


def _update_report_score_sync(report_id: str) -> tuple[float, float]:
    """Recalculate overall score from database engine results using calibration.

    Returns the range the score can still land in (see score_range)."""
    from app.database import get_sync_connection

    conn = get_sync_connection()
    cursor = conn.execute(
        "SELECT engine_key, score FROM engine_results WHERE report_id = ?",
        (report_id,),
    )
    rows = cursor.fetchall()

    score_map = {row["engine_key"]: row["score"] for row in rows}

    # Fetch text for human signal scoring
    text_row = conn.execute(
        "SELECT text_excerpt FROM reports WHERE id = ?", (report_id,)
    ).fetchone()
    text = text_row["text_excerpt"] if text_row else ""

    # Build a lightweight result_map compatible with _calculate_full_calibrated_score
    class _ScoreObj:
        __slots__ = ("score",)

        def __init__(self, s):
            self.score = s

    result_map = {k: _ScoreObj(v) for k, v in score_map.items()}

    overall_score, _conf = _calculate_full_calibrated_score(result_map, text)

    overall_verdict = score_to_verdict_str(overall_score)
    engines_flagged = sum(1 for score in score_map.values() if score >= 0.4)

    tag = FAST_TAG if report_id in _fast_reports else CALIBRATION_VERSION
    update_report_score_sync(
        report_id, overall_score, overall_verdict, engines_flagged, tag
    )
    return score_range(score_map, text)


async def stream_results(
    report_id: str,
) -> AsyncGenerator[
    tuple[
        str,
        EngineResult | None,
        AnalysisReport | None,
        bool,
        tuple[float, float] | None,
    ],
    None,
]:
    """Yield (key, result, updated_report, score_final, score_range) as each
    engine completes; score_range is the (low, high) the score can still land in.

    score_final turns true once every engine the overall score depends on has
    reported; the remaining engines no longer move it. When a model engine
    starts, (key, None, None, False, None) is yielded first."""
    async with _pending_lock:
        queue = _pending.get(report_id)

    if not queue:
        return

    received = 0
    total = len(_engines)
    while received < total:
        try:
            key, result, score_final, current_range = await asyncio.wait_for(
                queue.get(), timeout=300
            )
            if result is None:
                yield key, None, None, False, None
                continue
            received += 1
            report = await db_get_report(report_id)
            if report:
                yield key, result, report, score_final, current_range
        except asyncio.TimeoutError:
            log.warning(f"Timeout waiting for engine results on {report_id}")
            break
        except asyncio.CancelledError:
            log.info(f"Stream cancelled for {report_id}")
            break


# Keep the old synchronous-style API for /api/analyze (still async underneath)
async def analyze_text(
    text: str, source_type: str = "text", source: str = ""
) -> AnalysisReport:
    """Run all engines on the text and produce an aggregated report."""
    async with _full_semaphore:
        return await _analyze_text_inner(text, source_type, source)


async def _analyze_text_inner(
    text: str, source_type: str, source: str, lane: str = "full"
) -> AnalysisReport:
    input_chars = len(text)
    text = fit_to_limit(text)
    text_hash = compute_text_hash(text)

    # Check cache first
    if CACHE_ENABLED:
        cached_report = await get_report_by_hash(text_hash, CALIBRATION_VERSION)
        if cached_report and is_cacheable_report(cached_report):
            log.debug(f"Cache hit for API request (hash {text_hash[:16]}...)")
            return cached_report

    loop = asyncio.get_event_loop()

    futures = []
    for key, engine in _engines:
        futures.append(
            (key, loop.run_in_executor(_executors[lane], _run_engine, engine, text))
        )

    results: list[EngineResult] = []
    result_map: dict[str, EngineResult] = {}
    for key, future in futures:
        try:
            result = await future
        except Exception as e:
            log.warning(f"Engine {key} failed: {e}")
            result = EngineResult(
                engine_name=key,
                score=0.0,
                verdict=score_to_engine_verdict(0.0),
                details=f"Engine error: {type(e).__name__}",
                description="",
            )
        results.append(result)
        result_map[key] = result

    overall_score, _confidence = _calculate_full_calibrated_score(result_map, text)

    engines_flagged = sum(1 for r in results if r.score >= 0.4)

    report_id = uuid.uuid4().hex[:12]
    word_count = count_words(text)

    # Create report in database
    await create_report(
        report_id=report_id,
        text_hash=text_hash,
        source_type=source_type,
        source=source if source else text[:100],
        text_excerpt=text,
        word_count=word_count,
        engines_total=len(_engines),
        input_chars=input_chars,
    )

    # Insert all engine results
    for key, result in result_map.items():
        try:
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
        except Exception as e:
            log.error(f"Failed to insert engine result: {e}")

    # Update scores and mark complete
    update_report_score_sync(
        report_id,
        overall_score,
        score_to_verdict_str(overall_score),
        engines_flagged,
        CALIBRATION_VERSION,
    )
    await mark_report_complete(report_id)

    report = await db_get_report(report_id)
    if not report:
        raise RuntimeError(f"Failed to retrieve created report {report_id}")
    return report


async def get_report(report_id: str) -> AnalysisReport | None:
    return await db_get_report(report_id)


async def get_recent_reports(limit: int = 10) -> list[AnalysisReport]:
    """Return the most recent completed reports (newest first)."""
    return await db_get_recent_reports(limit)


# --- Quick Score API for Chrome Extension ---


def quick_verdict(score: float) -> str:
    """The three-state verdict the quick and paragraph scans report.

    The edges live in ``app/config.py`` so they cannot drift from the report
    bands unnoticed. ``score`` is on the 0-100 scale both callers use.
    """
    if score <= QUICK_CLEAN_MAX:
        return "clean"
    if score <= QUICK_AI_MIN:
        return "mixed"
    return "ai"


def _calculate_calibrated_score(
    results: dict[str, float], text: str = ""
) -> tuple[float, str]:
    """Calibrated 0-100 score and confidence for the quick path (/api/quick-score).

    A logistic fit on SlopBench over the quick engines (app/calibration.py,
    quick_score). It replaced a hand-weighted consensus with "human signal"
    corrections that called 12.5% of SlopBench's human texts AI and 35% of
    TOEFL essays (issue #100).
    """
    return quick_score(results, text)


def _calculate_full_calibrated_score(
    result_map: dict[str, "EngineResult"], text: str = ""
) -> tuple[float, str]:
    """Overall 0-100 score and confidence for the full 25-engine pipeline.

    A logistic model over the engine scores whose weights were fitted on
    SlopBench (tests/eval/slopbench), with a separate fit for non-English
    text; see app/calibration.py.
    """
    score, confidence, _lang = calibrated_score(
        {key: result.score for key, result in result_map.items()}, text
    )
    return score, confidence


async def quick_analyze_text(text: str) -> dict:
    """
    Fast analysis using only the 4 best ML classifiers.
    Returns score in ~300-500ms instead of 2-7s.
    Uses calibrated scoring with Fakespot as anchor.
    """
    async with _snippet_semaphore:
        return await _quick_analyze_text_inner(text)


async def _quick_analyze_text_inner(text: str) -> dict:
    import time

    start_time = time.perf_counter()

    loop = asyncio.get_event_loop()

    if (
        FAST_ONNX_ENABLED
        and count_words(text) <= SHORT_LANE_WORDS
        and is_fast_onnx_available()
    ):
        fast_res = await fast_model_score(text)
    else:
        fast_res = None
    if fast_res is not None:
        try:
            ling_res = await loop.run_in_executor(
                _fast_instant_executor, _run_engine, _linguistic_engine, text, True
            )
            form_res = await loop.run_in_executor(
                _fast_instant_executor, _run_engine, _formulaic_engine, text, True
            )
            overall_score = round(max(0.0, min(100.0, fast_res.score * 100.0)), 1)
            verdict = quick_verdict(overall_score)
            confidence = (
                "high" if overall_score <= 25 or overall_score >= 75 else "medium"
            )
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            return {
                "score": overall_score,
                "verdict": verdict,
                "confidence": confidence,
                "engines": [
                    {
                        "engine": "classifier_sloptotal_fast",
                        "score": overall_score,
                        "verdict": fast_res.verdict.value,
                    },
                    {
                        "engine": "linguistic",
                        "score": round(ling_res.score * 100, 1),
                        "verdict": ling_res.verdict.value,
                    },
                    {
                        "engine": "formulaic",
                        "score": round(form_res.score * 100, 1),
                        "verdict": form_res.verdict.value,
                    },
                ],
                "elapsed_ms": round(elapsed_ms, 1),
            }
        except Exception as e:
            log.warning(f"Quick fast-mode checks failed: {type(e).__name__}: {e}")

    # Run all 4 quick engines in parallel
    futures = []
    for key, engine in _quick_engines:
        futures.append(
            (key, loop.run_in_executor(_snippet_executor, _run_engine, engine, text))
        )

    results: dict[str, float] = {}
    engine_details: list[dict] = []

    for key, future in futures:
        try:
            result = await future
            results[key] = result.score
            engine_details.append(
                {
                    "engine": key,
                    "score": round(result.score * 100, 1),
                    "verdict": result.verdict.value,
                }
            )
        except Exception as e:
            log.warning(f"Quick engine {key} failed: {e}")
            results[key] = 0.5  # Default to uncertain, not 0
            engine_details.append(
                {
                    "engine": key,
                    "score": 50.0,
                    "verdict": "error",
                }
            )

    # Calculate calibrated score
    overall_score, confidence = _calculate_calibrated_score(results, text)

    verdict = quick_verdict(overall_score)

    elapsed_ms = (time.perf_counter() - start_time) * 1000

    return {
        "score": overall_score,
        "verdict": verdict,
        "confidence": confidence,
        "engines": engine_details,
        "elapsed_ms": round(elapsed_ms, 1),
    }


async def paragraph_analyze(text: str) -> dict:
    """
    Split text into paragraphs and score each individually.
    Detects mixed human/AI content (e.g. human intro + AI body).
    Returns per-paragraph scores + overall summary.
    """
    import re
    import time

    start_time = time.perf_counter()

    # Split into paragraphs by double newline, then fall back to single newlines
    raw_paragraphs = re.split(r"\n\s*\n", text.strip())
    if len(raw_paragraphs) == 1:
        raw_paragraphs = text.strip().split("\n")

    # If still one big block, split by sentence groups (~3 sentences per chunk)
    if len(raw_paragraphs) == 1 and len(text) > 300:
        sentences = re.split(r"(?<=[.!?])\s+", text.strip())
        raw_paragraphs = []
        chunk = []
        for s in sentences:
            chunk.append(s)
            if len(chunk) >= 3:
                raw_paragraphs.append(" ".join(chunk))
                chunk = []
        if chunk:
            raw_paragraphs.append(" ".join(chunk))

    # Filter out too-short paragraphs, merge tiny ones
    paragraphs = []
    buffer = ""
    for p in raw_paragraphs:
        p = p.strip()
        if not p:
            continue
        if len(p) < 50:
            buffer = (buffer + " " + p).strip() if buffer else p
        else:
            if buffer:
                paragraphs.append((buffer + " " + p).strip())
                buffer = ""
            else:
                paragraphs.append(p)
    if buffer:
        if paragraphs:
            paragraphs[-1] = paragraphs[-1] + " " + buffer
        else:
            paragraphs.append(buffer)

    if not paragraphs:
        return {
            "paragraphs": [],
            "overall_score": 0,
            "overall_verdict": "clean",
            "paragraph_count": 0,
            "ai_paragraph_count": 0,
            "elapsed_ms": 0,
        }

    # Score each paragraph in parallel
    async def score_para(idx: int, para_text: str) -> dict:
        result = await quick_analyze_text(para_text)
        return {
            "index": idx,
            "text": para_text[:500],
            "char_count": len(para_text),
            "score": result["score"],
            "verdict": result["verdict"],
            "confidence": result["confidence"],
        }

    tasks = [score_para(i, p) for i, p in enumerate(paragraphs)]
    para_results = await asyncio.gather(*tasks)
    para_results = sorted(para_results, key=lambda x: x["index"])

    # Weighted overall score by character count
    total_chars = sum(p["char_count"] for p in para_results)
    if total_chars > 0:
        overall_score = (
            sum(p["score"] * p["char_count"] for p in para_results) / total_chars
        )
    else:
        overall_score = 0

    overall_score = round(overall_score, 1)
    ai_count = sum(1 for p in para_results if p["score"] > QUICK_AI_MIN)
    overall_verdict = quick_verdict(overall_score)

    elapsed_ms = (time.perf_counter() - start_time) * 1000

    return {
        "paragraphs": para_results,
        "overall_score": overall_score,
        "overall_verdict": overall_verdict,
        "paragraph_count": len(para_results),
        "ai_paragraph_count": ai_count,
        "elapsed_ms": round(elapsed_ms, 1),
    }


async def quick_analyze_batch(texts: list[tuple[str, str]]) -> list[dict]:
    """
    Analyze multiple texts in parallel using quick engines.
    Input: list of (id, text) tuples
    Returns: list of {id, score, verdict, confidence, elapsed_ms}
    """
    import time

    start_time = time.perf_counter()

    async def analyze_one(item_id: str, text: str) -> dict:
        result = await quick_analyze_text(text)
        result["id"] = item_id
        return result

    tasks = [analyze_one(item_id, text) for item_id, text in texts]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Handle any exceptions
    output = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            log.error(f"Batch item {texts[i][0]} failed: {result}")
            output.append(
                {
                    "id": texts[i][0],
                    "score": 0,
                    "verdict": "error",
                    "confidence": "none",
                    "error": str(result),
                }
            )
        else:
            output.append(result)

    total_elapsed = (time.perf_counter() - start_time) * 1000
    log.info(f"Quick batch analysis: {len(texts)} items in {total_elapsed:.0f}ms")

    return output


# --- Page-Level Structural Analysis for URL Scanning ---

# Heuristic engines for page structural analysis (pure regex, <5ms)
_heuristic_engines = [
    ("linguistic", _linguistic_engine, 0.20),
    ("formulaic", _formulaic_engine, 0.25),
    ("structural", _structural_engine, 0.30),
    ("sentiment", _sentiment_engine, 0.10),
    ("vocabulary", _vocabulary_engine, 0.10),
    ("readability", _readability_engine, 0.05),
]


def _compute_dom_score(dom_features: dict) -> tuple[float, str]:
    """Compute a structural AI score from client-side DOM features.

    Returns (score 0.0-1.0, detail_string).
    High heading->list count and list density are strong AI formatting signals.
    """
    hl_count = dom_features.get("heading_list_count", 0)
    li_count = dom_features.get("li_count", 0)
    heading_count = dom_features.get("heading_count", 0)
    para_count = dom_features.get("paragraph_count", 0)
    content_ratio = dom_features.get("content_ratio", 0)

    score = 0.0
    parts = []

    # Heading->list patterns: AI loves "Heading: \n - item \n - item" structure
    if hl_count >= 5:
        score += 0.35
        parts.append(f"{hl_count} heading->list sections")
    elif hl_count >= 3:
        score += 0.20
        parts.append(f"{hl_count} heading->list sections")
    elif hl_count >= 1:
        score += 0.08

    # High list density relative to paragraphs
    if para_count > 0 and li_count > 0:
        li_ratio = li_count / para_count
        if li_ratio > 3.0:
            score += 0.25
            parts.append(f"list-heavy ({li_count} items/{para_count} paras)")
        elif li_ratio > 1.5:
            score += 0.12

    # Many headings relative to paragraphs (over-structured)
    if para_count > 0 and heading_count > 0:
        h_ratio = heading_count / para_count
        if h_ratio > 0.5 and heading_count >= 5:
            score += 0.15
            parts.append(f"over-structured ({heading_count} headings)")

    # Low content ratio suggests boilerplate-heavy page (less reliable signal)
    if content_ratio > 0 and content_ratio < 0.3:
        score += 0.05

    score = min(score, 1.0)
    detail = "; ".join(parts) if parts else "DOM features within normal range"
    return score, detail


def analyze_page_structure(
    text: str,
    html_features: dict | None = None,
    dom_features: dict | None = None,
) -> dict:
    """Run 6 heuristic engines on page text for structural AI signals.

    Pure regex/string analysis — <5ms on 4000ch text.
    When html_features is provided (Phase B server-side), adds HTML-derived signals.
    When dom_features is provided (Phase C client-side), adds DOM-derived signals.
    DOM features are preferred over html_features as they see the rendered state.

    Returns structural_score (0-100), per-engine scores, top signals, signal count.
    """
    if not text or len(text) < 50:
        return {
            "score": 0.0,
            "signals": {},
            "signal_count": 0,
            "top_signals": [],
        }

    weighted_sum = 0.0
    weight_total = 0.0
    signals = {}
    descriptions = []
    engines_above_threshold = 0

    for key, engine, weight in _heuristic_engines:
        try:
            result = engine.analyze(text)
            signals[key] = round(result.score, 4)
            weighted_sum += result.score * weight
            weight_total += weight
            if result.score > 0.30:
                engines_above_threshold += 1
            # Collect non-empty descriptions for top signals
            if result.score > 0.20 and result.details:
                descriptions.append((result.score, key, result.details))
        except Exception as e:
            log.warning(f"Heuristic engine {key} failed: {e}")
            signals[key] = 0.0

    # HTML features — logged for research but NOT included in scoring.
    # Lists, headings, and formatting are universal in structured web content.
    # Both AI content farms and documentation sites score 1.0 on these signals.
    # They don't discriminate AI from human — they detect "structured page."
    if html_features:
        word_count = max(len(text.split()), 1)
        li_count = html_features.get("list_items", 0)
        if li_count > 0:
            list_per_1k = (li_count / word_count) * 1000
            signals["html_lists"] = round(min(list_per_1k / 30.0, 1.0), 4)
        hl_sections = html_features.get("heading_list_sections", 0)
        if hl_sections > 0:
            signals["html_heading_list"] = round(min(hl_sections / 3.0, 1.0), 4)
        bold = html_features.get("bold_count", 0)
        headings = html_features.get("headings", 0)
        if bold + headings > 0:
            format_density = ((bold + headings) / word_count) * 1000
            signals["html_formatting"] = round(min(format_density / 10.0, 1.0), 4)

    # DOM features: logged for research but NOT included in scoring.
    # Same issue as HTML features — structured pages (docs, tutorials) look
    # identical to AI content farms on structural DOM metrics alone.
    if dom_features:
        dom_score, dom_detail = _compute_dom_score(dom_features)
        signals["dom"] = round(dom_score, 4)

    composite = (weighted_sum / weight_total * 100) if weight_total > 0 else 0.0
    composite = round(min(max(composite, 0), 100), 1)

    # Top 3 signals sorted by score descending
    descriptions.sort(key=lambda x: x[0], reverse=True)
    top_signals = [
        {"engine": d[1], "score": round(d[0] * 100, 1), "detail": d[2][:120]}
        for d in descriptions[:3]
    ]

    return {
        "score": composite,
        "signals": signals,
        "signal_count": engines_above_threshold,
        "top_signals": top_signals,
    }


def compute_gpt2_signals(text: str) -> dict | None:
    """Extract GPT-2 perplexity signals for URL scan blending.

    Returns burstiness CV, overall perplexity, and GLTR-style token rank
    percentages — or None if text is too short / model fails.
    """
    import math
    import re
    import statistics

    import torch

    try:
        from app.engines.gpt2_cache import get_gpt2_outputs

        outputs = get_gpt2_outputs(text)
    except Exception as e:
        log.warning(f"GPT-2 signals failed: {e}")
        return None

    if outputs["logits"] is None or outputs["n_tokens"] < 10:
        return None

    logits = outputs["logits"]
    input_ids = outputs["input_ids"]
    n_tokens = outputs["n_tokens"]
    perplexity = math.exp(outputs["loss"]) if outputs["loss"] is not None else None

    # --- GLTR-style token rank percentages ---
    pred_logits = logits[0, :-1]
    actual_tokens = input_ids[0, 1:]
    actual_logit_vals = pred_logits.gather(1, actual_tokens.unsqueeze(1))
    ranks = (pred_logits > actual_logit_vals).sum(dim=-1)

    top10_pct = (ranks < 10).sum().item() / n_tokens
    top100_pct = (ranks < 100).sum().item() / n_tokens

    # --- Burstiness: per-sentence perplexity CV ---
    log_probs = torch.log_softmax(logits[0, :-1], dim=-1)
    token_losses = -log_probs.gather(1, actual_tokens.unsqueeze(1)).squeeze()

    sentences = re.split(r"(?<=[.!?])\s+", text)
    sentences = [s.strip() for s in sentences if len(s.strip().split()) >= 5]

    burstiness_cv = None
    if len(sentences) >= 4:
        from app.engines.perplexity import _load_model

        _, tokenizer = _load_model()

        sentence_pps = []
        token_offset = 0
        full_token_count = token_losses.size(0)

        for sent in sentences:
            sent_tokens = tokenizer.encode(sent, add_special_tokens=False)
            sent_len = len(sent_tokens)
            if token_offset + sent_len > full_token_count:
                sent_len = full_token_count - token_offset
            if sent_len >= 4:
                sent_losses = token_losses[token_offset : token_offset + sent_len]
                mean_loss = sent_losses.mean().item()
                sentence_pps.append(math.exp(mean_loss))
            token_offset += sent_len
            if token_offset >= full_token_count:
                break

        if len(sentence_pps) >= 4:
            mean_pp = statistics.mean(sentence_pps)
            if mean_pp > 0:
                burstiness_cv = statistics.stdev(sentence_pps) / mean_pp

    return {
        "burstiness_cv": round(burstiness_cv, 4) if burstiness_cv is not None else None,
        "perplexity": round(perplexity, 2) if perplexity is not None else None,
        "top10_pct": round(top10_pct, 4),
        "top100_pct": round(top100_pct, 4),
    }


def _blend_fakespot_structural(
    fakespot_score: float,
    structural: dict,
    page_type: dict,
    text_len: int,
) -> tuple[float, str]:
    """Fakespot-primary scoring for URL scans, with structural as tiebreaker.

    Fakespot is the reliable ML signal. Structural analysis is only blended
    when Fakespot is near-zero and structural independently shows AI patterns.
    Otherwise, Fakespot score is used directly.

    Args:
        fakespot_score: 0-100 from _compute_fakespot_score
        structural: dict from analyze_page_structure()
        page_type: dict from classify_page_type()
        text_len: character count of the page text

    Returns: (blended_score 0-100, confidence)
    """
    # Non-scoreable pages: extension shows info badge
    if not page_type.get("scoreable", True):
        return 0.0, "none"

    # Reference/docs: Fakespot only (structural unreliable for code-heavy pages)
    if page_type.get("type") == "reference":
        return fakespot_score, "low"

    s_score = structural["score"]
    s_count = structural["signal_count"]

    # Only blend structural when Fakespot is low AND structural shows
    # AI writing patterns. Structural rarely exceeds 20%, so threshold is low.
    if fakespot_score <= 20 and s_score >= 12 and s_count >= 1:
        # Structural caught patterns Fakespot missed — let it nudge the score up
        # but cap at 50 (structural alone can't produce a "high" verdict)
        blended = fakespot_score * 0.40 + s_score * 0.60
        blended = min(blended, 50)
        return round(min(max(blended, 0), 100), 1), "low"

    # Everything else: trust Fakespot directly
    if fakespot_score >= 75 or fakespot_score <= 15:
        confidence = "high"
    else:
        confidence = "medium"

    return fakespot_score, confidence


# Keep old name as alias for backward compatibility in imports
def _blend_url_scores(
    ml_score: float,
    structural: dict,
    guard_hit: bool,
    text_len: int,
    gpt2_signals: dict | None = None,
) -> tuple[float, str]:
    """Legacy wrapper — redirects to _blend_fakespot_structural."""
    page_type = {"type": "article", "label": "Article", "scoreable": True}
    return _blend_fakespot_structural(ml_score, structural, page_type, text_len)


# --- Snippet Scan API (Ultra-fast for Google Search Results) ---


def _compute_fakespot_score(fakespot: float, text_len: int) -> tuple[float, str, str]:
    """Fakespot-only scoring for snippets and URL scans.

    Fakespot is the sole ML engine with genuine discriminative power
    (AI-vs-human gap of 0.229). BERT/E5/TMR detect formality, not AI.

    Returns (score 0-100, indicator, confidence).

    Thresholds:
      fakespot >= 0.85 → 75-90 (red, "Likely AI")
      fakespot >= 0.65 → 55-74 (yellow, "Maybe AI")
      fakespot >= 0.45 → 35-54 (yellow, "Uncertain")
      fakespot >= 0.25 → 15-34 (green, "Probably Human")
      fakespot < 0.25  → 0-14  (green, "Likely Human")

    Text length penalties:
      <150ch: cap 55%, confidence "low"
      150-299ch: cap 75%, confidence "medium"
      300ch+: full range
    """
    # Map fakespot raw (0-1) to score (0-100) with thresholds
    if fakespot >= 0.85:
        # Linear interpolation: 0.85→75, 1.0→90
        score = 75 + (fakespot - 0.85) / 0.15 * 15
    elif fakespot >= 0.65:
        # 0.65→55, 0.85→75
        score = 55 + (fakespot - 0.65) / 0.20 * 20
    elif fakespot >= 0.45:
        # 0.45→35, 0.65→55
        score = 35 + (fakespot - 0.45) / 0.20 * 20
    elif fakespot >= 0.25:
        # 0.25→15, 0.45→35
        score = 15 + (fakespot - 0.25) / 0.20 * 20
    else:
        # 0.0→0, 0.25→15
        score = fakespot / 0.25 * 15

    # Text length penalties
    if text_len < 150:
        score = min(score, 55)
        confidence = "low"
    elif text_len < 300:
        score = min(score, 75)
        confidence = "medium" if fakespot >= 0.50 else "low"
    else:
        confidence = "high" if fakespot >= 0.80 or fakespot < 0.20 else "medium"

    score = round(min(max(score, 0), 100), 1)

    if score >= 65:
        indicator = "red"
    elif score > 35:
        indicator = "yellow"
    else:
        indicator = "green"

    return score, indicator, confidence


async def scan_snippet(text: str) -> dict:
    """
    Fast analysis using Fakespot — the sole ML engine with discriminative power.
    Optimized for short snippets (~150 chars) from search results.
    Single engine, ~113ms latency.
    """
    import time

    start_time = time.perf_counter()

    loop = asyncio.get_event_loop()

    try:
        result = await loop.run_in_executor(
            _snippet_executor, _run_engine, _fakespot_engine, text
        )
        fakespot_raw = result.score
    except Exception as e:
        log.warning(f"Fakespot engine failed: {e}")
        fakespot_raw = 0.5

    score, indicator, confidence = _compute_fakespot_score(fakespot_raw, len(text))

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    return {
        "score": score,
        "indicator": indicator,
        "confidence": confidence,
        "elapsed_ms": round(elapsed_ms, 1),
    }


async def scan_snippets_batch(snippets: list[dict]) -> dict:
    """
    Batch scan multiple snippets using engine-level batching.
    Instead of N individual forward passes per engine, runs 1 batched pass.
    """
    async with _snippet_semaphore:
        return await _scan_snippets_batch_inner(snippets)


def _run_engine_batch_timed(engine, texts: list[str]) -> tuple[list[float], float]:
    """Run batch inference on an engine. Returns (scores, elapsed_ms)."""
    import time

    t0 = time.perf_counter()
    scores = engine.analyze_batch(texts)
    elapsed = (time.perf_counter() - t0) * 1000
    return scores, elapsed


async def _scan_snippets_batch_inner(snippets: list[dict]) -> dict:
    import time

    start_time = time.perf_counter()

    # Collect analyzable texts (>=20 chars), truncate to 500 chars for speed
    MAX_SNIPPET_CHARS = 500
    texts = []
    char_counts = []
    for s in snippets:
        text = s.get("text", "")
        if len(text) >= 20:
            texts.append(text[:MAX_SNIPPET_CHARS])
            char_counts.append(len(text))

    total_chars = sum(char_counts)
    fakespot_ms = 0.0

    # Run Fakespot only — single batched forward pass (~113ms for 5 texts)
    if texts:
        loop = asyncio.get_event_loop()
        fakespot_fut = loop.run_in_executor(
            _snippet_executor, _run_engine_batch_timed, _fakespot_engine, texts
        )

        try:
            fakespot_scores, fakespot_ms = await fakespot_fut
        except Exception as e:
            log.error(f"Fakespot batch failure: {e}")
            fakespot_scores = [0.5] * len(texts)
    else:
        fakespot_scores = []

    # Build results with per-snippet diagnostics
    output = []
    text_idx = 0
    for s in snippets:
        sid = s.get("id", "")
        surl = s.get("url", "")
        text = s.get("text", "")

        if len(text) < 20:
            output.append(
                {
                    "id": sid,
                    "url": surl,
                    "score": 50,
                    "indicator": "yellow",
                    "confidence": "none",
                    "chars": len(text),
                    "raw": {"fakespot": 0.5},
                }
            )
        else:
            f = fakespot_scores[text_idx]
            clen = char_counts[text_idx]
            score, indicator, confidence = _compute_fakespot_score(f, clen)
            output.append(
                {
                    "id": sid,
                    "url": surl,
                    "score": score,
                    "indicator": indicator,
                    "confidence": confidence,
                    "chars": clen,
                    "raw": {"fakespot": round(f, 4)},
                }
            )

            # Fire-and-forget scan logging
            scan_type = "url" if surl else "snippet"
            _text_for_hash = texts[text_idx]
            import hashlib

            _thash = hashlib.sha256(_text_for_hash.encode()).hexdigest()
            loop.run_in_executor(
                _snippet_executor,
                log_scan_sync,
                scan_type,
                text[:200],
                _thash,
                clen,
                score,
                indicator,
                confidence,
                0.0,
                0.0,
                0.0,
                f,
                False,
                "",
                surl,
                sid,
            )

            text_idx += 1

    total_elapsed = (time.perf_counter() - start_time) * 1000

    timing = {
        "total_ms": round(total_elapsed, 1),
        "fakespot_ms": round(fakespot_ms, 1),
        "texts": len(texts),
        "total_chars": total_chars,
        "avg_chars": round(total_chars / len(texts), 0) if texts else 0,
        "char_range": [
            min(char_counts) if char_counts else 0,
            max(char_counts) if char_counts else 0,
        ],
    }

    log.info(
        f"Snippet batch: {len(texts)} texts, {total_chars} chars "
        f"(avg {timing['avg_chars']:.0f}, range {timing['char_range'][0]}-{timing['char_range'][1]}) | "
        f"fakespot={fakespot_ms:.0f}ms | total={total_elapsed:.0f}ms"
    )

    return {
        "results": output,
        "total": len(snippets),
        "timing": timing,
    }
