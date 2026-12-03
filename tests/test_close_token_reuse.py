import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class CloseTokenReuseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {"token_file": "account.json", "app_id": "mock-app", "app_secret": "mock-secret"}
        self.enterContext(patch.object(monitor, "ROOT", self.root))
        self.enterContext(patch.object(monitor, "_token_file_locks", {}))
        self.enterContext(patch.object(monitor, "_recent_token_refreshes", {}))
        self.enterContext(patch.object(monitor, "write_auth_status"))
        self.enterContext(patch.object(monitor, "log"))
        self.clock = self.enterContext(patch.object(monitor.time, "monotonic", return_value=1000))
        self.http = self.enterContext(patch.object(monitor, "http_json"))
        self.write_token(self.config, "previous-access", "previous-refresh")

    @staticmethod
    def response(access, refresh, **fields):
        return {"code": 0, "data": {"access_token": access, "refresh_token": refresh, **fields}}

    def write_token(self, config, access, refresh):
        token_path = self.root / config["token_file"]
        token_path.write_text(
            json.dumps({"token_response": self.response(access, refresh), "saved_at": "fixture"}),
            encoding="utf-8",
        )

    def requests_ending_in(self, suffix):
        return [call.kwargs for call in self.http.call_args_list if call.args[0].endswith(suffix)]

    def test_forty_units_reuse_one_refresh_and_close_the_same_forty_ids(self):
        def reply(url, *, body, **kwargs):
            if url.endswith("/refresh_token/"):
                return self.response("fresh-access", "fresh-refresh")
            return {"code": 0, "data": {"promotion_ids": [body["data"][0]["promotion_id"]], "errors": []}}

        self.http.side_effect = reply
        targets = range(500, 540)
        for promotion in targets:
            outcome = monitor.close_unit_open_api(self.config, "101", str(promotion))
            self.assertEqual(outcome["data"]["promotion_ids"], [promotion])

        self.assertEqual(len(self.requests_ending_in("/refresh_token/")), 1)
        closes = self.requests_ending_in("/status/update/")
        self.assertEqual([request["body"] for request in closes], [
            {"advertiser_id": 101, "data": [{"promotion_id": promotion, "opt_status": "DISABLE"}]}
            for promotion in targets
        ])
        self.assertTrue(all(request["headers"] == {"Access-Token": "fresh-access"} for request in closes))

    def test_expiry_and_reuse_window_both_limit_the_cache(self):
        for provided_ttl, deadline in ((3, 3), (900, 60)):
            with self.subTest(provided_ttl=provided_ttl):
                self.http.reset_mock()
                self.http.side_effect = [
                    self.response("fresh-access", "fresh-refresh", expires_in=provided_ttl),
                    self.response("later-access", "later-refresh"),
                ]
                self.write_token(self.config, "previous-access", "previous-refresh")
                self.clock.return_value = 1000
                self.assertEqual(monitor.refresh_token(self.config), "fresh-access")

                self.clock.return_value = 1000 + deadline - 1
                self.assertEqual(monitor.refresh_token(self.config), "fresh-access")
                self.clock.return_value = 1000 + deadline
                self.assertEqual(monitor.refresh_token(self.config), "later-access")
                self.assertEqual(len(self.requests_ending_in("/refresh_token/")), 2)

    def test_reimport_uses_current_refresh_credential_even_inside_the_cache_window(self):
        self.http.side_effect = [
            self.response("fresh-access", "fresh-refresh"),
            self.response("new-access", "new-refresh"),
        ]
        self.assertEqual(monitor.refresh_token(self.config), "fresh-access")
        self.write_token(self.config, "reimported-access", "reimported-refresh")
        self.assertEqual(monitor.refresh_token(self.config), "new-access")

        calls = self.requests_ending_in("/refresh_token/")
        self.assertEqual([call["body"]["refresh_token"] for call in calls], [
            "previous-refresh", "reimported-refresh",
        ])

    def test_in_flight_old_refresh_does_not_replace_a_reimported_credential(self):
        def reimport_while_refreshing(*args, **kwargs):
            self.write_token(self.config, "reimported-access", "reimported-refresh")
            return self.response("obsolete-access", "obsolete-refresh")

        self.http.side_effect = reimport_while_refreshing
        self.assertEqual(monitor.refresh_token(self.config), "reimported-access")
        self.assertEqual(monitor.token_data(self.root / self.config["token_file"])[0], "reimported-access")

    def test_failed_first_refresh_still_uses_that_files_existing_credential(self):
        success = {"code": 0}
        self.http.side_effect = [{"code": "network_error"}, success]
        self.assertEqual(monitor.close_unit_open_api(self.config, "101", "501"), success)
        requests = self.requests_ending_in("/status/update/")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["headers"], {"Access-Token": "previous-access"})

    def test_invalid_refresh_token_still_needs_authorization_before_any_close(self):
        self.http.return_value = {"code": 40103}
        with self.assertRaises(monitor.AuthRequired):
            monitor.close_unit_open_api(self.config, "101", "501")
        self.assertEqual(self.requests_ending_in("/status/update/"), [])

    def test_other_token_file_refreshes_while_first_file_is_waiting(self):
        other_config = {**self.config, "token_file": "other-account.json"}
        self.write_token(other_config, "other-access", "other-refresh")
        slow_entered = threading.Event()
        release_slow = threading.Event()

        def refresh(_url, *, body, **kwargs):
            if body["refresh_token"] == "previous-refresh":
                slow_entered.set()
                if not release_slow.wait(timeout=3):
                    raise AssertionError("First refresh was not released")
                return self.response("fresh-access", "fresh-refresh")
            return self.response("other-fresh-access", "other-fresh-refresh")

        self.http.side_effect = refresh
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(monitor.refresh_token, self.config)
            try:
                self.assertTrue(slow_entered.wait(timeout=2))
                parallel = pool.submit(monitor.refresh_token, other_config)
                self.assertEqual(parallel.result(timeout=2), "other-fresh-access")
            finally:
                release_slow.set()
            self.assertEqual(slow.result(timeout=2), "fresh-access")

    def test_definitive_token_rejection_retries_only_once_with_a_different_credential(self):
        rejected = {"code": "40105"}
        self.http.side_effect = [
            self.response("fresh-access", "fresh-refresh"), rejected,
            self.response("second-access", "second-refresh"), rejected,
        ]
        self.assertEqual(monitor.close_unit_open_api(self.config, "101", "501"), rejected)

        calls = self.requests_ending_in("/status/update/")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["body"], calls[1]["body"])
        self.assertEqual([call["headers"]["Access-Token"] for call in calls], ["fresh-access", "second-access"])

    def test_rejected_token_is_not_retried_if_refresh_cannot_replace_it(self):
        rejected = {"code": 40105}
        self.http.side_effect = [
            self.response("fresh-access", "fresh-refresh"), rejected, {"code": "network_error"},
        ]
        self.assertEqual(monitor.close_unit_open_api(self.config, "101", "501"), rejected)
        self.assertEqual(len(self.requests_ending_in("/status/update/")), 1)

    def test_ambiguous_or_other_business_failure_does_not_replay_close(self):
        for result in ({"code": "network_error"}, {"code": 40110}, {"code": 0, "data": {"errors": [501]}}):
            with self.subTest(result=result):
                self.http.reset_mock()
                self.write_token(self.config, "previous-access", "previous-refresh")
                self.http.side_effect = [self.response("fresh-access", "fresh-refresh"), result]
                self.assertEqual(monitor.close_unit_open_api(self.config, "101", "501"), result)
                self.assertEqual(len(self.requests_ending_in("/refresh_token/")), 1)
                self.assertEqual(len(self.requests_ending_in("/status/update/")), 1)


if __name__ == "__main__":
    unittest.main()
