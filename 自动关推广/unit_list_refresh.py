"""Refresh only the verified advertiser's idle unit-list page."""

import json
import time


RELOAD_TIMEOUT_SECONDS = 8
RELOAD_POLL_SECONDS = 0.2

_PAGE_STATE = r"""
({advertiserId, guard}) => {
    const query = new URLSearchParams(location.search);
    if (location.origin !== "https://ad.oceanengine.com"
        || !/^\/promotion\/promote-manage\/ad\/?$/.test(location.pathname)
        || query.getAll("aadvid").length !== 1 || query.get("aadvid") !== advertiserId
        || location.hash.startsWith("#guantuiguang-preview-")) {
        return {status: "unavailable"};
    }

    const visible = node => node && node.getClientRects().length > 0
        && getComputedStyle(node).visibility === "visible";
    const search = [...document.querySelectorAll(
        "input[placeholder='输入单元ID或名称后回车搜索'],input[placeholder='输入单元ID或名称回车搜索']"
    )].filter(visible);
    if (guard) {
        const modal = [...document.querySelectorAll(
            ".ovui-modal,[role='dialog'],[role='alertdialog'],[aria-modal='true']"
        )].some(visible);
        const tasks = window.__guantuiguangUnitPreview;
        const previewTitle = [...document.querySelectorAll("div,span,h1,h2,h3,h4,header")]
            .some(node => node.childElementCount === 0 && node.textContent.trim() === "单元预览" && visible(node));
        if (tasks || modal || previewTitle || search.some(input => input.value || input === document.activeElement)) {
            return {status: "deferred"};
        }
    }
    return {
        status: "current",
        timeOrigin: performance.timeOrigin,
        ready: document.readyState !== "loading" && (
            search.length > 0 || [...document.querySelectorAll(".oc-promotion-operation-more-action")].some(visible)
        ),
    };
}
"""


def _page_state(cdp, advertiser_id, *, guard=False):
    args = json.dumps({"advertiserId": advertiser_id, "guard": guard})
    result = cdp.eval(f"({_PAGE_STATE})({args})")
    return result if isinstance(result, dict) else {}


def refresh_unit_list(cdp, advertiser_id):
    """Reload a verified idle list and confirm the same account has a new document."""
    advertiser_id = str(advertiser_id)
    if not advertiser_id.isascii() or not advertiser_id.isdigit():
        return "unavailable"
    try:
        before = _page_state(cdp, advertiser_id, guard=True)
        if before.get("status") != "current":
            return "deferred" if before.get("status") == "deferred" else "unavailable"
        origin = before.get("timeOrigin")
        if not isinstance(origin, (int, float)) or not before.get("ready"):
            return "deferred"
        cdp.command("Page.reload", {"ignoreCache": True})
    except Exception:
        return "failed"

    deadline = time.monotonic() + RELOAD_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            after = _page_state(cdp, advertiser_id)
        except Exception:
            # Reload can briefly dispose of the JavaScript execution context.
            after = {}
        after_origin = after.get("timeOrigin")
        if (after.get("status") == "current" and after.get("ready")
                and isinstance(after_origin, (int, float)) and after_origin != origin):
            return "refreshed"
        time.sleep(RELOAD_POLL_SECONDS)
    return "failed"
