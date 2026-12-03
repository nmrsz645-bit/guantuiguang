import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import monitor_oceanengine_units as monitor


class ListingRebuildTests(unittest.TestCase):
    PORT = 9401
    ACCOUNT = "101"
    URL = f"{monitor.LISTING_ORIGIN}{monitor.LISTING_PATH}?aadvid={ACCOUNT}"

    def setUp(self):
        self.now = 100
        self.opened = []
        self.closed = []
        self.creation_mutator = lambda target: target
        self.lose_creation_reply = False
        self.may_close = True
        self.targets = [
            self.page("old", self.URL),
            self.page("other", self.URL.replace("101", "202")),
            self.page("preview", self.URL + "#guantuiguang-preview-" + "a" * 32),
        ]
        self.enterContext(patch.object(monitor, "_preferred_listing_targets", {}))
        self.enterContext(patch.object(monitor, "_pending_listing_targets", {}))
        self.enterContext(patch.object(monitor, "monitor_stopping", return_value=False))
        self.enterContext(patch.object(monitor, "_devtools_request", side_effect=self.request))
        self.enterContext(patch.object(monitor.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(monitor.time, "sleep", side_effect=self.sleep))
        self.enter = self.enterContext(
            patch.object(monitor.Cdp, "__enter__", autospec=True, side_effect=lambda cdp: cdp)
        )
        self.evaluate = self.enterContext(patch.object(monitor.Cdp, "eval", return_value=True))

    def sleep(self, duration):
        self.now += duration

    def page(self, target_id, url):
        return {
            "id": target_id,
            "type": "page",
            "url": url,
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.PORT}/devtools/page/{target_id}",
        }

    def request(self, port, path, *, method="GET", timeout=3):
        self.assertEqual(port, self.PORT)
        self.assertGreater(timeout, 0)
        if path == "/json":
            self.assertEqual(method, "GET")
            return json.dumps(self.targets).encode()
        if path.startswith("/json/new?"):
            self.assertEqual(method, "PUT")
            url = urllib.parse.unquote(path.removeprefix("/json/new?"))
            self.opened.append(url)
            target = self.page(f"managed-{len(self.opened)}", url)
            self.targets.append(self.creation_mutator(target.copy()))
            if self.lose_creation_reply:
                raise TimeoutError("simulated missing creation reply")
            return json.dumps({**target, "url": "about:blank"}).encode()
        if path.startswith("/json/close/"):
            self.assertEqual(method, "GET")
            target_id = path.removeprefix("/json/close/")
            self.closed.append(target_id)
            if not self.may_close:
                raise TimeoutError("simulated close timeout")
            self.targets = [target for target in self.targets if target["id"] != target_id]
            return b"Target is closing"
        self.fail(f"Unexpected fixture request: {method} {path}")

    def rebuild(self, **kwargs):
        return monitor.rebuild_account_listing(self.PORT, self.ACCOUNT, **kwargs)

    def test_verified_fresh_page_is_used_before_the_stale_page_and_leaves_existing_tabs(self):
        self.assertTrue(self.rebuild())
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(self.opened[0].startswith(self.URL + "#guantuiguang-listing-"))
        self.assertIn("location.origin", self.evaluate.call_args.args[0])
        self.assertEqual(monitor.Cdp(self.PORT, self.ACCOUNT).pick_target()["id"], "managed-1")
        self.assertEqual(monitor.Cdp(self.PORT, "202").pick_target()["id"], "other")
        self.assertEqual(self.closed, [])

    def test_unresponsive_new_page_does_not_replace_a_known_good_page(self):
        self.assertTrue(self.rebuild())
        self.evaluate.side_effect = monitor.BrowserCommandTimeout("simulated runtime timeout")
        self.assertFalse(self.rebuild())
        self.assertEqual(monitor.Cdp(self.PORT, self.ACCOUNT).pick_target()["id"], "managed-1")
        self.assertEqual(self.closed, ["managed-2"])

    def test_checks_url_scope_and_local_debugger_before_trying_or_closing_new_page(self):
        variants = (
            lambda target: {**target, "url": target["url"].replace("aadvid=101", "aadvid=202")},
            lambda target: {**target, "url": target["url"].replace("aadvid=101", "aadvid=101&aadvid=202")},
            lambda target: {**target, "url": self.URL + "#guantuiguang-preview-" + "b" * 32},
            lambda target: {**target, "webSocketDebuggerUrl": target["webSocketDebuggerUrl"].replace(
                "127.0.0.1", "example.invalid",
            )},
        )
        for mutate in variants:
            with self.subTest(mutate=mutate):
                monitor._pending_listing_targets.clear()
                self.creation_mutator = mutate
                self.assertFalse(self.rebuild())
        self.enter.assert_not_called()
        self.assertEqual(self.closed, [])

    def test_failed_cleanup_does_not_accumulate_spare_tabs(self):
        self.evaluate.return_value = False
        self.may_close = False
        self.assertFalse(self.rebuild())
        self.assertFalse(self.rebuild())
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(set(self.closed), {"managed-1"})

    def test_open_tab_is_identified_by_marker_when_chrome_loses_the_creation_reply(self):
        self.lose_creation_reply = True
        self.assertFalse(self.rebuild())
        self.assertEqual(self.closed, [])
        self.lose_creation_reply = False
        self.assertTrue(self.rebuild())
        self.assertEqual(self.closed, ["managed-1"])
        self.assertEqual(monitor.Cdp(self.PORT, self.ACCOUNT).pick_target()["id"], "managed-2")

    def test_new_healthy_replacement_only_closes_prior_managed_page(self):
        self.assertTrue(self.rebuild())
        self.assertTrue(self.rebuild())
        self.assertEqual(self.closed, ["managed-1"])
        self.assertEqual(monitor.Cdp(self.PORT, self.ACCOUNT).pick_target()["id"], "managed-2")
        self.assertEqual({target["id"] for target in self.targets}, {"old", "other", "preview", "managed-2"})

    def test_preview_exclusions_are_honored_and_stale_preference_expires(self):
        self.assertFalse(self.rebuild(excluded_targets={"managed-1"}))
        self.enter.assert_not_called()
        self.assertEqual(self.closed, [])
        self.assertTrue(self.rebuild())
        self.targets = [target for target in self.targets if target["id"] != "managed-2"]
        self.assertEqual(monitor.Cdp(self.PORT, self.ACCOUNT).pick_target()["id"], "old")
        self.assertFalse(monitor._preferred_listing_targets)


if __name__ == "__main__":
    unittest.main()
