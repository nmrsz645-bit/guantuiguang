import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class PreviewEvidenceIntegrationTests(unittest.TestCase):
    PORT = 9401
    ACCOUNT = "101"
    UNIT = "501"
    OTHER_UNIT = "502"
    AD = "601"
    START = 1_800_000_000
    TAB = {"target_id": "owned-tab", "marker": "guantuiguang-preview-" + "a" * 32}
    PENDING = {"ok": True, "status": 200, "data": {"code": 0, "data": {}}}
    READY = {
        "ok": True,
        "status": 200,
        "data": {"code": 0, "data": {"preview_url": "https://example.invalid/private-fixture"}},
    }

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = {"units": {}, "active_preview_tabs": {}}
        self.watches = {}
        self.open_real_tab = monitor.open_preview_in_new_tab
        self.dependencies = self.enterContext(patch.multiple(
            monitor,
            Cdp=DEFAULT,
            list_units=DEFAULT,
            preview_info=DEFAULT,
            close_preview_tab=DEFAULT,
            close_unit_preview=DEFAULT,
            close_unit_open_api=DEFAULT,
            open_preview_in_new_tab=DEFAULT,
            refresh_listing_if_due=DEFAULT,
            log=DEFAULT,
            DATA_DIR=folder,
            STATE_FILE=folder / "unit_state.json",
            STATE_SAVE_PENDING=threading.Event(),
            _preview_qr_watches=self.watches,
        ))
        self.dependencies["preview_info"].return_value = self.PENDING
        self.dependencies["close_preview_tab"].return_value = True
        self.dependencies["close_unit_preview"].return_value = "closed"
        self.dependencies["close_unit_open_api"].side_effect = lambda _config, _account, unit: {
            "code": 0, "data": {"promotion_ids": [unit], "errors": []},
        }
        self.set_open_units(self.UNIT)

    def set_open_units(self, *units):
        self.dependencies["list_units"].return_value = {
            "ok": True, "status": 200,
            "data": {"code": 0, "data": {"ads": [
                {"promotion_id": unit, "auto_ad_id": self.AD, "ad_opt_status": 0}
                for unit in units
            ]}},
        }

    def activate(self, *, unit=None, account=None, tab=None):
        unit = unit or self.UNIT
        account = account or self.ACCOUNT
        task = {
            "advertiser_id": account, "promotion_id": unit, "port": self.PORT,
            "tab": (tab or self.TAB).copy(),
            "close_at": self.START + monitor.PREVIEW_HOLD_SECONDS,
        }
        self.state["active_preview_tabs"][f"{account}:{unit}"] = task
        return task

    def scan(self, elapsed=0, *, config=None, **options):
        config = {"auto_preview_enabled": True, **(config or {})}
        with patch.object(monitor.time, "time", return_value=self.START + elapsed):
            return monitor.scan_advertiser(config, self.state, self.PORT, self.ACCOUNT, **options)

    def record_watch(self, *, key=None, ready=True):
        watch = Mock()
        watch.is_ready.return_value = ready
        if key is None:
            key = (self.PORT, self.ACCOUNT, self.UNIT, self.TAB["target_id"], self.TAB["marker"])
        self.watches[key] = watch
        return watch

    def test_normal_api_confirmation_still_closes_an_owned_preview_then_promotion(self):
        self.activate()
        events = []
        self.dependencies["preview_info"].return_value = self.READY
        self.dependencies["close_preview_tab"].side_effect = lambda *_args, **_kwargs: events.append("tab") or True
        self.dependencies["close_unit_open_api"].side_effect = lambda *_args: events.append("promotion") or {
            "code": 0, "data": {"promotion_ids": [self.UNIT], "errors": []},
        }

        result = self.scan()

        self.assertEqual(result["closed_count"], 1)
        self.assertEqual(events, ["tab", "promotion"])

    def test_promotion_does_not_advance_on_unrelated_active_preview_slots(self):
        self.activate(account="999")
        self.activate(unit=self.OTHER_UNIT)
        watch = self.record_watch()
        self.state["active_previews"] = {
            self.ACCOUNT: {"promotion_id": self.UNIT, "close_at": self.START + monitor.PREVIEW_HOLD_SECONDS},
        }

        result = self.scan()

        self.assertEqual(result["qr_ready_count"], 0)
        self.dependencies["close_unit_open_api"].assert_not_called()
        self.dependencies["close_preview_tab"].assert_not_called()
        self.dependencies["close_unit_preview"].assert_not_called()
        watch.is_ready.assert_not_called()

    def test_owned_web_receipt_completes_a_pending_poll_for_its_exact_unit(self):
        self.activate()
        watch = self.record_watch()
        self.set_open_units(self.UNIT, self.OTHER_UNIT)

        result = self.scan()

        self.assertEqual(result["closed_count"], 1)
        self.assertEqual(result["qr_ready_count"], 1)
        watch.is_ready.assert_called_once()
        self.dependencies["close_unit_open_api"].assert_called_once_with(
            {"auto_preview_enabled": True}, self.ACCOUNT, self.UNIT,
        )
        own = self.state["units"][f"{self.ACCOUNT}:{self.UNIT}"]
        other = self.state["units"][f"{self.ACCOUNT}:{self.OTHER_UNIT}"]
        self.assertTrue(own["last_preview_response"]["has_preview_url"])
        self.assertFalse(other["last_preview_response"]["has_preview_url"])
        self.assertNotIn("qr_ready_at", other)

    def test_queue_arms_receipt_watch_before_the_click_and_releases_it_after_close(self):
        watch = Mock()
        actions = []
        target = {"id": self.TAB["target_id"]}
        watch.start.side_effect = lambda: actions.append("start") or True
        watch.arm.side_effect = lambda: actions.append("arm")
        watch.is_ready.return_value = True
        watch.stop.side_effect = lambda: actions.append("stop")
        self.dependencies["Cdp"].return_value.__enter__.return_value.eval.return_value = True
        with (
            patch.object(monitor, "open_preview_in_new_tab", self.open_real_tab),
            patch.object(monitor, "create_preview_tab", return_value=self.TAB),
            patch.object(monitor, "lookup_preview_target", return_value=target),
            patch.object(monitor, "PreviewQrWatch", return_value=watch),
            patch.object(monitor, "open_unit_preview", side_effect=lambda *_args, **_kwargs: actions.append("click") or "opened"),
            patch.object(monitor.time, "time", return_value=self.START),
        ):
            candidates = {self.ACCOUNT: {self.UNIT: {"queued_at": self.START}}}
            monitor.start_queued_previews(self.state, self.PORT, candidates)

        self.assertEqual(actions, ["start", "arm", "click"])
        self.assertEqual(self.scan(elapsed=1)["closed_count"], 1)
        self.assertEqual(actions, ["start", "arm", "click", "stop"])
        self.assertFalse(self.watches)

    def test_owned_web_receipt_completes_a_poll_that_explicitly_timed_out(self):
        self.activate()
        self.record_watch()
        self.dependencies["preview_info"].return_value = {
            "ok": False, "status": None, "timed_out": True, "data": None,
        }

        result = self.scan()

        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["closed_count"], 1)

    def test_api_denial_cannot_be_overridden_by_a_web_receipt(self):
        self.activate()
        watch = self.record_watch()
        self.dependencies["preview_info"].return_value = {
            "ok": False, "status": 403, "data": {"code": 403},
        }

        result = self.scan()

        self.assertEqual(result["closed_count"], 0)
        self.assertEqual(result["qr_ready_count"], 0)
        self.dependencies["close_unit_open_api"].assert_not_called()
        watch.is_ready.assert_not_called()

    def test_evidence_from_a_different_port_account_unit_target_or_marker_does_not_count(self):
        exact = (self.PORT, self.ACCOUNT, self.UNIT, self.TAB["target_id"], self.TAB["marker"])
        for position, mismatch in enumerate((9402, "999", self.OTHER_UNIT, "other-tab", "other-marker")):
            with self.subTest(position=position):
                self.state = {"units": {}, "active_preview_tabs": {}}
                self.activate()
                self.watches.clear()
                other = exact[:position] + (mismatch,) + exact[position + 1:]
                watch = self.record_watch(key=other)

                result = self.scan()

                self.assertEqual(result["qr_ready_count"], 0)
                self.assertEqual(result["closed_count"], 0)
                watch.is_ready.assert_not_called()
        self.dependencies["close_unit_open_api"].assert_not_called()
        self.dependencies["close_preview_tab"].assert_not_called()

    def test_owned_tab_without_a_ready_receipt_remains_waiting(self):
        self.activate()
        watch = self.record_watch(ready=False)

        result = self.scan()

        self.assertEqual(result["closed_count"], 0)
        self.assertEqual(result["qr_ready_count"], 0)
        self.dependencies["close_unit_open_api"].assert_not_called()
        watch.is_ready.assert_called_once()

    def test_web_receipt_does_not_bypass_detection_only_modes(self):
        for config, options in (({"dry_run": True}, {}), ({}, {"no_close": True})):
            with self.subTest(config=config, options=options):
                self.state = {"units": {}, "active_preview_tabs": {}}
                self.activate()
                self.record_watch()

                result = self.scan(config=config, **options)

                self.assertEqual(result["closed_count"], 0)
        self.dependencies["close_unit_open_api"].assert_not_called()

    def test_cleanup_failure_still_holds_the_promotion_until_owned_tab_cleanup_succeeds(self):
        self.activate()
        self.record_watch()
        self.dependencies["close_preview_tab"].side_effect = [False, True]

        early = self.scan()
        self.assertEqual(early["qr_ready_count"], 1)
        self.assertEqual(early["closed_count"], 0)
        self.dependencies["close_unit_open_api"].assert_not_called()

        later = self.scan(elapsed=monitor.PREVIEW_TAB_CLOSE_RETRY_SECONDS + 1)

        self.assertEqual(later["closed_count"], 1)
        self.dependencies["close_unit_open_api"].assert_called_once()

    def test_temporary_lookup_obstruction_does_not_spend_the_failure_budget_or_block_next_item(self):
        waits = {
            self.UNIT: {"queued_at": self.START},
            self.OTHER_UNIT: {"queued_at": self.START + 1},
        }

        def open_tab(_port, _account, unit, *, on_created, **_options):
            if unit == self.UNIT:
                return "search_obscured", None
            self.assertTrue(on_created(self.TAB))
            return "opened", self.TAB

        opened = self.dependencies["open_preview_in_new_tab"]
        opened.side_effect = open_tab
        with patch.object(monitor.time, "time", return_value=self.START + 2):
            monitor.start_queued_previews(self.state, self.PORT, {self.ACCOUNT: waits})

        self.assertEqual([call.args[2] for call in opened.call_args_list], [self.UNIT, self.OTHER_UNIT])
        self.assertEqual(waits[self.UNIT].get("attempts", 0), 0)
        self.assertGreater(waits[self.UNIT]["retry_at"], self.START + 2)
        self.assertIn(f"{self.ACCOUNT}:{self.OTHER_UNIT}", self.state["active_preview_tabs"])
        self.dependencies["close_unit_open_api"].assert_not_called()

    def test_incomplete_lookup_resumes_in_the_same_owned_tab_on_a_later_queue_pass(self):
        wait = {"queued_at": self.START}
        candidates = {self.ACCOUNT: {self.UNIT: wait}}

        def open_tab(_port, _account, _unit, *, on_created, resume_tab=None, **_options):
            if resume_tab is None:
                self.assertTrue(on_created(self.TAB))
                return "lookup_pending", self.TAB
            self.assertEqual(resume_tab, self.TAB)
            return "opened", self.TAB

        opened = self.dependencies["open_preview_in_new_tab"]
        opened.side_effect = open_tab
        with patch.object(monitor.time, "time", return_value=self.START):
            monitor.start_queued_previews(self.state, self.PORT, candidates)
        self.assertNotIn(f"{self.ACCOUNT}:{self.UNIT}", self.state["active_preview_tabs"])
        self.assertEqual(wait.get("attempts", 0), 0)

        with patch.object(monitor.time, "time", return_value=self.START + monitor.PREVIEW_RETRY_SECONDS):
            monitor.start_queued_previews(self.state, self.PORT, candidates)

        self.assertEqual(opened.call_count, 2)
        self.assertEqual(opened.call_args.kwargs["resume_tab"], self.TAB)
        self.assertEqual(wait.get("attempts", 0), 0)
        self.assertIn(f"{self.ACCOUNT}:{self.UNIT}", self.state["active_preview_tabs"])


if __name__ == "__main__":
    unittest.main()
