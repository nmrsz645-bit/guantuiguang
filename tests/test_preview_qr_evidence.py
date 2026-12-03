import base64
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "自动关推广"))
from monitor_oceanengine_units import preview_status
from preview_qr_evidence import PreviewQrEvidence, PreviewQrWatch


ADVERTISER = "701"
UNIT = "830"
AD = "975"
MARKER = "guantuiguang-preview-" + "a" * 32
DOCUMENT = f"https://ad.oceanengine.com/promotion/promote-manage/ad?aadvid={ADVERTISER}#{MARKER}"
API = f"https://ad.oceanengine.com/superior/api/promote/ads/get_preview_info?aadvid={ADVERTISER}&promotion_id={UNIT}&ad_id={AD}"
READY = {"code": 0, "data": {"preview_url": "https://example.invalid/preview"}}


def network_events(request_id, when, *, url=API, document=DOCUMENT, response_url=None, status=200,
                   method="GET", cached=False):
    common = {"requestId": request_id}
    return [
        {"method": "Network.requestWillBeSent", "params": {
            **common, "wallTime": when, "documentURL": document, "request": {"url": url, "method": method},
        }},
        {"method": "Network.responseReceived", "params": {
            **common, "response": {"url": response_url or url, "status": status, "fromDiskCache": cached},
        }},
        {"method": "Network.loadingFinished", "params": common},
    ]


class PreviewQrEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.cdp = Mock()
        self.cdp.command.return_value = {"body": json.dumps(READY)}
        self.evidence = PreviewQrEvidence(ADVERTISER, UNIT, AD, tab_marker=MARKER)
        self.now = 1000.0
        self.clock = self.enterContext(patch("preview_qr_evidence.time.time", side_effect=lambda: self.now))
        self.evidence.arm()

    def observe(self, request_id="r", when=None, **settings):
        for event in network_events(request_id, self.now if when is None else when, **settings):
            self.evidence.on_event(event)

    def test_reads_only_a_complete_fresh_response_and_keeps_a_boolean(self):
        request, received, finished = network_events("r", self.now)
        self.evidence.on_event(request)
        self.evidence.on_event(received)
        self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))
        self.cdp.command.assert_not_called()

        self.evidence.on_event(finished)
        body = base64.b64encode(json.dumps(READY).encode("utf-8")).decode("ascii")
        self.cdp.command.return_value = {"body": body, "base64Encoded": True}
        self.assertTrue(self.evidence.is_ready(self.cdp, preview_status))
        self.assertTrue(self.evidence.is_ready(self.cdp, preview_status))
        self.cdp.command.assert_called_once_with("Network.getResponseBody", {"requestId": "r"}, timeout=2)
        self.assertNotIn("https://example.invalid/preview", repr(vars(self.evidence)))

        self.now += 91
        self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))

    def test_rejects_other_accounts_units_ads_origins_documents_and_duplicate_query_ids(self):
        cases = (
            {"url": API.replace(f"aadvid={ADVERTISER}", "aadvid=999")},
            {"url": API.replace(f"promotion_id={UNIT}", "promotion_id=999")},
            {"url": API.replace(f"ad_id={AD}", "ad_id=999")},
            {"url": API + "&ad_id=999"},
            {"url": API.replace(f"&ad_id={AD}", "")},
            {"url": API.replace("https://", "http://")},
            {"url": API.replace("ad.oceanengine.com", "ad.oceanengine.com.example.invalid")},
            {"url": API.replace("get_preview_info", "get_related_info")},
            {"document": DOCUMENT.replace(f"aadvid={ADVERTISER}", "aadvid=999")},
            {"document": DOCUMENT.replace(MARKER, "manual-tab")},
            {"response_url": API.replace(f"promotion_id={UNIT}", "promotion_id=999")},
            {"status": 403},
            {"method": "POST"},
            {"cached": True},
            {"when": self.now - 1},
        )
        for case in cases:
            with self.subTest(case=case):
                self.observe(**case)
                self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))
        self.cdp.command.assert_not_called()

    def test_rejects_redirected_failed_and_expired_requests(self):
        request, received, finished = network_events("old", self.now)
        self.evidence.on_event(request)
        self.evidence.on_event({"method": "Network.loadingFailed", "params": {"requestId": "old"}})
        self.evidence.on_event(received)
        self.evidence.on_event(finished)

        request, received, finished = network_events("redirected", self.now)
        self.evidence.on_event(request)
        request["params"]["redirectResponse"] = {"status": 302}
        self.evidence.on_event(request)
        self.evidence.on_event(received)
        self.evidence.on_event(finished)

        self.observe("expired")
        self.now += 91
        self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))
        self.cdp.command.assert_not_called()

    def test_missing_known_ad_id_can_still_bind_one_explicit_request_id(self):
        self.evidence = PreviewQrEvidence(ADVERTISER, UNIT)
        self.evidence.arm()
        self.observe()
        self.assertTrue(self.evidence.is_ready(self.cdp, preview_status))
        self.assertTrue(self.evidence.matches(ADVERTISER, UNIT))
        self.assertFalse(self.evidence.matches(ADVERTISER, "999"))

    def test_rejects_pending_platform_errors_and_contradictory_body_identity(self):
        for status_data in (
            {"code": 0, "data": {}},
            {"code": 40099, "data": READY["data"]},
            {"code": 0, "data": {**READY["data"], "promotion_id": "999"}},
            {"code": 0, "data": {**READY["data"], "advertiser_id": "999"}},
            {"code": 0, "data": {**READY["data"], "ad_id": "999"}},
        ):
            with self.subTest(status_data=status_data):
                self.observe()
                self.cdp.command.return_value = {"body": json.dumps(status_data)}
                self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))

    def test_newer_recognized_response_can_invalidate_an_old_qr(self):
        self.observe("qr")
        self.assertTrue(self.evidence.is_ready(self.cdp, preview_status))
        self.now += 1
        self.observe("later")
        self.cdp.command.return_value = {"body": json.dumps({"code": 0, "data": {}})}
        self.assertFalse(self.evidence.is_ready(self.cdp, preview_status))


class PreviewQrWatchTests(unittest.TestCase):
    def test_worker_observes_late_events_then_drops_proof_after_navigation(self):
        events = []
        changed_document = threading.Event()
        disconnected = threading.Event()

        class Client:
            def __init__(self, on_event):
                self.on_event = on_event

            def __enter__(self):
                return self

            def __exit__(self, *_):
                disconnected.set()

            def eval(self, expression, *, timeout):
                while events:
                    self.on_event(events.pop(0))
                return {"url": DOCUMENT, "timeOrigin": 2 if changed_document.is_set() else 1}

            def command(self, method, params, *, timeout):
                if method == "Network.getResponseBody":
                    return {"body": json.dumps(READY)}
                if method != "Network.enable":
                    raise AssertionError(method)
                return {}

        watch = PreviewQrWatch(ADVERTISER, UNIT, Client, preview_status, auto_ad_id=AD, tab_marker=MARKER, max_seconds=3)
        self.addCleanup(watch.stop)
        with patch("preview_qr_evidence.WATCH_POLL_SECONDS", 0.01):
            self.assertTrue(watch.start())
            watch.arm()
            events.extend(network_events("after-click", time.time()))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not watch.is_ready():
                time.sleep(0.01)
            self.assertTrue(watch.is_ready())
            changed_document.set()
            self.assertTrue(disconnected.wait(2))
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and watch.is_ready():
                time.sleep(0.01)
            self.assertFalse(watch.is_ready())


if __name__ == "__main__":
    unittest.main()
