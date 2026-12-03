"""Collect fresh QR evidence from a monitor-owned preview tab's network responses."""

import base64
import binascii
import json
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit


PREVIEW_API_PATH = "/superior/api/promote/ads/get_preview_info"
PREVIEW_API_HOST = "ad.oceanengine.com"
PREVIEW_DOCUMENT_PATH = "/promotion/promote-manage/ad"
MAX_PREVIEW_BODY_BYTES = 128 * 1024
MAX_PENDING_REQUESTS = 16
MAX_COMPLETED_REQUESTS = 4
EVIDENCE_MAX_AGE_SECONDS = 90
WATCH_POLL_SECONDS = 1
WATCH_COMMAND_TIMEOUT_SECONDS = 2


def _decimal_id(value):
    value = str(value)
    return value if value.isascii() and value.isdecimal() else None


def _preview_document(url, advertiser_id, tab_marker=None):
    if not isinstance(url, str) or len(url) > 4096:
        return False
    try:
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.path.rstrip("/")) != (
            "https", PREVIEW_API_HOST, PREVIEW_DOCUMENT_PATH,
        ):
            return False
        params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        return False
    return params.get("aadvid") == [advertiser_id] and (
        not tab_marker or not parsed.fragment or parsed.fragment == tab_marker
    )


@dataclass
class _PreviewRequest:
    requested_at: float
    ad_id: str | None
    status: int | float | None = None


class PreviewQrEvidence:
    """Observe only one unit's responses on the same dedicated-tab CDP connection."""

    def __init__(self, advertiser_id, promotion_id, auto_ad_id=None, *, tab_marker=None,
                 freshness_seconds=EVIDENCE_MAX_AGE_SECONDS):
        self.advertiser_id = _decimal_id(advertiser_id)
        self.promotion_id = _decimal_id(promotion_id)
        self.auto_ad_id = _decimal_id(auto_ad_id) if auto_ad_id is not None else None
        if not self.advertiser_id or not self.promotion_id or (auto_ad_id is not None and not self.auto_ad_id):
            raise ValueError("Invalid preview identifiers")
        self.tab_marker = tab_marker
        self._freshness_seconds = min(EVIDENCE_MAX_AGE_SECONDS, float(freshness_seconds))
        if not 0 < self._freshness_seconds:
            raise ValueError("Invalid QR evidence freshness")
        self._not_before = None
        self._requests = OrderedDict()
        self._finished = deque(maxlen=MAX_COMPLETED_REQUESTS)
        self._verified_until = 0.0

    @property
    def ready_until(self):
        return self._verified_until

    def matches(self, advertiser_id, promotion_id, auto_ad_id=None):
        return (
            _decimal_id(advertiser_id) == self.advertiser_id
            and _decimal_id(promotion_id) == self.promotion_id
            and (auto_ad_id is None or _decimal_id(auto_ad_id) == self.auto_ad_id)
        )

    def enable(self, cdp, *, timeout=2):
        cdp.command("Network.enable", {
            "maxTotalBufferSize": MAX_PREVIEW_BODY_BYTES * MAX_COMPLETED_REQUESTS,
            "maxResourceBufferSize": MAX_PREVIEW_BODY_BYTES,
        }, timeout=timeout)

    def arm(self, *, not_before=None):
        """Start after the previous events, rejecting already buffered old requests by wall time."""
        self._not_before = time.time() if not_before is None else not_before
        self._requests.clear()
        self._finished.clear()
        self._verified_until = 0.0

    def _matching_url(self, url):
        if not isinstance(url, str) or len(url) > 4096:
            return False, None
        try:
            parsed = urlsplit(url)
            if (parsed.scheme, parsed.netloc, parsed.path) != ("https", PREVIEW_API_HOST, PREVIEW_API_PATH):
                return False, None
            params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
        except ValueError:
            return False, None
        if params.get("aadvid") != [self.advertiser_id] or params.get("promotion_id") != [self.promotion_id]:
            return False, None
        values = params.get("ad_id")
        if values is None:
            return self.auto_ad_id is None, None
        if len(values) != 1 or not _decimal_id(values[0]):
            return False, None
        return self.auto_ad_id is None or values[0] == self.auto_ad_id, values[0]

    def on_event(self, message):
        if self._not_before is None:
            return
        event = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            return
        request_id = params.get("requestId")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
            return
        if event == "Network.requestWillBeSent":
            self._requests.pop(request_id, None)
            request = params.get("request")
            wall_time = params.get("wallTime")
            if (
                not isinstance(request, dict) or request.get("method") != "GET"
                or params.get("redirectResponse") is not None
                or type(wall_time) not in (int, float)
                or not self._not_before <= wall_time <= time.time() + 1
                or not _preview_document(params.get("documentURL"), self.advertiser_id, self.tab_marker)
            ):
                return
            matched, ad_id = self._matching_url(request.get("url"))
            if matched:
                self._requests[request_id] = _PreviewRequest(wall_time, ad_id)
                if len(self._requests) > MAX_PENDING_REQUESTS:
                    self._requests.popitem(last=False)
            return
        if event == "Network.responseReceived":
            pending = self._requests.get(request_id)
            if pending is None:
                return
            response = params.get("response")
            if not isinstance(response, dict):
                self._requests.pop(request_id, None)
                return
            matched, ad_id = self._matching_url(response.get("url"))
            status = response.get("status")
            if (not matched or ad_id != pending.ad_id or type(status) not in (int, float)
                or not 200 <= status < 300 or response.get("fromDiskCache")
                or response.get("fromServiceWorker") or response.get("fromPrefetchCache")):
                self._requests.pop(request_id, None)
                return
            pending.status = status
        elif event == "Network.loadingFinished":
            pending = self._requests.pop(request_id, None)
            if pending is not None and pending.status is not None:
                self._finished.append((request_id, pending))
                self._verified_until = 0.0
        elif event in ("Network.loadingFailed", "Network.requestServedFromCache"):
            self._requests.pop(request_id, None)

    def _response_has_consistent_identity(self, payload, ad_id):
        expected = {
            "aadvid": self.advertiser_id,
            "advertiser_id": self.advertiser_id,
            "promotion_id": self.promotion_id,
            "ad_id": ad_id,
            "auto_ad_id": ad_id,
        }
        for _ in range(3):
            if not isinstance(payload, dict):
                break
            for key, identity in expected.items():
                if identity is not None and key in payload and _decimal_id(payload[key]) != identity:
                    return False
            payload = payload.get("data")
        return True

    def is_ready(self, cdp, preview_status, *, timeout=2):
        """Resolve one fresh completed response to a boolean; never keep the raw QR data."""
        now = time.time()
        if 0 < self._verified_until - now <= self._freshness_seconds + 1:
            return True
        while self._finished:
            request_id, pending = self._finished.pop()
            expires = pending.requested_at + self._freshness_seconds
            if not pending.requested_at - 1 <= now <= expires:
                continue
            # A newer completed request takes precedence over older responses.
            self._finished.clear()
            reply = cdp.command("Network.getResponseBody", {"requestId": request_id}, timeout=timeout)
            if self._finished:
                # An even newer response completed while the body was being read.
                return False
            data = _response_json(reply)
            if data is None or not self._response_has_consistent_identity(data, pending.ad_id):
                return False
            if preview_status({"ok": True, "status": pending.status, "data": data}) != "ready":
                return False
            self._verified_until = expires
            return time.time() < expires
        return False


class PreviewQrWatch:
    """Keep one opt-in observer running while the preview document gets its QR."""

    def __init__(self, advertiser_id, promotion_id, client_factory, preview_status, *, tab_marker=None,
                 auto_ad_id=None, max_seconds=360, freshness_seconds=EVIDENCE_MAX_AGE_SECONDS):
        self._evidence = PreviewQrEvidence(advertiser_id, promotion_id, auto_ad_id, tab_marker=tab_marker,
                                          freshness_seconds=freshness_seconds)
        self._client_factory = client_factory
        self._preview_status = preview_status
        self._max_seconds = min(360, float(max_seconds))
        if not 0 < self._max_seconds:
            raise ValueError("Invalid QR observation duration")
        self._lock = threading.Lock()
        self._startup_done = threading.Event()
        self._stopping = threading.Event()
        self._enabled = False
        self._thread = None
        self._requested_arm = None
        self._applied_arm = None
        self._expires_at = 0.0

    def matches(self, advertiser_id, promotion_id, auto_ad_id=None):
        return self._evidence.matches(advertiser_id, promotion_id, auto_ad_id)

    def start(self, timeout=2.5):
        with self._lock:
            if self._stopping.is_set():
                return False
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="preview-qr-watch", daemon=True)
                self._thread.start()
        if not self._startup_done.wait(timeout):
            self.stop()
            return False
        with self._lock:
            return self._enabled and not self._stopping.is_set()

    def arm(self, *, not_before=None):
        with self._lock:
            self._requested_arm = time.time() if not_before is None else not_before
            self._expires_at = 0.0

    def is_ready(self):
        with self._lock:
            return not self._stopping.is_set() and time.monotonic() < self._expires_at

    def stop(self):
        self._stopping.set()
        with self._lock:
            self._expires_at = 0.0

    def _on_event(self, message):
        if self._stopping.is_set():
            return
        with self._lock:
            requested_arm = self._requested_arm
        if requested_arm is not None and requested_arm != self._applied_arm:
            self._evidence.arm(not_before=requested_arm)
            self._applied_arm = requested_arm
        self._evidence.on_event(message)

    def _document(self, cdp, timeout):
        identity = cdp.eval("({url: location.href, timeOrigin: performance.timeOrigin})", timeout=timeout)
        if not isinstance(identity, dict) or not _preview_document(
            identity.get("url"), self._evidence.advertiser_id, self._evidence.tab_marker,
        ):
            return None
        time_origin = identity.get("timeOrigin")
        if type(time_origin) in (int, float) and math.isfinite(time_origin) and time_origin > 0:
            return time_origin
        return None

    def _run(self):
        deadline = time.monotonic() + self._max_seconds
        try:
            with self._client_factory(self._on_event) as cdp:
                document = self._document(cdp, WATCH_COMMAND_TIMEOUT_SECONDS)
                if document is None or self._stopping.is_set():
                    return
                self._evidence.enable(cdp, timeout=WATCH_COMMAND_TIMEOUT_SECONDS)
                with self._lock:
                    self._enabled = True
                self._startup_done.set()
                while not self._stopping.is_set() and (remaining := deadline - time.monotonic()) > 0:
                    timeout = min(WATCH_COMMAND_TIMEOUT_SECONDS, remaining)
                    if self._document(cdp, timeout) != document:
                        break
                    try:
                        ready = self._evidence.is_ready(cdp, self._preview_status, timeout=timeout)
                    except (RuntimeError, OSError, ValueError):
                        # Chrome can evict a completed response body before we retrieve it.
                        ready = False
                    with self._lock:
                        if ready and self._requested_arm == self._applied_arm and not self._stopping.is_set():
                            self._expires_at = time.monotonic() + max(0, self._evidence.ready_until - time.time())
                        else:
                            self._expires_at = 0.0
                    self._stopping.wait(min(WATCH_POLL_SECONDS, remaining))
        except Exception:
            # The normal preview API path remains available if this optional observer disconnects.
            pass
        finally:
            self.stop()
            self._startup_done.set()


def _response_json(reply):
    if not isinstance(reply, dict):
        return None
    body = reply.get("body")
    if not isinstance(body, str) or len(body) > MAX_PREVIEW_BODY_BYTES * 2:
        return None
    try:
        if reply.get("base64Encoded") is True:
            body = base64.b64decode(body, validate=True)
        else:
            body = body.encode("utf-8")
        if len(body) <= MAX_PREVIEW_BODY_BYTES:
            result = json.loads(body)
            return result if isinstance(result, dict) else None
    except (binascii.Error, ValueError, UnicodeError):
        pass
    return None
