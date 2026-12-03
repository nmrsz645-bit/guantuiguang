import argparse
import http.client
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, suppress
from datetime import datetime, timedelta
from pathlib import Path

from dedicated_chrome_restart import stop_dedicated_chrome
from preview_qr_evidence import PreviewQrWatch
from preview_settings import preview_wait_minutes
from preview_tabs import TARGET_ID, close_preview_tab, create_preview_tab, find_preview_tab, is_preview_tab
from unit_list_refresh import refresh_unit_list
from unit_preview_browser import PREVIEW_OPEN_TRANSIENT, close_unit_preview, open_unit_preview, owns_unit_preview

try:
    import websocket
except Exception:
    websocket = None


# A desktop build supplies a writable data folder; source installs preserve
# their original folder-based layout when the variable is absent.
ROOT = Path(os.environ.get("OCEANENGINE_ROOT") or Path(__file__).resolve().parent)
CONFIG_FILE = ROOT / "config.json"
STATE_WRITE_LOCK = threading.Lock()
STATE_SAVE_PENDING = threading.Event()
STATE_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)
TOKEN_REFRESH_REUSE_SECONDS = 60
_token_file_locks_lock = threading.Lock()
_token_file_locks = {}
_recent_token_refreshes = {}
LOG_DIR = ROOT / "rizhi"
DATA_DIR = ROOT / "data"
MAIN_LOG = LOG_DIR / "monitor.log"
EVENT_LOG = LOG_DIR / "events.jsonl"
CRASH_LOG = LOG_DIR / "crash.log"
STATE_FILE = DATA_DIR / "unit_state.json"
LOCK_FILE = DATA_DIR / "monitor.lock"
AUTH_STATUS_FILE = LOG_DIR / "授权状态.txt"
OPEN_API_BASE = "https://api.oceanengine.com"
HEARTBEAT_SECONDS = int(os.getenv("OCEANENGINE_HEARTBEAT_SECONDS", "60"))
AUTO_AUTH_TIMEOUT_SECONDS = int(os.getenv("OCEANENGINE_AUTO_AUTH_TIMEOUT_SECONDS", "240"))
LOG_RETENTION_HOURS = int(os.getenv("OCEANENGINE_LOG_RETENTION_HOURS", "72"))
LOG_CLEANUP_INTERVAL_SECONDS = 60 * 60
PREVIEW_HOLD_SECONDS = 5 * 60
PREVIEW_RETRY_SECONDS = 5 * 60
PREVIEW_MAX_ATTEMPTS = 3
PREVIEW_ADAPTER_REVISION = 8
PREVIEW_TAB_BACKOFF_SECONDS = 60
PREVIEW_LOOKUP_RETENTION_SECONDS = 8 * 60
PREVIEW_TAB_CLOSE_REVISION = 2
PREVIEW_TAB_CLOSE_RETRY_SECONDS = 40
PREVIEW_TABS_PER_BROWSER = 3
LISTING_REFRESH_SECONDS = 40
QR_REQUEST_TIMEOUT_SECONDS = 8
QR_REQUEST_RESPONSE_GRACE_SECONDS = 2
BROWSER_HEALTH_PROBE_SECONDS = 3
MINIMUM_SCAN_REST_SECONDS = 10
CHROME_TIMEOUT_RESTART_THRESHOLD = 3
CHROME_RESTART_MAX_ATTEMPTS = 3
CHROME_RESTART_COOLDOWN_SECONDS = 180
_listing_refresh_times = {}
_preview_starting_ports = set()
_preview_qr_watches = {}
_last_log_cleanup = 0.0


class AuthRequired(RuntimeError):
    pass


class BrowserUnavailable(RuntimeError):
    pass


class BrowserCommandTimeout(BrowserUnavailable):
    pass


class BrowserTimeoutRecovery:
    def __init__(self):
        self.timeouts = {}
        self.attempts = {}
        self.last_attempt = {}
        self.awaiting_recovery = {}

    def after_scan(self, config, state, advertisers, timed_out, responses, rescan):
        port = config["chrome_debug_port"]
        browser = port, config["chrome_profile_dir"]
        previous = self.timeouts.get(browser, {})
        consecutive = {item: previous.get(item, 0) + 1 for item in timed_out}
        self.timeouts[browser] = consecutive
        if self._reset_if_recovered(browser, advertisers, responses):
            return
        affected = [item for item in advertisers if consecutive.get(item, 0) >= CHROME_TIMEOUT_RESTART_THRESHOLD]
        if not affected:
            return
        attempts = self.attempts.get(browser, 0)
        if attempts >= CHROME_RESTART_MAX_ATTEMPTS or monitor_stopping():
            return
        now = time.monotonic()
        if browser in self.last_attempt and now - self.last_attempt[browser] < CHROME_RESTART_COOLDOWN_SECONDS:
            return
        self.last_attempt[browser] = now
        self.awaiting_recovery.setdefault(browser, set()).update(affected)
        self.timeouts[browser] = {}
        for advertiser in affected:
            if monitor_stopping():
                return
            try:
                replaced = rebuild_account_listing(port, advertiser)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                replaced = False
            if replaced and not monitor_stopping():
                log("已重建专用 Chrome 列表页，立即补扫", port=port, advertiser_id=advertiser)
                rescan(advertiser)
                if advertiser not in timed_out:
                    continue
            break
        else:
            self._reset_if_recovered(browser, advertisers, responses)
            return
        if monitor_stopping():
            return
        attempts += 1
        self.attempts[browser] = attempts
        log("列表页未能恢复扫描，正在重开专用 Chrome", port=port, attempt=attempts)
        try:
            restart_chrome(config, state, advertisers)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            log("专用 Chrome 自动重开未完成，继续定时检测", port=port, attempt=attempts,
                reason=str(exc) if type(exc) is RuntimeError else type(exc).__name__)
        else:
            log("专用 Chrome 已重开，立即补扫受影响账户", port=port, attempt=attempts)
            for advertiser in advertisers:
                if advertiser in timed_out and not monitor_stopping():
                    rescan(advertiser)
        if self._reset_if_recovered(browser, advertisers, responses):
            return
        if attempts == CHROME_RESTART_MAX_ATTEMPTS:
            log("专用 Chrome 本次故障已用完自动重开次数，继续定时检测", port=port, attempts=attempts)

    def _reset_if_recovered(self, browser, advertisers, responses):
        targets = self.awaiting_recovery.get(browser)
        if targets is not None:
            targets.intersection_update(advertisers)
            targets.difference_update(responses)
            if targets:
                return False
            self.awaiting_recovery.pop(browser, None)
        elif not all(item in responses for item in advertisers):
            return False
        if not self.timeouts.get(browser):
            self.timeouts.pop(browser, None)
        self.attempts.pop(browser, None)
        if self.last_attempt.pop(browser, None) is not None:
            log("专用 Chrome 已恢复读取单元列表", port=browser[0])
        return True


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cleanup_old_logs(force=False):
    """Keep diagnostic output bounded, including log files that are appended forever."""
    global _last_log_cleanup
    now_ts = time.time()
    if not force and now_ts - _last_log_cleanup < LOG_CLEANUP_INTERVAL_SECONDS:
        return
    _last_log_cleanup = now_ts
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.now() - timedelta(hours=max(1, LOG_RETENTION_HOURS))
    cutoff_ts = cutoff.timestamp()
    for path in LOG_DIR.rglob("*"):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime < cutoff_ts:
                path.unlink()
                continue
            if path.suffix.lower() not in {".log", ".jsonl"}:
                continue
            kept = []
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                timestamp = None
                if line.startswith("[") and len(line) >= 20:
                    try:
                        timestamp = datetime.strptime(line[1:20], "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        pass
                elif path.suffix.lower() == ".jsonl":
                    try:
                        raw_time = json.loads(line).get("time")
                        timestamp = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        pass
                if timestamp is None or timestamp >= cutoff:
                    kept.append(line)
            new_text = "\n".join(kept)
            if kept:
                new_text += "\n"
            path.write_text(new_text, encoding="utf-8")
        except OSError:
            # Logging must never stop the monitor.
            continue


def log(message, **fields):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs()
    line = f"[{now_text()}] {message}"
    if fields:
        line += " " + json.dumps(fields, ensure_ascii=False, default=str)
    print(line, flush=True)
    with MAIN_LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    payload = {"time": now_text(), "message": message, **fields}
    with EVENT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")


def auto_reauthorize():
    script = ROOT / "write_auth_code.py"
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--auth-service"]
    elif not script.exists():
        log("自动重新授权脚本不存在", script=str(script))
        return False
    else:
        command = [sys.executable, str(script)]
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    log("开始自动重新授权", script=str(script), timeout_seconds=AUTO_AUTH_TIMEOUT_SECONDS)
    try:
        result = subprocess.run(
            command,
            cwd=str(ROOT),
            env=env,
            timeout=AUTO_AUTH_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        log("自动重新授权超时，等待下轮继续尝试", timeout_seconds=AUTO_AUTH_TIMEOUT_SECONDS)
        return False
    except Exception as exc:
        log("自动重新授权异常，等待下轮继续尝试", error=str(exc))
        return False
    if result.returncode == 0:
        write_auth_status("正常", "授权失效后已自动重新获取")
        log("自动重新授权成功")
        return True
    log("自动重新授权失败，等待下轮继续尝试", returncode=result.returncode)
    return False


def write_auth_status(status, detail=None):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lines = [
        f"状态: {status}",
        f"时间: {now_text()}",
    ]
    if detail:
        lines.append(f"说明: {detail}")
    lines.append("")
    lines.append("如果显示需要重新授权，请双击“重新授权并写入.bat”。")
    AUTH_STATUS_FILE.write_text("\n".join(lines), encoding="utf-8")


def write_crash_log(title, error):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with CRASH_LOG.open("a", encoding="utf-8") as f:
        f.write(f"[{now_text()}] {title}: {error}\n")
        f.write(traceback.format_exc())
        f.write("\n")


def is_refresh_invalid(result):
    code = str(result.get("code") or "")
    msg = str(result.get("message") or result.get("api_message") or result.get("msg") or "")
    return code == "40103" or "refresh_token" in msg and ("失效" in msg or "重新授权" in msg)


def load_config():
    if not CONFIG_FILE.exists():
        raise RuntimeError(f"缺少配置文件: {CONFIG_FILE}")
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))


def normalize_main_accounts(config):
    accounts = config.get("main_accounts")
    if not accounts:
        advertisers = [str(x).strip() for x in config.get("advertiser_ids", []) if str(x).strip()]
        if not advertisers:
            return []
        return [{
            "id": "main_01",
            "name": config.get("main_account_name") or "主账户01",
            "enabled": True,
            "advertiser_ids": advertisers,
            "chrome_debug_port": int(config.get("chrome_debug_port", 9222)),
            "chrome_profile_dir": config.get("chrome_profile_dir", "chrome-debug-profile"),
            "token_file": config.get("token_file", "oceanengine_tokens.json"),
        }]
    normalized = []
    used_ports = set()
    for index, account in enumerate(accounts, start=1):
        if not account or account.get("enabled") is False:
            continue
        advertisers = [str(x).strip() for x in account.get("advertiser_ids", []) if str(x).strip()]
        if not advertisers:
            continue
        account_id = str(account.get("id") or f"main_{index:02d}")
        port = int(account.get("chrome_debug_port") or (9221 + index))
        if port in used_ports:
            raise RuntimeError(f"主账户端口重复: {port}")
        used_ports.add(port)
        normalized.append({
            "id": account_id,
            "name": str(account.get("name") or account_id),
            "enabled": True,
            "advertiser_ids": advertisers,
            "chrome_debug_port": port,
            "chrome_profile_dir": account.get("chrome_profile_dir") or f"chrome-profiles/{account_id}",
            "token_file": account.get("token_file") or f"tokens/{account_id}.json",
            "app_id": account.get("app_id"),
            "app_secret": account.get("app_secret"),
            "redirect_uri": account.get("redirect_uri"),
            "allow_close": account.get("allow_close", True),
        })
    return normalized


def account_config(config, account):
    merged = dict(config)
    merged["chrome_debug_port"] = account["chrome_debug_port"]
    merged["chrome_profile_dir"] = account["chrome_profile_dir"]
    merged["token_file"] = account["token_file"]
    merged["main_account_id"] = account["id"]
    merged["main_account_name"] = account["name"]
    if account.get("app_id"):
        merged["app_id"] = account["app_id"]
    if account.get("app_secret"):
        merged["app_secret"] = account["app_secret"]
    if account.get("redirect_uri"):
        merged["redirect_uri"] = account["redirect_uri"]
    if account.get("allow_close") is False:
        merged["dry_run"] = True
    return merged


try:
    from main_accounts import normalize_main_accounts as normalize_main_accounts
except Exception:
    pass


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"units": {}, "last_cycle": None}
    except (json.JSONDecodeError, UnicodeDecodeError):
        backup = STATE_FILE.with_suffix(f".broken-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        STATE_FILE.replace(backup)
        log("状态文件损坏，已备份并重建", backup=str(backup))
        return {"units": {}, "last_cycle": None}


def save_state(state):
    with STATE_WRITE_LOCK:
        tmp = None
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=STATE_FILE.parent,
                prefix=f"{STATE_FILE.stem}-", suffix=".tmp", delete=False,
            ) as stream:
                tmp = Path(stream.name)
                json.dump(state, stream, ensure_ascii=False, indent=2)
            for delay in (*STATE_REPLACE_RETRY_DELAYS, None):
                try:
                    tmp.replace(STATE_FILE)
                    break
                except OSError as error:
                    busy = isinstance(error, PermissionError) or getattr(error, "winerror", None) in (5, 32, 33)
                    if delay is None or not busy:
                        raise
                    time.sleep(delay)
        except OSError as error:
            if not STATE_SAVE_PENDING.is_set():
                STATE_SAVE_PENDING.set()
                with suppress(OSError):
                    log("监控状态暂时无法保存，暂停新的预览和关单元操作", code=getattr(error, "winerror", None) or error.errno)
            return False
        finally:
            if tmp is not None:
                with suppress(OSError):
                    tmp.unlink(missing_ok=True)
        if STATE_SAVE_PENDING.is_set():
            STATE_SAVE_PENDING.clear()
            with suppress(OSError):
                log("监控状态保存恢复")
        return True


def pid_running(pid):
    if not pid:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False
    except Exception:
        return False


def acquire_lock():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            data = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        old_pid = data.get("pid")
        if pid_running(old_pid):
            raise RuntimeError(f"监控已经在运行，PID={old_pid}")
        log("发现旧锁文件但进程不存在，自动清理", old_pid=old_pid)
        LOCK_FILE.unlink(missing_ok=True)
    LOCK_FILE.write_text(json.dumps({"pid": os.getpid(), "started_at": now_text()}, ensure_ascii=False), encoding="utf-8")


def release_lock():
    try:
        if LOCK_FILE.exists():
            data = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
            if int(data.get("pid", 0)) == os.getpid():
                LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def find_chrome():
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
    ]
    for item in candidates:
        if item and Path(item).exists():
            return item
    raise RuntimeError("没有找到 Google Chrome，请先安装谷歌浏览器，或设置 CHROME_PATH")


def http_json(url, timeout=10, method="GET", body=None, headers=None):
    data = None
    req_headers = headers or {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **req_headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = {"raw": text}
        parsed["http_status"] = exc.code
        return parsed
    except (urllib.error.URLError, TimeoutError) as exc:
        return {
            "code": "network_error",
            "message": str(exc),
            "http_status": None,
        }


LISTING_ORIGIN = "https://ad.oceanengine.com"
LISTING_PATH = "/promotion/promote-manage/ad"
LISTING_REBUILD_SECONDS = 10
_preferred_listing_targets = {}
_pending_listing_targets = {}


def _devtools_request(port, path, *, method="GET", timeout=3):
    # Use the local socket directly so a proxy or redirect cannot handle DevTools requests.
    with closing(http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)) as client:
        client.request(method, path)
        with client.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"Chrome 调试接口状态码 {response.status}")
            return response.read()


def devtools_targets(port, *, timeout=3):
    try:
        targets = json.loads(_devtools_request(port, "/json", timeout=timeout))
    except (OSError, RuntimeError, http.client.HTTPException, ValueError) as error:
        log("Chrome 调试端口未返回页面列表", port=port, reason=type(error).__name__)
        return []
    if isinstance(targets, list):
        return [target for target in targets if isinstance(target, dict)]
    log("Chrome 调试端口未返回页面列表", port=port, result_type=type(targets).__name__)
    return []


def open_devtools_page(port, url, *, timeout=5):
    encoded = urllib.parse.quote(url, safe=":/?&=%")
    return json.loads(_devtools_request(port, f"/json/new?{encoded}", method="PUT", timeout=timeout))


def _local_page_target(target, port):
    if not isinstance(target, dict):
        return False
    target_id = target.get("id")
    if target.get("type") != "page" or not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
        return False
    try:
        debugger = urllib.parse.urlsplit(target.get("webSocketDebuggerUrl") or "")
    except (TypeError, ValueError):
        return False
    return (
        debugger.scheme == "ws" and debugger.netloc in {f"127.0.0.1:{port}", f"localhost:{port}"}
        and debugger.path == f"/devtools/page/{target_id}" and not debugger.query and not debugger.fragment
    )


def _verified_listing_target(target, port, advertiser_id, marker):
    if not _local_page_target(target, port):
        return False
    try:
        page = urllib.parse.urlsplit(target.get("url") or "")
    except (TypeError, ValueError):
        return False
    return (
        page.scheme == "https" and page.netloc == "ad.oceanengine.com"
        and page.path.rstrip("/") == LISTING_PATH
        and urllib.parse.parse_qs(page.query, keep_blank_values=True).get("aadvid") == [advertiser_id]
        and page.fragment == marker
    )


def _listing_ready(cdp, advertiser_id, *, timeout):
    advertiser = json.dumps(advertiser_id)
    return cdp.eval(
        f"""(() => {{
            const accounts = new URLSearchParams(location.search).getAll("aadvid");
            return location.origin === "{LISTING_ORIGIN}"
                && location.pathname.replace(/[/]$/, "") === "{LISTING_PATH}"
                && accounts.length === 1 && accounts[0] === {advertiser}
                && !location.hash.startsWith("#guantuiguang-preview-")
                && document.readyState !== "loading";
        }})()""",
        timeout=timeout,
    ) is True


def _close_owned_listing(port, advertiser_id, metadata, *, excluded_targets=(), timeout=2):
    target_id, marker = metadata
    deadline = time.monotonic() + timeout
    targets = devtools_targets(port, timeout=timeout)
    if not targets:
        return False
    if target_id is None:
        marked = [item for item in targets if _verified_listing_target(item, port, advertiser_id, marker)]
        if len(marked) > 1:
            return False
        target = marked[0] if marked else None
    else:
        target = next((item for item in targets if item.get("id") == target_id), None)
    if target is None:
        return True
    remaining = deadline - time.monotonic()
    if (
        remaining <= 0 or monitor_stopping() or target["id"] in excluded_targets
        or not _verified_listing_target(target, port, advertiser_id, marker)
    ):
        return False
    try:
        _devtools_request(port, f"/json/close/{target['id']}", timeout=remaining)
    except (OSError, RuntimeError, http.client.HTTPException):
        return False
    return True


def rebuild_account_listing(port, advertiser_id, *, excluded_targets=()):
    """Prepare a responsive exact-account tab and reserve it for the next actual scan."""
    advertiser_id = str(advertiser_id)
    if not advertiser_id.isascii() or not advertiser_id.isdigit() or monitor_stopping():
        return False
    port = int(port)
    if not 1 <= port <= 65535:
        return False
    key = port, advertiser_id
    excluded_targets = set(excluded_targets)
    deadline = time.monotonic() + LISTING_REBUILD_SECONDS
    # When a previous candidate could not be removed, reuse it or wait for Chrome
    # to release it. Each account can have at most one preferred and one spare tab.
    spare = _pending_listing_targets.get(key)
    if spare and spare[0] in excluded_targets:
        return False
    if spare and _close_owned_listing(port, advertiser_id, spare, excluded_targets=excluded_targets):
        _pending_listing_targets.pop(key, None)
        spare = None
    try:
        if not spare:
            marker = "guantuiguang-listing-" + uuid.uuid4().hex
            url = f"{LISTING_ORIGIN}{LISTING_PATH}?aadvid={advertiser_id}#{marker}"
            remaining = deadline - time.monotonic()
            if remaining <= 0 or monitor_stopping():
                return False
            try:
                created = open_devtools_page(port, url, timeout=min(5, remaining))
            except (OSError, RuntimeError, ValueError, http.client.HTTPException):
                # Chrome may create the page without returning its ID.
                _pending_listing_targets[key] = (None, marker)
                return False
            if not _local_page_target(created, port):
                _pending_listing_targets[key] = (None, marker)
                return False
            if created["id"] in excluded_targets:
                return False
            spare = created["id"], marker
            _pending_listing_targets[key] = spare
        target_id, marker = spare
        if target_id in excluded_targets:
            return False
        while (remaining := deadline - time.monotonic()) > 0 and not monitor_stopping():
            targets = devtools_targets(port, timeout=min(2, remaining))
            matching = [
                item for item in targets
                if (target_id is None or item.get("id") == target_id)
                and item.get("id") not in excluded_targets
                and _verified_listing_target(item, port, advertiser_id, marker)
            ]
            target = matching[0] if len(matching) == 1 else None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if target:
                try:
                    with Cdp(port, advertiser_id, target=target, connect_timeout=min(1, remaining)) as cdp:
                        remaining = deadline - time.monotonic()
                        ready = remaining > 0 and _listing_ready(cdp, advertiser_id, timeout=min(2, remaining))
                except Exception:
                    ready = False
                if ready and time.monotonic() < deadline and not monitor_stopping():
                    old = _preferred_listing_targets.get(key)
                    current = target["id"], marker
                    _preferred_listing_targets[key] = current
                    _pending_listing_targets.pop(key, None)
                    if old and old != current and not _close_owned_listing(
                        port, advertiser_id, old, excluded_targets=excluded_targets,
                    ):
                        _pending_listing_targets[key] = old
                    return True
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.25, remaining))
    except (OSError, RuntimeError, ValueError, http.client.HTTPException):
        pass
    if spare and not monitor_stopping() and _close_owned_listing(
        port, advertiser_id, spare, excluded_targets=excluded_targets,
    ):
        _pending_listing_targets.pop(key, None)
    return False


def ensure_chrome(config, first_advertiser):
    port = int(config.get("chrome_debug_port", 9222))
    profile = ROOT / config.get("chrome_profile_dir", "chrome-debug-profile")
    url = f"https://ad.oceanengine.com/promotion/promote-manage/ad?aadvid={first_advertiser}"
    try:
        targets = devtools_targets(port)
        if targets:
            return port
    except Exception:
        pass
    chrome = find_chrome()
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--start-maximized",
        "--disable-features=Translate",
        url,
    ]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("已启动专用 Chrome", port=port, profile=str(profile))
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if devtools_targets(port):
                return port
        except Exception:
            pass
        time.sleep(1)
    raise BrowserUnavailable("专用 Chrome 启动后未在限时内提供调试页面")


def monitor_stopping():
    return any((DATA_DIR / name).exists() for name in ("desktop-stop.flag", "stop-supervisor.flag"))


def restart_chrome(config, state, advertisers):
    if monitor_stopping():
        raise RuntimeError("监控正在停止")
    port = config["chrome_debug_port"]
    stop_dedicated_chrome(port, ROOT / config["chrome_profile_dir"])
    reschedule_interrupted_previews(state, port, advertisers)
    if monitor_stopping():
        raise RuntimeError("监控正在停止")
    ensure_chrome(config, advertisers[0])


class Cdp:
    def __init__(self, port, advertiser_id, *, target=None, excluded_targets=(), connect_timeout=10, on_event=None):
        if websocket is None:
            raise RuntimeError("缺少 websocket-client，请先运行 首次安装.bat")
        self.port = port
        self.advertiser_id = str(advertiser_id)
        self.target = target
        self.target_id = None
        self.excluded_targets = frozenset(excluded_targets)
        self.connect_timeout = connect_timeout
        self.on_event = on_event
        self.ws = None
        self.next_id = 1

    def __enter__(self):
        target = self.target if self.target is not None else self.pick_target()
        self.target_id = target.get("id")
        try:
            self.ws = websocket.create_connection(
                target["webSocketDebuggerUrl"], timeout=self.connect_timeout, suppress_origin=True,
            )
        except (websocket.WebSocketTimeoutException, TimeoutError) as exc:
            raise BrowserCommandTimeout("连接专用 Chrome 页面超时") from exc
        except (websocket.WebSocketException, OSError) as exc:
            raise BrowserUnavailable("无法连接专用 Chrome 页面") from exc
        self.ws.settimeout(45)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass

    def pick_target(self):
        targets = devtools_targets(self.port)
        pages = [
            target for target in targets
            if target.get("type") == "page"
            and target.get("webSocketDebuggerUrl")
            and target.get("id") not in self.excluded_targets
            and not is_preview_tab(target)
        ]
        key = int(self.port), self.advertiser_id
        preferred = _preferred_listing_targets.get(key)
        if preferred:
            preferred_id, marker = preferred
            for target in pages:
                if target.get("id") == preferred_id and _verified_listing_target(
                    target, self.port, self.advertiser_id, marker,
                ):
                    return target
            if targets:
                _preferred_listing_targets.pop(key, None)
        account_pages = []
        for target in pages:
            url = urllib.parse.urlsplit(target.get("url") or "")
            if url.scheme != "https" or url.hostname != "ad.oceanengine.com":
                continue
            if urllib.parse.parse_qs(url.query).get("aadvid") != [self.advertiser_id]:
                continue
            if url.path.rstrip("/") == "/promotion/promote-manage/ad":
                return target
            account_pages.append(target)
        page_url = f"https://ad.oceanengine.com/promotion/promote-manage/ad?aadvid={self.advertiser_id}"
        try:
            target = open_devtools_page(self.port, page_url)
            time.sleep(3)
            return target
        except Exception:
            pass
        if account_pages:
            return account_pages[0]
        for target in pages:
            if urllib.parse.urlsplit(target.get("url") or "").hostname == "ad.oceanengine.com":
                return target
        if pages:
            return pages[0]
        raise BrowserUnavailable("没有找到可调试的 Chrome 页面")

    def command(self, method, params, *, timeout=45):
        msg_id = self.next_id
        self.next_id += 1
        deadline = time.monotonic() + timeout
        try:
            self.ws.settimeout(timeout)
            self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params}))
            while (remaining := deadline - time.monotonic()) > 0:
                self.ws.settimeout(remaining)
                res = json.loads(self.ws.recv())
                if res.get("id") != msg_id:
                    if self.on_event and "method" in res:
                        self.on_event(res)
                    continue
                if res.get("error"):
                    raise RuntimeError("浏览器未能执行请求")
                return res.get("result") or {}
        except (websocket.WebSocketTimeoutException, TimeoutError) as exc:
            raise BrowserCommandTimeout(f"浏览器接口等待超时 {timeout} 秒，已跳过本轮") from exc
        except (websocket.WebSocketConnectionClosedException, OSError) as exc:
            raise BrowserUnavailable("专用 Chrome 页面连接中断") from exc
        raise BrowserCommandTimeout("CDP 执行超时")

    def eval(self, expression, *, timeout=45):
        reply = self.command("Runtime.evaluate", {
            "expression": expression,
            "awaitPromise": True,
            "returnByValue": True,
            "timeout": 60000,
        }, timeout=timeout)
        if reply.get("exceptionDetails"):
            raise RuntimeError("浏览器未能执行请求")
        result = reply.get("result") or {}
        return result.get("value", result)

    def fetch_json(self, path, method="GET", body=None, *, request_timeout=None):
        body_js = "undefined" if body is None else json.dumps(body, ensure_ascii=False)
        deadline_ms = 0 if request_timeout is None else request_timeout * 1000
        expr = f"""
        (async () => {{
          const controller = {deadline_ms} ? new AbortController() : null;
          const timer = controller ? setTimeout(() => controller.abort(), {deadline_ms}) : null;
          try {{
            const resp = await fetch({json.dumps(path)}, {{
              method: {json.dumps(method)},
              credentials: 'include',
              headers: {{'content-type': 'application/json'}},
              body: {body_js} === undefined ? undefined : JSON.stringify({body_js}),
              signal: controller?.signal
            }});
            const text = await resp.text();
            let data = null;
            try {{ data = JSON.parse(text); }} catch(e) {{ data = {{raw: text}}; }}
            return {{ok: resp.ok, status: resp.status, data}};
          }} catch (error) {{
            if (!controller?.signal.aborted) throw error;
            return {{ok: false, status: null, data: null, timed_out: true}};
          }} finally {{
            if (timer !== null) clearTimeout(timer);
          }}
        }})()
        """
        if request_timeout is None:
            return self.eval(expr)
        return self.eval(expr, timeout=request_timeout + QR_REQUEST_RESPONSE_GRACE_SECONDS)


def today_range():
    day = datetime.now().strftime("%Y-%m-%d")
    return day, day


def list_units(cdp, advertiser_id, page, page_size):
    st, et = today_range()
    body = {
        "project_ids": [],
        "project_status": [-1],
        "promotion_status": [-1],
        "page": page,
        "limit": page_size,
        "fields": [],
        "cascade_fields": [],
        "campaign_type": [1],
        "sort_stat": "create_time",
        "isSophonx": 1,
        "sort_order": 1,
        "st": st,
        "et": et,
    }
    path = f"/ad/api/promotion/ads/list?aadvid={advertiser_id}"
    result = cdp.fetch_json(path, "POST", body)
    return result


def preview_info(cdp, advertiser_id, promotion_id, auto_ad_id):
    params = urllib.parse.urlencode({
        "aadvid": str(advertiser_id),
        "promotion_id": str(promotion_id),
        "ad_id": str(auto_ad_id or promotion_id),
    })
    return cdp.fetch_json(
        f"/superior/api/promote/ads/get_preview_info?{params}", "GET",
        request_timeout=QR_REQUEST_TIMEOUT_SECONDS,
    )


def token_data(token_file):
    if not token_file.exists():
        raise RuntimeError(f"缺少授权文件: {token_file}")
    data = json.loads(token_file.read_text(encoding="utf-8-sig"))
    token = ((data.get("token_response") or {}).get("data") or {}).get("access_token")
    refresh = ((data.get("token_response") or {}).get("data") or {}).get("refresh_token")
    if not token:
        raise RuntimeError("授权文件里没有 access_token，请重新授权")
    return token, refresh, data


def refresh_token(config, *, rejected_token=None):
    token_file = (ROOT / config.get("token_file", "oceanengine_tokens.json")).resolve()
    cache_key = token_file, str(config.get("app_id") or "")
    with _token_file_locks_lock:
        file_lock = _token_file_locks.setdefault(token_file, threading.Lock())
    with file_lock:
        token, refresh, saved = token_data(token_file)
        if rejected_token is not None and token != rejected_token:
            return token
        snapshot = token, refresh, saved.get("saved_at")
        cached = _recent_token_refreshes.get(cache_key)
        if rejected_token is None and cached and cached[0] == snapshot and time.monotonic() < cached[1]:
            return token
        _recent_token_refreshes.pop(cache_key, None)
        if not refresh:
            return token
        return _refresh_token_locked(config, token_file, saved, token, refresh, cache_key)


def _refresh_token_locked(config, token_file, saved, token, refresh, cache_key):
    body = {
        "app_id": config["app_id"],
        "secret": config["app_secret"],
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }
    requested_at = time.monotonic()
    result = http_json(f"{OPEN_API_BASE}/open_api/oauth2/refresh_token/", method="POST", body=body, timeout=30)
    # Authorization can be imported in the desktop process while the request is in flight.
    current_token, _, current = token_data(token_file)
    if current != saved:
        return current_token
    if not isinstance(result, dict):
        log("access_token 刷新返回格式异常，继续使用旧 token")
        return token
    payload = result.get("data")
    if result.get("code") == 0 and isinstance(payload, dict) and payload.get("access_token"):
        saved["token_response"] = result
        saved["saved_at"] = now_text()
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            expires_in = float(payload.get("expires_in", TOKEN_REFRESH_REUSE_SECONDS))
        except (TypeError, ValueError, OverflowError):
            expires_in = TOKEN_REFRESH_REUSE_SECONDS
        reuse_for = min(TOKEN_REFRESH_REUSE_SECONDS, max(0, expires_in))
        access_token = payload["access_token"]
        _recent_token_refreshes[cache_key] = (
            (access_token, payload.get("refresh_token"), saved["saved_at"]), requested_at + reuse_for,
        )
        write_auth_status("正常", "access_token 已自动刷新")
        log("access_token 已刷新")
        return access_token
    if is_refresh_invalid(result):
        write_auth_status("需要重新授权", "refresh_token 已失效")
        log("refresh_token 已失效，已停止本轮关推广，请运行重新授权并写入.bat", code=result.get("code"), http_status=result.get("http_status"))
        raise AuthRequired("refresh_token 已失效，请运行 重新授权并写入.bat")
    log("access_token 刷新失败，继续使用旧 token", code=result.get("code"), http_status=result.get("http_status"))
    return token


def close_unit_open_api(config, advertiser_id, promotion_id):
    body = {
        "advertiser_id": int(advertiser_id),
        "data": [
            {
                "promotion_id": int(promotion_id),
                "opt_status": "DISABLE",
            }
        ],
    }

    def send_close(access_token):
        return http_json(
            f"{OPEN_API_BASE}/open_api/v3.0/promotion/status/update/", method="POST", body=body,
            headers={"Access-Token": access_token}, timeout=30,
        )

    access_token = refresh_token(config)
    result = send_close(access_token)
    if isinstance(result, dict) and str(result.get("code")) == "40105":
        replacement = refresh_token(config, rejected_token=access_token)
        if replacement != access_token:
            log("关闭单元的凭证被拒绝，已取得新凭证，重试一次", advertiser_id=advertiser_id,
                promotion_id=promotion_id, code=40105)
            return send_close(replacement)
    return result


def close_result_confirms_unit(result, promotion_id):
    if result.get("code") != 0:
        return False
    details = result.get("data")
    if not isinstance(details, dict) or details.get("errors"):
        return False
    confirmed = details.get("promotion_ids")
    return isinstance(confirmed, list) and any(str(item) == str(promotion_id) for item in confirmed)


def unit_status_text(ad):
    return " ".join(str(ad.get(k) or "") for k in [
        "promotion_status_name",
        "promotion_status_first_name",
        "promotion_status_second_name",
    ])


def is_unit_open(ad):
    text = f"{unit_status_text(ad)} {ad.get('project_status_name') or ''}"
    opt = ad.get("ad_opt_status")
    if any(word in text for word in ("已暂停", "已删除")):
        return False
    return opt == 0 or any(word in text for word in ("投放中", "启用中"))


def unit_reported_off(ad):
    opt = ad.get("ad_opt_status")
    if (type(opt) is int and opt in (0, 1)) or opt in ("0", "1"):
        return str(opt) == "1"
    return any(
        word in unit_status_text(ad) for word in ("已暂停", "已删除", "已关闭", "已停用")
    )


def prepare_close_verification(state, unit_state):
    retry_delays = (10, 30, 60, 120)
    now = time.time()
    with STATE_WRITE_LOCK:
        previous = unit_state.get("close_verification")
        if previous and 0 < previous["retry_after"] - now <= retry_delays[-1]:
            return None
        attempts = previous["attempts"] + 1 if previous else 1
        delay = retry_delays[min(attempts - 1, len(retry_delays) - 1)]
        pending = {"attempts": attempts, "retry_after": now + delay, "outcome": "awaiting_response"}
        unit_state["close_verification"] = pending
    # Save the intention before sending the request. After a crash, the next
    # scan can use the actual switch state even when the response was lost.
    if save_state(state):
        return pending, delay
    with STATE_WRITE_LOCK:
        if previous:
            unit_state["close_verification"] = previous
        else:
            unit_state.pop("close_verification", None)
    return None


def ad_summary(ad):
    return {
        "promotion_id": str(ad.get("promotion_id") or ""),
        "auto_ad_id": str(ad.get("auto_ad_id") or ""),
        "ad_id": str(ad.get("ad_id") or ""),
        "name": ad.get("promotion_name") or ad.get("name"),
        "project_name": ad.get("project_name"),
        "ad_opt_status": ad.get("ad_opt_status"),
        "promotion_status": ad.get("promotion_status"),
        "promotion_status_name": ad.get("promotion_status_name"),
        "promotion_status_first_name": ad.get("promotion_status_first_name"),
        "promotion_status_second_name": ad.get("promotion_status_second_name"),
        "is_preview_able": ad.get("is_preview_able"),
    }


def response_data_dict(result):
    data = result.get("data") if isinstance(result, dict) else None
    return data if isinstance(data, dict) else {}


def preview_payload_dict(prev):
    outer = response_data_dict(prev)
    inner = outer.get("data")
    if isinstance(inner, dict):
        return inner
    return outer


def preview_status(result):
    outer = response_data_dict(result)
    payload = preview_payload_dict(result)
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or not isinstance(result.get("data"), dict)
        or any(
            "raw" in data or data.get("code") not in (None, 0, "0")
            for data in (outer, payload)
        )
    ):
        return "error"
    for key in ("preview_url", "qr_code_url"):
        url = payload.get(key)
        if isinstance(url, str) and url.strip():
            return "ready"
    if (
        outer.get("code") in (0, "0")
        or isinstance(outer.get("data"), dict)
        or any(key in payload for key in ("preview_url", "qr_code_url"))
    ):
        return "pending"
    return "error"


def active_preview_slots(state, advertiser_id):
    with STATE_WRITE_LOCK:
        primary = state.setdefault("active_previews", {})
        extra = state.setdefault("active_preview_tabs", {})
        slots = {
            task["promotion_id"]: (extra, key, task)
            for key, task in extra.items() if task["advertiser_id"] == advertiser_id
        }
        if advertiser_id in primary:
            task = primary[advertiser_id]
            slots[task["promotion_id"]] = (primary, advertiser_id, task)
        return slots


def reschedule_interrupted_previews(state, port, advertisers):
    for key in list(_preview_qr_watches):
        if key[0] == port:
            watch = _preview_qr_watches.pop(key, None)
            if watch is not None:
                watch.stop()
    with STATE_WRITE_LOCK:
        units = state.get("units", {})
        primary = state.get("active_previews", {})
        for advertiser_id in advertisers:
            task = primary.pop(advertiser_id, None)
            if task:
                wait = units.get(f"{advertiser_id}:{task['promotion_id']}", {}).get("qr_wait", {})
                wait.pop("previewed", None)
        for task in state.get("active_preview_tabs", {}).values():
            if task["port"] == port:
                wait = units.get(f"{task['advertiser_id']}:{task['promotion_id']}", {}).get("qr_wait", {})
                wait.pop("previewed", None)
                task["close_at"] = 0
                task.pop("next_close_at", None)
        for task in state.get("blocked_preview_tabs", {}).values():
            if task["port"] == port:
                task["retry_at"] = 0
        lookups = state.get("preview_lookup_tabs", {})
        for key, task in list(lookups.items()):
            if task["port"] == port:
                record_blocked_preview_tab(state, task["advertiser_id"], port, task["tab"], task["promotion_id"])
                state["blocked_preview_tabs"][f"{port}:{task['tab']['target_id']}"]["retry_at"] = 0
                del lookups[key]
        for key in list(_listing_refresh_times):
            if key[0] == port:
                del _listing_refresh_times[key]


def record_blocked_preview_tab(state, advertiser_id, port, tab, promotion_id):
    state.setdefault("blocked_preview_tabs", {})[f"{port}:{tab['target_id']}"] = {
        "advertiser_id": advertiser_id, "port": port, "tab": tab,
        "promotion_id": promotion_id, "retry_at": time.time() + PREVIEW_RETRY_SECONDS,
        "close_revision": PREVIEW_TAB_CLOSE_REVISION,
    }


def close_queue_preview_tab(port, advertiser_id, tab, promotion_id=None):
    def verify_owned(target):
        with Cdp(port, advertiser_id, target=target, connect_timeout=5) as tab_cdp:
            return owns_unit_preview(tab_cdp, advertiser_id, promotion_id, tab_marker=tab["marker"])

    return close_preview_tab(port, advertiser_id, tab, verify_owned=verify_owned)


def preview_watch_key(port, advertiser_id, promotion_id, tab):
    return port, str(advertiser_id), str(promotion_id), tab["target_id"], tab["marker"]


def stop_preview_watch(port, advertiser_id, promotion_id, tab):
    key = preview_watch_key(port, advertiser_id, promotion_id, tab)
    watch = _preview_qr_watches.pop(key, None)
    if watch is not None:
        watch.stop()


def browser_preview_ready(slot, port, advertiser_id, promotion_id, auto_ad_id=None):
    task = slot[2] if slot else {}
    tab = task.get("tab")
    if (
        not tab or task.get("port") != port or task.get("advertiser_id") != advertiser_id
        or task.get("promotion_id") != promotion_id or time.time() >= task["close_at"]
    ):
        return False
    watch = _preview_qr_watches.get(preview_watch_key(port, advertiser_id, promotion_id, tab))
    return (
        watch is not None and watch.matches(advertiser_id, promotion_id, auto_ad_id)
        and watch.is_ready()
    )


def finish_unit_preview(cdp, slot, state, advertiser_id, *, qr_ready=False, disable_preview=False):
    tasks, key, task = slot
    now = time.time()
    before_deadline = now < task["close_at"]
    dedicated = "tab" in task
    retry_with_new_check = dedicated and task.get("close_revision") != PREVIEW_TAB_CLOSE_REVISION
    if before_deadline and not (qr_ready or disable_preview):
        return False
    if now < task.get("next_close_at", 0) and not retry_with_new_check:
        return False
    promotion_id = task["promotion_id"]
    try:
        if dedicated:
            closed = close_queue_preview_tab(task["port"], advertiser_id, task["tab"], promotion_id)
            result = "closed" if closed else "unavailable"
        else:
            result = close_unit_preview(cdp, advertiser_id, promotion_id)
    except Exception as exc:
        result = type(exc).__name__
    with STATE_WRITE_LOCK:
        if result in ("closed", "already_closed"):
            tasks.pop(key, None)
            if disable_preview:
                message = "自动点击预览已停用，已结束单元预览"
            else:
                message = "二维码已生成，单元预览提前结束" if before_deadline else "五分钟预览已结束"
        else:
            attempts = task.get("close_attempts", 0) + 1
            task["close_attempts"] = attempts
            if dedicated:
                task["close_revision"] = PREVIEW_TAB_CLOSE_REVISION
            retry_seconds = PREVIEW_TAB_CLOSE_RETRY_SECONDS if dedicated and (qr_ready or disable_preview) else PREVIEW_RETRY_SECONDS
            retry_at = time.time() + retry_seconds
            task["next_close_at"] = min(retry_at, task["close_at"]) if before_deadline else retry_at
            if attempts >= PREVIEW_MAX_ATTEMPTS:
                tasks.pop(key, None)
                if dedicated:
                    record_blocked_preview_tab(state, advertiser_id, task["port"], task["tab"], promotion_id)
            message = "关闭单元预览弹窗失败"
        released = key not in tasks
    if dedicated and released:
        stop_preview_watch(task["port"], advertiser_id, promotion_id, task["tab"])
    log(message, advertiser_id=advertiser_id, promotion_id=promotion_id, result=result)
    return released


def lookup_preview_target(port, advertiser_id, tab, *, resuming):
    target = find_preview_tab(port, advertiser_id, tab)
    if target or not resuming:
        return target
    # A search can replace the URL hash. A hashless tab is eligible for the
    # subsequent ownership check only if its target and account still match.
    return next((
        item for item in devtools_targets(port)
        if item.get("id") == tab["target_id"] and _verified_listing_target(item, port, advertiser_id, "")
    ), None)


def open_preview_in_new_tab(
    port, advertiser_id, promotion_id, *, existing_targets, on_created, resume_tab=None, auto_ad_id=None,
):
    if resume_tab is None:
        try:
            tab = create_preview_tab(port, advertiser_id, limit=PREVIEW_TABS_PER_BROWSER, existing_targets=existing_targets)
        except Exception:
            return "tab_create_failed", None
        if tab is None:
            return "tab_capacity", None
        recorded = on_created(tab)
    else:
        tab = resume_tab
        recorded = True

    ready_script = """
        document.readyState !== "loading" && Boolean(
            document.querySelector(".oc-promotion-operation-more-action,"
                + "[data-promotion-id], input[placeholder*='单元ID'], input[aria-label*='单元ID'],"
                + ".oc-pagination-wrapper .ovui-page-turner"))
    """
    deadline = time.monotonic() + 8
    result = "tab_ready_timeout" if recorded else "tab_state_save_failed"
    action_attempted = resume_tab is not None
    watch = None
    while recorded and time.monotonic() < deadline:
        try:
            target = lookup_preview_target(port, advertiser_id, tab, resuming=resume_tab is not None)
        except Exception:
            result = "tab_lookup_failed"
            time.sleep(0.25)
            continue
        if target is not None:
            try:
                with Cdp(port, advertiser_id, target=target, connect_timeout=2) as cdp:
                    try:
                        ready = True if resume_tab else cdp.eval(ready_script, timeout=2)
                    except RuntimeError:
                        # Chrome may replace its execution context while the tab loads.
                        ready = False
                    if ready is True:
                        try:
                            if resume_tab and not owns_unit_preview(
                                cdp, advertiser_id, promotion_id, tab_marker=tab["marker"],
                            ):
                                result = "lookup_claim_lost"
                                break
                        except Exception:
                            result = "lookup_claim_lost"
                            break
                        try:
                            watch = PreviewQrWatch(
                                advertiser_id, promotion_id,
                                lambda on_event: Cdp(port, advertiser_id, target=target,
                                                     connect_timeout=2, on_event=on_event),
                                preview_status, tab_marker=tab["marker"], auto_ad_id=auto_ad_id,
                            )
                            if watch.start():
                                watch.arm()
                            else:
                                watch.stop()
                                watch = None
                        except Exception:
                            if watch is not None:
                                watch.stop()
                            watch = None
                        try:
                            action_attempted = True
                            result = open_unit_preview(cdp, advertiser_id, promotion_id, tab_marker=tab["marker"])
                        except Exception:
                            result = "tab_action_failed"
                        break
                    result = "tab_ready_timeout"
            except Exception:
                result = "tab_connect_failed"
        time.sleep(0.25)

    if result == "opened":
        if watch is not None:
            _preview_qr_watches[preview_watch_key(port, advertiser_id, promotion_id, tab)] = watch
        return result, tab
    if watch is not None:
        watch.stop()
    if result == "lookup_pending":
        return result, tab
    try:
        if action_attempted:
            closed = close_queue_preview_tab(port, advertiser_id, tab, promotion_id)
        else:
            closed = close_preview_tab(port, advertiser_id, tab)
    except Exception:
        closed = False
    if not closed:
        log("预览标签页未能关闭，保留该标签的位置", advertiser_id=advertiser_id, promotion_id=promotion_id)
    return result, None if closed else tab


def preview_target_ids(state, port):
    return {
        task["tab"]["target_id"]
        for group in ("active_preview_tabs", "blocked_preview_tabs", "preview_lookup_tabs")
        for task in state.get(group, {}).values()
        if task["port"] == port
    }


def start_queued_previews(state, port, candidates_by_advertiser):
    with STATE_WRITE_LOCK:
        continuing = set(state.get("preview_lookup_tabs", {}))
    eligible = sorted(
        (f"{advertiser_id}:{promotion_id}" not in continuing, wait["queued_at"], advertiser_id, promotion_id, wait)
        for advertiser_id, candidates in candidates_by_advertiser.items()
        for promotion_id, wait in candidates.items()
    )
    if not eligible or not save_state(state):
        return
    attempts = 0
    for _, _, advertiser_id, promotion_id, wait in eligible:
        if attempts >= PREVIEW_TABS_PER_BROWSER or STATE_SAVE_PENDING.is_set():
            break
        task_key = f"{advertiser_id}:{promotion_id}"
        with STATE_WRITE_LOCK:
            existing_targets = preview_target_ids(state, port)
            if port in _preview_starting_ports:
                break
            lookups = state.setdefault("preview_lookup_tabs", {})
            lookup = lookups.get(task_key)
            resume_tab = lookup["tab"] if lookup and lookup["port"] == port else None
            if not resume_tab and len(existing_targets) >= PREVIEW_TABS_PER_BROWSER:
                continue
            primary = state.setdefault("active_previews", {})
            extra = state.setdefault("active_preview_tabs", {})
            if wait.get("previewed") or task_key in extra or primary.get(advertiser_id, {}).get("promotion_id") == promotion_id:
                continue
            backoff = state.setdefault("preview_tab_retry_at", {})
            if not resume_tab and time.time() < backoff.get(advertiser_id, 0):
                continue
            auto_ad_id = state.get("units", {}).get(task_key, {}).get("auto_ad_id")
            _preview_starting_ports.add(port)
        recorded_key = None

        def record_created(tab):
            nonlocal recorded_key
            recorded_key = f"{port}:{tab['target_id']}"
            with STATE_WRITE_LOCK:
                record_blocked_preview_tab(state, advertiser_id, port, tab, promotion_id)
            return save_state(state)

        attempts += 1
        try:
            try:
                options = {"resume_tab": resume_tab} if resume_tab else {}
                if auto_ad_id:
                    options["auto_ad_id"] = auto_ad_id
                result, tab = open_preview_in_new_tab(
                    port, advertiser_id, promotion_id, existing_targets=existing_targets, on_created=record_created,
                    **options,
                )
                if result == "opened" and not tab:
                    result = "tab_action_failed"
            except Exception as exc:
                result, tab = "tab_action_failed", resume_tab
                log("预览标签页操作异常", advertiser_id=advertiser_id, promotion_id=promotion_id, error=type(exc).__name__)
                keep_recorded_tab = True
            else:
                keep_recorded_tab = result not in ("opened", "lookup_pending") and tab is not None
            if result == "tab_capacity":
                break
            with STATE_WRITE_LOCK:
                if recorded_key is not None and not keep_recorded_tab:
                    state["blocked_preview_tabs"].pop(recorded_key, None)
                lookups.pop(task_key, None)
                if result == "opened":
                    wait["previewed"] = True
                    extra[task_key] = {
                        "advertiser_id": advertiser_id, "promotion_id": promotion_id, "port": port,
                        "tab": tab, "close_at": time.time() + PREVIEW_HOLD_SECONDS,
                    }
                    message = "二维码等待时长已到，已打开单元预览"
                elif result == "lookup_pending" and tab:
                    lookups[task_key] = {
                        "advertiser_id": advertiser_id, "promotion_id": promotion_id, "port": port,
                        "tab": tab, "updated_at": time.time(),
                    }
                    message = "专用预览正在继续查找该单元"
                else:
                    if tab and recorded_key is None:
                        record_blocked_preview_tab(state, advertiser_id, port, tab, promotion_id)
                    if result.startswith("tab_") or result == "list_filtered":
                        backoff[advertiser_id] = time.time() + PREVIEW_TAB_BACKOFF_SECONDS
                        message = "专用预览标签暂不可用，任务继续排队"
                    elif result in PREVIEW_OPEN_TRANSIENT or result == "lookup_claim_lost":
                        transient = min(wait.get("transient_attempts", 0) + 1, 5)
                        wait["transient_attempts"] = transient
                        wait["retry_at"] = time.time() + transient * PREVIEW_TAB_BACKOFF_SECONDS
                        message = "预览步骤暂时不可用，稍后重建专用页再试"
                    else:
                        wait.pop("transient_attempts", None)
                        if result != "busy":
                            wait["attempts"] = wait.get("attempts", 0) + 1
                        wait["retry_at"] = time.time() + PREVIEW_RETRY_SECONDS
                        message = "本轮未能打开单元预览"
            log(message, advertiser_id=advertiser_id, promotion_id=promotion_id, result=result)
            save_state(state)
        finally:
            with STATE_WRITE_LOCK:
                _preview_starting_ports.remove(port)


def retire_preview_lookups(state, items):
    for key, task in items:
        port, advertiser_id, promotion_id, tab = (
            task["port"], task["advertiser_id"], task["promotion_id"], task["tab"],
        )
        try:
            closed = close_queue_preview_tab(port, advertiser_id, tab, promotion_id)
        except Exception:
            closed = False
        with STATE_WRITE_LOCK:
            state["preview_lookup_tabs"].pop(key, None)
            if not closed:
                record_blocked_preview_tab(state, advertiser_id, port, tab, promotion_id)
    if items:
        save_state(state)


def reconcile_preview_lookups(state, port, browser_jobs, enabled):
    now = time.time()
    expired = []
    with STATE_WRITE_LOCK:
        for key, task in state.get("preview_lookup_tabs", {}).items():
            if task["port"] != port:
                continue
            job = browser_jobs.get(task["advertiser_id"])
            if (not enabled or now - task["updated_at"] >= PREVIEW_LOOKUP_RETENTION_SECONDS
                or (job and job[2] and task["promotion_id"] not in job[0])):
                expired.append((key, task))
    retire_preview_lookups(state, expired)


def update_preview_queue_summary(state, advertiser_id, observed_units, *, complete, enabled):
    now = time.time()
    today = now_text()[:10]
    active = active_preview_slots(state, advertiser_id)
    counts = {"waiting": 0, "active": len(active), "retry": 0, "failed": 0}
    with STATE_WRITE_LOCK:
        for key, row in state["units"].items():
            if row.get("advertiser_id") != advertiser_id:
                continue
            wait = row.get("qr_wait")
            if not wait:
                continue
            if (row.get("last_seen_at") or "")[:10] != today or (complete and key not in observed_units):
                if row.get("promotion_id") not in active:
                    row.pop("qr_wait", None)
                continue
            if not enabled or wait.get("previewed"):
                continue
            if wait.get("attempts", 0) >= PREVIEW_MAX_ATTEMPTS:
                counts["failed"] += 1
            elif wait.get("retry_at", 0) > now:
                counts["retry"] += 1
            elif "since" in wait or "queued_at" in wait:
                counts["waiting"] += 1
        state.setdefault("preview_queue", {})[advertiser_id] = counts
    log("预览队列", advertiser_id=advertiser_id, **counts)
    return counts


def refresh_listing_if_due(cdp, advertiser_id):
    if not isinstance(cdp.target_id, str) or not cdp.target_id:
        return
    key = (cdp.port, str(advertiser_id), cdp.target_id)
    now = time.monotonic()
    with STATE_WRITE_LOCK:
        previous = _listing_refresh_times.get(key)
        if previous is not None and now - previous < LISTING_REFRESH_SECONDS:
            return
        _listing_refresh_times[key] = now
    try:
        result = refresh_unit_list(cdp, advertiser_id)
    except Exception as exc:
        result = type(exc).__name__
    if result == "refreshed":
        log("已刷新单元列表页面", advertiser_id=advertiser_id)
    elif result != "deferred":
        log("未能刷新单元列表页面，本轮继续查询接口", advertiser_id=advertiser_id, result=result)
    return result


def scan_advertiser(
    config, state, port, advertiser_id, once=False, no_close=False, *, browser_jobs=None, attempted_closes=None,
):
    advertiser_id = str(advertiser_id)
    if attempted_closes is None:
        attempted_closes = set()
    preview_enabled = config.get("auto_preview_enabled") is True
    can_queue = preview_enabled and not (once or no_close or config.get("dry_run"))
    pre_click_wait_seconds = preview_wait_minutes(config) * 60
    page_size = int(config.get("page_size", 20))
    max_pages = int(config.get("max_pages", 120))
    total = 0
    open_count = 0
    qr_ready_count = 0
    closed_count = 0
    verified_close_count = 0
    close_state_changed = False
    errors = 0
    candidates = {}
    observed_units = set()
    complete = False
    with STATE_WRITE_LOCK:
        units = state.setdefault("units", {})
    active = active_preview_slots(state, advertiser_id)
    with STATE_WRITE_LOCK:
        excluded_targets = preview_target_ids(state, port)
    with Cdp(port, advertiser_id, excluded_targets=excluded_targets) as cdp:
        for page in range(1, max_pages + 1):
            if not once:
                for promotion_id, slot in list(active.items()):
                    if finish_unit_preview(cdp, slot, state, advertiser_id, disable_preview=not preview_enabled):
                        active.pop(promotion_id)
                if advertiser_id not in state["active_previews"]:
                    refresh_listing_if_due(cdp, advertiser_id)
            if page == 1 or page % 10 == 0:
                log("正在读取单元列表页", advertiser_id=advertiser_id, page=page)
            result = list_units(cdp, advertiser_id, page, page_size)
            if not isinstance(result, dict):
                log("读取单元列表返回异常类型", advertiser_id=advertiser_id, page=page, result_type=type(result).__name__, result=str(result)[:1000])
                errors += 1
                break
            if not result.get("ok"):
                log("读取单元列表失败", advertiser_id=advertiser_id, page=page, status=result.get("status"), data=result.get("data"))
                errors += 1
                break
            data = result.get("data") or {}
            if not isinstance(data, dict):
                log("读取单元列表内容不是JSON对象，本轮跳过", advertiser_id=advertiser_id, page=page, data_type=type(data).__name__, data=str(data)[:1000])
                errors += 1
                break
            if data.get("code") not in (None, 0):
                extra = data.get("extra") or {}
                log(
                    "读取单元列表返回错误，可能需要先登录专用 Chrome",
                    advertiser_id=advertiser_id,
                    page=page,
                    code=data.get("code"),
                    msg=data.get("msg") or data.get("message"),
                    redirect_url=extra.get("redirect_url"),
                    request_id=data.get("request_id"),
                )
                errors += 1
                break
            payload = data.get("data") or data
            if not isinstance(payload, dict):
                log("读取单元列表数据格式异常，本轮跳过", advertiser_id=advertiser_id, page=page, payload_type=type(payload).__name__, payload=str(payload)[:1000])
                errors += 1
                break
            ads = payload.get("ads") or payload.get("list") or []
            if not isinstance(ads, list):
                log("读取单元列表 ads 格式异常，本轮跳过", advertiser_id=advertiser_id, page=page, ads_type=type(ads).__name__)
                errors += 1
                break
            pagination = payload.get("pagination")
            total_pages = pagination.get("total_page") if isinstance(pagination, dict) else None
            if type(total_pages) is not int or total_pages < 0 or (ads and total_pages == 0):
                total_pages = None
            if not ads:
                if total_pages is not None and page < total_pages:
                    continue
                complete = True
                break
            total += len(ads)
            for ad in ads:
                if not isinstance(ad, dict):
                    log("跳过异常单元记录", advertiser_id=advertiser_id, page=page, ad_type=type(ad).__name__, ad=str(ad)[:500])
                    continue
                summary = ad_summary(ad)
                promotion_id = summary["promotion_id"]
                if not promotion_id:
                    continue
                key = f"{advertiser_id}:{promotion_id}"
                if key in observed_units:
                    continue
                observed_units.add(key)
                is_open = is_unit_open(ad)
                verified_close = False
                with STATE_WRITE_LOCK:
                    unit_state = units.setdefault(key, {})
                    seen_at = now_text()
                    unit_state.setdefault("first_seen_at", unit_state.get("last_seen_at") or seen_at)
                    unit_state.update({
                        "advertiser_id": advertiser_id,
                        "promotion_id": promotion_id,
                        "auto_ad_id": summary["auto_ad_id"],
                        "name": summary["name"],
                        "project_name": summary["project_name"],
                        "last_seen_at": seen_at,
                        "last_status": summary,
                    })
                    pending_close = unit_state.get("close_verification")
                    if (pending_close or unit_state.get("close_verified_at")) and unit_reported_off(ad):
                        is_open = False
                        if pending_close:
                            unit_state.pop("close_verification")
                            unit_state["closed_at"] = seen_at
                            unit_state["close_verified_at"] = seen_at
                            verified_close = True
                    if not is_open:
                        unit_state.pop("qr_wait", None)
                if verified_close:
                    close_state_changed = True
                    verified_close_count += 1
                    log("列表已确认单元开关关闭", advertiser_id=advertiser_id, promotion_id=promotion_id)
                if not is_open:
                    continue

                open_count += 1
                log("发现打开状态单元", advertiser_id=advertiser_id, unit=summary)
                auto_ad_id = summary["auto_ad_id"] or summary["ad_id"] or promotion_id
                try:
                    prev = preview_info(cdp, advertiser_id, promotion_id, auto_ad_id)
                except Exception as exc:
                    if isinstance(exc, BrowserCommandTimeout):
                        # Abort this scan if even a local browser command cannot return.
                        # A slow QR request alone does not prevent checking later units.
                        try:
                            cdp.eval("1", timeout=BROWSER_HEALTH_PROBE_SECONDS)
                        except BrowserUnavailable:
                            raise
                        except Exception:
                            pass
                    elif isinstance(exc, BrowserUnavailable):
                        raise
                    prev = {}
                    log("二维码查询异常", advertiser_id=advertiser_id, promotion_id=promotion_id, error=type(exc).__name__)
                result = preview_status(prev)
                response = prev if isinstance(prev, dict) else {}
                outer = response_data_dict(response)
                preview_code = outer.get("code", preview_payload_dict(response).get("code"))
                if response.get("timed_out"):
                    preview_code = "request_timeout"
                slot = active.get(promotion_id)
                browser_ready = (
                    preview_enabled and not once and (result == "pending" or response.get("timed_out"))
                    and browser_preview_ready(slot, port, advertiser_id, promotion_id, summary["auto_ad_id"] or None)
                )
                if browser_ready:
                    result = "ready"
                    log("已从专用预览页面的对应回执确认出码", advertiser_id=advertiser_id, promotion_id=promotion_id)
                if (
                    result == "ready" and not once and preview_enabled and slot
                    and finish_unit_preview(cdp, slot, state, advertiser_id, qr_ready=True)
                ):
                    active.pop(promotion_id)
                    slot = None
                holding_preview = bool(preview_enabled and slot and time.time() < slot[2]["close_at"])

                with STATE_WRITE_LOCK:
                    unit_state["last_preview_check_at"] = now_text()
                    unit_state["last_preview_response"] = {
                        "ok": response.get("ok"),
                        "status": response.get("status"),
                        "code": preview_code,
                        "has_preview_url": result == "ready",
                    }
                    if browser_ready:
                        unit_state["last_preview_response"]["ready_source"] = "browser_response"
                    if result == "ready":
                        unit_state["qr_ready_at"] = unit_state.get("qr_ready_at") or now_text()
                        if not holding_preview:
                            unit_state.pop("qr_wait", None)
                    elif result == "error":
                        wait = unit_state.get("qr_wait")
                        if wait:
                            wait.pop("since", None)
                            wait.pop("queued_at", None)
                    elif can_queue:
                        now = time.time()
                        wait = unit_state.setdefault("qr_wait", {})
                        if not wait.get("previewed") and wait.get("adapter_revision") != PREVIEW_ADAPTER_REVISION:
                            wait["adapter_revision"] = PREVIEW_ADAPTER_REVISION
                            wait.pop("attempts", None)
                            wait.pop("retry_at", None)
                            wait.pop("transient_attempts", None)
                        since = wait.setdefault("since", now)
                        due_at = since + pre_click_wait_seconds
                        if now < due_at:
                            wait.pop("queued_at", None)
                        if (
                            not slot and not wait.get("previewed")
                            and wait.get("attempts", 0) < PREVIEW_MAX_ATTEMPTS
                            and now >= max(due_at, wait.get("retry_at", 0))
                        ):
                            wait["queued_at"] = due_at
                            candidates[promotion_id] = wait

                if result == "error":
                    errors += 1
                    log("未能确认二维码状态", advertiser_id=advertiser_id, promotion_id=promotion_id,
                        status=response.get("status"), code=preview_code)
                    continue
                if result == "pending":
                    log("二维码未生成，本轮继续等待", advertiser_id=advertiser_id, promotion_id=promotion_id, auto_ad_id=auto_ad_id)
                    continue
                qr_ready_count += 1
                if holding_preview:
                    continue
                if config.get("dry_run") or no_close:
                    log("测试模式：二维码已生成但不关闭", advertiser_id=advertiser_id, promotion_id=promotion_id, name=summary["name"])
                    continue
                if key in attempted_closes or STATE_SAVE_PENDING.is_set():
                    continue
                verification = prepare_close_verification(state, unit_state)
                if verification is None:
                    continue
                pending, delay = verification
                attempted_closes.add(key)
                if pending["attempts"] > 1:
                    log("复查仍开启，按原条件补关", advertiser_id=advertiser_id, promotion_id=promotion_id)
                try:
                    close_result = close_unit_open_api(config, advertiser_id, promotion_id)
                except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                    close_result = {
                        "code": "invalid_response",
                        "message": "关闭请求未收到可核对的回执",
                        "result_type": type(exc).__name__,
                    }
                if not isinstance(close_result, dict):
                    close_result = {
                        "code": "invalid_response",
                        "message": "关闭接口未返回 JSON 对象",
                        "result_type": type(close_result).__name__,
                    }
                accepted = close_result_confirms_unit(close_result, promotion_id)
                with STATE_WRITE_LOCK:
                    unit_state["last_close_attempt_at"] = now_text()
                    unit_state["last_close_result"] = close_result
                    pending["outcome"] = "accepted" if accepted else "unconfirmed"
                    pending["retry_after"] = time.time() + delay
                close_state_changed = True
                if is_refresh_invalid(close_result):
                    write_auth_status("需要重新授权", close_result.get("message") or "关闭接口提示授权失效")
                    raise AuthRequired("巨量授权已失效，请运行 重新授权并写入.bat")
                if accepted:
                    closed_count += 1
                    log("平台已接受关闭请求，等待列表复查", advertiser_id=advertiser_id,
                        promotion_id=promotion_id, name=summary["name"], result=close_result.get("data"))
                else:
                    errors += 1
                    code = close_result.get("code")
                    message = "平台未确认该单元已关闭" if code == 0 else close_result.get("message")
                    log("关闭单元失败", advertiser_id=advertiser_id, promotion_id=promotion_id,
                        code=code, api_message=message, http_status=close_result.get("http_status"),
                        result=close_result)
            last_page = page >= total_pages if total_pages is not None else len(ads) < page_size
            if last_page:
                complete = True
                break
    result = {
        "advertiser_id": str(advertiser_id),
        "rows_seen": total,
        "open_count": open_count,
        "qr_ready_count": qr_ready_count,
        "closed_count": closed_count,
        "verified_close_count": verified_close_count,
        "errors": errors,
    }
    if browser_jobs is None:
        if close_state_changed:
            save_state(state)
        if not once:
            reconcile_preview_lookups(
                state, port, {advertiser_id: (candidates, observed_units, complete, result)}, can_queue,
            )
        if candidates:
            start_queued_previews(state, port, {advertiser_id: candidates})
        result["preview_queue"] = update_preview_queue_summary(
            state, advertiser_id, observed_units, complete=complete, enabled=preview_enabled,
        )
    else:
        browser_jobs[advertiser_id] = (candidates, observed_units, complete, result)
    return result


def run_cycle_sequential(config, state, accounts, once=False, no_close=False, *, recovery=None):
    summaries = []
    preview_enabled = config.get("auto_preview_enabled") is True
    for account in accounts:
        acct_config = account_config(config, account)
        advertisers = [str(item) for item in account["advertiser_ids"]]
        port = acct_config["chrome_debug_port"]
        timed_out = set()
        responses = set()
        attempted_closes = set()
        browser_jobs = {}
        results = {}

        def scan(advertiser_id):
            timed_out.discard(advertiser_id)
            responses.discard(advertiser_id)
            browser_jobs.pop(advertiser_id, None)
            try:
                item = scan_advertiser(
                    acct_config, state, port, advertiser_id, once=once, no_close=no_close,
                    browser_jobs=browser_jobs, attempted_closes=attempted_closes,
                )
                job = browser_jobs.get(advertiser_id)
                if (job and job[2]) or item.get("rows_seen"):
                    responses.add(advertiser_id)
            except Exception as exc:
                if isinstance(exc, BrowserUnavailable):
                    timed_out.add(advertiser_id)
                log("检测账号失败", main_account=account["name"], main_account_id=account["id"],
                    advertiser_id=advertiser_id, error=str(exc), traceback=traceback.format_exc())
                item = {"advertiser_id": advertiser_id, "errors": 1, "error": str(exc)}
            item["main_account"] = account["name"]
            item["main_account_id"] = account["id"]
            results[advertiser_id] = item
            save_state(state)

        try:
            try:
                port = ensure_chrome(acct_config, advertisers[0])
            except BrowserUnavailable as exc:
                timed_out.update(advertisers)
                log("专用 Chrome 调试页面暂不可用", port=port, error=str(exc))
                results.update({
                    advertiser_id: {"main_account": account["name"], "main_account_id": account["id"],
                                    "advertiser_id": advertiser_id, "errors": 1, "error": str(exc)}
                    for advertiser_id in advertisers
                })
            else:
                if not once:
                    retry_blocked_preview_tabs(state, port)
                log("开始检测主账户", main_account=account["name"], main_account_id=account["id"],
                    port=port, advertisers=advertisers)
                for advertiser_id in advertisers:
                    scan(advertiser_id)
            if recovery is not None and not once:
                recovery.after_scan(acct_config, state, advertisers, timed_out, responses, scan)
            if not once:
                reconcile_preview_lookups(state, port, browser_jobs, preview_enabled and not (
                    no_close or acct_config.get("dry_run")
                ))
            if preview_enabled:
                start_queued_previews(state, port, {advertiser_id: job[0] for advertiser_id, job in browser_jobs.items()})
            for advertiser_id, (_, observed_units, complete, item) in browser_jobs.items():
                item["preview_queue"] = update_preview_queue_summary(
                    state, advertiser_id, observed_units, complete=complete, enabled=preview_enabled,
                )
        except Exception as exc:
            log("主账户浏览器启动或检测失败", main_account=account["name"], main_account_id=account["id"], error=str(exc), traceback=traceback.format_exc())
            summaries.append({"main_account": account["name"], "main_account_id": account["id"], "advertiser_id": "", "errors": 1, "error": str(exc)})
            save_state(state)
        summaries.extend(results.values())
    with STATE_WRITE_LOCK:
        state["last_cycle"] = {"time": now_text(), "summary": summaries}
    save_state(state)
    log("本轮检测完成", summary=summaries)
    return summaries


def reconcile_preview_accounts(state, accounts):
    ports = {
        str(advertiser_id): account["chrome_debug_port"]
        for account in accounts for advertiser_id in account["advertiser_ids"]
    }
    primary = state.setdefault("active_previews", {})
    extra = state.setdefault("active_preview_tabs", {})
    summaries = state.setdefault("preview_queue", {})
    changed = False
    with STATE_WRITE_LOCK:
        for key in list(_listing_refresh_times):
            port, advertiser_id, _ = key
            if ports.get(advertiser_id) != port:
                del _listing_refresh_times[key]
    for records in (primary, summaries, state.get("preview_tab_retry_at", {})):
        for advertiser_id in records.keys() - ports.keys():
            del records[advertiser_id]
            changed = True
    for key, task in list(extra.items()):
        advertiser_id = task["advertiser_id"]
        if ports.get(advertiser_id) == task["port"]:
            continue
        try:
            closed = close_queue_preview_tab(task["port"], advertiser_id, task["tab"], task["promotion_id"])
        except Exception:
            closed = False
        del extra[key]
        stop_preview_watch(task["port"], advertiser_id, task["promotion_id"], task["tab"])
        changed = True
        if not closed:
            record_blocked_preview_tab(state, advertiser_id, task["port"], task["tab"], task["promotion_id"])
            log("账户变更后无法关闭已脱离队列的标签页",
                advertiser_id=advertiser_id, promotion_id=task["promotion_id"])
    if changed:
        save_state(state)
    with STATE_WRITE_LOCK:
        stale_lookups = [
            (key, task) for key, task in state.get("preview_lookup_tabs", {}).items()
            if ports.get(task["advertiser_id"]) != task["port"]
        ]
    retire_preview_lookups(state, stale_lookups)
    retry_blocked_preview_tabs(state)


def retry_blocked_preview_tabs(state, port=None):
    now = time.time()
    with STATE_WRITE_LOCK:
        blocked = state.get("blocked_preview_tabs", {})
        tasks = list(blocked.items())
    changed = False
    for key, task in tasks:
        advertiser_id = task["advertiser_id"]
        if port is not None and task["port"] != port:
            continue
        checked = task.get("close_revision") == PREVIEW_TAB_CLOSE_REVISION
        if now < task["retry_at"] and checked:
            continue
        try:
            closed = close_queue_preview_tab(task["port"], advertiser_id, task["tab"], task.get("promotion_id"))
        except Exception:
            # Chrome may be down before ensure_chrome; try again when its port is ready.
            continue
        with STATE_WRITE_LOCK:
            if closed:
                blocked.pop(key, None)
            else:
                task["retry_at"] = now + PREVIEW_RETRY_SECONDS
                task["close_revision"] = PREVIEW_TAB_CLOSE_REVISION
        changed = True
    if changed:
        save_state(state)


def run_cycle(config, state, accounts, once=False, no_close=False, *, recovery=None):
    if not once:
        reconcile_preview_accounts(state, accounts)
    workers = max(1, int(config.get("parallel_browser_count", 3)))
    log("parallel advertiser scan", workers=workers, account_count=len(accounts), one_browser_per_advertiser=bool(config.get("one_browser_per_advertiser")))
    summaries = []
    with ThreadPoolExecutor(max_workers=min(workers, len(accounts))) as pool:
        futures = [
            pool.submit(run_cycle_sequential, config, state, [account], once, no_close, recovery=recovery)
            for account in accounts
        ]
        for future in as_completed(futures):
            try:
                summaries.extend(future.result())
            except Exception as exc:
                log("parallel advertiser worker failed", error=str(exc))
                summaries.append({"error": str(exc)})
    with STATE_WRITE_LOCK:
        state["last_cycle"] = {"time": now_text(), "summary": summaries}
    save_state(state)
    log("parallel advertiser scan complete", summary=summaries)
    return summaries


def prepare_accounts(config):
    accounts = normalize_main_accounts(config)
    if not accounts:
        raise RuntimeError("config.json 里没有启用的主账户或 advertiser_ids 为空")

    all_advertisers = set()
    conflicting_advertisers = set()
    for account in accounts:
        advertisers = set(account["advertiser_ids"])
        conflicting_advertisers.update(all_advertisers & advertisers)
        all_advertisers.update(advertisers)
    if conflicting_advertisers:
        log("同一个投放账户出现在多个主账户下，已跳过这些投放账户",
            advertiser_ids=sorted(conflicting_advertisers))
        if not all_advertisers - conflicting_advertisers:
            raise RuntimeError("没有可监控的投放账户，请检查多个主账户之间重复配置的投放账户 ID")

    try:
        from main_accounts import split_accounts_for_parallel_browsers
        # Keep the original positions used by the Chrome login launcher when allocating ports.
        accounts = split_accounts_for_parallel_browsers(config, accounts)
    except Exception as exc:
        log("parallel browser account split failed", error=str(exc))

    prepared = []
    assigned = set(conflicting_advertisers)
    for account in accounts:
        unique_advertisers = []
        for advertiser_id in account["advertiser_ids"]:
            if advertiser_id not in assigned:
                assigned.add(advertiser_id)
                unique_advertisers.append(advertiser_id)
        if unique_advertisers:
            prepared.append({**account, "advertiser_ids": unique_advertisers})
    return prepared


def account_signature(accounts):
    return tuple(
        (
            str(account.get("id") or ""),
            tuple(str(item) for item in account.get("advertiser_ids") or []),
            int(account.get("chrome_debug_port") or 0),
            str(account.get("token_file") or ""),
        )
        for account in accounts
    )


def sleep_with_heartbeat(total_seconds, label):
    remaining = max(0, int(total_seconds))
    heartbeat = max(5, int(HEARTBEAT_SECONDS))
    while remaining > 0:
        step = min(heartbeat, remaining)
        time.sleep(step)
        remaining -= step
        if remaining > 0:
            log("监控心跳", status=label, remaining_seconds=remaining)


def cycle_wait_seconds(interval, elapsed):
    interval = max(0, interval)
    return max(min(interval, MINIMUM_SCAN_REST_SECONDS), math.ceil(interval - elapsed))


def main():
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="只检测一次")
    parser.add_argument("--no-close", action="store_true", help="只检测不关闭")
    args = parser.parse_args()

    config = load_config()
    accounts = prepare_accounts(config)

    acquire_lock()
    try:
        interval = int(config.get("check_interval_seconds", 40))
        while True:
            try:
                state = load_state()
                break
            except OSError as error:
                with suppress(OSError):
                    log("暂时无法读取监控状态，等待下轮重试", code=getattr(error, "winerror", None) or error.errno)
                if args.once:
                    return 2
                time.sleep(max(1, interval))
        write_auth_status("正常", "监控已启动")
        log("监控启动", root=str(ROOT), main_accounts=[{"id": a["id"], "name": a["name"], "advertisers": a["advertiser_ids"], "port": a["chrome_debug_port"]} for a in accounts], interval_seconds=interval, dry_run=bool(config.get("dry_run")), no_close=args.no_close, auto_preview_enabled=config.get("auto_preview_enabled") is True, auto_preview_wait_minutes=preview_wait_minutes(config))
        recovery = BrowserTimeoutRecovery()
        while True:
            cycle_started = time.monotonic()
            try:
                # Authorization import can update advertiser IDs while the monitor is running.
                latest_config = load_config()
                latest_accounts = prepare_accounts(latest_config)
                if account_signature(latest_accounts) != account_signature(accounts):
                    log(
                        "account configuration reloaded",
                        main_accounts=[{"id": a["id"], "advertisers": a["advertiser_ids"], "port": a["chrome_debug_port"]} for a in latest_accounts],
                    )
                preview_enabled = latest_config.get("auto_preview_enabled") is True
                if preview_enabled != (config.get("auto_preview_enabled") is True):
                    log("自动点击预览设置已生效", enabled=preview_enabled)
                wait_minutes = preview_wait_minutes(latest_config)
                if wait_minutes != preview_wait_minutes(config):
                    log("自动预览等待时长设置已生效", minutes=wait_minutes)
                config = latest_config
                accounts = latest_accounts
                interval = int(config.get("check_interval_seconds", 40))
                summaries = run_cycle(config, state, accounts, once=args.once, no_close=args.no_close, recovery=recovery)
            except AuthRequired as exc:
                log("授权失效，开始尝试自动重新获取", error=str(exc))
                write_crash_log("授权失效，尝试自动重新获取", exc)
                if auto_reauthorize():
                    continue
                write_auth_status("需要重新授权", "自动重新授权未完成，请确认专用 Chrome 是否已登录巨量账号")
                if args.once:
                    return 2
                log("自动重新授权未完成，等待下轮继续尝试", seconds=interval)
                sleep_with_heartbeat(interval, "等待下轮授权重试")
                continue
            if args.once:
                if STATE_SAVE_PENDING.is_set() or any(int(item.get("errors") or 0) > 0 for item in summaries):
                    return 2
                break
            wait = cycle_wait_seconds(interval, time.monotonic() - cycle_started)
            log("等待下轮检测", seconds=wait)
            sleep_with_heartbeat(wait, "等待下轮检测")
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("用户手动停止")
    except AuthRequired as exc:
        log("授权需要处理，程序已停止", error=str(exc))
        write_crash_log("授权需要处理", exc)
        print("")
        print("巨量授权已失效。请双击：重新授权并写入.bat")
        print("授权写入成功后，再重新启动监控。")
        raise SystemExit(3)
    except Exception as exc:
        log("程序异常退出", error=str(exc))
        write_crash_log("程序异常退出", exc)
        raise
