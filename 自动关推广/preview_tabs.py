"""Create and close only identifiable preview tabs in the dedicated local Chrome."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid


SITE = "https://ad.oceanengine.com"
UNIT_LIST = "/promotion/promote-manage/ad"
MARKER_PREFIX = "guantuiguang-preview-"
MARKER = re.compile(rf"{MARKER_PREFIX}[0-9a-f]{{32}}")
TARGET_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Do not send local browser control requests through a configured system proxy.
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _request(port, path, method="GET"):
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid Chrome debug port")
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    return _HTTP.open(request, timeout=3)


def _json(port, path, method="GET"):
    with _request(port, path, method) as response:
        return json.load(response)


def _targets(port):
    targets = _json(port, "/json/list")
    if not isinstance(targets, list) or not all(isinstance(target, dict) for target in targets):
        raise RuntimeError("Invalid Chrome target list")
    return targets


def _url_parts(value):
    try:
        return urllib.parse.urlsplit(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _metadata(metadata):
    if not isinstance(metadata, dict):
        raise ValueError("Invalid preview target metadata")
    target_id = metadata.get("target_id")
    marker = metadata.get("marker")
    if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
        raise ValueError("Invalid preview target ID")
    if not isinstance(marker, str) or not MARKER.fullmatch(marker):
        raise ValueError("Invalid preview marker")
    return target_id, marker


def _account_page_url(target, advertiser_id):
    url = _url_parts(target.get("url"))
    if (
        target.get("type") == "page"
        and url
        and url.scheme == "https"
        and url.netloc == "ad.oceanengine.com"
        and url.path.rstrip("/") == UNIT_LIST
        and urllib.parse.parse_qs(url.query, keep_blank_values=True).get("aadvid") == [str(advertiser_id)]
    ):
        return url
    return None


def _owned(target, advertiser_id, marker):
    url = _account_page_url(target, advertiser_id)
    return url is not None and url.fragment == marker


def _local_debugger(target, port):
    url = _url_parts(target.get("webSocketDebuggerUrl"))
    return bool(
        url
        and url.scheme == "ws"
        and url.netloc in {f"127.0.0.1:{int(port)}", f"localhost:{int(port)}"}
        and url.path == f"/devtools/page/{target['id']}"
        and not url.query
        and not url.fragment
    )


def is_preview_tab(target):
    """Exclude queue tabs from the monitor's normal account-page selection."""
    url = _url_parts(target.get("url"))
    return bool(url and MARKER.fullmatch(url.fragment))


def create_preview_tab(port, advertiser_id, *, limit, existing_targets):
    """Request a new tab and return its target ID and unique URL marker."""
    advertiser_id = str(advertiser_id)
    if not re.fullmatch(r"[0-9]+", advertiser_id):
        raise ValueError("Invalid advertiser ID")
    occupied = set(existing_targets)
    occupied.update(
        target.get("id") for target in _targets(port)
        if target.get("type") == "page" and is_preview_tab(target)
    )
    if len(occupied) >= limit:
        return None
    marker = MARKER_PREFIX + uuid.uuid4().hex
    url = f"{SITE}{UNIT_LIST}?aadvid={advertiser_id}#{marker}"
    target = _json(port, "/json/new?" + urllib.parse.quote(url, safe=""), method="PUT")
    if not isinstance(target, dict) or target.get("type") != "page":
        raise RuntimeError("Chrome did not create a preview page")
    metadata = {"target_id": target.get("id"), "marker": marker}
    _metadata(metadata)
    return metadata


def find_preview_tab(port, advertiser_id, metadata):
    """Return the exact owned, still-on-account tab after its URL has loaded."""
    target_id, marker = _metadata(metadata)
    for target in _targets(port):
        if target.get("id") == target_id and _owned(target, advertiser_id, marker) and _local_debugger(target, port):
            return target
    return None


def close_preview_tab(port, advertiser_id, metadata, *, verify_owned=None):
    """Close the recorded tab if its URL marker or active preview proves ownership."""
    target_id, marker = _metadata(metadata)
    targets = _targets(port)
    target = next((item for item in targets if item.get("id") == target_id), None)
    if target is None:
        # Chrome can restore the marked page with a new target ID after a restart.
        restored = [
            item for item in targets
            if TARGET_ID.fullmatch(str(item.get("id") or ""))
            and _owned(item, advertiser_id, marker) and _local_debugger(item, port)
        ]
        if len(restored) != 1:
            return not restored
        target = restored[0]
        target_id = target["id"]
        verify_owned = None
    url = _account_page_url(target, advertiser_id)
    if url is None:
        return False
    if verify_owned is None:
        if url.fragment != marker:
            return False
    else:
        if url.fragment not in ("", marker) or not _local_debugger(target, port):
            return False
        debugger = target["webSocketDebuggerUrl"]
        if verify_owned(target) is not True:
            return False
        # The page can navigate or disappear while the callback checks its DOM.
        current = next((item for item in _targets(port) if item.get("id") == target_id), None)
        if current is None:
            return True
        current_url = _account_page_url(current, advertiser_id)
        if (
            current_url is None
            or current_url.fragment not in ("", marker)
            or current.get("webSocketDebuggerUrl") != debugger
        ):
            return False
    try:
        with _request(port, f"/json/close/{target_id}"):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return True
        raise
