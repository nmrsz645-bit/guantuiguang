import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import unit_list_refresh


class UnitListRefreshTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.advance)
        self.enterContext(patch.object(unit_list_refresh, "time", clock))
        self.cdp = Mock()
        self.before = {"status": "current", "timeOrigin": 1, "ready": True}

    def advance(self, seconds):
        self.now += seconds

    def test_unresponsive_guard_yields_after_three_seconds_without_reloading(self):
        def eval_page(_expression, *, timeout):
            self.assertEqual(timeout, 3)
            self.advance(timeout)
            raise TimeoutError("guard timed out")

        self.cdp.eval.side_effect = eval_page
        self.assertEqual(unit_list_refresh.refresh_unit_list(self.cdp, "301"), "failed")
        self.assertEqual(self.now, 3)
        self.cdp.command.assert_not_called()

    def test_guard_reload_and_post_reload_poll_share_one_eight_second_budget(self):
        def eval_page(_expression, *, timeout):
            if self.cdp.eval.call_count == 1:
                self.assertEqual(timeout, 3)
                self.advance(2)
                return self.before
            self.assertEqual(timeout, 2)
            self.advance(timeout)
            raise TimeoutError("page state timed out")

        def reload_page(_method, _params, *, timeout):
            self.assertEqual(timeout, 6)
            self.advance(4)

        self.cdp.eval.side_effect = eval_page
        self.cdp.command.side_effect = reload_page
        self.assertEqual(unit_list_refresh.refresh_unit_list(self.cdp, "301"), "failed")
        self.assertEqual(self.now, 8)
        self.assertEqual(self.cdp.eval.call_count, 2)

    def test_reload_succeeds_only_after_new_ready_document(self):
        after = {**self.before, "timeOrigin": 2}
        self.cdp.eval.side_effect = [self.before, self.before, after]
        self.assertEqual(unit_list_refresh.refresh_unit_list(self.cdp, "301"), "refreshed")
        self.cdp.command.assert_called_once_with("Page.reload", {"ignoreCache": True}, timeout=8)
        self.assertEqual(self.cdp.eval.call_count, 3)

    def test_busy_page_is_still_deferred_without_reloading(self):
        self.cdp.eval.return_value = {"status": "deferred"}
        self.assertEqual(unit_list_refresh.refresh_unit_list(self.cdp, "301"), "deferred")
        self.cdp.command.assert_not_called()
