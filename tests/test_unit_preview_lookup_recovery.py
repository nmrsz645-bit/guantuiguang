"""Run the browser preview adapter against an isolated, simulated DOM."""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "自动关推广"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from unit_preview_browser import _PREVIEW_SCRIPT


SIMULATED_DOM = r"""
const {script, scenario} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const advertiserId = "500010101";
const promotionId = "7731000000000000327";
const tabMarker = "guantuiguang-preview-" + "a".repeat(32);
const ids = Array.from({length: 330}, (_, i) => String(7731000000000000000n + BigInt(i)));
const clicked = [];
const pages = [1];
let page = 1;
let rows = [];
let searched = false;
let lastPoint;
let virtualClock = 1000;
let menu;
let dialog;

class FakeElement {
    constructor(kind, text = "", attributes = {}) {
        this.kind = kind;
        this.innerText = this.textContent = text;
        this.attributes = attributes;
        this.classList = new Set();
        this.classList.contains = this.classList.has.bind(this.classList);
        this.isConnected = true;
        this.children = [];
    }
    append(...elements) {
        for (const element of elements) {
            element.parentElement = this;
            this.children.push(element);
        }
    }
    contains(element) {
        return this === element || this.children.some(child => child.contains(element));
    }
    getClientRects() { return [this.getBoundingClientRect()]; }
    getBoundingClientRect() {
        lastPoint = this;
        return {x: 20, y: 45, width: 10, height: 10};
    }
    getAttribute(name) { return this.attributes[name] ?? null; }
    scrollIntoView() {}
    addEventListener() {}
    matches(selector) {
        return this.kind === "more" && selector === ".oc-promotion-operation-more-action";
    }
    closest(selector) {
        for (let node = this; node; node = node.parentElement) {
            if (selector.startsWith("tr,") && node.kind === "row") {
                return node;
            }
            if (selector.startsWith("button,") && ["more", "preview", "pagination"].includes(node.kind)) {
                return node;
            }
            if (selector.startsWith("[role='dialog']") && node.kind === "dialog") {
                return node;
            }
            if (selector === "[role='menu']" && node.kind === "menu") {
                return node;
            }
            if (selector === "li.ovui-page-turner__item" && node.kind === "pagination") {
                return node;
            }
        }
        return null;
    }
    dispatchEvent(event) {
        if (this.kind === "more" && event.type === "mouseenter") {
            menu = new FakeElement("menu");
            const button = new FakeElement("preview", "预览");
            button.unit = this.unit;
            menu.append(button);
        }
        return true;
    }
    click() {
        if (this.kind === "pagination") {
            page = this.destination;
            pages.push(page);
            renderRows();
        }
        if (this.kind === "preview") {
            clicked.push(this.unit);
            menu = undefined;
            dialog = new FakeElement("dialog");
            dialog.append(new FakeElement("title", "单元预览"));
        }
    }
    querySelectorAll(selector) {
        if (this.kind === "row" && selector.includes(".oc-promotion-operation-more-action")) {
            return this.children.filter(item => item.kind === "more");
        }
        if (this.kind === "turner" && selector.includes("--active")) {
            return [new FakeElement("activePage", String(page))];
        }
        if (this.kind === "turner" && selector === ".ovui-page-turner__next-icon") {
            const next = new FakeElement("pagination");
            next.destination = page + 1;
            if (page >= 33) {
                next.classList.add("ovui-page-turner__item--disabled");
                next.attributes["aria-disabled"] = "true";
            }
            const icon = new FakeElement("nextIcon");
            next.append(icon);
            next.parentElement = this;
            return [icon];
        }
        return [];
    }
}

class FakeInput extends FakeElement {
    constructor() {
        super("input", "", {placeholder: "请输入单元ID或名称"});
        this.currentValue = "";
    }
    set value(value) { this.currentValue = value; }
    get value() { return this.currentValue; }
    dispatchEvent(event) {
        if (event.type === "keydown") {
            searched = Boolean(this.value);
            if (searched) {
                // The portal leaves the list address but drops the preview fragment.
                location.hash = "";
            }
            page = 1;
            renderRows();
        }
        return true;
    }
}

const input = new FakeInput();
const turner = new FakeElement("turner");
const body = new FakeElement("body");
function renderRows() {
    const current = searched
        ? []
        : ids.slice((page - 1) * 10, page * 10);
    if (scenario === "duplicate" && page === 1 && !searched) {
        current.unshift(promotionId, promotionId);
    }
    if (scenario === "missing" && !searched) {
        const actual = current.indexOf(promotionId);
        if (actual >= 0) current[actual] = "9" + promotionId;
    }
    rows = current.map(id => {
        const row = new FakeElement("row", "ID: " + id);
        const more = new FakeElement("more");
        more.unit = id;
        row.append(more);
        return row;
    });
}

global.Element = FakeElement;
global.HTMLInputElement = FakeInput;
global.Event = global.KeyboardEvent = global.MouseEvent = class {
    constructor(type, properties) { this.type = type; Object.assign(this, properties); }
};
global.window = global;
global.addEventListener = () => {};
global.location = new URL("https://ad.oceanengine.com/promotion/promote-manage/ad?"
    + "aadvid=" + (scenario === "wrong-account" ? "99" : advertiserId) + "#" + tabMarker);
global.getComputedStyle = () => ({visibility: "visible"});
global.NodeFilter = {SHOW_TEXT: 1};
Date.now = () => virtualClock;
global.setTimeout = (callback, delay) => { virtualClock += delay; callback(); };
global.document = {
    body,
    addEventListener() {},
    elementFromPoint() { return lastPoint; },
    getElementById() { return null; },
    querySelectorAll(selector) {
        if (selector.startsWith("tr,")) return rows;
        if (selector === "input[placeholder],input[aria-label]") return scenario === "pager-only" ? [] : [input];
        if (selector.startsWith(".oc-pagination-wrapper")) return [turner];
        if (selector.startsWith("[role='dialog']")) return dialog ? [dialog] : [];
        return [];
    },
    createTreeWalker(root) {
        const entries = [];
        const visit = element => {
            if (element.textContent) entries.push({nodeValue: element.textContent, parentElement: element});
            element.children.forEach(visit);
        };
        if (root === this) {
            if (menu) visit(menu);
            if (dialog) visit(dialog);
        } else {
            visit(root);
        }
        return {
            index: -1,
            nextNode() {
                this.currentNode = entries[++this.index];
                return Boolean(this.currentNode);
            },
        };
    },
};
renderRows();

(async () => {
    const run = eval(script);
    const request = {action: "open", advertiserId, promotionId, tabMarker};
    const results = [];
    let result;
    let resumeOwnership;
    for (let iteration = 0; iteration < 20; iteration++) {
        result = await run(request);
        results.push(result);
        if (result !== "lookup_pending") break;
        resumeOwnership = await run({...request, action: "owns"});
        if (scenario === "replaced-page") location.hash = "#operator";
    }
    console.log(JSON.stringify({result, results, clicked, pages, resumeOwnership}));
})().catch(error => {
    console.error(error.stack);
    process.exitCode = 1;
});
"""


def node_binary():
    return shutil.which("node") or next((str(path) for path in (
        Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe",
    ) if path.is_file()), None)


@unittest.skipUnless(node_binary(), "Node is needed for the isolated browser-script fixture")
class PreviewLookupRecoveryTests(unittest.TestCase):
    def run_simulation(self, scenario):
        result = subprocess.run(
            [node_binary(), "-e", SIMULATED_DOM],
            input=json.dumps({"script": _PREVIEW_SCRIPT, "scenario": scenario}),
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_finds_exact_unit_on_page_33_and_resumes_on_the_owned_tab(self):
        result = self.run_simulation("late")
        self.assertEqual(result["result"], "opened")
        self.assertIn("lookup_pending", result["results"])
        self.assertEqual(result["resumeOwnership"], "owned")
        self.assertEqual(result["clicked"], ["7731000000000000327"])
        self.assertEqual(max(result["pages"]), 33)

    def test_rejects_different_account_and_ambiguous_rows(self):
        for scenario, expected in (("wrong-account", "page_mismatch"), ("duplicate", "row_ambiguous")):
            with self.subTest(scenario=scenario):
                result = self.run_simulation(scenario)
                self.assertEqual(result["result"], expected)
                self.assertEqual(result["clicked"], [])

    def test_identical_suffix_never_confirms_exact_target(self):
        result = self.run_simulation("missing")
        self.assertEqual(result["result"], "not_found")
        self.assertEqual(result["clicked"], [])

    def test_dedicated_pager_is_a_safe_fallback_when_search_is_absent(self):
        result = self.run_simulation("pager-only")
        self.assertEqual(result["result"], "opened")
        self.assertEqual(result["clicked"], ["7731000000000000327"])
        self.assertEqual(max(result["pages"]), 33)

    def test_navigation_away_from_the_owned_marker_never_clicks(self):
        result = self.run_simulation("replaced-page")
        self.assertEqual(result["results"], ["lookup_pending", "page_mismatch"])
        self.assertEqual(result["clicked"], [])
