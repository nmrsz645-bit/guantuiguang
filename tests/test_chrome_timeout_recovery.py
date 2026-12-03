import sys
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class BrowserCommandTests(unittest.TestCase):
    def test_chrome_websocket_receive_timeout_uses_the_recovery_exception(self):
        client = monitor.Cdp(9401, "101")
        client.ws = Mock()
        client.ws.recv.side_effect = monitor.websocket.WebSocketTimeoutException("mock receive timeout")

        with self.assertRaises(monitor.BrowserCommandTimeout):
            client.command("Runtime.evaluate", {})


class BrowserRestartTests(unittest.TestCase):
    def test_stopped_browser_releases_preview_for_retry_even_if_relaunch_fails(self):
        config = {"chrome_debug_port": 9401, "chrome_profile_dir": "chrome-profiles/account"}
        interrupted_wait = {"since": 1000, "previewed": True}
        other_wait = {"since": 2000, "previewed": True}
        interrupted_preview = {"advertiser_id": "101", "promotion_id": "501", "port": 9401, "close_at": 1600}
        other_preview = {"advertiser_id": "201", "promotion_id": "601", "port": 9402, "close_at": 2600}
        state = {
            "units": {"101:501": {"qr_wait": interrupted_wait}, "201:601": {"qr_wait": other_wait}},
            "active_preview_tabs": {"101:501": interrupted_preview, "201:601": other_preview},
        }
        with (
            patch.object(monitor, "monitor_stopping", return_value=False),
            patch.object(monitor, "stop_dedicated_chrome") as stop,
            patch.object(monitor, "ensure_chrome", side_effect=RuntimeError("mock launch failure")) as launch,
            patch.object(monitor, "save_state"),
            patch.object(monitor, "_listing_refresh_times", {}),
        ):
            with self.assertRaisesRegex(RuntimeError, "mock launch failure"):
                monitor.restart_chrome(config, state, ["101"])

        stop.assert_called_once_with(9401, monitor.ROOT / "chrome-profiles/account")
        launch.assert_called_once_with(config, "101")
        self.assertEqual(interrupted_wait, {"since": 1000})
        self.assertEqual(interrupted_preview["close_at"], 0)
        self.assertEqual(other_wait, {"since": 2000, "previewed": True})
        self.assertEqual(other_preview["close_at"], 2600)


class BrowserTimeoutRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.recovery = monitor.BrowserTimeoutRecovery()
        self.state = {}
        self.deps = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT,
            ensure_chrome=DEFAULT,
            refresh_listing_if_due=DEFAULT,
            list_units=DEFAULT,
            preview_info=DEFAULT,
            close_unit_open_api=DEFAULT,
            monitor_stopping=DEFAULT,
            rebuild_account_listing=DEFAULT,
            restart_chrome=DEFAULT,
            save_state=DEFAULT,
            log=DEFAULT,
        ))
        self.deps["ensure_chrome"].side_effect = lambda config, _: config["chrome_debug_port"]
        self.deps["monitor_stopping"].return_value = False
        self.deps["rebuild_account_listing"].return_value = False
        self.deps["save_state"].return_value = True
        self.deps["restart_chrome"].return_value = 9401
        self.deps["close_unit_open_api"].return_value = {
            "code": 0, "data": {"promotion_ids": [501], "errors": []},
        }
        self.deps["preview_info"].return_value = {
            "ok": True, "status": 200,
            "data": {"code": 0, "data": {"preview_url": "https://example.invalid/qr"}},
        }
        self.deps["list_units"].side_effect = self.read_list
        self.responses = {}

    def read_list(self, _cdp, advertiser_id, _page, _page_size):
        response = self.responses.get(advertiser_id, [])
        if isinstance(response, Exception):
            raise response
        return {"ok": True, "status": 200, "data": {"code": 0, "data": {"ads": response}}}

    def account(self, account_id, port, *advertisers):
        return {
            "id": account_id,
            "name": account_id,
            "advertiser_ids": list(advertisers),
            "chrome_debug_port": port,
            "chrome_profile_dir": f"chrome-profiles/{account_id}",
            "token_file": f"tokens/{account_id}.json",
        }

    def run_round(self, *accounts, once=False):
        return monitor.run_cycle(
            {}, self.state, accounts, once=once, recovery=self.recovery,
        )

    def set_list_timeout(self, *advertisers):
        for advertiser_id in advertisers:
            self.responses[advertiser_id] = monitor.BrowserCommandTimeout("mock list read timed out")

    def test_reopens_only_the_unresponsive_browser_after_three_rounds_and_closes_next_round(self):
        stuck = self.account("stuck", 9401, "101", "102")
        healthy = self.account("healthy", 9402, "201")
        self.set_list_timeout("101", "102")
        for _ in range(2):
            self.run_round(stuck, healthy)
            self.deps["restart_chrome"].assert_not_called()

        self.run_round(stuck, healthy)

        self.deps["restart_chrome"].assert_called_once()
        args = self.deps["restart_chrome"].call_args.args
        self.assertEqual(args[0]["chrome_debug_port"], 9401)
        self.assertEqual(args[0]["chrome_profile_dir"], "chrome-profiles/stuck")
        self.assertIs(args[1], self.state)
        self.assertEqual(args[2], ["101", "102"])

        self.responses = {"101": [{"promotion_id": "501", "ad_opt_status": 0}]}
        results = self.run_round(stuck, healthy)

        self.deps["restart_chrome"].assert_called_once()
        self.deps["close_unit_open_api"].assert_called_once()
        self.assertEqual(self.deps["close_unit_open_api"].call_args.args[1:], ("101", "501"))
        self.assertEqual(sum(item["closed_count"] for item in results), 1)

    def test_healthy_advertiser_does_not_hide_timeouts_for_its_browser_peer(self):
        account = self.account("shared", 9401, "101", "102")
        self.set_list_timeout("102")
        for _ in range(2):
            self.run_round(account)
            self.deps["restart_chrome"].assert_not_called()

        results = self.run_round(account)
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(item["errors"] for item in results), 1)
        self.deps["restart_chrome"].assert_called_once()

    def test_a_successful_list_response_breaks_a_timeout_streak(self):
        account = self.account("account", 9401, "101")
        self.set_list_timeout("101")
        for _ in range(2):
            self.run_round(account)

        self.responses.clear()
        self.run_round(account)

        self.set_list_timeout("101")
        for _ in range(2):
            self.run_round(account)
            self.deps["restart_chrome"].assert_not_called()

        self.run_round(account)
        self.deps["restart_chrome"].assert_called_once()

    def test_preview_only_timeouts_do_not_trigger_browser_restart(self):
        account = self.account("account", 9401, "101")
        self.responses = {"101": [{"promotion_id": "501", "ad_opt_status": 0}]}
        self.deps["preview_info"].side_effect = monitor.BrowserCommandTimeout("mock QR lookup timed out")
        for _ in range(3):
            self.run_round(account)

        self.deps["preview_info"].assert_called()
        self.deps["restart_chrome"].assert_not_called()
        self.deps["close_unit_open_api"].assert_not_called()

    def test_restart_failures_are_rate_limited_and_scanning_continues_after_the_limit(self):
        account = self.account("account", 9401, "101")
        self.set_list_timeout("101")
        restart = self.deps["restart_chrome"]
        restart.side_effect = RuntimeError("mock restart failure")

        with patch.object(monitor.time, "monotonic", return_value=1000) as clock:
            for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
                self.run_round(account)
            self.assertEqual(restart.call_count, 1)

            for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
                self.run_round(account)
            self.assertEqual(restart.call_count, 1)

            for attempt in range(2, monitor.CHROME_RESTART_MAX_ATTEMPTS + 1):
                clock.return_value += monitor.CHROME_RESTART_COOLDOWN_SECONDS + 1
                for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
                    self.run_round(account)
                self.assertEqual(restart.call_count, attempt)

            clock.return_value += monitor.CHROME_RESTART_COOLDOWN_SECONDS + 1
            for _ in range(monitor.CHROME_TIMEOUT_RESTART_THRESHOLD):
                self.run_round(account)
            self.assertEqual(restart.call_count, monitor.CHROME_RESTART_MAX_ATTEMPTS)

            self.responses.clear()
            results = self.run_round(account)
            self.assertEqual(results[0]["errors"], 0)

    def test_once_never_restarts_browser(self):
        account = self.account("account", 9401, "101")
        self.set_list_timeout("101")
        for _ in range(3):
            self.run_round(account, once=True)

        self.deps["restart_chrome"].assert_not_called()
