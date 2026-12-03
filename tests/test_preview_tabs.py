import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import preview_tabs


class PreviewTabCloseTests(unittest.TestCase):
    PORT = 9500
    ADVERTISER = "1001"
    TARGET_ID = "owned-preview"
    MARKER = "guantuiguang-preview-" + "a" * 32

    def setUp(self):
        self.metadata = {"target_id": self.TARGET_ID, "marker": self.MARKER}
        self.targets = self.enterContext(patch.object(preview_tabs, "_targets"))
        self.request = self.enterContext(patch.object(preview_tabs, "_request"))
        self.verify = Mock(return_value=True)

    def target(self, *, advertiser=None, fragment="", debugger=None):
        advertiser = self.ADVERTISER if advertiser is None else advertiser
        return {
            "id": self.TARGET_ID,
            "type": "page",
            "url": f"https://ad.oceanengine.com/promotion/promote-manage/ad?aadvid={advertiser}{fragment}",
            "webSocketDebuggerUrl": debugger or f"ws://127.0.0.1:{self.PORT}/devtools/page/{self.TARGET_ID}",
        }

    def close(self):
        return preview_tabs.close_preview_tab(
            self.PORT, self.ADVERTISER, self.metadata, verify_owned=self.verify,
        )

    def test_hashless_tab_closes_only_after_verified_ownership_and_target_recheck(self):
        target = self.target()
        self.targets.side_effect = [[target], [target.copy()]]

        def confirm_ownership(candidate):
            self.assertEqual(candidate, target)
            self.assertEqual(self.targets.call_count, 1)
            self.request.assert_not_called()
            return True

        self.verify.side_effect = confirm_ownership

        def request_close(port, path):
            self.assertEqual(self.targets.call_count, 2)
            self.verify.assert_called_once()
            return response

        response = self.request.return_value
        self.request.side_effect = request_close
        self.assertTrue(self.close())
        self.request.assert_called_once_with(self.PORT, f"/json/close/{self.TARGET_ID}")

    def test_unsafe_targets_do_not_trigger_ownership_callback(self):
        for target in (
            self.target(advertiser="2002"),
            self.target(fragment="#user-page"),
            self.target(debugger=f"ws://external.invalid:{self.PORT}/devtools/page/{self.TARGET_ID}"),
            self.target(debugger=f"ws://127.0.0.1:{self.PORT}/devtools/page/unrelated"),
        ):
            with self.subTest(target=target):
                self.targets.return_value = [target]
                self.assertFalse(self.close())
                self.verify.assert_not_called()
                self.request.assert_not_called()

    def test_unverified_hashless_tab_is_left_open(self):
        self.targets.return_value = [self.target()]
        self.verify.return_value = False
        self.assertFalse(self.close())
        self.verify.assert_called_once_with(self.targets.return_value[0])
        self.request.assert_not_called()

    def test_target_navigation_or_debugger_change_after_verification_is_rejected(self):
        for changed in (
            self.target(advertiser="2002"),
            self.target(fragment="#user-page"),
            self.target(debugger=f"ws://localhost:{self.PORT}/devtools/page/{self.TARGET_ID}"),
        ):
            with self.subTest(changed=changed):
                self.targets.side_effect = [[self.target()], [changed]]
                self.assertFalse(self.close())
                self.request.assert_not_called()
        self.assertEqual(self.verify.call_count, 3)

    def test_exact_marker_still_checks_ownership_after_preview_action(self):
        target = self.target(fragment=f"#{self.MARKER}")
        self.targets.return_value = [target]
        self.verify.return_value = False
        self.assertFalse(self.close())
        self.verify.assert_called_once_with(target)
        self.request.assert_not_called()

    def test_close_never_claimed_marked_target_and_allow_missing_target(self):
        self.targets.return_value = [self.target(fragment=f"#{self.MARKER}")]
        self.assertTrue(preview_tabs.close_preview_tab(self.PORT, self.ADVERTISER, self.metadata))
        self.request.assert_called_once_with(self.PORT, f"/json/close/{self.TARGET_ID}")
        self.request.reset_mock()
        self.targets.return_value = [{**self.target(), "id": "different-preview"}]
        self.assertTrue(self.close())
        self.verify.assert_not_called()
        self.request.assert_not_called()

    def test_close_restored_tab_only_with_matching_account_marker_and_local_debugger(self):
        restored = {
            **self.target(fragment=f"#{self.MARKER}"),
            "id": "restored-preview",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.PORT}/devtools/page/restored-preview",
        }
        self.targets.return_value = [
            {**self.target(advertiser="2002", fragment=f"#{self.MARKER}"), "id": "other-account"},
            restored,
        ]
        self.assertTrue(self.close())
        self.verify.assert_not_called()
        self.request.assert_called_once_with(self.PORT, "/json/close/restored-preview")

    def test_physical_cap_includes_marked_orphans_and_deduplicates_recorded_targets(self):
        self.targets.return_value = [
            {**self.target(fragment=f"#{self.MARKER}"), "id": "known-marked"},
            {**self.target(fragment=f"#{self.MARKER}"), "id": "orphan-marked"},
            {**self.target(), "id": "ordinary-list"},
        ]
        with patch.object(preview_tabs, "_json", return_value={"type": "page", "id": "new-preview"}) as create:
            self.assertIsNone(preview_tabs.create_preview_tab(
                self.PORT, self.ADVERTISER, limit=3, existing_targets={"known-marked", "known-hashless"},
            ))
            create.assert_not_called()
            metadata = preview_tabs.create_preview_tab(
                self.PORT, self.ADVERTISER, limit=3, existing_targets={"known-marked"},
            )
        self.assertEqual(metadata["target_id"], "new-preview")
        self.assertTrue(preview_tabs.MARKER.fullmatch(metadata["marker"]))
        create.assert_called_once()


if __name__ == "__main__":
    unittest.main()
