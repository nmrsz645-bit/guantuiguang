import sys
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class PreviewRequestTests(unittest.TestCase):
    def test_qr_request_sets_both_browser_and_devtools_timeouts(self):
        browser = monitor.Cdp(9401, "101")
        response = {"ok": True, "status": 200, "data": {}}
        with patch.object(browser, "eval", return_value=response) as evaluate:
            self.assertIs(monitor.preview_info(browser, "101", "501", "501"), response)

        evaluate.assert_called_once()
        self.assertEqual(evaluate.call_args.kwargs["timeout"], 10)
        expression = evaluate.call_args.args[0]
        self.assertRegex(expression, r"\bAbortController\b|\bAbortSignal\.timeout\b")


class MonitorScanTests(unittest.TestCase):
    PORT = 9401
    ACCOUNT_ID = "101"
    SLOW_UNIT_ID = "501"
    READY_UNIT_ID = "502"
    READY_QR = {
        "ok": True,
        "status": 200,
        "data": {"code": 0, "data": {"preview_url": "https://example.invalid/qr"}},
    }
    PENDING_QR = {"ok": True, "status": 200, "data": {"code": 0, "data": {}}}

    def setUp(self):
        self.state = {}
        self.deps = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT,
            ensure_chrome=DEFAULT,
            list_units=DEFAULT,
            preview_info=DEFAULT,
            close_unit_open_api=DEFAULT,
            monitor_stopping=DEFAULT,
            rebuild_account_listing=DEFAULT,
            restart_chrome=DEFAULT,
            save_state=DEFAULT,
            log=DEFAULT,
            STATE_SAVE_PENDING=DEFAULT,
        ))
        self.browser = self.deps["Cdp"].return_value.__enter__.return_value
        self.browser.target_id = None
        self.deps["ensure_chrome"].return_value = self.PORT
        self.deps["monitor_stopping"].return_value = False
        self.deps["rebuild_account_listing"].return_value = False
        self.deps["save_state"].return_value = True
        self.deps["STATE_SAVE_PENDING"].is_set.return_value = False
        self.deps["list_units"].return_value = {
            "ok": True,
            "status": 200,
            "data": {"code": 0, "data": {"ads": [
                {"promotion_id": self.SLOW_UNIT_ID, "ad_opt_status": 0},
                {"promotion_id": self.READY_UNIT_ID, "ad_opt_status": 0},
            ]}},
        }
        self.deps["preview_info"].side_effect = self.read_preview
        self.deps["close_unit_open_api"].return_value = self.confirmed_response(self.READY_UNIT_ID)

    def read_preview(self, _browser, _advertiser_id, promotion_id, _auto_ad_id):
        if promotion_id == self.SLOW_UNIT_ID:
            raise monitor.BrowserCommandTimeout("fixture QR lookup timed out")
        return self.READY_QR

    def confirmed_response(self, promotion_id):
        return {"code": 0, "data": {"promotion_ids": [int(promotion_id)], "errors": []}}

    def scan(self, config=None, **kwargs):
        return monitor.scan_advertiser(config or {}, self.state, self.PORT, self.ACCOUNT_ID, **kwargs)

    def test_a_slow_qr_does_not_block_the_next_ready_unit_when_chrome_responds(self):
        self.browser.eval.return_value = 1

        result = self.scan()

        self.browser.eval.assert_called_once_with("1", timeout=3)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["closed_count"], 1)
        self.deps["close_unit_open_api"].assert_called_once_with(
            {}, self.ACCOUNT_ID, self.READY_UNIT_ID,
        )

    def test_unresponsive_browser_reaches_the_existing_recovery_without_scanning_every_unit(self):
        self.browser.eval.side_effect = monitor.BrowserCommandTimeout("fixture Chrome probe timed out")
        recovery = monitor.BrowserTimeoutRecovery()
        account = {
            "id": "test",
            "name": "test",
            "advertiser_ids": [self.ACCOUNT_ID],
            "chrome_debug_port": self.PORT,
            "chrome_profile_dir": "chrome-profiles/test",
            "token_file": "tokens/test.json",
        }

        for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD - 1):
            monitor.run_cycle({}, self.state, [account], recovery=recovery)
            self.deps["restart_chrome"].assert_not_called()
        monitor.run_cycle({}, self.state, [account], recovery=recovery)

        self.deps["restart_chrome"].assert_called_once()
        self.assertEqual(
            [request.args[2] for request in self.deps["preview_info"].call_args_list],
            [self.SLOW_UNIT_ID] * (monitor.CHROME_TIMEOUT_RESTART_THRESHOLD + 1),
        )
        self.deps["close_unit_open_api"].assert_not_called()

    def test_only_the_requested_unit_can_be_confirmed_closed(self):
        self.deps["preview_info"].side_effect = None
        self.deps["preview_info"].return_value = self.READY_QR
        for unconfirmed in (
            {
                "code": 0,
                "data": {
                    "promotion_ids": [],
                    "errors": [{"promotion_id": self.SLOW_UNIT_ID, "message": "fixture rejected"}],
                },
            },
            self.confirmed_response("999"),
            {"code": 0, "data": {}},
            {
                "code": 0,
                "data": {
                    "promotion_ids": [self.SLOW_UNIT_ID],
                    "errors": [{"promotion_id": self.SLOW_UNIT_ID, "message": "fixture rejected"}],
                },
            },
        ):
            with self.subTest(response=unconfirmed):
                self.state = {}
                close = self.deps["close_unit_open_api"]
                close.reset_mock()
                close.side_effect = [unconfirmed, self.confirmed_response(self.READY_UNIT_ID)]

                result = self.scan()

                rejected = self.state["units"][f"{self.ACCOUNT_ID}:{self.SLOW_UNIT_ID}"]
                confirmed = self.state["units"][f"{self.ACCOUNT_ID}:{self.READY_UNIT_ID}"]
                self.assertNotIn("closed_at", rejected)
                self.assertNotIn("closed_at", confirmed)
                self.assertEqual(confirmed["close_verification"]["outcome"], "accepted")
                self.assertEqual(result["errors"], 1)
                self.assertEqual(result["closed_count"], 1)
                self.assertEqual(close.call_count, 2)

    def test_pending_or_unavailable_qr_never_requests_a_close(self):
        self.deps["preview_info"].side_effect = [
            self.PENDING_QR,
            {"ok": False, "status": 503, "data": {"code": 503}},
        ]

        result = self.scan()

        self.assertEqual(result["open_count"], 2)
        self.assertEqual(result["qr_ready_count"], 0)
        self.assertEqual(result["closed_count"], 0)
        self.deps["close_unit_open_api"].assert_not_called()

    def test_detection_only_modes_do_not_close_units_with_ready_qrs(self):
        self.deps["preview_info"].side_effect = None
        self.deps["preview_info"].return_value = self.READY_QR

        for config, options in (({"dry_run": True}, {}), ({}, {"no_close": True})):
            with self.subTest(config=config, options=options):
                result = self.scan(config, **options)

                self.assertEqual(result["qr_ready_count"], 2)
                self.assertEqual(result["closed_count"], 0)
                self.deps["close_unit_open_api"].assert_not_called()


class ScanIntervalTests(unittest.TestCase):
    def test_wait_accounts_for_scan_duration_and_keeps_a_short_pause(self):
        for interval, elapsed, expected in ((40, 51, 10), (80, 51, 29), (5, 6, 5)):
            with self.subTest(interval=interval, elapsed=elapsed):
                self.assertEqual(monitor.cycle_wait_seconds(interval, elapsed), expected)


if __name__ == "__main__":
    unittest.main()
