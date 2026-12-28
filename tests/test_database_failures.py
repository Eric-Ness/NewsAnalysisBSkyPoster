"""Failure handling shared by the database classes, daily metrics, and migrations."""

from datetime import date, datetime
from unittest.mock import MagicMock

import pandas as pd
import pytest

import run_migrations
from config import settings
from data.database import DatabaseConnection
from data.models import BlueSkyDailyMetrics, SocialPostData
from data.youtube_database import YouTubeDatabaseConnection
from utils.exceptions import ConnectionError as DatabaseConnectionError
from utils.exceptions import QueryError

DAY = date(2026, 1, 2)
METRICS = BlueSkyDailyMetrics(snapshot_date=DAY, follower_count=5, following_count=6, total_posts_count=7)
POST = SocialPostData(platform="bluesky", post_id="1", post_text="t", author_handle="h",
                      created_at=datetime(2026, 1, 2))

# (class, call, value returned on failure)
WRITES = [
    pytest.param(DatabaseConnection, lambda d: d.execute_query("UPDATE t SET a = 1"), None, id="execute_query"),
    pytest.param(DatabaseConnection, lambda d: d.update_news_feed(1, "a", "b", "c", "d"), False, id="bluesky"),
    pytest.param(DatabaseConnection, lambda d: d.update_news_feed(1, "a", "b", "c", "d", "twitter"), False, id="twitter"),
    pytest.param(DatabaseConnection, lambda d: d.insert_social_post(POST), None, id="insert_social_post"),
    pytest.param(DatabaseConnection, lambda d: d.upsert_daily_metrics(METRICS), None, id="upsert_daily_metrics"),
    pytest.param(DatabaseConnection, lambda d: d.increment_stories_posted(DAY), False, id="increment_posted"),
    pytest.param(DatabaseConnection, lambda d: d.increment_stories_skipped(DAY), False, id="increment_skipped"),
    pytest.param(YouTubeDatabaseConnection, lambda d: d.mark_video_posted(1), False, id="mark_video_posted"),
]
READS = [
    pytest.param(DatabaseConnection, lambda d: d.get_news_feed(), id="get_news_feed"),
    pytest.param(YouTubeDatabaseConnection, lambda d: d.get_youtube_candidates(), id="get_youtube_candidates"),
]


def connected(db_class, error=None):
    db = db_class()
    db.conn = MagicMock()
    cursor = db.conn.cursor.return_value
    cursor.execute.side_effect = error
    return db, cursor


@pytest.mark.parametrize("db_class, call, failure", WRITES)
class TestWriteFailures:
    def test_no_connection(self, db_class, call, failure):
        # conftest blocks pyodbc.connect, so connecting fails here
        assert call(db_class()) is failure

    def test_error_rolls_back(self, db_class, call, failure):
        db, _ = connected(db_class, RuntimeError("deadlock"))
        assert call(db) is failure
        db.conn.rollback.assert_called_once()
        db.conn.commit.assert_not_called()

    def test_failed_rollback_is_contained(self, db_class, call, failure):
        db, _ = connected(db_class, RuntimeError("connection lost"))
        db.conn.rollback.side_effect = RuntimeError("connection lost")
        assert call(db) is failure

    def test_application_errors_propagate(self, db_class, call, failure):
        db, _ = connected(db_class, QueryError("bad query"))
        with pytest.raises(QueryError):
            call(db)


@pytest.mark.parametrize("db_class, call", READS)
class TestReadFailures:
    def test_no_connection(self, db_class, call):
        assert call(db_class()) is None

    @pytest.mark.parametrize("error", [RuntimeError("timeout"), QueryError("bad query")])
    def test_query_errors(self, db_class, call, error, monkeypatch):
        db, _ = connected(db_class)
        monkeypatch.setattr(pd, "read_sql", MagicMock(side_effect=error))
        if isinstance(error, QueryError):
            with pytest.raises(QueryError):
                call(db)
        else:
            assert call(db) is None


@pytest.mark.parametrize("db_class", [DatabaseConnection, YouTubeDatabaseConnection])
class TestConnectionLifecycle:
    def test_connection_error_propagates(self, db_class, monkeypatch):
        monkeypatch.setattr("pyodbc.connect", MagicMock(side_effect=DatabaseConnectionError("auth")))
        with pytest.raises(DatabaseConnectionError):
            db_class().connect()

    def test_close_without_connection(self, db_class):
        db_class().close()

    def test_close_error_is_contained(self, db_class):
        db, _ = connected(db_class)
        db.conn.close.side_effect = RuntimeError("already closed")
        db.close()


class TestDailyMetrics:
    def test_upsert_binds_every_placeholder(self):
        db, cursor = connected(DatabaseConnection)
        cursor.fetchone.return_value = (99,)
        assert db.upsert_daily_metrics(METRICS) == 99
        query, params = cursor.execute.call_args.args
        assert query.count("?") == len(params)
        db.conn.commit.assert_called_once()

    def test_upsert_without_returned_row(self):
        db, cursor = connected(DatabaseConnection)
        cursor.fetchone.return_value = None
        assert db.upsert_daily_metrics(METRICS) is None

    @pytest.mark.parametrize("method, column", [
        ("increment_stories_posted", "Stories_Posted"), ("increment_stories_skipped", "Stories_Skipped"),
    ])
    def test_increment_updates_the_right_counter(self, method, column):
        db, cursor = connected(DatabaseConnection)
        assert getattr(db, method)(DAY) is True
        query, params = cursor.execute.call_args.args
        assert f"[{column}] = [{column}] + 1" in query
        assert params == (DAY, DAY)
        db.conn.commit.assert_called_once()

    @pytest.mark.parametrize("method, args, params, first_only", [
        ("get_daily_metrics", (DAY,), (DAY,), True),
        ("get_daily_metrics_range", (DAY, DAY), (DAY, DAY), False),
        ("get_latest_daily_metrics", (7,), (-7,), False),
    ])
    def test_queries(self, method, args, params, first_only):
        db, cursor = connected(DatabaseConnection)
        cursor.description = [("Metric_ID",)]
        cursor.fetchall.return_value = [(1,), (2,)]
        rows = [{"Metric_ID": 1}, {"Metric_ID": 2}]
        assert getattr(db, method)(*args) == (rows[0] if first_only else rows)
        assert cursor.execute.call_args.args[1] == params

    def test_missing_day(self):
        db, cursor = connected(DatabaseConnection)
        cursor.fetchall.return_value = []
        cursor.description = [("Metric_ID",)]
        assert db.get_daily_metrics(DAY) is None


class TestVideoLookup:
    def test_no_connection(self):
        assert YouTubeDatabaseConnection().get_video_by_key("key") is None

    @pytest.mark.parametrize("description, row, expected", [
        ([("Title",)], ("Clip",), {"Title": "Clip"}), ([("Title",)], None, None), (None, None, None),
    ])
    def test_results(self, description, row, expected):
        db, cursor = connected(YouTubeDatabaseConnection)
        cursor.description, cursor.fetchone.return_value = description, row
        assert db.get_video_by_key("key") == expected

    def test_errors(self):
        assert connected(YouTubeDatabaseConnection, RuntimeError())[0].get_video_by_key("key") is None
        with pytest.raises(QueryError):
            connected(YouTubeDatabaseConnection, QueryError())[0].get_video_by_key("key")


@pytest.mark.parametrize("migrate, database", [
    (run_migrations.run_migration_003, "YOUTUBE_DB_CONNECTION_STRING"),
    (run_migrations.run_migration_004, "DB_CONNECTION_STRING"),
])
class TestMigrations:
    @pytest.fixture
    def connection(self, monkeypatch):
        connect = MagicMock()
        monkeypatch.setattr(run_migrations.pyodbc, "connect", connect)
        return connect

    def test_applies_missing_changes(self, connection, migrate, database):
        connection.return_value.cursor.return_value.fetchone.return_value = None
        migrate()
        connection.assert_called_once_with(getattr(settings, database))
        statements = [c.args[0] for c in connection.return_value.cursor.return_value.execute.call_args_list]
        assert [s.split()[0] for s in statements] == ["SELECT", "ALTER", "SELECT", "CREATE"]
        assert connection.return_value.commit.call_count == 2
        connection.return_value.close.assert_called_once()

    def test_rerun_changes_nothing(self, connection, migrate, database):
        connection.return_value.cursor.return_value.fetchone.return_value = (1,)
        migrate()
        connection.return_value.commit.assert_not_called()
