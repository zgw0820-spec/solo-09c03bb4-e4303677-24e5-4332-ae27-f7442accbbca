"""Self-tests for the stress-test bench refresh.

Like ``test_precheck.py`` these run over HTTP against a live API and use direct
MySQL connections for the invariants that can only be checked at the server
(metadata locks, snapshot visibility, atomic swaps).

They are skipped (not failed) when the API or MySQL is not reachable.

Set:
  API_BASE_URL  default http://127.0.0.1:8000
  DB_HOST/PORT/USER/PASSWORD/NAME  default 127.0.0.1/13306/audit/auditpw/account_audit
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import pytest

httpx = pytest.importorskip("httpx")

try:
    import pymysql
    from pymysql.cursors import DictCursor as _DictCursor

    _pymysql_available = True
except ImportError:  # pragma: no cover
    pymysql = None  # type: ignore[assignment]
    _pymysql_available = False

API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = int(os.getenv("DB_PORT", "13306"))
DB_USER = os.getenv("DB_USER", "audit")
DB_PASSWORD = os.getenv("DB_PASSWORD", "auditpw")
DB_NAME = os.getenv("DB_NAME", "account_audit")

# Same configuration defaults as docker-compose.yml / bench.py.
BENCH_TABLE = os.getenv("BENCH_TABLE", "account_bench")
SOURCE_TABLE = os.getenv("ACCOUNT_TABLE", "account")
PUBLISH_WAIT = 2


def _api_alive() -> bool:
    try:
        return httpx.get(f"{API_BASE_URL}/healthz", timeout=3).status_code == 200
    except Exception:
        return False


def _db_connect(**kwargs: Any):
    if not _pymysql_available:
        pytest.skip("PyMySQL not installed")
    try:
        return pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=3,
            cursorclass=_DictCursor,
            **kwargs,
        )
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"direct MySQL connection unavailable: {exc}")


def _root_connect():
    """Optional superuser connection for lock introspection / fault injection."""
    try:
        return pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=os.getenv("DB_ROOT_USER", "root"),
            password=os.getenv("DB_ROOT_PASSWORD", ""),
            database=DB_NAME,
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=3,
            cursorclass=_DictCursor,
        )
    except Exception:
        return None


pytestmark = pytest.mark.skipif(not _api_alive(), reason="API is not running")


def refresh() -> httpx.Response:
    return httpx.post(f"{API_BASE_URL}/bench/refresh", timeout=600)


def bench_row(cursor: Any, *columns: str) -> Any:
    cursor.execute(f"SELECT {', '.join(columns)} FROM `{BENCH_TABLE}`")
    return cursor.fetchall()


def source_row_count(cursor: Any) -> int:
    cursor.execute(f"SELECT COUNT(*) AS n FROM `{SOURCE_TABLE}`")
    return int(cursor.fetchone()["n"])


@pytest.fixture(scope="module", autouse=True)
def _ensured_published() -> None:
    r = refresh()
    assert r.status_code == 200, r.text

# --------------------------------------------------------------------------- #
# Copy correctness / definition parity
# --------------------------------------------------------------------------- #


def test_refresh_copies_every_row_from_the_snapshot() -> None:
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            expected = source_row_count(cur)
    finally:
        conn.close()

    r = refresh()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "refreshed"
    assert body["rows_copied"] == expected
    assert body["copy_mode"]["source_rows_locked"] is False
    assert body["copy_mode"]["streamed_in_python"] is False

    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            assert source_row_count(cur) == expected
            assert len(bench_row(cur, "*")) == expected
            cur.execute(f"CHECKSUM TABLE `{SOURCE_TABLE}`, `{BENCH_TABLE}`")
            values = [list(row.values())[-1] for row in cur.fetchall()]
            assert values[0] == values[1], "bench content must equal the source"
    finally:
        conn.close()


def test_bench_keeps_columns_collations_and_indexes() -> None:
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SHOW CREATE TABLE `{SOURCE_TABLE}`")
            src = list(cur.fetchone().values())[1]
            cur.execute(f"SHOW CREATE TABLE `{BENCH_TABLE}`")
            dst = list(cur.fetchone().values())[1]
        src = src.replace(f"`{SOURCE_TABLE}`", "`t`", 1)
        dst = dst.replace(f"`{BENCH_TABLE}`", "`t`", 1)
        assert src == dst
    finally:
        conn.close()

    # Also via the public status endpoint.
    r = httpx.get(f"{API_BASE_URL}/bench", timeout=10)
    assert r.status_code == 200
    body = r.json()
    assert body["bench_exists"] is True
    indexes = {i["index_name"] for i in body["bench"]["indexes"]}
    for name in (
        "PRIMARY",
        "uk_login_name",
        "uk_tenant_login",
        "uk_login_prefix4",
        "uk_login_region",
        "uk_login_recovery",
        "idx_status",
    ):
        assert name in indexes
    login = next(
        c for c in body["bench"]["columns"] if c["name"] == "login_name"
    )
    assert login["collation"] == "utf8mb4_bin"


# --------------------------------------------------------------------------- #
# Locking / concurrency
# --------------------------------------------------------------------------- #


def test_refresh_does_not_lock_account_rows() -> None:
    """The copy is a consistent read: only the concurrent writer locks rows."""
    root = _root_connect()
    if root is None:
        pytest.skip("superuser MySQL connection unavailable for lock introspection")

    stop = threading.Event()
    writer_errors: list[Exception] = []
    shared_locks: list[Any] = []

    def writer() -> None:
        conn = _db_connect()
        try:
            with conn.cursor() as cur:
                i = 0
                while not stop.is_set():
                    i += 1
                    cur.execute(
                        f"UPDATE `{SOURCE_TABLE}` SET remark=%s WHERE id=1001",
                        (f"bench-writer-{i}",),
                    )
        except Exception as exc:  # pragma: no cover
            writer_errors.append(exc)
        finally:
            conn.close()

    def sampler() -> None:
        conn = _root_connect()
        try:
            with conn.cursor() as cur:
                while not stop.is_set():
                    # Shared locks would mean the copy itself is locking rows;
                    # the writer's own exclusive locks are expected.
                    cur.execute(
                        """
                        SELECT LOCK_MODE, COUNT(*) AS n
                          FROM performance_schema.data_locks
                         WHERE OBJECT_SCHEMA = %s AND OBJECT_NAME = %s
                           AND LOCK_TYPE = 'RECORD' AND LOCK_MODE LIKE 'S%%'
                         GROUP BY LOCK_MODE
                        """,
                        (DB_NAME, SOURCE_TABLE),
                    )
                    if cur.fetchall():
                        shared_locks.append(True)
                    time.sleep(0.01)
        finally:
            conn.close()

    t_writer = threading.Thread(target=writer, daemon=True)
    t_sampler = threading.Thread(target=sampler, daemon=True)
    t_writer.start()
    t_sampler.start()
    try:
        for _ in range(3):
            r = refresh()
            assert r.status_code == 200, r.text
            time.sleep(0.1)
    finally:
        stop.set()
        t_writer.join(timeout=15)
        t_sampler.join(timeout=15)
        with root.cursor() as cur:
            cur.execute(f"UPDATE `{SOURCE_TABLE}` SET remark='seed' WHERE id=1001")
        root.close()
    assert not writer_errors, writer_errors
    assert not shared_locks, "copy must not take shared locks on account rows"


def test_concurrent_refresh_is_rejected_as_busy() -> None:
    results: list[httpx.Response] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        results.append(refresh())

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]
    busy = next(r for r in results if r.status_code == 409)
    assert busy.json()["code"] == "REFRESH_IN_PROGRESS"


# --------------------------------------------------------------------------- #
# Atomic switch / bounded publish
# --------------------------------------------------------------------------- #


def test_readers_never_see_a_partial_bench_during_refresh() -> None:
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n, COUNT(DISTINCT login_name) AS d FROM `{BENCH_TABLE}`")
            baseline = cur.fetchone()
    finally:
        conn.close()

    stop = threading.Event()
    observed: list[dict[str, Any]] = []
    errors: list[Exception] = []

    def reader() -> None:
        c = _db_connect()
        try:
            with c.cursor() as cur:
                while not stop.is_set():
                    cur.execute(
                        f"SELECT COUNT(*) AS n, COUNT(DISTINCT login_name) AS d,"
                        f" COUNT(*) - COUNT(id) AS null_ids FROM `{BENCH_TABLE}`"
                    )
                    observed.append(cur.fetchone())
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            c.close()

    readers = [threading.Thread(target=reader) for _ in range(4)]
    for t in readers:
        t.start()
    try:
        for _ in range(3):
            r = refresh()
            assert r.status_code == 200, r.text
            time.sleep(0.05)
    finally:
        stop.set()
        for t in readers:
            t.join(timeout=15)

    assert not errors, errors
    assert observed, "readers must have observed the bench"
    # The source is not being modified here, so every observation - including
    # the one straddling a swap - must be the same complete table.
    assert all(o["n"] == baseline["n"] for o in observed)
    assert all(o["d"] == baseline["d"] for o in observed)


def test_publish_gives_up_after_two_seconds_and_keeps_old_copy() -> None:
    reader = _db_connect()
    with reader.cursor() as cur:
        cur.execute("START TRANSACTION")
        cur.execute(f"SELECT COUNT(*) FROM `{BENCH_TABLE}`")
        before = int(cur.fetchone()["COUNT(*)"])
    try:
        started = time.monotonic()
        r = refresh()
        wall = time.monotonic() - started
    finally:
        with reader.cursor() as cur:
            cur.execute("ROLLBACK")
        reader.close()

    assert r.status_code == 503, r.text
    body = r.json()
    assert body["code"] == "REFRESH_TIMEOUT"
    assert body["stage"] == "publish"
    assert body["previous_bench_preserved"] is True
    assert body["elapsed_ms"] <= PUBLISH_WAIT * 1000 + 600, body["elapsed_ms"]
    assert wall <= PUBLISH_WAIT + 2.0, wall

    # The old copy is still complete and queryable, and nothing from the failed
    # attempt appears later.
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n FROM `{BENCH_TABLE}`")
            assert int(cur.fetchone()["n"]) == before
            cur.execute(
                "SELECT COUNT(*) AS n FROM information_schema.TABLES"
                " WHERE TABLE_SCHEMA = %s AND TABLE_NAME LIKE '\\_bench\\_stage\\_%%'",
                (DB_NAME,),
            )
            assert int(cur.fetchone()["n"]) == 0
    finally:
        conn.close()

    # A subsequent refresh (reader gone) succeeds.
    assert refresh().status_code == 200


def test_first_refresh_never_exposes_an_empty_or_partial_copy() -> None:
    """Simulate a brand-new install: drop the bench, refresh, verify contents."""
    root = _root_connect()
    if root is None:
        pytest.skip("superuser MySQL connection unavailable")
    root.close()

    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            expected = source_row_count(cur)
            cur.execute(f"DROP TABLE IF EXISTS `{BENCH_TABLE}`")
    finally:
        conn.close()

    # While the bench is gone the API's GET /bench reports it absent (this is
    # only reachable when someone drops it manually; normally the shell exists
    # from startup).
    r = refresh()
    assert r.status_code == 200, r.text
    assert r.json()["bench_before"] is None
    conn = _db_connect()
    try:
        with conn.cursor() as cur:
            assert source_row_count(cur) == expected
            assert len(bench_row(cur, "*")) == expected
    finally:
        conn.close()
