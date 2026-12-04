from __future__ import annotations

import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rem_card.app.sqlite_shared import SQLiteWriteController, configure_connection


class SQLiteWriteCommitRetryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "central.db"
        self.lock_path = self.root / "db.lock"
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            configure_connection(conn, profile="network")
            conn.execute(
                "CREATE TABLE clinical_events (id INTEGER PRIMARY KEY, value TEXT)"
            )
        finally:
            conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_short_begin_yields_the_file_lock_and_restores_commit_policy(self):
        controller = SQLiteWriteController(
            str(self.db_path), str(self.lock_path), "test-doctor", retry_delay_ms=20,
        )
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as writer:
            with closing(sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)) as blocker:
                writer.execute("PRAGMA busy_timeout = 1200")
                blocker.execute("BEGIN IMMEDIATE")
                lock_released_before_begin = threading.Event()
                holder_waited_for_release = []
                original_release = controller.lock.release
                statements = []
                writer.set_trace_callback(statements.append)

                def release_file_lock():
                    result = original_release()
                    if result and not writer.in_transaction:
                        lock_released_before_begin.set()
                    return result

                def release_sqlite_lock():
                    holder_waited_for_release.append(lock_released_before_begin.wait(3.0))
                    blocker.execute("ROLLBACK")

                holder = threading.Thread(target=release_sqlite_lock, daemon=True)
                holder.start()
                try:
                    with patch.object(controller.lock, "release", side_effect=release_file_lock):
                        with controller.transaction(
                            writer, source="status_outcome_details",
                            write_options={"begin_busy_timeouts_ms": {"status_outcome_details": 30}},
                        ) as cursor:
                            assert cursor.execute("PRAGMA busy_timeout").fetchone()[0] == 1200
                            cursor.execute("INSERT INTO clinical_events(value) VALUES ('transferred')")
                    assert writer.execute("SELECT value FROM clinical_events").fetchall() == [("transferred",)]
                finally:
                    holder.join(timeout=4.0)
                assert holder_waited_for_release == [True]
                assert statements.index("PRAGMA busy_timeout = 30") < statements.index("BEGIN IMMEDIATE")

    def test_interactive_commit_waits_for_reader_without_replaying_write(self):
        reader = sqlite3.connect(
            self.db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        writer = sqlite3.connect(self.db_path, isolation_level=None)
        configure_connection(reader, readonly=True, profile="network")
        configure_connection(writer, profile="network")
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM clinical_events").fetchall()

        reader_released = threading.Event()
        commit_retry_observed = threading.Event()

        def release_reader():
            if not commit_retry_observed.wait(timeout=2.0):
                return
            reader.execute("ROLLBACK")
            reader_released.set()

        def capture_metric(name, *_args, **_kwargs):
            if name == "sqlite_write_commit_retry":
                commit_retry_observed.set()

        release_thread = threading.Thread(target=release_reader, daemon=True)
        release_thread.start()
        controller = SQLiteWriteController(
            db_path=str(self.db_path),
            lock_path=str(self.lock_path),
            owner_id="test-nurse",
            retry_delay_ms=50,
        )
        try:
            with patch(
                "rem_card.app.sqlite_shared.record_metric",
                side_effect=capture_metric,
            ) as metric:
                with controller.transaction(
                    writer,
                    source="nurse_order_mark:test",
                    write_options={
                        "interactive": True,
                        "role": "nurse",
                        "source": "nurse_order_mark:test",
                        "timeout_ms": 5000,
                    },
                ) as cursor:
                    cursor.execute(
                        "INSERT INTO clinical_events(value) VALUES ('saved')"
                    )

            release_thread.join(timeout=2.0)
            self.assertTrue(reader_released.is_set())
            rows = writer.execute(
                "SELECT value FROM clinical_events ORDER BY id"
            ).fetchall()
            self.assertEqual([tuple(row) for row in rows], [("saved",)])
            metric_names = [call.args[0] for call in metric.call_args_list]
            self.assertIn("sqlite_write_commit_retry", metric_names)
            self.assertIn("sqlite_write_commit_wait_ms", metric_names)
        finally:
            if reader.in_transaction:
                reader.execute("ROLLBACK")
            release_thread.join(timeout=2.0)
            reader.close()
            writer.close()

    def test_interactive_commit_timeout_rolls_back_without_replaying_write(self):
        reader = sqlite3.connect(self.db_path, isolation_level=None)
        writer = sqlite3.connect(self.db_path, isolation_level=None)
        configure_connection(reader, readonly=True, profile="network")
        configure_connection(writer, profile="network")
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM clinical_events").fetchall()
        controller = SQLiteWriteController(
            db_path=str(self.db_path),
            lock_path=str(self.lock_path),
            owner_id="test-nurse",
            retry_delay_ms=50,
        )
        body_calls = 0
        try:
            with (
                patch(
                    "rem_card.app.sqlite_shared."
                    "_bounded_opblock_interactive_timeout_ms",
                    return_value=300,
                ),
                patch("rem_card.app.sqlite_shared.record_metric") as metric,
            ):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError,
                    "database is locked",
                ):
                    with controller.transaction(
                        writer,
                        source="nurse_order_mark:test",
                        write_options={
                            "interactive": True,
                            "role": "nurse",
                            "source": "nurse_order_mark:test",
                            "timeout_ms": 300,
                        },
                    ) as cursor:
                        body_calls += 1
                        cursor.execute(
                            "INSERT INTO clinical_events(value) VALUES ('no-save')"
                        )

            # Здесь проверяем настоящий SQLite, откат и однократность записи.
            # Время всей транзакции включает файловый lock, ОС и завершение;
            # предел COMMIT проверяется отдельно управляемыми часами ниже.
            self.assertEqual(body_calls, 1)
            self.assertFalse(writer.in_transaction)
            metric_names = [call.args[0] for call in metric.call_args_list]
            self.assertIn("sqlite_write_commit_retry", metric_names)
            self.assertIn("sqlite_write_commit_timeout", metric_names)
            timeout_call = next(call for call in metric.call_args_list if call.args[0] == "sqlite_write_commit_timeout")
            self.assertEqual(timeout_call.kwargs["timeout_ms"], 300)

            reader.execute("ROLLBACK")
            rows = writer.execute(
                "SELECT value FROM clinical_events ORDER BY id"
            ).fetchall()
            self.assertEqual(rows, [])
        finally:
            if reader.in_transaction:
                reader.execute("ROLLBACK")
            reader.close()
            writer.close()


if __name__ == "__main__":
    unittest.main()


def test_commit_retry_cannot_start_after_deadline_or_exceed_remaining_budget(tmp_path):
    from rem_card.app import sqlite_shared

    clock = SimpleNamespace(now=0.0)
    attempts = []
    budgets = []

    def sleep(seconds):
        assert seconds >= 0
        clock.now += seconds

    class BusyConnection:
        busy_timeout_ms = 50

        def execute(self, sql):
            if sql.startswith("PRAGMA busy_timeout"):
                self.busy_timeout_ms = int(sql.split("=")[1])
                budgets.append((clock.now, self.busy_timeout_ms))
                return
            assert sql == "COMMIT"
            attempts.append(clock.now)
            clock.now += self.busy_timeout_ms / 1000
            raise sqlite3.OperationalError("database is locked")

    controller = SQLiteWriteController(str(tmp_path / "db"), str(tmp_path / "lock"), "test", retry_delay_ms=50)
    state = SimpleNamespace(deadline=0.3, source="test", metric_context={}, timeout_ms=300, is_interactive_write=True, is_bounded_write=True)
    with (
        patch.object(sqlite_shared, "time", SimpleNamespace(perf_counter=lambda: clock.now, sleep=sleep)),
        patch.object(sqlite_shared, "record_metric") as metric,
    ):
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            controller._commit_transaction(BusyConnection(), state)
    assert len(attempts) > 1
    assert all(start < state.deadline for start in attempts)
    assert clock.now <= state.deadline + 1e-9
    assert budgets and all(timeout <= (state.deadline - start) * 1000 + 1e-6 for start, timeout in budgets)
    assert sum(call.args[0] == "sqlite_write_commit_timeout" for call in metric.call_args_list) == 1
