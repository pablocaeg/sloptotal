"""Keep CPUs free for the fast ONNX model, so heavy analyses can never starve it.

With SLOPTOTAL_FAST_RESERVED_CPUS=N (N > 0), apply() splits the CPUs this
process may run on (os.sched_getaffinity, i.e. the container's cpuset) in two:
the last N go to the fast model, the rest to everything else. It then pins the
calling thread (the main thread, at import of app.main, before torch starts any
thread) to the heavy set. Linux threads inherit the mask of the thread that
creates them, so torch's OpenMP workers, the executors and the event loop all
stay on the heavy CPUs. Only the fast executor's threads widen themselves onto
the fast set (fast_thread_init), and the ONNX session is created from one of
them, so its intra-op threads inherit the fast set too.

A heavy thread also lowers its own priority (nice +5) when the split is active:
inside the container's CPU share, the kernel then weighs the fast CPUs higher
when the host is busy.

N = 0 (the default), no affinity API (macOS, Windows) or too few CPUs leave
everything as it was: fast inference shares the snippet executor.
"""

from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("sloptotal.cpu")

HEAVY_NICE = 5

_heavy_cpus: frozenset[int] | None = None
_fast_cpus: frozenset[int] | None = None


def split_cpus(
    available: set[int] | frozenset[int], reserved: int
) -> tuple[frozenset[int], frozenset[int]] | None:
    """(heavy, fast) CPU sets, or None when no split is possible.

    The fast set is the `reserved` highest-numbered CPUs; at least one CPU
    must stay for the heavy work.
    """
    if reserved <= 0:
        return None
    cpus = sorted(available)
    if len(cpus) <= reserved:
        return None
    return frozenset(cpus[:-reserved]), frozenset(cpus[-reserved:])


def reserved_from_env() -> int:
    raw = os.getenv("SLOPTOTAL_FAST_RESERVED_CPUS", "0").strip() or "0"
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning(f"Ignoring SLOPTOTAL_FAST_RESERVED_CPUS={raw!r}: not an integer")
        return 0


def apply(reserved: int | None = None) -> tuple[frozenset[int], frozenset[int]] | None:
    """Split the CPUs and pin the calling thread to the heavy set.

    Call it from the main thread before torch or any pool creates threads.
    Returns (heavy, fast), or None when the reservation is off.
    """
    global _heavy_cpus, _fast_cpus
    if reserved is None:
        reserved = reserved_from_env()
    if reserved <= 0:
        return None
    if not hasattr(os, "sched_getaffinity") or not hasattr(os, "sched_setaffinity"):
        log.warning("Fast CPU reservation needs Linux CPU affinity; disabled")
        return None
    try:
        available = os.sched_getaffinity(0)
    except OSError as exc:
        log.warning(f"Fast CPU reservation disabled: {exc}")
        return None
    split = split_cpus(available, reserved)
    if split is None:
        log.warning(
            f"Fast CPU reservation disabled: {len(available)} CPUs available, "
            f"{reserved} requested for the fast model"
        )
        return None
    heavy, fast = split
    try:
        os.sched_setaffinity(0, heavy)
    except OSError as exc:
        log.warning(f"Fast CPU reservation disabled: {exc}")
        return None
    _heavy_cpus, _fast_cpus = heavy, fast
    log.info(
        f"CPU reservation: heavy work on {sorted(heavy)}, fast model on {sorted(fast)}"
    )
    return split


def fast_cpus() -> frozenset[int] | None:
    return _fast_cpus


def heavy_cpus() -> frozenset[int] | None:
    return _heavy_cpus


def is_active() -> bool:
    return _fast_cpus is not None


def fast_thread_init() -> None:
    """ThreadPoolExecutor initializer: move this thread onto the fast CPUs."""
    if _fast_cpus is None:
        return
    try:
        os.sched_setaffinity(0, _fast_cpus)
    except OSError as exc:
        log.warning(f"Could not pin fast thread to {sorted(_fast_cpus)}: {exc}")


def heavy_thread_init() -> None:
    """ThreadPoolExecutor initializer: keep this thread (and the torch threads
    it starts) on the heavy CPUs, at a lower priority."""
    if _heavy_cpus is None:
        return
    try:
        os.sched_setaffinity(0, _heavy_cpus)
    except OSError as exc:
        log.warning(f"Could not pin heavy thread to {sorted(_heavy_cpus)}: {exc}")
    try:
        tid = threading.get_native_id()
        current = os.getpriority(os.PRIO_PROCESS, tid)
        if current < HEAVY_NICE:
            os.setpriority(os.PRIO_PROCESS, tid, HEAVY_NICE)
    except (AttributeError, OSError) as exc:
        log.debug(f"Could not renice heavy thread: {exc}")
