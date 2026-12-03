"""Operate the legacy unit preview in the advertiser's browser tab."""

import json
import re


PREVIEW_OPEN_TRANSIENT = frozenset({
    "page_mismatch", "page_busy", "busy", "list_filtered", "search_missing", "search_obscured",
    "search_submit_failed", "search_reset_failed", "pagination_unavailable", "pagination_stalled",
    "pagination_changed",
})
_OPEN_OUTCOMES = PREVIEW_OPEN_TRANSIENT | {
    "opened", "lookup_pending", "not_found", "lookup_limit", "row_ambiguous",
    "more_control_missing", "more_menu_failed", "preview_control_missing",
    "preview_click_failed", "preview_dialog_timeout", "unavailable", "failed",
}


_PREVIEW_SCRIPT = r"""
async ({action, advertiserId, promotionId, tabMarker}) => {
    const stateKey = "__guantuiguangUnitPreview";
    const claimKey = "__guantuiguangUnitPreviewTab";
    let openingClaim = null;

    function onAccountPage(url = location) {
        const query = new URLSearchParams(url.search);
        return url.origin === "https://ad.oceanengine.com"
            && /^\/promotion\/promote-manage\/ad\/?$/.test(url.pathname)
            && query.getAll("aadvid").length === 1 && query.get("aadvid") === advertiserId;
    }

    function matchesClaim(claim) {
        return claim && window[claimKey] === claim && claim.document === document && !claim.interrupted
            && claim.advertiserId === advertiserId && claim.tabMarker === tabMarker
            && typeof claim.promotionId === "string" && /^[0-9]+$/.test(claim.promotionId)
            && (promotionId === null || claim.promotionId === promotionId)
            && claim.state?.dedicatedClaim === claim && !claim.state.interrupted;
    }

    function onExpectedPage() {
        if (!onAccountPage()) {
            if (openingClaim) {
                openingClaim.interrupted = true;
            }
            return false;
        }
        if (!tabMarker) {
            return true;
        }
        const marked = location.hash === "#" + tabMarker;
        if (openingClaim) {
            if ((!marked && location.hash) || window[stateKey] !== openingClaim.state || !matchesClaim(openingClaim)) {
                openingClaim.interrupted = true;
                return false;
            }
            return true;
        }
        return marked || (action === "owns" && location.hash === "");
    }

    const pendingState = window[stateKey];
    if (action === "open" && tabMarker && pendingState?.pagination && matchesClaim(window[claimKey])
        && window[claimKey].state === pendingState) {
        openingClaim = window[claimKey];
    }
    if (!onExpectedPage()) {
        return action === "open" ? "page_mismatch" : "unavailable";
    }

    const rowSelector = "tr,[role='row']";
    const legacyMoreSelector = ".oc-promotion-operation-more-action";
    const controlSelector = "button,[role='button'],[role='menuitem'],a,[tabindex]," + legacyMoreSelector;
    const dialogSelector = "[role='dialog'],[aria-modal='true']";
    const unique = items => items.length === 1 ? items[0] : null;
    const visible = element => element && element.isConnected && element.getClientRects().length > 0
        && getComputedStyle(element).visibility === "visible";
    const normalize = text => (text || "").replace(/\s+/g, " ").trim();

    // Find the element containing the exact label, excluding unrelated ancestor text.
    function labels(root, text) {
        const matches = new Set();
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const parent = walker.currentNode.parentElement;
            if (normalize(walker.currentNode.nodeValue) === text && visible(parent)) {
                matches.add(parent);
            }
        }
        return [...matches];
    }

    function findRows() {
        return [...document.querySelectorAll(rowSelector)].filter(row => {
            if (!visible(row)) {
                return false;
            }
            const explicitId = row.getAttribute("data-promotion-id");
            const labels = [...row.innerText.matchAll(/(?:^|[^A-Za-z0-9])ID\s*[:：]\s*([0-9]+)(?![A-Za-z0-9])/g)]
                .map(match => match[1]);
            return (explicitId || labels[0]) === promotionId && labels.every(id => id === promotionId);
        });
    }

    function controlFor(element, boundary) {
        const control = element.closest(controlSelector);
        return control && control !== boundary && boundary.contains(control) ? control : element;
    }

    function canClick(element) {
        return visible(element) && !element.closest("[disabled],[aria-disabled='true']");
    }

    function unobstructed(element) {
        const rect = element.getBoundingClientRect();
        const top = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return element.contains(top);
    }

    function click(element) {
        if (!canClick(element) || !unobstructed(element)) {
            return false;
        }
        if (typeof element.click === "function") {
            element.click();
        } else {
            element.dispatchEvent(new MouseEvent("click", {bubbles: true}));
        }
        return true;
    }

    function openMore(element) {
        if (!element.matches(legacyMoreSelector)) {
            return click(element);
        }
        if (!canClick(element) || !unobstructed(element)) {
            return false;
        }
        // The legacy IconPark action opens its menu on mouseenter.
        const box = element.getBoundingClientRect();
        const options = {
            view: window,
            clientX: box.x + box.width / 2,
            clientY: box.y + box.height / 2,
        };
        element.dispatchEvent(new MouseEvent("mouseover", {...options, bubbles: true}));
        element.dispatchEvent(new MouseEvent("mouseenter", options));
        return true;
    }

    function threeVerticalDots(icon) {
        const shapes = [...icon.querySelectorAll("circle,path")].filter(visible);
        if (shapes.length !== 1 && shapes.length !== 3) {
            return false;
        }
        const box = icon.getBBox();
        if (box.width <= 0 || box.height <= 2 * box.width) {
            return false;
        }
        if (shapes.length === 1) {
            const path = shapes[0].getAttribute("d") || "";
            return (path.match(/[Mm]/g) || []).length === 3;
        }
        const parts = shapes.map(shape => shape.getBBox()).sort((a, b) => a.y - b.y);
        return parts.every((part, index) => {
            const previous = parts[index - 1];
            return part.width > 0 && part.height > 0 && part.height <= 1.3 * part.width
                && (!previous || part.y >= previous.y + previous.height);
        });
    }

    function findMore(row) {
        const named = candidate => {
            return [candidate.getAttribute("aria-label"), candidate.getAttribute("title")].some(
                label => /^(更多|更多操作|更多选项|more|more actions)$/i.test(normalize(label))
            );
        };
        const trustedSelector = legacyMoreSelector + ",[aria-label],[title]";
        const trusted = [...new Set([...row.querySelectorAll(trustedSelector)]
            .filter(item => item.closest(rowSelector) === row && (item.matches(legacyMoreSelector) || named(item)))
            .map(item => controlFor(item, row)))].filter(canClick);
        if (trusted.length) {
            return unique(trusted);
        }
        const cell = unique([...row.querySelectorAll("td,[role='cell'],[role='gridcell']")].filter(
            item => item.closest(rowSelector) === row && labels(item, "编辑").length
                && labels(item, "复制").length
        ));
        if (!cell) {
            return null;
        }
        const explicitSelector = legacyMoreSelector + ",[aria-haspopup],[aria-label],[title]";
        const explicit = [...cell.querySelectorAll(explicitSelector)].filter(
            item => item.matches(legacyMoreSelector) || item.getAttribute("aria-haspopup") === "menu" ||
                named(item)
        );
        const dots = ["⋮", "…", "..."].flatMap(label => labels(cell, label));
        const icons = [...cell.querySelectorAll("svg")].filter(
            icon => visible(icon) && threeVerticalDots(icon)
        );
        return unique([...new Set([...explicit, ...dots, ...icons]
            .map(item => controlFor(item, cell)))].filter(canClick));
    }

    function findPreviewItem(previous, more) {
        return unique(labels(document, "预览").filter(item => {
            if (previous.has(item)) {
                return false;
            }
            const menuIds = [more.getAttribute("aria-controls"), more.getAttribute("aria-owns")]
                .flatMap(value => (value || "").split(/\s+/)).filter(Boolean);
            if (menuIds.some(id => document.getElementById(id)?.contains(item))) {
                return canClick(item);
            }
            const anchor = more.getBoundingClientRect();
            const rect = item.getBoundingClientRect();
            if (Math.abs(anchor.x - rect.x) > 180 || Math.abs(anchor.y - rect.y) > 220) {
                return false;
            }
            if (item.closest("[role='menu']")) {
                return canClick(item);
            }
            let scope = item.parentElement;
            for (let depth = 0; scope && scope !== document.body && depth < 4; depth++, scope = scope.parentElement) {
                const neighbors = ["删除", "日志", "诊断"].filter(label => labels(scope, label).length);
                if (neighbors.length >= 2 && labels(scope, "预览").length === 1) {
                    return canClick(item);
                }
            }
            return false;
        }));
    }

    function findClose(scope) {
        if (scope.matches(".ovui-modal")) {
            const icons = [...scope.querySelectorAll(":scope > .ovui-modal__close-icon")].filter(canClick);
            if (icons.length) {
                return unique(icons);
            }
        }
        const named = [...scope.querySelectorAll("button,[role='button'],[aria-label],[title],[class]")].filter(item => {
            const label = normalize(item.getAttribute("aria-label") || item.getAttribute("title"));
            const closeClass = [...item.classList].some(name => /(?:^|[-_])(?:modal|dialog)[-_]close(?:$|[-_])/.test(name));
            return /^(关闭|close)$/i.test(label) || closeClass;
        });
        const crosses = ["×", "✕", "✖"].flatMap(label => labels(scope, label));
        return unique([...new Set([...named, ...crosses]
            .map(item => controlFor(item, scope)))].filter(canClick));
    }

    function findDialog() {
        const title = unique(labels(document, "单元预览"));
        if (!title) {
            return null;
        }
        const dialog = title.closest(dialogSelector + ",.ovui-modal");
        if (dialog) {
            return dialog;
        }
        let scope = title.parentElement;
        for (let depth = 0; scope && scope !== document.body && depth < 5; depth++, scope = scope.parentElement) {
            if (findClose(scope)) {
                return scope;
            }
        }
        return null;
    }

    function visibleDialogs() {
        return [...document.querySelectorAll(dialogSelector + ",.ovui-modal")].filter(visible);
    }

    function claimDedicatedTab(state) {
        const claim = {document, advertiserId, promotionId, tabMarker, state, released: false, interrupted: false};
        const onInteraction = event => {
            if (event.isTrusted) {
                claim.interrupted = true;
            }
        };
        for (const type of ["pointerdown", "click", "keydown", "input", "wheel"]) {
            document.addEventListener(type, onInteraction, true);
        }
        window.addEventListener("hashchange", event => {
            const next = new URL(event.newURL);
            if (!onAccountPage(next) || (next.hash && next.hash !== "#" + tabMarker)) {
                claim.interrupted = true;
            }
        });
        state.dedicatedClaim = claim;
        window[claimKey] = claim;
        return claim;
    }

    function searchBoxes() {
        const explicit = /^(?:请输入|输入|搜索)?(?:推广)?单元\s*ID(?:或(?:单元)?名称)?(?:后)?(?:回车)?(?:搜索)?$/i;
        return [...document.querySelectorAll("input[placeholder],input[aria-label]")]
            .filter(input => canClick(input) && !input.readOnly && [
                input.getAttribute("placeholder"), input.getAttribute("aria-label"),
            ].some(label => explicit.test(normalize(label))));
    }

    function searchBox() {
        return unique(searchBoxes());
    }

    function searchIcons(input) {
        const wrapper = input.closest(".ovui-input__wrapper");
        return wrapper ? [...wrapper.querySelectorAll(".ovui-input__suffix iconpark-icon[name='oc-icon-search']")]
            .filter(icon => icon.closest(".ovui-input__wrapper") === wrapper) : [];
    }

    function setSearchValue(input, text) {
        const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
        setValue.call(input, text);
        input.dispatchEvent(new Event("input", {bubbles: true}));
    }

    async function submitSearch(input, text) {
        if (!onExpectedPage() || searchBox() !== input) {
            return false;
        }
        const icons = searchIcons(input);
        const usesIcon = icons.length > 0;
        if (usesIcon && (!canClick(unique(icons)) || !unobstructed(icons[0]))) {
            return false;
        }
        const previous = input.value;
        const stillOwnsValue = () => onExpectedPage() && searchBox() === input && input.value === text;
        setSearchValue(input, text);
        if (usesIcon) {
            // The legacy field updates its model on input and submits via the adjacent search icon.
            await Promise.resolve();
            if (stillOwnsValue() && click(unique(searchIcons(input)))) {
                return true;
            }
        } else if (stillOwnsValue()) {
            input.dispatchEvent(new KeyboardEvent("keydown", {
                key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true
            }));
            return true;
        }
        if (stillOwnsValue()) {
            setSearchValue(input, previous);
        }
        return false;
    }

    function pageSnapshot() {
        const turner = unique([...document.querySelectorAll(".oc-pagination-wrapper .ovui-page-turner")].filter(visible));
        const current = turner && unique([...turner.querySelectorAll(":scope > li.ovui-page-turner__item--active")].filter(visible));
        const number = current && normalize(current.innerText);
        if (!/^[1-9][0-9]{0,4}$/.test(number || "")) {
            return null;
        }
        const rowIds = [...document.querySelectorAll(rowSelector)].filter(visible)
            .map(row => row.innerText.match(/(?:^|[^A-Za-z0-9])ID\s*[:：]\s*([0-9]+)/)?.[1])
            .filter(Boolean).sort().join(",");
        return {turner, number: Number(number), rowIds};
    }

    function numberedPage(page, number) {
        return unique([...page.turner.querySelectorAll(":scope > li.ovui-page-turner__item")]
            .filter(item => visible(item) && normalize(item.innerText) === String(number)));
    }

    function nextPage(page) {
        const icon = unique([...page.turner.querySelectorAll(".ovui-page-turner__next-icon")].filter(visible));
        const item = icon?.closest("li.ovui-page-turner__item");
        return item?.parentElement === page.turner ? item : null;
    }

    function observeManualInput(state, input) {
        const observer = new AbortController();
        const wrapper = input.closest(".ovui-input__wrapper") || input;
        const onInteraction = event => {
            const target = event.target;
            if (event.isTrusted && target instanceof Element &&
                (wrapper.contains(target) || target.closest(".oc-pagination-wrapper"))) {
                state.interrupted = true;
            }
        };
        for (const type of ["pointerdown", "click", "keydown"]) {
            document.addEventListener(type, onInteraction, {capture: true, signal: observer.signal});
        }
        state.stopWatching = () => observer.abort();
    }

    function paginationAllowed(state) {
        if (state.interrupted || !onExpectedPage() || labels(document, "单元预览").length) {
            return false;
        }
        const inputs = searchBoxes();
        return (inputs.length === 1 && inputs[0].value === "") ||
            (state.pagerOnly && inputs.length === 0);
    }

    async function movePage(state, page, number, control, deadline) {
        if (!paginationAllowed(state) || pageSnapshot()?.number !== page.number ||
            !control || control.classList.contains("ovui-page-turner__item--disabled") || Date.now() >= deadline) {
            return null;
        }
        control.scrollIntoView({block: "nearest", inline: "nearest"});
        if (!paginationAllowed(state) || !click(control)) {
            return null;
        }
        state.ownPage = number;
        const next = await waitFor(() => {
            if (!paginationAllowed(state)) {
                return {aborted: true};
            }
            const rendered = pageSnapshot();
            if (rendered?.number === number && rendered.rowIds && rendered.rowIds !== page.rowIds) {
                return rendered;
            }
            return rendered && rendered.number !== page.number && rendered.number !== number
                ? {aborted: true} : null;
        }, Math.max(0, Math.min(1900, deadline - Date.now())));
        return next && !next.aborted ? next : null;
    }

    async function findByPagination(state) {
        const maxPages = 120;
        const pagesPerPass = 6;
        const deadline = Date.now() + 4000;
        let page = await waitFor(() => {
            if (!paginationAllowed(state)) {
                return {aborted: true};
            }
            const current = pageSnapshot();
            return current?.rowIds ? current : null;
        }, 1900);
        if (!page || page.aborted) {
            return {status: page?.aborted ? "page_mismatch" : "pagination_unavailable"};
        }
        const progress = state.pagination ??= {
            visited: 0, cursor: page.number, rowIds: page.rowIds, atStart: page.number === 1,
        };
        const record = next => {
            progress.cursor = next.number;
            progress.rowIds = next.rowIds;
            progress.atStart = true;
            progress.visited++;
            state.ownPage = next.number;
            progress.movingTo = null;
        };
        if (progress.movingTo) {
            if (page.number === progress.movingTo && page.rowIds !== progress.rowIds) {
                record(page);
            } else if ((page.number === progress.cursor || page.number === progress.movingTo) &&
                Date.now() < progress.moveDeadline) {
                return {status: "lookup_pending"};
            } else {
                return {status: "pagination_stalled"};
            }
        } else if (page.number !== progress.cursor || page.rowIds !== progress.rowIds) {
            return {status: "pagination_changed"};
        }
        state.ownPage = page.number;
        const advance = async (number, control) => {
            const next = await movePage(state, page, number, control, deadline);
            if (next) {
                record(next);
                page = next;
                return null;
            }
            if (tabMarker && state.ownPage === number && paginationAllowed(state)) {
                progress.movingTo = number;
                progress.moveDeadline = Date.now() + 6000;
                return "lookup_pending";
            }
            return "pagination_stalled";
        };
        if (!progress.atStart) {
            const status = await advance(1, numberedPage(page, 1));
            if (status) {
                return {status};
            }
        }
        let turned = 0;
        for (;;) {
            if (!paginationAllowed(state) || pageSnapshot()?.number !== progress.cursor) {
                return {status: "page_mismatch"};
            }
            const rows = findRows();
            if (rows.length) {
                return {rows};
            }
            const control = nextPage(page);
            if (!control) {
                return {status: "pagination_unavailable"};
            }
            if (control.classList.contains("ovui-page-turner__item--disabled") ||
                control.getAttribute("aria-disabled") === "true") {
                return {status: "not_found"};
            }
            if (progress.visited >= maxPages - 1) {
                return {status: "lookup_limit"};
            }
            if (turned >= pagesPerPass || Date.now() + 500 >= deadline) {
                return {status: tabMarker ? "lookup_pending" : "lookup_limit"};
            }
            const status = await advance(page.number + 1, control);
            if (status) {
                return {status};
            }
            turned++;
        }
    }

    async function release(state, status) {
        const input = state.searched && !state.dedicatedClaim && !state.interrupted && onExpectedPage() ? searchBox() : null;
        if (input && input.value === promotionId) {
            await submitSearch(input, "");
        }
        if (!state.dedicatedClaim && state.ownPage && state.originalPage &&
            state.ownPage !== state.originalPage && paginationAllowed(state)) {
            const page = pageSnapshot();
            if (page?.number === state.ownPage) {
                await movePage(state, page, state.originalPage, numberedPage(page, state.originalPage), Date.now() + 1900);
            }
        }
        state.stopWatching?.();
        if (window[stateKey] === state) {
            delete window[stateKey];
            if (state.dedicatedClaim) {
                state.dedicatedClaim.released = true;
            }
        }
        return status;
    }

    async function waitFor(read, milliseconds) {
        const deadline = Date.now() + milliseconds;
        do {
            const found = read();
            if (found) {
                return found;
            }
            await new Promise(resolve => setTimeout(resolve, 120));
        } while (Date.now() < deadline);
        return null;
    }

    const active = window[stateKey];
    if (action === "owns") {
        const claim = window[claimKey];
        if (claim || active?.dedicatedClaim) {
            if (!tabMarker || !matchesClaim(claim) || (active !== claim.state && (active || !claim.released))) {
                return "unavailable";
            }
            const titles = labels(document, "单元预览");
            const claimedDialog = active?.dialog;
            if (visibleDialogs().some(dialog => !titles.length || !(claimedDialog instanceof Element) ||
                (!dialog.contains(claimedDialog) && !claimedDialog.contains(dialog)))) {
                return "unavailable";
            }
            if (!titles.length) {
                const searchValue = searchBox()?.value;
                return !searchValue || (claim.state.searched && searchValue === claim.promotionId)
                    ? "owned" : "unavailable";
            }
        }
        if (!tabMarker || !active || active.interrupted ||
            typeof active.promotionId !== "string" || !/^[0-9]+$/.test(active.promotionId) ||
            (promotionId !== null && active.promotionId !== promotionId) ||
            (active.tabMarker !== undefined && active.tabMarker !== tabMarker) ||
            !(active.title instanceof Element) || normalize(active.title.textContent) !== "单元预览" ||
            !(active.dialog instanceof Element)) {
            return "unavailable";
        }
        const titles = labels(document, "单元预览");
        if (!titles.length) {
            return "owned";
        }
        return unique(titles) === active.title && findDialog() === active.dialog ? "owned" : "unavailable";
    }

    if (action === "close") {
        if (!active || active.promotionId !== promotionId) {
            return "already_closed";
        }
        const titles = labels(document, "单元预览");
        if (!titles.length) {
            return release(active, "already_closed");
        }
        const title = unique(titles);
        const dialog = findDialog();
        if (!dialog || !title || (dialog !== active.dialog && title !== active.title)) {
            return "unavailable";
        }
        const control = findClose(dialog);
        if (!control || !click(control)) {
            return "unavailable";
        }
        const closed = await waitFor(() => !visible(dialog) || !labels(dialog, "单元预览").length, 2000);
        return closed ? release(active, "closed") : "failed";
    }

    if ((active && !openingClaim) || labels(document, "单元预览").length) {
        return "page_busy";
    }
    if (tabMarker && !openingClaim && (window[claimKey] || visibleDialogs().length)) {
        return "page_busy";
    }
    if (tabMarker && !openingClaim && searchBox()?.value) {
        return "list_filtered";
    }
    const state = openingClaim?.state || {promotionId, tabMarker, searched: false, dialog: null, title: null, interrupted: false,
        originalPage: null, ownPage: null};
    if (!openingClaim) {
        window[stateKey] = state;
    }
    if (tabMarker && !openingClaim) {
        // The list can remove the marker with a same-document URL update while searching.
        openingClaim = claimDedicatedTab(state);
    }
    let rows = state.pagination ? [] : findRows();
    if (!rows.length && !state.pagination) {
        const input = searchBox();
        const initialPage = pageSnapshot();
        state.originalPage = initialPage?.number ?? null;
        if (!input) {
            if (!tabMarker || searchBoxes().length || !initialPage?.rowIds) {
                return release(state, "search_missing");
            }
            state.pagerOnly = true;
        } else {
            if (input.value) {
                return release(state, "list_filtered");
            }
            observeManualInput(state, input);
            input.scrollIntoView({block: "nearest", inline: "nearest"});
            if (!unobstructed(input)) {
                return release(state, "search_obscured");
            }
            if (!await submitSearch(input, promotionId)) {
                return release(state, "search_submit_failed");
            }
            state.searched = true;
            rows = await waitFor(() => {
                if (state.interrupted || !onExpectedPage() || searchBox()?.value !== promotionId) {
                    return [];
                }
                const found = findRows();
                return found.length ? found : null;
            }, 3500) || [];
            if (!rows.length) {
                if (state.interrupted || !onExpectedPage() || searchBox()?.value !== promotionId) {
                    return release(state, "page_mismatch");
                }
                if (!state.originalPage || labels(document, "单元预览").length) {
                    return release(state, "pagination_unavailable");
                }
                const filtered = pageSnapshot();
                if (!await submitSearch(input, "")) {
                    return release(state, "search_reset_failed");
                }
                state.searched = false;
                const reset = await waitFor(() => {
                    if (!paginationAllowed(state)) {
                        return {aborted: true};
                    }
                    const restored = pageSnapshot();
                    if (restored?.rowIds &&
                        (restored.rowIds === initialPage?.rowIds || restored.rowIds !== filtered?.rowIds)) {
                        return restored;
                    }
                    return null;
                }, 1600);
                if (!reset || reset.aborted) {
                    return release(state, "search_reset_failed");
                }
            }
        }
    }
    if (!rows.length) {
        if (state.advancing) {
            return "lookup_pending";
        }
        state.advancing = true;
        let lookup;
        try {
            lookup = await findByPagination(state);
        } finally {
            state.advancing = false;
        }
        if (lookup.status === "lookup_pending") {
            return lookup.status;
        }
        if (!lookup.rows) {
            return release(state, lookup.status);
        }
        rows = lookup.rows;
    }
    const ownsPosition = () => !state.interrupted && onExpectedPage() &&
        (!openingClaim || !visibleDialogs().length) &&
        (!state.searched || searchBox()?.value === promotionId) &&
        (!state.ownPage || (paginationAllowed(state) && pageSnapshot()?.number === state.ownPage));
    if (!ownsPosition()) {
        return release(state, "page_mismatch");
    }
    const row = unique(rows);
    if (!row) {
        return release(state, "row_ambiguous");
    }
    const more = findMore(row);
    if (!more) {
        return release(state, "more_control_missing");
    }
    const previous = new Set(labels(document, "预览"));
    more.scrollIntoView({block: "nearest", inline: "nearest"});
    if (!ownsPosition() || !openMore(more)) {
        return release(state, "more_menu_failed");
    }
    const sameRow = () => ownsPosition() && unique(findRows()) === row && !labels(document, "单元预览").length;
    const menuProbe = () => sameRow() ? findPreviewItem(previous, more) : null;
    let item = await waitFor(menuProbe, 1100);
    if (!item && sameRow() && more.matches(legacyMoreSelector) &&
        !labels(document, "预览").some(label => !previous.has(label)) && click(more)) {
        item = await waitFor(menuProbe, 1100);
    }
    if (!sameRow()) {
        return release(state, "page_mismatch");
    }
    if (!item) {
        return release(state, "preview_control_missing");
    }
    const itemControl = item.closest(controlSelector);
    if (!click(canClick(itemControl) && normalize(itemControl.innerText) === "预览" ? itemControl : item)) {
        return release(state, "preview_click_failed");
    }
    const title = await waitFor(() => unique(labels(document, "单元预览")), 3000);
    if (!onExpectedPage() || !title) {
        return release(state, "preview_dialog_timeout");
    }
    state.pagination = null;
    state.title = title;
    state.dialog = findDialog();
    return "opened";
}
"""


def _perform(cdp, action, advertiser_id, promotion_id, statuses, tab_marker=None):
    advertiser_id = str(advertiser_id)
    promotion_id = None if action == "owns" and promotion_id is None else str(promotion_id)
    if not re.fullmatch(r"[0-9]+", advertiser_id) or (
        promotion_id is not None and not re.fullmatch(r"[0-9]+", promotion_id)
    ):
        return "unavailable"
    arguments = json.dumps({"action": action, "advertiserId": advertiser_id,
                            "promotionId": promotion_id, "tabMarker": tab_marker})
    expression = f"({_PREVIEW_SCRIPT})({arguments})"
    result = cdp.eval(expression, timeout=17) if action == "open" else cdp.eval(expression)
    return result if isinstance(result, str) and result in statuses else "failed"


def open_unit_preview(cdp, advertiser_id, promotion_id, *, tab_marker=None):
    """Open the exact unit's preview, returning its observed browser outcome."""
    return _perform(cdp, "open", advertiser_id, promotion_id, _OPEN_OUTCOMES, tab_marker)


def owns_unit_preview(cdp, advertiser_id, promotion_id=None, *, tab_marker):
    """Check the same-document tab claim or the recorded legacy preview dialog."""
    if not isinstance(tab_marker, str) or not re.fullmatch(r"guantuiguang-preview-[0-9a-f]{32}", tab_marker):
        return False
    return _perform(cdp, "owns", advertiser_id, promotion_id, ("owned",), tab_marker) == "owned"


def close_unit_preview(cdp, advertiser_id, promotion_id):
    """Close only the preview opened by this adapter for the same unit."""
    return _perform(cdp, "close", advertiser_id, promotion_id,
                    ("closed", "already_closed", "unavailable", "failed"))
