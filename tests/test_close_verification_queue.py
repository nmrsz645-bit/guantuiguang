import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class CloseVerificationQueueTests(unittest.TestCase):
    ADVERTISER_ID = "101"
    UNIT = "501"
    KEY = f"{ADVERTISER_ID}:{UNIT}"
    READY_QR = {"ok": True, "data": {"code": 0, "data": {"preview_url": "https://example.invalid/qr"}}}
    PENDING_QR = {"ok": True, "data": {"code": 0, "data": {}}}
    ACCEPTED = {"code": 0, "data": {"promotion_ids": [501], "errors": []}}

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.deps = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT, list_units=DEFAULT, preview_info=DEFAULT, close_unit_open_api=DEFAULT, log=DEFAULT,
            DATA_DIR=folder, STATE_FILE=folder / "state.json", STATE_SAVE_PENDING=threading.Event(),
        ))
        self.deps["Cdp"].return_value.__enter__.return_value.target_id = None
        self.deps["preview_info"].return_value = self.READY_QR
        self.deps["close_unit_open_api"].return_value = self.ACCEPTED
        self.state = {}
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0})

    def set_rows(self, *rows):
        self.deps["list_units"].return_value = {"ok": True, "data": {"code": 0, "data": {"ads": list(rows)}}}

    def scan(self, elapsed=0, *, config=None, **kwargs):
        with patch.object(monitor.time, "time", return_value=1_700_000_000 + elapsed):
            return monitor.scan_advertiser(config or {}, self.state, 9401, self.ADVERTISER_ID, **kwargs)

    def unit_state(self):
        return self.state["units"][self.KEY]

    def test_accepted_close_remains_pending_across_restart_and_missing_or_unclear_list_status(self):
        result = self.scan()
        self.assertEqual(result["closed_count"], 1)
        self.assertEqual(result["verified_close_count"], 0)
        self.assertNotIn("closed_at", self.unit_state())
        self.state = monitor.load_state()
        self.assertEqual(self.unit_state()["close_verification"]["outcome"], "accepted")
        self.assertEqual(self.unit_state()["last_close_result"], self.ACCEPTED)

        self.deps["list_units"].return_value = {"ok": False, "status": 503}
        self.assertEqual(self.scan(35)["verified_close_count"], 0)
        self.set_rows()
        self.assertEqual(self.scan(60)["verified_close_count"], 0)
        self.set_rows({"promotion_id": self.UNIT})
        self.assertEqual(self.scan(90)["verified_close_count"], 0)
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0, "project_status_name": "已暂停"})
        self.assertEqual(self.scan(100)["verified_close_count"], 0)
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0, "promotion_status_name": "已暂停"})
        self.assertEqual(self.scan(110)["verified_close_count"], 0)
        self.assertIn("close_verification", self.unit_state())

        self.set_rows({"promotion_id": self.UNIT, "promotion_status_name": "已暂停"})
        self.assertEqual(self.scan(120)["verified_close_count"], 1)
        self.assertNotIn("close_verification", self.unit_state())
        self.assertIn("closed_at", monitor.load_state()["units"][self.KEY])
        self.deps["close_unit_open_api"].assert_called_once()

    def test_still_open_unit_requires_a_fresh_qr_and_all_original_close_guards(self):
        self.scan()
        self.deps["preview_info"].return_value = self.PENDING_QR
        self.assertEqual(self.scan(15)["closed_count"], 0)
        self.deps["preview_info"].return_value = self.READY_QR
        self.assertEqual(self.scan(25, config={"dry_run": True})["closed_count"], 0)
        self.assertEqual(self.scan(35, no_close=True)["closed_count"], 0)
        self.deps["close_unit_open_api"].assert_called_once()

        self.assertEqual(self.scan(45)["closed_count"], 1)
        self.assertEqual(self.unit_state()["close_verification"]["attempts"], 2)
        self.assertEqual(self.deps["close_unit_open_api"].call_count, 2)
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 1})
        self.assertEqual(self.scan(46)["verified_close_count"], 1)

        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0})
        self.assertEqual(self.scan(47)["closed_count"], 1)
        self.assertEqual(self.unit_state()["close_verification"]["attempts"], 1)

    def test_timeout_or_response_exception_does_not_replay_an_already_disabled_unit(self):
        for reply in ({"code": "network_error"}, TimeoutError("fixture lost response")):
            with self.subTest(reply=reply):
                self.state = {}
                self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0})
                close = self.deps["close_unit_open_api"]
                close.reset_mock()
                close.side_effect = [reply]

                self.assertEqual(self.scan()["closed_count"], 0)
                self.state = monitor.load_state()
                self.assertEqual(self.unit_state()["close_verification"]["outcome"], "unconfirmed")
                self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 1})
                self.assertEqual(self.scan(20)["verified_close_count"], 1)
                close.assert_called_once()

    def test_actual_off_switch_wins_over_lagging_status_text_for_a_pending_close(self):
        self.scan()
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 1, "promotion_status_name": "投放中"})
        self.assertEqual(self.scan(15)["verified_close_count"], 1)
        self.assertEqual(self.scan(45)["closed_count"], 0)
        self.deps["close_unit_open_api"].assert_called_once()
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 0, "promotion_status_name": "投放中"})
        self.assertEqual(self.scan(60)["closed_count"], 1)

    def test_shared_recovery_scan_does_not_resend_a_close_during_the_same_cycle(self):
        attempted = set()
        self.scan(attempted_closes=attempted)
        self.assertEqual(self.scan(90, attempted_closes=attempted)["closed_count"], 0)
        self.deps["close_unit_open_api"].assert_called_once()
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 1})
        self.assertEqual(self.scan(100, attempted_closes=attempted)["verified_close_count"], 1)

    def test_repeated_reclose_delays_are_bounded(self):
        for elapsed in (0, 10, 40, 100, 220):
            self.assertEqual(self.scan(elapsed)["closed_count"], 1)
            self.assertEqual(self.scan(elapsed + 1)["closed_count"], 0)
        pending = self.unit_state()["close_verification"]
        self.assertEqual(pending["attempts"], 5)
        self.assertEqual(pending["retry_after"], 1_700_000_340)
        self.assertEqual(self.scan(339)["closed_count"], 0)
        self.assertEqual(self.scan(340)["closed_count"], 1)

    def test_request_in_flight_is_recovered_from_its_saved_checkpoint(self):
        close = self.deps["close_unit_open_api"]
        close.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.scan()
        self.state = monitor.load_state()
        self.assertEqual(self.unit_state()["close_verification"]["outcome"], "awaiting_response")
        self.set_rows({"promotion_id": self.UNIT, "ad_opt_status": 1})
        self.assertEqual(self.scan(25)["verified_close_count"], 1)
        close.assert_called_once()

    def test_cannot_start_a_request_if_the_checkpoint_cannot_be_saved(self):
        with patch.object(monitor, "save_state", return_value=False):
            self.assertEqual(self.scan()["closed_count"], 0)
        self.assertNotIn("close_verification", self.unit_state())
        self.deps["close_unit_open_api"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
