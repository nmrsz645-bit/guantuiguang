import sys
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class UnattendedRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.recovery = monitor.BrowserTimeoutRecovery()
        self.state = {}
        self.dependencies = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT,
            ensure_chrome=DEFAULT,
            refresh_listing_if_due=DEFAULT,
            list_units=DEFAULT,
            preview_info=DEFAULT,
            close_unit_open_api=DEFAULT,
            STATE_SAVE_PENDING=DEFAULT,
            monitor_stopping=DEFAULT,
            rebuild_account_listing=DEFAULT,
            restart_chrome=DEFAULT,
            save_state=DEFAULT,
            log=DEFAULT,
        ))
        self.dependencies["ensure_chrome"].side_effect = lambda config, _: config["chrome_debug_port"]
        self.dependencies["monitor_stopping"].return_value = False
        self.dependencies["STATE_SAVE_PENDING"].is_set.return_value = False
        self.dependencies["save_state"].return_value = True
        self.dependencies["list_units"].side_effect = self.read_list_after_recovery
        self.dependencies["preview_info"].return_value = {
            "ok": True, "status": 200,
            "data": {"code": 0, "data": {"preview_url": "https://example.invalid/fixture"}},
        }
        self.dependencies["close_unit_open_api"].side_effect = lambda _config, _account_id, unit_id: {
            "code": 0, "data": {"promotion_ids": [int(unit_id)], "errors": []},
        }
        self.dependencies["restart_chrome"].return_value = 9401
        self.page_replaced = False
        self.rebuilt_page_works = True
        self.browser_reopened = False
        self.account = {
            "id": "fixture", "name": "fixture", "advertiser_ids": ["101", "102"],
            "chrome_debug_port": 9401, "chrome_profile_dir": "chrome-profiles/fixture",
            "token_file": "tokens/fixture.json",
        }

    def run_round(self, *, no_close=False):
        return monitor.run_cycle({}, self.state, [self.account], no_close=no_close, recovery=self.recovery)

    @staticmethod
    def ads(*ids):
        return {
            "ok": True, "status": 200,
            "data": {"code": 0, "data": {"ads": [
                {"promotion_id": unit_id, "ad_opt_status": 0} for unit_id in ids
            ]}},
        }

    def count_list_reads(self, advertiser_id):
        return sum(
            request.args[1] == advertiser_id
            for request in self.dependencies["list_units"].call_args_list
        )

    def read_list_after_recovery(self, _cdp, advertiser_id, _page, _page_size):
        if advertiser_id == "102":
            return self.ads()
        if not (self.browser_reopened or (self.page_replaced and self.rebuilt_page_works)):
            raise monitor.BrowserCommandTimeout("fixture stuck listing")
        return self.ads("501")

    def rebuild_listing(self, *_args, **_kwargs):
        self.page_replaced = True
        return True

    def restart_browser(self, *_args):
        self.browser_reopened = True
        return 9401

    def test_rebuilt_page_is_rescanned_immediately_without_restarting_other_accounts(self):
        self.dependencies["rebuild_account_listing"].side_effect = self.rebuild_listing

        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            self.run_round()
            self.dependencies["rebuild_account_listing"].assert_not_called()
        result = self.run_round()

        self.assertEqual(sum(item.get("closed_count", 0) for item in result), 1)
        self.assertEqual(self.count_list_reads("101"), monitor.CHROME_TIMEOUT_RESTART_THRESHOLD + 1)
        self.assertEqual(self.count_list_reads("102"), monitor.CHROME_TIMEOUT_RESTART_THRESHOLD)
        self.dependencies["rebuild_account_listing"].assert_called_once()
        self.assertEqual(self.dependencies["rebuild_account_listing"].call_args.args[:2], (9401, "101"))
        self.dependencies["restart_chrome"].assert_not_called()
        self.assertEqual(self.dependencies["close_unit_open_api"].call_args.args[1:], ("101", "501"))

    def test_failed_replacement_restarts_the_browser_and_rescans_in_the_same_round(self):
        self.dependencies["rebuild_account_listing"].return_value = False
        self.dependencies["restart_chrome"].side_effect = self.restart_browser
        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            self.run_round()
        result = self.run_round()

        self.dependencies["rebuild_account_listing"].assert_called_once()
        self.dependencies["restart_chrome"].assert_called_once()
        restart_args = self.dependencies["restart_chrome"].call_args.args
        self.assertEqual(restart_args[0]["chrome_debug_port"], 9401)
        self.assertIs(restart_args[1], self.state)
        self.assertEqual(restart_args[2], ["101", "102"])
        self.assertEqual(self.count_list_reads("102"), monitor.CHROME_TIMEOUT_RESTART_THRESHOLD)
        self.assertEqual(sum(item.get("closed_count", 0) for item in result), 1)
        self.dependencies["close_unit_open_api"].assert_called_once()

    def test_unavailable_browser_at_startup_is_reopened_and_scanned_without_an_extra_round(self):
        def ensure_chrome(config, _advertiser_id):
            if not self.browser_reopened:
                raise monitor.BrowserUnavailable("fixture debugging interface unavailable")
            return config["chrome_debug_port"]

        self.dependencies["ensure_chrome"].side_effect = ensure_chrome
        self.dependencies["rebuild_account_listing"].return_value = False
        self.dependencies["restart_chrome"].side_effect = self.restart_browser
        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            self.run_round()
        self.dependencies["list_units"].assert_not_called()
        self.dependencies["restart_chrome"].assert_not_called()

        results = self.run_round()

        self.dependencies["rebuild_account_listing"].assert_called_once()
        self.dependencies["restart_chrome"].assert_called_once()
        self.assertEqual(self.count_list_reads("101"), 1)
        self.assertEqual(self.count_list_reads("102"), 1)
        self.assertEqual(sum(item.get("closed_count", 0) for item in results), 1)

    def test_unrelated_business_failure_does_not_latch_recovery_for_a_new_browser_incident(self):
        ready_unit = None

        def read_list(_cdp, advertiser_id, _page, _page_size):
            if advertiser_id == "102":
                return {"ok": True, "status": 200, "data": {"code": 12345, "message": "fixture business error"}}
            if not self.browser_reopened:
                raise monitor.BrowserCommandTimeout("fixture stuck listing")
            return self.ads(ready_unit)

        self.dependencies["list_units"].side_effect = read_list
        self.dependencies["rebuild_account_listing"].return_value = False
        self.dependencies["restart_chrome"].side_effect = self.restart_browser
        with (
            patch.object(monitor, "CHROME_RESTART_MAX_ATTEMPTS", 1),
            patch.object(monitor.time, "monotonic", return_value=1000),
        ):
            for ready_unit in ("501", "502"):
                self.browser_reopened = False
                for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
                    results = self.run_round()
                by_advertiser = {item["advertiser_id"]: item for item in results}
                self.assertEqual(by_advertiser["101"]["closed_count"], 1)
                self.assertEqual(by_advertiser["102"]["errors"], 1)

        self.assertEqual(self.dependencies["restart_chrome"].call_count, 2)
        requests = self.dependencies["close_unit_open_api"].call_args_list
        self.assertEqual([request.args[1:] for request in requests], [("101", "501"), ("101", "502")])

    def test_recovery_rescan_does_not_repeat_a_close_sent_before_the_timeout(self):
        allow_first_page = False

        def read_list(_cdp, advertiser_id, page, _page_size):
            if advertiser_id == "102":
                return self.ads()
            if not self.page_replaced and (not allow_first_page or page == 2):
                raise monitor.BrowserCommandTimeout("fixture interrupted scan")
            result = self.ads("501" if page == 1 else "502")
            result["data"]["data"]["pagination"] = {"total_page": 2}
            return result

        self.dependencies["list_units"].side_effect = read_list
        self.dependencies["rebuild_account_listing"].side_effect = self.rebuild_listing
        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            self.run_round()
        allow_first_page = True
        self.run_round()

        self.dependencies["rebuild_account_listing"].assert_called_once()
        requests = self.dependencies["close_unit_open_api"].call_args_list
        self.assertEqual([request.args[1:] for request in requests], [("101", "501"), ("101", "502")])

    def test_replacement_page_that_cannot_read_the_list_falls_back_to_browser_restart(self):
        self.rebuilt_page_works = False
        self.dependencies["rebuild_account_listing"].side_effect = self.rebuild_listing
        self.dependencies["restart_chrome"].side_effect = self.restart_browser
        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            self.run_round()
        results = self.run_round()

        self.dependencies["rebuild_account_listing"].assert_called_once()
        self.dependencies["restart_chrome"].assert_called_once()
        self.assertEqual(self.count_list_reads("101"), monitor.CHROME_TIMEOUT_RESTART_THRESHOLD + 2)
        self.assertEqual(sum(item.get("closed_count", 0) for item in results), 1)

    def test_recovery_rescan_retains_the_detection_only_guard(self):
        self.dependencies["rebuild_account_listing"].side_effect = self.rebuild_listing
        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
            results = self.run_round(no_close=True)

        self.dependencies["rebuild_account_listing"].assert_called_once()
        self.dependencies["preview_info"].assert_called_once()
        self.assertEqual(self.dependencies["preview_info"].call_args.args[1:], ("101", "501", "501"))
        self.assertEqual(sum(item.get("qr_ready_count", 0) for item in results), 1)
        self.dependencies["close_unit_open_api"].assert_not_called()
