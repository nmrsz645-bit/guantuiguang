import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class MonitorLogicTests(unittest.TestCase):
    def test_prepare_accounts_skips_cross_account_conflicts_and_keeps_original_ports(self):
        main_accounts = [
            {"id": "first", "name": "First", "advertiser_ids": ["101", "101", "202"], "chrome_debug_port": 9301},
            {"id": "second", "name": "Second", "advertiser_ids": ["202", "303"], "chrome_debug_port": 9302},
        ]
        for independent, expected in (
            (False, [("first", ["101"], 9301), ("second", ["303"], 9302)]),
            (True, [("first__101", ["101"], 9501), ("second__303", ["303"], 9505)]),
        ):
            with self.subTest(independent=independent), patch.object(
                monitor, "normalize_main_accounts", return_value=main_accounts
            ), patch.object(monitor, "log") as log:
                accounts = monitor.prepare_accounts({
                    "one_browser_per_advertiser": independent, "per_advertiser_port_base": 9500,
                })
                self.assertEqual([
                    (account["id"], account["advertiser_ids"], account["chrome_debug_port"])
                    for account in accounts
                ], expected)
                log.assert_called_once_with(
                    "同一个投放账户出现在多个主账户下，已跳过这些投放账户",
                    advertiser_ids=["202"],
                )
        self.assertEqual(main_accounts[0]["advertiser_ids"], ["101", "101", "202"])
        self.assertEqual(main_accounts[1]["advertiser_ids"], ["202", "303"])

    def test_prepare_accounts_errors_if_all_advertisers_conflict(self):
        accounts = [{"advertiser_ids": ["202"]}, {"advertiser_ids": ["202"]}]
        with patch.object(monitor, "normalize_main_accounts", return_value=accounts), patch.object(monitor, "log"):
            with self.assertRaisesRegex(RuntimeError, "没有可监控的投放账户.*重复"):
                monitor.prepare_accounts({})

    def test_refresh_invalid_detection(self):
        self.assertTrue(monitor.is_refresh_invalid({"code": 40103}))
        self.assertTrue(monitor.is_refresh_invalid({"message": "refresh_token 已失效，请重新授权"}))
        self.assertFalse(monitor.is_refresh_invalid({"code": 0, "message": "ok"}))

    def test_unit_open_status(self):
        self.assertTrue(monitor.is_unit_open({"ad_opt_status": 0}))
        self.assertTrue(monitor.is_unit_open({"promotion_status_name": "投放中"}))
        self.assertFalse(monitor.is_unit_open({"promotion_status_name": "已暂停"}))
        self.assertFalse(monitor.is_unit_open({
            "promotion_status_name": "已暂停",
            "project_status_name": "启用中",
            "ad_opt_status": 1,
        }))
        self.assertFalse(monitor.is_unit_open({"promotion_status_name": "审核中"}))

    def test_response_helpers_handle_nested_and_invalid_data(self):
        self.assertEqual(monitor.response_data_dict({"data": {"items": []}}), {"items": []})
        self.assertEqual(monitor.response_data_dict({"data": []}), {})
        self.assertEqual(monitor.preview_payload_dict({"data": {"data": {"url": "x"}}}), {"url": "x"})
        self.assertEqual(monitor.preview_payload_dict({"data": {"url": "x"}}), {"url": "x"})

    def test_account_config_forces_dry_run_when_closing_is_disabled(self):
        config = {"dry_run": False, "app_id": "global"}
        account = {
            "id": "main_01",
            "name": "主体一",
            "chrome_debug_port": 9401,
            "chrome_profile_dir": "chrome-profiles/main_01",
            "token_file": "tokens/main_01.json",
            "allow_close": False,
        }

        result = monitor.account_config(config, account)

        self.assertTrue(result["dry_run"])
        self.assertEqual(result["main_account_id"], "main_01")
        self.assertEqual(result["chrome_debug_port"], 9401)

    def test_running_monitor_reloads_preview_settings_with_unchanged_accounts(self):
        accounts = [{"id": "account", "name": "Account", "advertiser_ids": ["101"], "chrome_debug_port": 9401}]
        settings = [
            {},
            {"auto_preview_enabled": True},
            {"auto_preview_enabled": True, "auto_preview_wait_minutes": 1.5},
            {"auto_preview_enabled": False},
        ]

        with (
            patch.multiple(
                monitor, sys=SimpleNamespace(stdout=None), load_config=DEFAULT, prepare_accounts=DEFAULT,
                load_state=DEFAULT, acquire_lock=DEFAULT, release_lock=DEFAULT, write_auth_status=DEFAULT,
                run_cycle=DEFAULT, sleep_with_heartbeat=DEFAULT, log=DEFAULT,
            ) as deps,
            patch.object(monitor.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace(once=False, no_close=False)),
        ):
            deps["load_config"].side_effect = [{}, *settings]
            deps["prepare_accounts"].return_value = accounts
            deps["run_cycle"].return_value = []
            deps["sleep_with_heartbeat"].side_effect = [None] * (len(settings) - 1) + [KeyboardInterrupt()]
            with self.assertRaises(KeyboardInterrupt):
                monitor.main()

        self.assertEqual([request.args[0] for request in deps["run_cycle"].call_args_list], settings)
        deps["release_lock"].assert_called_once()

    def test_log_retention_is_72_hours_and_only_touches_temp_logs(self):
        self.assertEqual(monitor.LOG_RETENTION_HOURS, 72)
        with tempfile.TemporaryDirectory() as temp_dir:
            log_dir = Path(temp_dir)
            old_file = log_dir / "old.log"
            old_file.write_text("old", encoding="utf-8")
            old_time = time.time() - 73 * 60 * 60
            os.utime(old_file, (old_time, old_time))

            event_file = log_dir / "events.jsonl"
            old_event = {"time": (datetime.now() - timedelta(hours=73)).isoformat(), "message": "old"}
            fresh_event = {"time": datetime.now().isoformat(), "message": "fresh"}
            event_file.write_text(
                json.dumps(old_event) + "\n" + json.dumps(fresh_event) + "\n",
                encoding="utf-8",
            )

            with patch.object(monitor, "LOG_DIR", log_dir), patch.object(monitor, "_last_log_cleanup", 0.0):
                monitor.cleanup_old_logs(force=True)

            self.assertFalse(old_file.exists())
            self.assertEqual(event_file.read_text(encoding="utf-8").count("fresh"), 1)
            self.assertNotIn("old", event_file.read_text(encoding="utf-8"))


class MonitorStateSaveTests(unittest.TestCase):
    def test_busy_state_replacement_retries_with_a_unique_sibling_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            state_file = directory / "unit_state.json"
            stale_temp = state_file.with_suffix(".tmp")
            old = {"units": {"101": {"status": "waiting"}}}
            new = {"units": {"101": {"status": "opened"}}}
            state_file.write_text(json.dumps(old), encoding="utf-8")
            stale_temp.write_text("unrelated previous temp", encoding="utf-8")
            replace = os.replace
            sources = []

            def replace_after_first_denial(source, destination):
                source, destination = Path(source), Path(destination)
                self.assertEqual(destination, state_file)
                self.assertEqual(source.parent, directory)
                self.assertNotIn(source, (state_file, stale_temp))
                self.assertEqual(json.loads(source.read_text(encoding="utf-8")), new)
                sources.append(source)
                if len(sources) == 1:
                    self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), old)
                    error = PermissionError("Destination temporarily busy")
                    error.winerror = 5
                    raise error
                return replace(source, destination)

            with patch.object(monitor, "DATA_DIR", directory), patch.object(
                monitor, "STATE_FILE", state_file
            ), patch.object(monitor.os, "replace", side_effect=replace_after_first_denial), patch.object(
                monitor.time, "sleep"
            ), patch.object(monitor, "log"):
                self.assertTrue(monitor.save_state(new))

            self.assertEqual(len(sources), 2)
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), new)
            self.assertEqual(stale_temp.read_text(encoding="utf-8"), "unrelated previous temp")
            self.assertCountEqual(directory.iterdir(), [state_file, stale_temp])

    def test_persistent_sharing_violation_preserves_state_and_allows_later_save(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            state_file = directory / "unit_state.json"
            old = {"units": {"101": {"status": "waiting"}}}
            new = {"units": {"101": {"status": "opened"}}}
            state_file.write_text(json.dumps(old), encoding="utf-8")
            error = OSError("Destination held open")
            error.winerror = 32

            with patch.object(monitor, "DATA_DIR", directory), patch.object(
                monitor, "STATE_FILE", state_file
            ), patch.object(monitor.time, "sleep"), patch.object(monitor, "log"):
                with patch.object(monitor.os, "replace", side_effect=error) as replace:
                    self.assertFalse(monitor.save_state(new))

                self.assertGreater(replace.call_count, 1)
                self.assertLessEqual(replace.call_count, 10)
                self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), old)
                self.assertCountEqual(directory.iterdir(), [state_file])
                self.assertTrue(monitor.save_state(new))

            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), new)
            self.assertCountEqual(directory.iterdir(), [state_file])


class MonitorListingRefreshTests(unittest.TestCase):
    def test_refresh_occurs_at_40_seconds_per_monitor_listing_tab(self):
        listing = SimpleNamespace(port=9401, target_id="listing")
        other_tab = SimpleNamespace(port=9401, target_id="replacement")
        other_browser = SimpleNamespace(port=9402, target_id="listing")

        with patch.object(monitor, "_listing_refresh_times", {}), patch.object(
            monitor, "refresh_unit_list", return_value="refreshed"
        ) as refresh, patch.object(monitor, "log"), patch.object(monitor.time, "monotonic") as clock:
            clock.return_value = 100
            monitor.refresh_listing_if_due(listing, "101")
            refresh.assert_called_once_with(listing, "101")

            clock.return_value = 139.999
            monitor.refresh_listing_if_due(listing, "101")
            self.assertEqual(refresh.call_count, 1)

            clock.return_value = 140
            monitor.refresh_listing_if_due(listing, "101")
            self.assertEqual(refresh.call_count, 2)

            monitor.refresh_listing_if_due(other_tab, "101")
            monitor.refresh_listing_if_due(other_browser, "101")
            monitor.refresh_listing_if_due(listing, "102")
            self.assertEqual(refresh.call_count, 5)

            monitor.refresh_listing_if_due(listing, "101")
            self.assertEqual(refresh.call_count, 5)


class MonitorPreviewTests(unittest.TestCase):
    ADVERTISER_ID = "101"
    WAITING_UNIT_ID = "201"
    READY_UNIT_ID = "202"
    START_TIME = 1_800_000_000
    MISSING_QR = {"ok": True, "status": 200, "data": {"code": 0, "data": {}}}
    READY_QR = {
        "ok": True,
        "status": 200,
        "data": {"code": 0, "data": {"preview_url": "https://example.invalid/preview"}},
    }

    def setUp(self):
        self.state = {"units": {}}
        self.ads = [{"promotion_id": self.WAITING_UNIT_ID, "ad_opt_status": 0}]
        self.responses = {}
        self.actions = []
        self.dependencies = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT,
            list_units=DEFAULT,
            preview_info=DEFAULT,
            open_unit_preview=DEFAULT,
            open_preview_in_new_tab=DEFAULT,
            close_unit_preview=DEFAULT,
            close_preview_tab=DEFAULT,
            close_unit_open_api=DEFAULT,
            save_state=DEFAULT,
            log=DEFAULT,
        ))
        self.cdp = self.dependencies["Cdp"].return_value.__enter__.return_value
        self.dependencies["list_units"].return_value = {
            "ok": True, "status": 200, "data": {"code": 0, "data": {"ads": self.ads}},
        }
        self.dependencies["preview_info"].side_effect = self.read_preview
        self.dependencies["save_state"].return_value = True
        self.dependencies["open_preview_in_new_tab"].side_effect = self.open_preview_tab
        self.dependencies["close_unit_preview"].side_effect = self.close_preview
        self.dependencies["close_preview_tab"].side_effect = self.close_preview_tab
        self.dependencies["close_unit_open_api"].side_effect = self.close_unit

    def scan(self, elapsed, *, dry_run=False, config=None, **options):
        if config is None:
            config = {"auto_preview_enabled": True}
        with patch.object(monitor.time, "time", return_value=self.START_TIME + elapsed):
            return monitor.scan_advertiser(
                {"dry_run": dry_run, **config},
                self.state, 9401, self.ADVERTISER_ID, **options,
            )

    def read_preview(self, _cdp, _advertiser_id, promotion_id, _auto_ad_id):
        self.actions.append(("query", promotion_id))
        return self.responses.get(promotion_id, self.MISSING_QR)

    def open_preview_tab(self, _port, _advertiser_id, promotion_id, *, existing_targets, on_created):
        self.actions.append(("open_tab", promotion_id))
        tab = {"target_id": promotion_id, "marker": f"preview-{promotion_id}"}
        self.assertNotIn(tab["target_id"], existing_targets)
        self.assertTrue(on_created(tab))
        return "opened", tab

    def close_preview_tab(self, _port, _advertiser_id, metadata, *, verify_owned=None):
        self.actions.append(("close_tab", metadata["target_id"]))
        return True

    def opened_units(self):
        return [unit for action, unit in self.actions if action == "open_tab"]

    def preview_launches(self):
        return [request.args for request in self.dependencies["open_preview_in_new_tab"].call_args_list]

    def close_preview(self, _cdp, _advertiser_id, promotion_id):
        self.actions.append(("close_preview", promotion_id))
        return "closed"

    def close_unit(self, _config, _advertiser_id, promotion_id):
        self.actions.append(("close_unit", promotion_id))
        return {"code": 0, "data": {"promotion_ids": [promotion_id], "errors": []}}

    def test_toggle_preserves_the_previous_wait_and_starts_no_new_timers_while_off(self):
        pending_key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"
        new_key = f"{self.ADVERTISER_ID}:{self.READY_UNIT_ID}"
        disabled = {"auto_preview_enabled": False}
        self.scan(0)
        previous_wait = self.state["units"][pending_key]["qr_wait"].copy()
        self.ads.append({"promotion_id": self.READY_UNIT_ID, "ad_opt_status": 0})

        result = self.scan(300, config=disabled)
        self.assertFalse(self.preview_launches())
        self.assertEqual(self.state["units"][pending_key]["qr_wait"], previous_wait)
        self.assertNotIn("qr_wait", self.state["units"][new_key])
        self.assertEqual(result["preview_queue"]["waiting"], 0)

        self.scan(301)
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        self.assertEqual(self.state["units"][new_key]["qr_wait"]["since"], self.START_TIME + 301)

    def test_disabling_preview_preserves_unverified_tabs_and_closes_ready_units(self):
        self.scan(0)
        self.scan(300)
        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        task_key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"
        tab = self.state["active_preview_tabs"][task_key]["tab"]
        target = {"id": tab["target_id"]}

        def close_if_owned(port, advertiser_id, metadata, *, verify_owned):
            if verify_owned(target):
                return self.close_preview_tab(port, advertiser_id, metadata)
            return False

        self.dependencies["close_preview_tab"].side_effect = close_if_owned
        disabled = {"auto_preview_enabled": False}
        with patch.object(monitor, "owns_unit_preview", return_value=False) as owns:
            self.actions.clear()
            result = self.scan(301, config=disabled)
            self.assertIn(task_key, self.state["active_preview_tabs"])
            self.assertEqual(self.actions, [
                ("query", self.WAITING_UNIT_ID), ("close_unit", self.WAITING_UNIT_ID),
            ])
            self.assertEqual(result["closed_count"], 1)
            owns.assert_called_once_with(self.cdp, self.ADVERTISER_ID, self.WAITING_UNIT_ID, tab_marker=tab["marker"])
            self.assertEqual(
                self.dependencies["close_preview_tab"].call_args.args,
                (9401, self.ADVERTISER_ID, tab),
            )

            owns.return_value = True
            self.ads[0]["ad_opt_status"] = 1
            self.actions.clear()
            retry_at = self.state["active_preview_tabs"][task_key]["next_close_at"]
            self.scan(retry_at - self.START_TIME, config=disabled)
        self.assertNotIn(task_key, self.state["active_preview_tabs"])
        self.assertEqual(self.actions, [("close_tab", self.WAITING_UNIT_ID)])
        self.assertEqual(len(self.preview_launches()), 1)

    def test_disabling_preview_closes_a_legacy_listing_popup_before_its_deadline(self):
        self.state["active_previews"] = {
            self.ADVERTISER_ID: {
                "promotion_id": self.WAITING_UNIT_ID,
                "close_at": self.START_TIME + 300,
            },
        }
        self.scan(1, config={})
        self.assertEqual(self.actions, [
            ("close_preview", self.WAITING_UNIT_ID), ("query", self.WAITING_UNIT_ID),
        ])
        self.assertFalse(self.state["active_previews"])
        self.assertFalse(self.preview_launches())

    def test_scans_do_not_refresh_a_listing_with_a_primary_preview(self):
        self.cdp.port = 9401
        self.cdp.target_id = "listing"
        self.state["active_previews"] = {
            self.ADVERTISER_ID: {
                "promotion_id": self.WAITING_UNIT_ID,
                "close_at": self.START_TIME + 300,
            },
        }

        with patch.object(monitor, "refresh_listing_if_due") as refresh:
            self.scan(299)
            refresh.assert_not_called()

            self.scan(300)
            refresh.assert_called_once_with(self.cdp, self.ADVERTISER_ID)
            self.dependencies["close_unit_preview"].assert_called_once_with(
                self.cdp, self.ADVERTISER_ID, self.WAITING_UNIT_ID,
            )
            self.dependencies["open_unit_preview"].assert_not_called()

    def test_single_scan_does_not_refresh_the_browser_listing(self):
        self.cdp.port = 9401
        self.cdp.target_id = "listing"
        with patch.object(monitor, "refresh_listing_if_due") as refresh:
            self.scan(0, once=True)
            refresh.assert_not_called()

    def test_refresh_check_precedes_each_paginated_listing_request(self):
        self.cdp.port = 9401
        self.cdp.target_id = "listing"
        pages = [
            {"ok": True, "data": {"ads": [{"promotion_id": "201", "ad_opt_status": 1}]}},
            {"ok": True, "data": {"ads": []}},
        ]

        def list_page(_cdp, _advertiser_id, page, _page_size):
            self.actions.append(("list", page))
            return pages.pop(0)

        self.dependencies["list_units"].side_effect = list_page
        with patch.object(
            monitor, "refresh_listing_if_due", side_effect=lambda *_: self.actions.append(("refresh", None))
        ):
            self.scan(0, config={"auto_preview_enabled": True, "page_size": 1})

        self.assertEqual(self.actions, [
            ("refresh", None), ("list", 1), ("refresh", None), ("list", 2),
        ])

    def test_missing_false_and_non_boolean_settings_keep_auto_preview_off(self):
        for config in (
            {}, {"auto_preview_enabled": False, "auto_preview_wait_minutes": 0}, {"auto_preview_enabled": 1},
        ):
            with self.subTest(config=config):
                self.state = {"units": {}}
                self.actions.clear()
                self.responses.clear()
                self.scan(0, config=config)
                result = self.scan(600, config=config)
                self.assertEqual(self.actions, [("query", self.WAITING_UNIT_ID)] * 2)
                self.assertEqual(result["closed_count"], 0)
                unit = self.state["units"][f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"]
                self.assertNotIn("qr_wait", unit)

                self.responses[self.WAITING_UNIT_ID] = self.READY_QR
                self.actions.clear()
                result = self.scan(601, config=config)
                self.assertEqual(self.actions, [
                    ("query", self.WAITING_UNIT_ID), ("close_unit", self.WAITING_UNIT_ID),
                ])
                self.assertEqual(result["closed_count"], 1)

        self.dependencies["open_unit_preview"].assert_not_called()
        self.dependencies["open_preview_in_new_tab"].assert_not_called()

    def test_fractional_delay_changes_only_when_the_preview_opens(self):
        config = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 1.5}
        self.scan(0, config=config)
        self.scan(89.9, config=config)
        self.assertFalse(self.preview_launches())

        self.scan(90, config=config)
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        self.scan(389.9, config=config)
        self.dependencies["close_preview_tab"].assert_not_called()

        self.scan(390, config=config)
        self.dependencies["close_preview_tab"].assert_called_once()
        self.dependencies["close_unit_open_api"].assert_not_called()

    def test_invalid_delays_fall_back_to_five_minutes(self):
        for minutes in (None, -1, "bad", True, float("nan"), float("inf")):
            with self.subTest(minutes=minutes):
                self.state = {"units": {}}
                dedicated = self.dependencies["open_preview_in_new_tab"]
                dedicated.reset_mock()
                config = {"auto_preview_enabled": True, "auto_preview_wait_minutes": minutes}

                self.scan(0, config=config)
                self.scan(299, config=config)
                dedicated.assert_not_called()
                self.scan(300, config=config)
                self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])

    def test_changing_the_delay_rechecks_already_queued_units_against_the_original_wait(self):
        units = [self.WAITING_UNIT_ID, "202", "203", "204"]
        self.ads[:] = [{"promotion_id": unit, "ad_opt_status": 0} for unit in units]
        initial = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 1}
        extended = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 3.5}
        shortened = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 1.5}

        self.scan(0, config=initial)
        result = self.scan(60, config=initial)
        self.assertEqual(self.opened_units(), units[:3])
        self.assertEqual(result["preview_queue"]["waiting"], 1)

        self.actions.clear()
        self.responses[units[0]] = self.READY_QR
        self.scan(61, config=extended)
        self.assertIn(("close_tab", units[0]), self.actions)
        self.assertFalse(self.opened_units())
        self.ads[0]["ad_opt_status"] = 1

        self.scan(89.9, config=shortened)
        self.assertFalse(self.opened_units())
        self.scan(90, config=shortened)
        self.assertEqual(self.opened_units(), units[3:])

    def test_waiting_time_does_not_delay_shutting_down_a_unit_with_a_ready_qr(self):
        config = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 60}
        self.scan(0, config=config)
        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        result = self.scan(1, config=config)
        self.assertEqual(result["closed_count"], 1)
        self.dependencies["close_unit_open_api"].assert_called_once()
        self.assertFalse(self.preview_launches())

    def test_waits_five_minutes_then_holds_missing_qr_while_other_units_continue(self):
        self.scan(0)
        self.scan(299)
        self.dependencies["open_preview_in_new_tab"].assert_not_called()

        self.scan(300)
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        self.dependencies["close_unit_open_api"].assert_not_called()

        self.responses[self.READY_UNIT_ID] = self.READY_QR
        self.ads.append({"promotion_id": self.READY_UNIT_ID, "ad_opt_status": 0})
        self.scan(301)
        self.assertIn(("close_unit", self.READY_UNIT_ID), self.actions)
        self.assertNotIn(("close_unit", self.WAITING_UNIT_ID), self.actions)
        self.ads[-1]["ad_opt_status"] = 1

        self.responses[self.WAITING_UNIT_ID] = {
            "ok": True, "status": 200,
            "data": {"code": 40105, "data": {"preview_url": "https://example.invalid/preview"}},
        }
        self.scan(599)
        self.dependencies["close_preview_tab"].assert_not_called()
        self.assertNotIn(("close_unit", self.WAITING_UNIT_ID), self.actions)

        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        self.actions.clear()
        self.scan(600)
        self.dependencies["close_preview_tab"].assert_called_once()
        self.assertEqual(self.actions, [
            ("close_tab", self.WAITING_UNIT_ID),
            ("query", self.WAITING_UNIT_ID),
            ("close_unit", self.WAITING_UNIT_ID),
        ])

    def test_ready_qr_ends_preview_early_before_closing_unit(self):
        self.scan(0)
        self.scan(300)

        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        self.actions.clear()
        result = self.scan(301)

        self.dependencies["close_preview_tab"].assert_called_once()
        self.assertEqual(self.actions, [
            ("query", self.WAITING_UNIT_ID),
            ("close_tab", self.WAITING_UNIT_ID),
            ("close_unit", self.WAITING_UNIT_ID),
        ])
        self.assertFalse(self.state["active_preview_tabs"])
        self.assertEqual(result["closed_count"], 1)

    def test_failed_early_tab_close_defers_unit_close_until_the_next_attempt(self):
        self.scan(0)
        self.scan(300)
        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        browser_close = self.dependencies["close_preview_tab"]
        browser_close.side_effect = None
        browser_close.return_value = False
        retry_at = 301 + monitor.PREVIEW_TAB_CLOSE_RETRY_SECONDS
        key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"

        self.scan(301)
        self.scan(retry_at - 1)
        browser_close.assert_called_once()
        self.dependencies["close_unit_open_api"].assert_not_called()
        self.assertIn(key, self.state["active_preview_tabs"])

        browser_close.side_effect = self.close_preview_tab
        self.actions.clear()
        self.scan(retry_at)
        self.assertEqual(browser_close.call_count, 2)
        self.dependencies["close_unit_open_api"].assert_called_once()
        self.assertLess(
            self.actions.index(("close_tab", self.WAITING_UNIT_ID)),
            self.actions.index(("close_unit", self.WAITING_UNIT_ID)),
        )

    def test_unavailable_responses_do_not_start_missing_qr_timer(self):
        self.responses[self.WAITING_UNIT_ID] = {"ok": False, "status": 503, "data": {}}
        self.scan(0)
        self.responses[self.WAITING_UNIT_ID] = {"ok": True, "status": 200, "data": {"code": 40105}}
        self.scan(300)
        self.responses.clear()
        self.scan(301)
        self.scan(600)
        self.dependencies["open_preview_in_new_tab"].assert_not_called()
        self.scan(601)
        self.dependencies["open_preview_in_new_tab"].assert_called_once()

    def test_missing_qr_after_preview_hold_keeps_unit_open(self):
        self.scan(0)
        self.scan(300)
        self.scan(600)

        self.dependencies["open_preview_in_new_tab"].assert_called_once()
        self.dependencies["close_preview_tab"].assert_called_once()
        self.dependencies["close_unit_open_api"].assert_not_called()

    def test_lookup_error_interrupts_wait_and_cannot_confirm_qr(self):
        self.scan(0)
        self.responses[self.WAITING_UNIT_ID] = {
            "ok": True, "status": 200,
            "data": {"code": 40105, "data": {"preview_url": "https://example.invalid/preview"}},
        }
        self.scan(299)
        self.dependencies["close_unit_open_api"].assert_not_called()

        self.responses.clear()
        self.scan(300)
        self.scan(599)
        self.dependencies["open_preview_in_new_tab"].assert_not_called()
        self.scan(600)
        self.dependencies["open_preview_in_new_tab"].assert_called_once()

    def test_zero_delay_opens_immediately_but_retries_have_a_cooldown_and_attempt_limit(self):
        config = {"auto_preview_enabled": True, "auto_preview_wait_minutes": 0}
        browser_open = self.dependencies["open_preview_in_new_tab"]
        browser_open.side_effect = None
        browser_open.return_value = ("not_found", None)

        for elapsed, attempts in ((0, 1), (299, 1), (300, 2), (599, 2), (600, 3), (900, 3)):
            with self.subTest(elapsed=elapsed):
                self.scan(elapsed, config=config)
                self.assertEqual(browser_open.call_count, attempts)

        self.dependencies["close_preview_tab"].assert_not_called()
        self.dependencies["close_unit_open_api"].assert_not_called()


    def test_adapter_upgrade_retries_an_exhausted_legacy_wait_once(self):
        wait = {
            "since": self.START_TIME,
            "attempts": 3,
            "retry_at": self.START_TIME + 900,
        }
        key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"
        self.state["units"][key] = {"qr_wait": wait}
        browser_open = self.dependencies["open_preview_in_new_tab"]
        browser_open.side_effect = None
        browser_open.return_value = ("not_found", None)

        self.scan(300)

        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        self.assertEqual(wait["since"], self.START_TIME)
        self.assertEqual(wait["adapter_revision"], monitor.PREVIEW_ADAPTER_REVISION)
        self.assertEqual(wait["attempts"], 1)
        self.assertEqual(wait["retry_at"], self.START_TIME + 600)

        self.scan(599)
        browser_open.assert_called_once()
        self.scan(600)
        self.assertEqual(browser_open.call_count, 2)
        self.assertEqual(wait["attempts"], 2)

    def test_adapter_upgrade_does_not_repeat_an_opened_preview(self):
        saved_wait = {
            "since": self.START_TIME,
            "attempts": 2,
            "retry_at": self.START_TIME + 600,
            "previewed": True,
        }
        wait = saved_wait.copy()
        key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"
        self.state["units"][key] = {"qr_wait": wait}

        self.scan(900)

        self.dependencies["open_preview_in_new_tab"].assert_not_called()
        self.assertEqual({field: wait.get(field) for field in saved_wait}, saved_wait)

    def test_large_paginated_queue_preserves_fifo_and_releases_ready_slots(self):
        older = [str(unit) for unit in range(1500, 1504)]
        younger = [str(unit) for unit in range(1000, 1356)]
        paused = "1900"
        page_size = 30

        def list_page(_cdp, _advertiser_id, page, size):
            start = (page - 1) * size
            return {
                "ok": True, "status": 200,
                "data": {"code": 0, "data": {"ads": self.ads[start:start + size]}},
            }

        def scan_queue(elapsed):
            return self.scan(elapsed, config={"auto_preview_enabled": True, "page_size": page_size})

        self.dependencies["list_units"].side_effect = list_page
        self.ads[:] = [{"promotion_id": unit, "ad_opt_status": 0} for unit in older]
        self.ads.append({"promotion_id": paused, "ad_opt_status": 1})
        scan_queue(0)
        self.ads.extend({"promotion_id": unit, "ad_opt_status": 0} for unit in younger)
        self.ads.append({"promotion_id": older[0], "ad_opt_status": 0})
        scan_queue(60)
        self.assertEqual(self.opened_units(), [])

        scan_queue(300)
        self.assertEqual(self.opened_units(), older[:3])
        self.dependencies["open_unit_preview"].assert_not_called()
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, unit) for unit in older[:3]])

        self.actions.clear()
        scan_queue(360)
        queried = [
            unit for action, unit in self.actions if action == "query"
        ]
        self.assertCountEqual(queried, older + younger)
        self.assertEqual(self.opened_units(), [])
        self.assertEqual(
            self.state["preview_queue"][self.ADVERTISER_ID],
            {"waiting": 357, "active": 3, "retry": 0, "failed": 0},
        )

        self.state = json.loads(json.dumps(self.state))
        self.ads.reverse()
        for unit in (older[0], younger[0]):
            self.responses[unit] = self.READY_QR
        self.actions.clear()
        scan_queue(361)
        self.assertEqual(self.opened_units(), [older[3]])
        self.assertIn(("close_tab", older[0]), self.actions)
        self.assertIn(("close_unit", younger[0]), self.actions)
        self.assertEqual(
            self.state["preview_queue"][self.ADVERTISER_ID],
            {"waiting": 355, "active": 3, "retry": 0, "failed": 0},
        )

        for ad in self.ads:
            if ad["promotion_id"] in {older[0], younger[0]}:
                ad["ad_opt_status"] = 1
        self.responses[older[1]] = self.READY_QR
        self.actions.clear()
        scan_queue(362)
        self.assertIn(("close_tab", older[1]), self.actions)
        self.assertLess(
            self.actions.index(("close_tab", older[1])),
            self.actions.index(("close_unit", older[1])),
        )
        self.assertEqual(len(self.opened_units()), 1)
        self.assertIn(self.opened_units()[0], younger[1:])
        self.assertEqual(
            self.state["preview_queue"][self.ADVERTISER_ID],
            {"waiting": 354, "active": 3, "retry": 0, "failed": 0},
        )

    def test_upgrade_closes_ready_tab_without_waiting_for_previous_retry(self):
        previously_open = "202"
        slot = f"{self.ADVERTISER_ID}:{previously_open}"
        self.ads.append({"promotion_id": previously_open, "ad_opt_status": 0})
        self.responses[previously_open] = self.READY_QR
        self.state["active_preview_tabs"] = {slot: {
            "advertiser_id": self.ADVERTISER_ID, "promotion_id": previously_open, "port": 9401,
            "tab": {"target_id": previously_open, "marker": "test"},
            "close_at": self.START_TIME + 300, "next_close_at": self.START_TIME + 300,
            "close_attempts": 1,
        }}
        target = {"id": previously_open}
        owned_tab = self.dependencies["Cdp"].return_value.__enter__.return_value

        def close_with_ownership_proof(port, advertiser_id, metadata, *, verify_owned):
            self.assertTrue(verify_owned(target))
            return self.close_preview_tab(port, advertiser_id, metadata)

        self.dependencies["close_preview_tab"].side_effect = close_with_ownership_proof
        with patch.object(monitor, "owns_unit_preview", return_value=True) as owns:
            self.scan(60)
        owns.assert_called_once_with(owned_tab, self.ADVERTISER_ID, previously_open, tab_marker="test")
        self.assertNotIn(slot, self.state["active_preview_tabs"])
        self.assertLess(self.actions.index(("close_tab", previously_open)),
                        self.actions.index(("close_unit", previously_open)))

    def test_failed_queue_head_retries_without_blocking_later_units(self):
        later_units = ("202", "203", "204")
        self.ads.extend({"promotion_id": unit, "ad_opt_status": 0} for unit in later_units)

        def open_with_unavailable_head(port, advertiser_id, promotion_id, **options):
            if promotion_id == self.WAITING_UNIT_ID:
                self.actions.append(("open_tab", promotion_id))
                return "not_found", None
            return self.open_preview_tab(port, advertiser_id, promotion_id, **options)

        self.dependencies["open_preview_in_new_tab"].side_effect = open_with_unavailable_head
        self.scan(0)
        self.scan(300)
        self.assertEqual(self.opened_units(), [self.WAITING_UNIT_ID, *later_units[:2]])
        self.assertEqual(self.state["preview_queue"][self.ADVERTISER_ID]["retry"], 1)

        self.actions.clear()
        self.scan(301)
        self.assertEqual(self.opened_units(), [later_units[2]])
        self.dependencies["close_unit_open_api"].assert_not_called()

    def test_pagination_metadata_finds_open_units_after_short_pages(self):
        units = [
            {"promotion_id": str(unit), "ad_opt_status": 1} for unit in range(200, 400)
        ]
        page_two_unit = units[10]["promotion_id"]
        page_three_unit = units[20]["promotion_id"]
        last_unit = units[199]["promotion_id"]
        for offset in (10, 20, 199):
            units[offset]["ad_opt_status"] = 0

        def list_page(_cdp, _advertiser_id, page, size):
            self.assertEqual(size, 20)
            self.actions.append(("list", page))
            start = (page - 1) * 10
            return {
                "ok": True,
                "status": 200,
                "data": {"code": 0, "data": {
                    "ads": units[start:start + 10],
                    "pagination": {
                        "page": page, "page_size": 10, "total_page": 20, "total_count": 200,
                    },
                }},
            }

        self.dependencies["list_units"].side_effect = list_page
        first_scan = self.scan(0, config={"auto_preview_enabled": True, "page_size": 20})
        self.assertEqual(
            [page for action, page in self.actions if action == "list"], list(range(1, 21)),
        )
        self.assertEqual(first_scan["rows_seen"], 200)
        self.assertEqual(first_scan["open_count"], 3)

        self.actions.clear()
        self.scan(300, config={"auto_preview_enabled": True, "page_size": 20})
        self.assertEqual(self.opened_units(), [page_two_unit, page_three_unit, last_unit])

    def test_dedicated_preview_keeps_the_listing_free_to_refresh(self):
        self.cdp.port = 9401
        self.cdp.target_id = "listing"
        unit = self.WAITING_UNIT_ID
        key = f"{self.ADVERTISER_ID}:{unit}"
        with patch.object(monitor, "refresh_listing_if_due") as refresh:
            self.scan(0)
            self.scan(300)
            refresh.reset_mock()
            self.scan(340)
        refresh.assert_called_once_with(self.cdp, self.ADVERTISER_ID)
        self.dependencies["open_unit_preview"].assert_not_called()
        self.dependencies["close_unit_preview"].assert_not_called()
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, unit)])
        self.assertNotIn(self.ADVERTISER_ID, self.state["active_previews"])
        self.assertEqual(self.state["active_preview_tabs"][key]["promotion_id"], unit)
        self.assertTrue(self.state["units"][key]["qr_wait"]["previewed"])

    def test_filtered_dedicated_tab_backs_off_without_spending_unit_retry(self):
        dedicated = self.dependencies["open_preview_in_new_tab"]
        dedicated.side_effect = None
        dedicated.return_value = ("list_filtered", None)

        self.scan(0)
        self.scan(300)

        unit = self.WAITING_UNIT_ID
        key = f"{self.ADVERTISER_ID}:{unit}"
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, unit)])
        self.assertEqual(self.state["preview_tab_retry_at"][self.ADVERTISER_ID], self.START_TIME + 360)
        self.assertEqual(self.state["units"][key]["qr_wait"].get("attempts", 0), 0)
        self.assertEqual(
            self.state["preview_queue"][self.ADVERTISER_ID],
            {"waiting": 1, "active": 0, "retry": 0, "failed": 0},
        )

        self.scan(359)
        dedicated.assert_called_once()
        self.assertEqual(self.state["units"][key]["qr_wait"].get("attempts", 0), 0)

        dedicated.side_effect = self.open_preview_tab
        self.scan(360)
        self.assertEqual(dedicated.call_count, 2)
        self.assertIn(key, self.state["active_preview_tabs"])
        self.assertEqual(self.state["units"][key]["qr_wait"].get("attempts", 0), 0)

    def test_tab_infrastructure_timeout_does_not_spend_unit_retry(self):
        later_unit = "202"
        self.ads.append({"promotion_id": later_unit, "ad_opt_status": 0})
        self.dependencies["open_preview_in_new_tab"].side_effect = None
        self.dependencies["open_preview_in_new_tab"].return_value = ("tab_ready_timeout", None)

        self.scan(0)
        self.scan(300)
        self.assertEqual(self.preview_launches(), [(9401, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        for promotion_id in (self.WAITING_UNIT_ID, later_unit):
            wait = self.state["units"][f"{self.ADVERTISER_ID}:{promotion_id}"]["qr_wait"]
            self.assertEqual(wait.get("attempts", 0), 0)
        self.assertEqual(self.state["preview_queue"][self.ADVERTISER_ID]["waiting"], 2)

        self.scan(301)
        self.dependencies["open_preview_in_new_tab"].assert_called_once()
        self.responses[self.WAITING_UNIT_ID] = self.READY_QR
        self.dependencies["open_preview_in_new_tab"].side_effect = self.open_preview_tab
        self.scan(360)
        self.assertIn(("close_unit", self.WAITING_UNIT_ID), self.actions)
        self.assertEqual(self.opened_units(), [later_unit])

    def test_accounts_sharing_a_browser_use_one_fifo_and_other_browsers_keep_their_own_slots(self):
        shared = ("101", "102")
        accounts = [
            {
                "id": str(port), "name": str(port), "chrome_debug_port": port,
                "chrome_profile_dir": "test-profile", "token_file": "test-token",
                "advertiser_ids": advertisers,
            }
            for port, advertisers in ((9401, shared), (9402, ["103"]), (9403, ["104"]))
        ]
        units_by_advertiser = {"102": ["290"]}

        def list_account(_cdp, advertiser_id, _page, _size):
            ads = [
                {"promotion_id": unit, "ad_opt_status": 0}
                for unit in units_by_advertiser.get(advertiser_id, ())
            ]
            return {"ok": True, "data": {"code": 0, "data": {"ads": ads}}}

        def scan_cycle(elapsed):
            with patch.object(monitor.time, "time", return_value=self.START_TIME + elapsed):
                return monitor.run_cycle_sequential({"auto_preview_enabled": True}, self.state, accounts)

        self.dependencies["list_units"].side_effect = list_account
        self.enterContext(patch.object(
            monitor, "ensure_chrome", side_effect=lambda config, _advertiser_id: config["chrome_debug_port"],
        ))
        scan_cycle(0)
        units_by_advertiser.update({
            "101": ["201", "202", "203"], "103": ["301", "302", "303"], "104": ["401", "402", "403"],
        })
        scan_cycle(60)
        units_by_advertiser["102"].append("291")
        scan_cycle(90)

        scan_cycle(390)
        self.assertEqual(self.preview_launches(), [
            (9401, "102", "290"), (9401, "101", "201"), (9401, "101", "202"),
            (9402, "103", "301"), (9402, "103", "302"), (9402, "103", "303"),
            (9403, "104", "401"), (9403, "104", "402"), (9403, "104", "403"),
        ])
        self.assertEqual(self.state["preview_queue"]["101"]["active"], 2)
        self.assertEqual(self.state["preview_queue"]["102"]["active"], 1)

        self.state = json.loads(json.dumps(self.state))
        self.responses["290"] = self.READY_QR
        self.actions.clear()
        scan_cycle(391)
        self.assertEqual(self.opened_units(), ["203"])
        self.assertEqual(self.preview_launches()[-1], (9401, "101", "203"))
        self.assertLess(self.actions.index(("close_tab", "290")), self.actions.index(("open_tab", "203")))
        self.assertEqual(self.state["preview_queue"]["102"]["waiting"], 1)

    def test_a_browser_counts_blocked_tabs_and_reserves_a_slot_while_creating_a_tab(self):
        port = 9401
        other_advertiser = "102"
        with patch.object(monitor.time, "time", return_value=self.START_TIME):
            for advertiser_id, unit in ((self.ADVERTISER_ID, "209"), (other_advertiser, "210")):
                tab = {"target_id": unit, "marker": f"preview-{unit}"}
                monitor.record_blocked_preview_tab(self.state, advertiser_id, port, tab, unit)

        def open_while_scheduling(port, advertiser_id, promotion_id, *, existing_targets, on_created):
            self.assertEqual(existing_targets, {"209", "210"})
            monitor.start_queued_previews(self.state, port, {
                other_advertiser: {"211": {"queued_at": self.START_TIME}},
            })
            return self.open_preview_tab(
                port, advertiser_id, promotion_id, existing_targets=existing_targets, on_created=on_created,
            )

        self.dependencies["open_preview_in_new_tab"].side_effect = open_while_scheduling
        self.scan(0)
        self.scan(300)
        self.assertEqual(self.preview_launches(), [(port, self.ADVERTISER_ID, self.WAITING_UNIT_ID)])
        self.assertEqual(len(self.state["active_preview_tabs"]) + len(self.state["blocked_preview_tabs"]), 3)

    def test_blocked_preview_is_retried_on_its_original_browser_after_account_moves(self):
        original_port = 9401
        tab = {"target_id": "old-tab", "marker": "old-preview"}
        task_key = f"{self.ADVERTISER_ID}:{self.WAITING_UNIT_ID}"
        self.state["active_preview_tabs"] = {task_key: {
            "advertiser_id": self.ADVERTISER_ID, "promotion_id": self.WAITING_UNIT_ID,
            "port": original_port, "tab": tab, "close_at": self.START_TIME + 300,
        }}
        accounts = [{"advertiser_ids": [self.ADVERTISER_ID], "chrome_debug_port": 9402}]
        browser_close = self.dependencies["close_preview_tab"]
        browser_close.side_effect = [False, True]

        with patch.object(monitor.time, "time", return_value=self.START_TIME):
            monitor.reconcile_preview_accounts(self.state, accounts)
        self.assertNotIn(task_key, self.state["active_preview_tabs"])
        self.state = json.loads(json.dumps(self.state))
        blocked_key = f"{original_port}:old-tab"
        self.assertIn(blocked_key, self.state["blocked_preview_tabs"])
        self.assertEqual(browser_close.call_args.args, (original_port, self.ADVERTISER_ID, tab))

        retry_at = self.state["blocked_preview_tabs"][blocked_key]["retry_at"]
        with patch.object(monitor.time, "time", return_value=retry_at):
            monitor.retry_blocked_preview_tabs(self.state, 9402)
            browser_close.assert_called_once()
            monitor.retry_blocked_preview_tabs(self.state, original_port)
        self.assertNotIn(blocked_key, self.state["blocked_preview_tabs"])
        self.assertEqual(browser_close.call_count, 2)
        self.assertEqual(browser_close.call_args.args, (original_port, self.ADVERTISER_ID, tab))

    def test_detection_only_options_do_not_open_preview(self):
        for option in ("once", "no_close", "dry_run"):
            with self.subTest(option=option):
                self.state = {"units": {}}
                self.scan(0, **{option: True})
                self.scan(300, **{option: True})
                self.dependencies["open_preview_in_new_tab"].assert_not_called()
