"""The fast-model CPU reservation (app/cpu_reservation.py)."""

import os
from unittest.mock import patch

import pytest

from app import cpu_reservation as cr


@pytest.fixture(autouse=True)
def _reset():
    saved = cr._heavy_cpus, cr._fast_cpus
    cr._heavy_cpus = cr._fast_cpus = None
    yield
    cr._heavy_cpus, cr._fast_cpus = saved


def test_split_takes_the_highest_cpus_for_fast():
    heavy, fast = cr.split_cpus({1, 2, 3, 4, 5, 11}, 2)
    assert heavy == {1, 2, 3, 4}
    assert fast == {5, 11}


def test_split_off_when_zero_or_negative():
    assert cr.split_cpus({0, 1, 2, 3}, 0) is None
    assert cr.split_cpus({0, 1, 2, 3}, -1) is None


def test_split_needs_at_least_one_heavy_cpu():
    assert cr.split_cpus({0, 1}, 2) is None
    assert cr.split_cpus({0}, 1) is None
    assert cr.split_cpus({0, 1, 2}, 2) == (frozenset({0}), frozenset({1, 2}))


@pytest.mark.parametrize("raw, expected", [("", 0), ("0", 0), ("2", 2), ("x", 0)])
def test_reserved_from_env(monkeypatch, raw, expected):
    monkeypatch.setenv("SLOPTOTAL_FAST_RESERVED_CPUS", raw)
    assert cr.reserved_from_env() == expected


def test_default_leaves_affinity_alone(monkeypatch):
    monkeypatch.delenv("SLOPTOTAL_FAST_RESERVED_CPUS", raising=False)
    with patch.object(os, "sched_setaffinity", create=True) as setaff:
        assert cr.apply() is None
    setaff.assert_not_called()
    assert not cr.is_active()
    # Initializers are no-ops without a reservation.
    with patch.object(os, "sched_setaffinity", create=True) as setaff:
        cr.fast_thread_init()
        cr.heavy_thread_init()
    setaff.assert_not_called()


def test_no_affinity_api_disables(monkeypatch):
    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    assert cr.apply(2) is None
    assert not cr.is_active()


def test_affinity_error_disables():
    with (
        patch.object(os, "sched_getaffinity", create=True, side_effect=OSError("no")),
        patch.object(os, "sched_setaffinity", create=True) as setaff,
    ):
        assert cr.apply(2) is None
    setaff.assert_not_called()


def test_fewer_cpus_than_reserved_disables():
    with (
        patch.object(os, "sched_getaffinity", create=True, return_value={0, 1}),
        patch.object(os, "sched_setaffinity", create=True) as setaff,
    ):
        assert cr.apply(2) is None
    setaff.assert_not_called()
    assert cr.fast_cpus() is None


def test_apply_pins_main_thread_to_heavy_and_threads_to_their_set():
    with (
        patch.object(
            os, "sched_getaffinity", create=True, return_value={1, 2, 3, 4, 5, 11}
        ),
        patch.object(os, "sched_setaffinity", create=True) as setaff,
        patch.object(os, "setpriority", create=True) as setprio,
        patch.object(os, "getpriority", create=True, return_value=0),
    ):
        assert cr.apply(2) == ({1, 2, 3, 4}, {5, 11})
        setaff.assert_called_once_with(0, frozenset({1, 2, 3, 4}))
        assert cr.is_active()

        setaff.reset_mock()
        cr.fast_thread_init()
        setaff.assert_called_once_with(0, frozenset({5, 11}))

        setaff.reset_mock()
        cr.heavy_thread_init()
        setaff.assert_called_once_with(0, frozenset({1, 2, 3, 4}))
        assert setprio.call_args.args[2] == cr.HEAVY_NICE


@pytest.mark.skipif(not hasattr(os, "sched_getaffinity"), reason="Linux only")
def test_real_affinity_round_trip():
    """On Linux, a thread pinned by fast_thread_init really runs on the fast set."""
    import threading

    original = os.sched_getaffinity(0)
    if len(original) < 2:
        pytest.skip("needs 2 CPUs")
    seen = {}
    try:
        split = cr.apply(1)
        assert split is not None
        heavy, fast = split
        assert os.sched_getaffinity(0) == heavy

        def worker():
            cr.fast_thread_init()
            seen["fast"] = os.sched_getaffinity(0)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        assert seen["fast"] == fast
    finally:
        os.sched_setaffinity(0, original)


def test_without_reservation_fast_mode_shares_the_old_executors():
    from app import analyzer

    if analyzer._fast_executor is not None:
        pytest.skip("test process started with a reservation")
    assert analyzer._fast_model_executor is analyzer._snippet_executor
    assert analyzer._fast_instant_executor is analyzer._cheap_executor
