import inspect
import json
import os
import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("MYSQL_PASSWORD", "test-password")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key")

from services import txdocs_statistics_monitor as monitor


def variant(key: str, content: str, community: str = "社区甲") -> monitor.MonitorVariant:
    return monitor.MonitorVariant(
        business_key_hash=key * 64,
        content_hash=content * 64,
        community_hash=("c" if community == "社区甲" else "d") * 64,
        community=community,
    )


class TxDocsStatisticsMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_window_uses_only_contiguous_common_snapshot_suffix(self):
        class Cursor:
            def __init__(self, dates):
                self.dates = dates
                self.query = None
                self.params = None

            async def execute(self, query, params):
                self.query = query
                self.params = params

            async def fetchall(self):
                return [(day,) for day in self.dates]

        contiguous = Cursor(["2026-11-25", "2026-11-26", "2026-11-27"])
        self.assertEqual(
            await monitor._versioned_monitor_window(
                contiguous, "2026-11-13", "2026-11-30", [(1, "全链条"), (4, "全链条")],
            ),
            ("2026-11-26", "2026-11-27"),
        )

        gap = Cursor(["2026-11-25", "2026-11-27", "2026-11-28"])
        self.assertEqual(
            await monitor._versioned_monitor_window(
                gap, "2026-11-13", "2026-11-30", [(1, "全链条"), (4, "全链条")],
            ),
            ("2026-11-28", "2026-11-28"),
        )

        isolated = Cursor(["2026-11-25", "2026-11-27"])
        self.assertIsNone(
            await monitor._versioned_monitor_window(
                isolated, "2026-11-13", "2026-11-30", [(1, "全链条"), (4, "全链条")],
            )
        )

    def test_monitoring_environment_is_production_only(self):
        with patch.object(monitor.settings, "APP_ENVIRONMENT", "production"):
            self.assertTrue(monitor.monitoring_environment_allowed())
        for environment in ("development", "staging", "shadow"):
            with patch.object(monitor.settings, "APP_ENVIRONMENT", environment):
                self.assertFalse(monitor.monitoring_environment_allowed())

    def test_monitor_stage_error_maps_to_safe_code_without_cause_text(self):
        error = monitor.MonitorStageError(
            "monitor_buckets_failed",
            ValueError("external row text must not enter diagnostics"),
        )
        self.assertEqual(monitor._safe_error_code(error), "monitor_buckets_failed")
        self.assertNotIn("external row text", str(error))

    def test_each_monitor_stage_has_a_stable_safe_code(self):
        for code in (
            "monitor_read_failed",
            "monitor_snapshot_failed",
            "monitor_buckets_failed",
            "monitor_task_states_failed",
            "monitor_row_snapshots_failed",
            "monitor_persist_failed",
        ):
            with self.subTest(code=code):
                self.assertEqual(
                    monitor._safe_error_code(monitor.MonitorStageError(code, RuntimeError("secret"))),
                    code,
                )

    async def test_failure_persistence_does_not_replace_current_snapshot(self):
        class Cursor:
            def __init__(self):
                self.queries = []

            async def execute(self, query, params=None):
                self.queries.append(query)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        class Connection:
            def __init__(self):
                self.cursor_instance = Cursor()

            def cursor(self):
                return self.cursor_instance

            async def commit(self):
                return None

        conn = Connection()
        await monitor._persist_failure(
            conn,
            {"id": 1, "parser_type": "全链条"},
            datetime(2026, 10, 14).date(),
            datetime(2026, 10, 14, 1, 0),
            "monitor_snapshot_failed",
        )
        sql = " ".join(conn.cursor_instance.queries).upper()
        self.assertIn("INSERT INTO _TXDOCS_MONITOR_RUNS", sql)
        self.assertNotIn("DELETE FROM _TXDOCS_MONITOR_CURRENT", sql)

    def test_allowlist_is_fixed_positive_ids(self):
        self.assertEqual(monitor.monitoring_spreadsheet_ids("3, 2, 3"), (3, 2))
        for invalid in ("0", "-1", "1,abc"):
            with self.assertRaises(ValueError):
                monitor.monitoring_spreadsheet_ids(invalid)

    def test_first_snapshot_is_a_baseline_not_mass_addition(self):
        current = Counter({variant("a", "1"): 2})

        delta = monitor.compare_monitor_snapshots(
            Counter(), current, has_baseline=False
        )

        self.assertEqual(delta.current_total, 2)
        self.assertEqual((delta.added, delta.changed, delta.removed), (0, 0, 0))

    def test_external_workload_transition_matches_local_rules(self):
        self.assertEqual(monitor.effective_workload_transition(None, "completed"), 0)
        self.assertEqual(monitor.effective_workload_transition("unchecked", "checked"), 1)
        self.assertEqual(monitor.effective_workload_transition("unchecked", "completed"), 1)
        self.assertEqual(monitor.effective_workload_transition("checked", "completed"), 1)
        self.assertEqual(monitor.effective_workload_transition("completed", "completed"), 0)
        self.assertEqual(monitor.effective_workload_transition("checked", "checked"), 0)

    def test_external_task_state_marks_duplicate_business_keys_ambiguous(self):
        rows = [
            {"values": {"下发日期": "2026-09-19", "核查人": "甲", "社区": "社区甲", "身份证号": "same"}},
            {"values": {"下发日期": "2026-09-19", "核查人": "乙", "社区": "社区甲", "身份证号": "same"}},
        ]
        states, duplicate_count = monitor.build_monitor_task_states(
            7, "全链条", rows, datetime(2026, 9, 19).date()
        )
        self.assertEqual(duplicate_count, 1)
        self.assertTrue(all(state.identity_status == "ambiguous_identity" for state in states))

    def test_reordering_and_identical_duplicates_do_not_create_changes(self):
        snapshot = Counter({variant("a", "1"): 2, variant("b", "2"): 1})

        delta = monitor.compare_monitor_snapshots(
            snapshot.copy(), snapshot.copy(), has_baseline=True
        )

        self.assertEqual(delta.current_total, 3)
        self.assertEqual((delta.added, delta.changed, delta.removed), (0, 0, 0))

    def test_same_business_key_content_edit_is_one_change(self):
        previous = Counter({variant("a", "1"): 1})
        current = Counter({variant("a", "2"): 1})

        delta = monitor.compare_monitor_snapshots(
            previous, current, has_baseline=True
        )

        self.assertEqual((delta.added, delta.changed, delta.removed), (0, 1, 0))
        self.assertEqual(delta.communities["社区甲"]["changed"], 1)

    def test_count_growth_and_removal_are_not_misclassified_as_edits(self):
        previous = Counter({variant("a", "1"): 1, variant("b", "2"): 2})
        current = Counter({variant("a", "1"): 3, variant("b", "2"): 1})

        delta = monitor.compare_monitor_snapshots(
            previous, current, has_baseline=True
        )

        self.assertEqual((delta.added, delta.changed, delta.removed), (2, 0, 1))

    def test_snapshot_discards_personal_text_and_physical_rows(self):
        source = [{
            "physical_row": 87,
            "values": {
                "下发日期": "2026-09-14",
                "截止日期": "2026-09-15",
                "核查人": "测试人员",
                "社区": "虚构社区",
                "来源": "测试",
                "姓名": "虚构甲",
                "身份证号": "320000190001010000",
                "电话号码": "13000000000",
                "地址": "测试路1号",
                "创建时间": "",
                "现住址": "测试路2号",
                "核查结果": "",
                "研判": "",
                "二次反馈": "",
                "登记情况": "",
            },
        }]

        snapshot, unkeyed = monitor.build_monitor_snapshot(7, "全链条", source)

        self.assertEqual(sum(snapshot.values()), 1)
        self.assertEqual(unkeyed, 0)
        serialized = repr(snapshot)
        for forbidden in ("虚构甲", "320000190001010000", "13000000000", "测试路1号"):
            self.assertNotIn(forbidden, serialized)
        self.assertIn("虚构社区", serialized)
        self.assertFalse(hasattr(next(iter(snapshot)), "physical_row"))

    def test_stored_rows_keep_normalized_fields_without_physical_row_metadata(self):
        source = [{
            "physical_row": 87,
            "values": {
                "下发日期": "2026-09-14",
                "截止日期": "2026-09-15",
                "核查人": "测试人员",
                "社区": "虚构社区",
                "姓名": "虚构甲",
                "身份证号": "SYNTHETIC-ID-001",
                "联系方式": "联系时间 2026-09-13，13000000000",
                "地址": "测试路1号",
                "登记情况": "未登记",
                "现住址": "测试路2号",
                "核查结果": "尚未核实",
                "备注": "虚构备注",
                "研判": "虚构研判",
                "二次反馈": "",
            },
        }]

        stored = monitor.build_monitor_stored_rows(
            7, "疑似漏登记", source * 2
        )
        current, _ = monitor.build_monitor_snapshot(
            7, "疑似漏登记", source * 2
        )

        self.assertEqual(sum(stored.values()), 2)
        item, count = next(iter(stored.items()))
        current_item = next(iter(current))
        values = json.loads(item.values_json)
        self.assertEqual(count, 2)
        self.assertEqual(item.business_key_hash, current_item.business_key_hash)
        self.assertEqual(item.content_hash, current_item.content_hash)
        self.assertEqual(values["姓名"], "虚构甲")
        self.assertEqual(values["身份证号"], "SYNTHETIC-ID-001")
        self.assertEqual(values["联系方式"], "13000000000")
        self.assertEqual(values["研判"], "虚构研判")
        self.assertNotIn("physical_row", values)
        self.assertNotIn("SYNTHETIC-ID-001", item.business_key_hash)

    async def test_success_persistence_links_row_versions_to_the_successful_run(self):
        class Cursor:
            def __init__(self):
                self.query_log = []
                self.executemany_log = []
                self.lastrowid = 45

            async def execute(self, query, params=None):
                self.query_log.append(query)

            async def executemany(self, query, params):
                self.executemany_log.append((query, list(params)))

            async def fetchall(self):
                return []

            async def fetchone(self):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        class Connection:
            def __init__(self):
                self.cursor_instance = Cursor()
                self.committed = False
                self.rolled_back = False

            def cursor(self):
                return self.cursor_instance

            async def begin(self):
                return None

            async def commit(self):
                self.committed = True

            async def rollback(self):
                self.rolled_back = True

        stored = monitor.build_monitor_stored_rows(
            7,
            "疑似未注销模型三",
            [{"values": {
                "姓名": "虚构人员",
                "身份证号": "SYNTHETIC-ID-002",
                "联系方式": "SYNTHETIC-CONTACT-002",
                "地址": "虚构地址",
                "下发社区": "虚构社区",
                "核查人": "虚构核查人",
                "核查结果": "在吴",
            }}],
        )
        conn = Connection()

        await monitor._persist_success(
            conn,
            {"id": 7, "parser_type": "疑似未注销模型三"},
            datetime(2026, 9, 20).date(),
            datetime(2026, 9, 20, 1, 0),
            Counter(),
            0,
            Counter(),
            [],
            stored,
        )

        sql = " ".join(conn.cursor_instance.query_log).upper()
        executemany_sql = " ".join(
            query for query, _ in conn.cursor_instance.executemany_log
        ).upper()
        self.assertIn("_TXDOCS_MONITOR_ROW_VERSIONS", executemany_sql)
        self.assertIn("_TXDOCS_MONITOR_RUN_ROWS", executemany_sql)
        self.assertIn("INSERT INTO _TXDOCS_MONITOR_RUNS", sql)
        self.assertTrue(conn.committed)
        self.assertFalse(conn.rolled_back)

    def test_business_buckets_use_dispatch_date_and_workflow_state(self):
        rows = [
            {"values": {
                "下发日期": "2026-09-19", "截止日期": "2026-09-20",
                "核查人": " 测试人员甲 ",
                "社区": "虚构社区", "身份证号": "320000190001010000",
                "电话号码": "13000000000", "核查结果": "",
            }},
            {"values": {
                "下发日期": "2026-09-10", "截止日期": "2026-09-11",
                "核查人": "测试人员乙",
                "社区": "虚构社区", "身份证号": "320000190001010001",
                "电话号码": "13000000001", "核查结果": "已登记",
            }},
        ]
        buckets = monitor.build_monitor_business_buckets(
            "全链条", rows, datetime(2026, 9, 19).date()
        )
        counts = {
            (bucket.checker_name, bucket.dispatch_date.isoformat(), bucket.task_state,
             bucket.unable_to_verify): count
            for bucket, count in buckets.items()
        }
        self.assertEqual(counts[("测试人员甲", "2026-09-19", "unchecked", False)], 1)
        self.assertEqual(counts[("测试人员乙", "2026-09-10", "completed", False)], 1)

    async def test_report_counts_opening_and_period_observations_without_invented_dates(self):
        kind = "疑似漏登记"
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE _txdocs_monitor_runs (
                    id INTEGER, spreadsheet_id INTEGER, parser_type TEXT,
                    row_snapshot_version INTEGER, observed_date TEXT,
                    status TEXT, finished_at TIMESTAMP
                );
                CREATE TABLE _txdocs_monitor_run_rows (
                    source_id INTEGER, parser_type TEXT, business_key_hash TEXT,
                    content_hash TEXT, run_id INTEGER, row_count INTEGER
                );
                CREATE TABLE _txdocs_monitor_row_versions (
                    source_id INTEGER, parser_type TEXT, business_key_hash TEXT,
                    content_hash TEXT, values_json TEXT
                );
                CREATE TABLE _txdocs_monitor_run_buckets (
                    run_id INTEGER, community TEXT, checker_name TEXT,
                    dispatch_date TEXT, task_state TEXT, unable_to_verify INTEGER,
                    row_count INTEGER
                );
                CREATE TABLE _txdocs_monitor_workload_ledger (
                    source_id INTEGER, parser_type TEXT, business_key_hash TEXT,
                    community TEXT, checker_name TEXT, observed_date TEXT,
                    run_id INTEGER, to_state TEXT
                );
            """)

            def snapshot(run_id, day, rows, *, target=1, status="success", version=1):
                db.execute("INSERT INTO _txdocs_monitor_runs VALUES (?, ?, ?, ?, ?, ?, ?)", (
                    run_id, target, kind, version, day, status, f"{day} 12:00:00",
                ))
                for key, result in rows:
                    db.execute("INSERT INTO _txdocs_monitor_run_rows VALUES (?, ?, ?, ?, ?, 1)", (
                        target, kind, key, str(run_id), run_id,
                    ))
                    db.execute("INSERT INTO _txdocs_monitor_row_versions VALUES (?, ?, ?, ?, ?)", (
                        target, kind, key, str(run_id), json.dumps({
                            "下发日期": "11.2", "截止日期": "11.3", "核查结果": result,
                            "社区": "测试旧称", "核查人": "虚构核查人",
                        }),
                    ))

            snapshot(1, "2026-11-25", [("old-open", ""), ("old-done", "已登记")])
            snapshot(2, "2026-11-26", [
                ("carry-done", ""), ("carry-pending", ""), ("opening-done", "已登记"),
                ("carry-removed", ""),
            ])
            snapshot(3, "2026-11-26", [("legacy-only", "")], target=3, version=0)
            db.execute("INSERT INTO _txdocs_monitor_run_buckets VALUES (?, ?, ?, ?, ?, ?, ?)", (
                3, "测试旧称", "虚构核查人", "2026-11-26", "unchecked", 0, 50,
            ))
            snapshot(4, "2026-11-27", [("foreign", "")], target=2)
            snapshot(10, "2026-11-25", [("cleared", "")], target=4)
            snapshot(11, "2026-11-26", [], target=4)
            snapshot(12, "2026-11-27", [], target=4)
            snapshot(5, "2026-11-27", [
                ("carry-done", "已登记"), ("carry-pending", ""),
                ("opening-done", ""), ("new-done", ""), ("new-pending", "待登记"),
            ])
            snapshot(6, "2026-11-28", [
                ("new-done", "已登记"), ("opening-done", "已登记"),
            ])
            snapshot(7, "2026-11-29", [("carry-pending", ""), ("new-pending", "待登记")])
            snapshot(8, "2026-11-29", [("failed-scan", "")], status="failed")
            snapshot(9, "2026-11-30", [("outside-period", ""), ("carry-removed", "已登记")])
            for key, day, run_id, state in [
                ("old-done", "2026-11-25", 1, "completed"),
                ("carry-done", "2026-11-27", 5, "completed"),
                ("new-done", "2026-11-28", 6, "completed"),
                ("opening-done", "2026-11-28", 6, "completed"),
                ("carry-removed", "2026-11-30", 9, "completed"),
            ]:
                db.execute("INSERT INTO _txdocs_monitor_workload_ledger VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                    1, kind, key, "测试旧称", "虚构核查人", day, run_id, state,
                ))

            class Cursor:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    self.cursor.close()

                async def execute(self, sql, params=()):
                    self.cursor = db.execute(sql.replace("%s", "?"), params)

                async def fetchall(self):
                    return self.cursor.fetchall()

                async def fetchone(self):
                    row = self.cursor.fetchone()
                    if row and len(row) == 1 and row[0]:
                        return (datetime.fromisoformat(row[0]),)
                    return row

            conn = Mock()
            conn.cursor.side_effect = Cursor
            pool = Mock(acquire=AsyncMock(return_value=conn))
            with (
                patch.object(monitor, "monitoring_environment_allowed", return_value=True),
                patch.object(monitor, "get_community_alias_lookup", new=AsyncMock(
                    return_value={"测试旧称": "测试社区"},
                )),
                patch("database.db_manager.get_pool", return_value=pool),
            ):
                result = await monitor.get_txdocs_business_overlay(
                    "2026-11-27", "2026-11-29", [kind], ["测试社区"],
                    inspector="虚构核查人", configured_source_ids=[1, 3, 4],
                )
                one_day = await monitor.get_txdocs_business_overlay(
                    "2026-11-26", "2026-11-26", [kind], ["测试社区"],
                    configured_source_ids=[3],
                )
                past_legacy_only = await monitor.get_txdocs_business_overlay(
                    "2026-11-29", "2026-11-29", [kind], ["测试社区"],
                    configured_source_ids=[3],
                )

                partial = await monitor.get_txdocs_business_overlay(
                    "2026-11-01", "2026-11-30", [kind], ["测试社区"],
                    partial_history_targets=[(1, kind), (4, kind)],
                )
                missing_target = await monitor.get_txdocs_business_overlay(
                    "2026-11-01", "2026-11-30", [kind], ["测试社区"],
                    partial_history_targets=[(1, kind), (4, kind), (5, kind)],
                )

        # Target 4's empty successful reads still establish valid coverage.
        # It did not read after the 27th, so the window stops on that day.
        self.assertTrue(partial["available"])
        self.assertFalse(partial["history_complete"])
        self.assertEqual(partial["history_coverage"], {
            "start_date": "2026-11-27", "end_date": "2026-11-27",
        })
        self.assertEqual(partial["history_blocked_dates"], ["2026-11-26"])
        self.assertEqual(partial["carryover_tasks"], 3)
        self.assertEqual(partial["new_tasks"], 2)
        self.assertEqual(partial["completed_tasks"], 1)
        self.assertEqual(partial["total_tasks"], 5)
        self.assertNotIn("assignees", next(iter(partial["communities"].values())))
        self.assertFalse(missing_target["available"])
        self.assertFalse(missing_target["history_complete"])
        self.assertNotIn("history_coverage", missing_target)

        self.assertTrue(result["available"])
        self.assertEqual(result["total_tasks"], 5)
        self.assertEqual(result["carryover_tasks"], 3)
        self.assertEqual(result["new_tasks"], 2)
        self.assertEqual(result["completed_tasks"], 2)
        self.assertEqual(result["pending_tasks"], 3)
        self.assertEqual(result["communities"]["测试社区"]["assignees"]["虚构核查人"]["total"], 5)
        self.assertEqual(result["last_success_at"], "2026-11-29T12:00:00Z")
        self.assertEqual(one_day["total_tasks"], 50)
        self.assertFalse(past_legacy_only["available"])
        self.assertEqual(pool.release.call_count, 5)

    def test_first_snapshot_completed_state_requires_a_completion_transition(self):
        values = {
            "截止时间": "2026-10-15",
            "核查人": "虚构核查人",
            "下发社区": "社区甲",
            "核查结果": "在吴",
        }
        task_key = (7, "疑似未注销模型三", "a" * 64)
        communities, _ = monitor.aggregate_monitor_window_rows(
            "疑似未注销模型三",
            [(task_key, json.dumps(values, ensure_ascii=False), 1, False)],
            {}, None, None, completed_task_keys=set(),
        )

        self.assertEqual(communities["社区甲"]["new"], 1)
        self.assertEqual(communities["社区甲"]["completed"], 0)
        self.assertEqual(communities["社区甲"]["pending"], 1)

    def test_multi_day_overlay_rejects_legacy_bucket_only_history(self):
        source = inspect.getsource(monitor.get_txdocs_business_overlay)
        self.assertIn("history_complete", source)
        self.assertIn("history_blocked_dates", source)
        self.assertIn("row_snapshot_version=0", source)
        self.assertIn("无法精确恢复任务状态变化", source)

    def test_changed_count_uses_one_latest_transition_per_task(self):
        source = inspect.getsource(monitor.get_txdocs_business_overlay)
        self.assertIn("_txdocs_monitor_workload_ledger", source)
        self.assertIn("PARTITION BY ledger.source_id", source)
        self.assertIn("ORDER BY ledger.observed_date DESC", source)
        self.assertNotIn("SUM(run_community.changed_count)", source)

    async def test_multi_day_overlay_returns_blocked_legacy_dates_without_aggregation(self):
        class Cursor:
            def __init__(self):
                self.queries = []
                self.query_index = 0

            async def execute(self, query, params=None):
                self.queries.append((query, params))

            async def fetchall(self):
                if self.query_index == 0:
                    self.query_index += 1
                    return [(date(2026, 11, 5),)]
                raise AssertionError("legacy history must block later aggregation")

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        class Connection:
            def __init__(self):
                self._cursor = Cursor()

            def cursor(self):
                return self._cursor

        class Pool:
            def __init__(self):
                self.connection = Connection()
                self.released = False

            async def acquire(self):
                return self.connection

            def release(self, conn):
                self.released = conn is self.connection

        pool = Pool()
        with (
            patch.object(monitor, "monitoring_environment_allowed", return_value=True),
            patch.object(monitor, "get_community_alias_lookup", new=AsyncMock(return_value={})),
            patch("database.db_manager.get_pool", return_value=pool),
        ):
            result = await monitor.get_txdocs_business_overlay(
                "2026-11-05", "2026-11-11", [next(iter(monitor.TASK_WORKFLOWS))], None,
                configured_source_ids=[17],
            )

        self.assertFalse(result["available"])
        self.assertFalse(result["history_complete"])
        self.assertEqual(result["history_blocked_dates"], ["2026-11-05"])
        self.assertIn("无法精确恢复任务状态变化", result["message"])
        self.assertEqual(len(pool.connection._cursor.queries), 1)
        self.assertTrue(pool.released)

    def test_unable_to_verify_is_a_checked_bucket_dimension(self):
        buckets = monitor.build_monitor_business_buckets(
            "全链条",
            [{"values": {
                "下发日期": "2026-09-19", "核查人": "虚构核查人",
                "社区": "虚构社区", "核查结果": "无法核实",
            }}],
            datetime(2026, 9, 19).date(),
        )
        bucket, count = next(iter(buckets.items()))
        self.assertEqual(count, 1)
        self.assertEqual(bucket.task_state, "checked")
        self.assertTrue(bucket.unable_to_verify)

    def test_external_overlay_uses_formal_community_for_alias_buckets(self):
        aliases = {
            "长板社区": "长板社区",
            "长板村": "长板社区",
        }

        self.assertEqual(
            monitor.canonical_monitor_community(" 长板村 ", aliases),
            "长板社区",
        )
        self.assertEqual(
            monitor.canonical_monitor_community("长板社区", aliases),
            "长板社区",
        )
        self.assertEqual(
            monitor.canonical_monitor_community("未配置来源", aliases),
            "未配置来源",
        )

    def test_daily_snapshot_rows_keep_dates_and_merge_community_aliases(self):
        rows = [
            (date(2026, 10, 3), 7, "全链条", "社区甲", 12),
            (date(2026, 10, 3), 7, "全链条", "旧社区甲", 3),
            (date(2026, 10, 4), 7, "全链条", "社区甲", 15),
            (date(2026, 10, 3), 8, "寄递业", "社区甲", 8),
            (date(2026, 10, 3), 7, "全链条", "社区乙", 9),
        ]

        result = monitor.canonicalize_daily_snapshot_rows(
            rows,
            {"旧社区甲": "社区甲", "社区甲": "社区甲"},
            ["社区甲"],
        )

        self.assertEqual(
            result,
            [
                {"observed_at": "2026-10-03", "target_id": 7, "parser_type": "全链条", "community": "社区甲", "count": 15},
                {"observed_at": "2026-10-03", "target_id": 8, "parser_type": "寄递业", "community": "社区甲", "count": 8},
                {"observed_at": "2026-10-04", "target_id": 7, "parser_type": "全链条", "community": "社区甲", "count": 15},
            ],
        )

    def test_daily_read_coverage_marks_dates_without_any_runs(self):
        result = monitor.build_daily_read_coverage(
            [(date(2026, 10, 1), 3, 1, 2)],
            "2026-10-01",
            "2026-10-03",
            2,
        )

        self.assertEqual(
            result,
            [
                {
                    "observed_at": "2026-10-01",
                    "successful_reads": 3,
                    "failed_reads": 1,
                    "successful_targets": 2,
                    "expected_targets": 2,
                },
                {
                    "observed_at": "2026-10-02",
                    "successful_reads": 0,
                    "failed_reads": 0,
                    "successful_targets": 0,
                    "expected_targets": 2,
                },
                {
                    "observed_at": "2026-10-03",
                    "successful_reads": 0,
                    "failed_reads": 0,
                    "successful_targets": 0,
                    "expected_targets": 2,
                },
            ],
        )

    def test_model_three_is_supported_as_a_read_only_monitor_target(self):
        rows = [{"values": {
            "截止时间": "2026-09-20",
            "核查人": "虚构核查人",
            "姓名": "虚构人员",
            "身份证号": "SYNTHETIC-ID-002",
            "联系方式": "SYNTHETIC-CONTACT-002",
            "地址": "虚构地址",
            "下发社区": "虚构社区",
            "核查结果": "在吴",
        }}]
        buckets = monitor.build_monitor_business_buckets(
            "疑似未注销模型三", rows, datetime(2026, 9, 20).date()
        )
        bucket = next(iter(buckets))
        assert bucket.community == "虚构社区"
        assert bucket.checker_name == "虚构核查人"
        assert bucket.task_state == "completed"
        assert bucket.unable_to_verify is False

    async def test_disabled_switch_makes_no_database_or_network_access(self):
        with patch.object(monitor.settings, "APP_ENVIRONMENT", "staging"):
            self.assertEqual(await monitor.run_txdocs_statistics_once(), 0)

    async def test_manual_failure_diagnostics_return_only_safe_codes(self):
        boundary = datetime(2026, 9, 19, 11, 46, 5)

        class Cursor:
            query = ""
            params = None

            async def execute(self, query, params=None):
                self.query = query
                self.params = params

            async def fetchall(self):
                return [
                    ("txdocs_400006",),
                    ("invalid_sheet_layout",),
                    ("",),
                    (None,),
                ]

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        class Connection:
            def __init__(self):
                self.cursor_instance = Cursor()

            def cursor(self):
                return self.cursor_instance

        class Pool:
            def __init__(self):
                self.connection = Connection()
                self.released = False

            async def acquire(self):
                return self.connection

            def release(self, conn):
                self.released = conn is self.connection

        pool = Pool()
        with patch("database.db_manager.get_pool", return_value=pool):
            result = await monitor.get_txdocs_monitor_failure_codes_since(boundary)

        self.assertEqual(result, ("txdocs_400006", "invalid_sheet_layout"))
        self.assertIn("_txdocs_monitor_runs", pool.connection.cursor_instance.query)
        self.assertEqual(pool.connection.cursor_instance.params, (boundary,))
        self.assertTrue(pool.released)

    async def test_legacy_allowlist_is_not_a_runtime_configuration(self):
        class Cursor:
            def __init__(self, credentials, configs):
                self.credentials = credentials
                self.configs = configs
                self.query = ""

            async def execute(self, query, params=None):
                self.query = query

            async def fetchone(self):
                return self.credentials if "oauth" in self.query else None

            async def fetchall(self):
                return self.configs

        with (
            patch.object(monitor.settings, "APP_ENVIRONMENT", "production"),
            patch.object(
                monitor.settings, "TXDOCS_MONITORING_SPREADSHEET_IDS", "7,8"
            ),
        ):
            self.assertFalse(
                await monitor.monitoring_configuration_ready(
                    Cursor(("client", "token", "open"), [(7, "全链条"), (8, "出租房屋核查")])
                )
            )
            self.assertFalse(await monitor.monitoring_configuration_ready(
                Cursor(None, [(7, "全链条"), (8, "出租房屋核查")])
            ))

    async def test_empty_target_configuration_does_not_read_legacy_snapshot(self):
        class Cursor:
            def __init__(self):
                self.results = iter([
                    (0,),
                    (0, 0, 0),
                    (2,),
                    (datetime.now(timezone.utc).replace(tzinfo=None), 2),
                    (0,),
                ])

            async def execute(self, query, params=None):
                return None

            async def fetchone(self):
                return next(self.results)

            async def fetchall(self):
                return []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        class Connection:
            def __init__(self):
                self._cursor = Cursor()

            def cursor(self):
                return self._cursor

        class Pool:
            def __init__(self):
                self.connection = Connection()

            async def acquire(self):
                return self.connection

            def release(self, conn):
                return None

        pool = Pool()
        with (
            patch.object(monitor.settings, "APP_ENVIRONMENT", "production"),
            patch.object(
                monitor.settings, "TXDOCS_MONITORING_SPREADSHEET_IDS", "7"
            ),
            patch("database.db_manager.get_pool", return_value=pool),
        ):
            result = await monitor.get_txdocs_statistics_overview(
                "2026-09-14",
                "2026-09-14",
                ["全链条"],
                None,
                configuration_ready=True,
            )

        self.assertEqual(result["current_rows"], 0)
        self.assertEqual(result["successful_reads"], 0)
        self.assertEqual(result["status"], "healthy")

    def test_daily_snapshot_query_selects_last_success_per_target_and_day(self):
        source = inspect.getsource(monitor.get_txdocs_statistics_overview)
        self.assertIn("WITH ranked_runs AS", source)
        self.assertIn("ROW_NUMBER() OVER", source)
        self.assertIn(
            "PARTITION BY spreadsheet_id, parser_type, observed_date", source
        )
        self.assertIn("WHERE run.snapshot_rank=1", source)

    def test_monitor_read_path_does_not_call_tencent_write_methods(self):
        source = inspect.getsource(monitor._read_config)
        for forbidden in (
            "batch_update", "clear_range", "clear_cell", "ensure_sheet",
            "build_delete_row_request",
        ):
            self.assertNotIn(forbidden, source)

    def test_monitor_schema_stores_full_rows_only_in_versioned_snapshot_tables(self):
        source = inspect.getsource(monitor.ensure_txdocs_statistics_schema)
        self.assertIn("business_key_hash", source)
        self.assertIn("content_hash", source)
        self.assertNotIn("first_seen_at", source)
        self.assertIn("checker_name", source)
        self.assertIn("_txdocs_monitor_task_state", source)
        self.assertIn("_txdocs_monitor_workload_ledger", source)
        self.assertIn("_txdocs_monitor_row_versions", source)
        self.assertIn("_txdocs_monitor_run_rows", source)
        self.assertIn("values_json JSON NOT NULL", source)
        for forbidden in (
            "physical_row", "access_token", "client_secret",
        ):
            self.assertNotIn(forbidden, source)

    def test_monitor_configuration_supports_shared_credentials_and_multiple_targets(self):
        config_source = inspect.getsource(monitor.ensure_txdocs_monitor_config_schema)
        loader_source = inspect.getsource(monitor._load_monitor_targets)
        self.assertIn("_txdocs_monitor_connection", config_source)
        self.assertIn("_txdocs_monitor_target", config_source)
        self.assertIn("UNIQUE KEY uq_txdocs_monitor_target", config_source)
        self.assertIn("include_legacy", loader_source)
        self.assertIn("enabled_only", loader_source)

    def test_monitor_runtime_is_separate_from_retired_business_switch(self):
        source = inspect.getsource(monitor.run_txdocs_statistics_once)
        self.assertIn("monitoring_environment_allowed", source)
        self.assertNotIn("TXDOCS_MONITORING_ENABLED", source)
        self.assertNotIn("TXDOCS_ENABLED", source)

    def test_schema_migration_does_not_use_deprecated_mysql_values_expression(self):
        source = inspect.getsource(monitor.ensure_txdocs_monitor_config_schema)
        self.assertNotIn("VALUES(client_id)", source)
        self.assertIn("NOT EXISTS", source)

    def test_scheduler_can_select_individual_target_intervals(self):
        source = inspect.getsource(monitor.run_txdocs_statistics_monitor)
        self.assertIn("target_ids", inspect.getsource(monitor.run_txdocs_statistics_once))
        self.assertIn("interval_seconds", source)


if __name__ == "__main__":
    unittest.main()
