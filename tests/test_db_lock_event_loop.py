"""An async write must not hold the write lock while it waits for the event loop.

The engine callbacks (_on_engine_done) write synchronously on the event loop
thread. aiosqlite used implicit transactions, so an INSERT/UPDATE took the
write lock in its own thread and released it only at the next `await
db.commit()`, which needs the loop. A callback that ran in between waited
busy_timeout for a lock only the blocked loop could release, failed with
"database is locked", and froze the loop meanwhile. In production this made
bursts of failed writes lasting minutes and left reports half-written.
"""

import asyncio
import uuid

import pytest

from app.config import DB_BUSY_TIMEOUT
from app.database import (
    create_report,
    get_db,
    get_sync_connection,
    init_database,
    insert_engine_result_sync,
    update_report_score_sync,
)


@pytest.fixture(scope="module", autouse=True)
def db():
    asyncio.run(init_database())


@pytest.fixture
def short_busy_timeout():
    # The failure is a full busy_timeout wait; keep it short so a regression
    # fails fast instead of stalling the suite.
    conn = get_sync_connection()
    conn.execute("PRAGMA busy_timeout=300")
    yield
    conn.execute(f"PRAGMA busy_timeout={DB_BUSY_TIMEOUT}")


async def _new_report() -> str:
    report_id = uuid.uuid4().hex[:12]
    await create_report(report_id, uuid.uuid4().hex, "text", "s", "Some text.", 2, 1)
    return report_id


async def test_engine_callback_can_write_between_an_async_write_and_its_commit(
    short_busy_timeout,
):
    report_id = await _new_report()
    async with get_db() as db:
        await db.execute(
            "UPDATE reports SET completed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (report_id,),
        )
        # What the loop may run before the coroutine reaches its commit: an
        # engine callback writing on the loop thread.
        insert_engine_result_sync(report_id, "gltr", "GLTR", 0.5, "clean", "", "")
        update_report_score_sync(report_id, 50.0, "Suspicious", 1, "test")
        await db.commit()

    row = (
        get_sync_connection()
        .execute(
            "SELECT overall_verdict, completed_at FROM reports WHERE id = ?",
            (report_id,),
        )
        .fetchone()
    )
    assert row["overall_verdict"] == "Suspicious"
    assert row["completed_at"] is not None


async def test_engine_callbacks_keep_writing_while_reports_are_created(
    short_busy_timeout,
):
    """The production pattern: new reports created through aiosqlite while
    engine callbacks of a running analysis write on the loop thread."""
    report_id = await _new_report()
    loop = asyncio.get_running_loop()
    failures: list[Exception] = []

    def engine_done(i: int) -> None:
        try:
            insert_engine_result_sync(
                report_id, f"engine{i}", "E", 0.5, "clean", "", ""
            )
            update_report_score_sync(report_id, 50.0, "Suspicious", 1, "test")
        except Exception as e:  # noqa: BLE001 - collected for the assertion
            failures.append(e)

    async def callbacks():
        for i in range(100):
            loop.call_soon(engine_done, i)
            await asyncio.sleep(0.005)

    async def creator():
        for _ in range(25):
            await _new_report()

    await asyncio.gather(callbacks(), creator(), creator())
    assert failures == []
