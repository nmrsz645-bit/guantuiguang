"""Query authorized advertising account balances without changing account data."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path

import requests


BALANCE_PLATFORMS = {"oceanengine": "巨量营销", "qianchuan": "巨量千川"}
DEFAULT_BALANCE_PLATFORM = "qianchuan"
_BALANCE_APIS = {
    # https://open.oceanengine.com/labels/7/docs/1696710526192652
    "oceanengine": ("https://ad.oceanengine.com/open_api/2/advertiser/fund/get/", "valid_balance", "balance"),
    # https://open.oceanengine.com/docs/1783322092364800
    "qianchuan": ("https://api.oceanengine.com/open_api/v1.0/qianchuan/account/balance/get/", "account_valid", "account_total"),
}
REQUEST_TIMEOUT = (5, 8)
RATE_LIMIT_FALLBACK_SECONDS = 60
ADVERTISER_ID = re.compile(r"[0-9]{10,30}")


@dataclass(frozen=True)
class BalanceTarget:
    account_id: str
    account_name: str
    advertiser_id: str
    token_file: str
    enabled: bool
    balance_platform: str = DEFAULT_BALANCE_PLATFORM

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.account_id, self.advertiser_id, self.token_file, self.balance_platform


@dataclass(frozen=True)
class BalanceResult:
    available: str | None = None
    total: str | None = None
    checked_at: str = ""
    status: str = "未查询"
    retry_after_seconds: int = 0


def _advertiser_ids(value):
    if isinstance(value, str):
        return re.split(r"[\s,，;；]+", value)
    return value if isinstance(value, (list, tuple)) else []


def balance_targets(config, normalized_accounts=None) -> list[BalanceTarget]:
    """List saved accounts, accepting normalized active accounts for legacy text mode."""
    saved = config.get("main_accounts") or []
    saved_platforms = {
        str(item.get("id") or f"main_{index:02d}"): item["balance_platform"]
        for index, item in enumerate(saved, start=1)
        if isinstance(item, dict) and "balance_platform" in item
    }
    if normalized_accounts is not None:
        normalized = list(normalized_accounts)
        normalized_ids = {str(item["id"]) for item in normalized if isinstance(item, dict) and item.get("id")}
        accounts = normalized + [
            item for item in saved
            if isinstance(item, dict) and item.get("enabled") is False and str(item.get("id")) not in normalized_ids
        ]
    elif saved:
        accounts = saved
    else:
        accounts = [{
            "id": "main_01",
            "name": config.get("main_account_name") or "主账户01",
            "advertiser_ids": config.get("advertiser_ids"),
            "token_file": config.get("token_file") or "oceanengine_tokens.json",
            "balance_platform": config.get("balance_platform", DEFAULT_BALANCE_PLATFORM),
        }]

    targets = {}
    for index, account in enumerate(accounts, start=1):
        if not isinstance(account, dict):
            continue
        account_id = str(account.get("id") or f"main_{index:02d}")
        account_name = str(account.get("name") or account_id)
        token_file = str(account.get("token_file") or f"tokens/{account_id}.json")
        enabled = account.get("enabled") is not False
        configured_platform = account.get("balance_platform", saved_platforms.get(account_id, DEFAULT_BALANCE_PLATFORM))
        balance_platform = str(configured_platform or "").strip().lower()
        for value in _advertiser_ids(account.get("advertiser_ids")):
            advertiser_id = str(value or "").strip()
            if not advertiser_id or advertiser_id.startswith("填写"):
                continue
            target = BalanceTarget(account_id, account_name, advertiser_id, token_file, enabled, balance_platform)
            targets.setdefault(target.key, target)
    return list(targets.values())


def _read_access_token(path: Path):
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    response = payload.get("token_response") if isinstance(payload, dict) else None
    data = response.get("data") if isinstance(response, dict) else None
    token = data.get("access_token") if isinstance(data, dict) else None
    if isinstance(token, str):
        token = token.strip()
        if token and all(33 <= ord(char) <= 126 for char in token):
            return token
    return None


def _format_balance(value, balance_platform):
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        return None
    try:
        raw = Decimal(value)
    except InvalidOperation:
        return None
    if not raw.is_finite() or not -(2**63) <= raw < 2**63:
        return None
    if raw == 0:
        return "¥0.00"
    amount = raw
    if balance_platform == "qianchuan":
        # Qianchuan reports thousandths of a fen (100,000 units per yuan).
        if raw != raw.to_integral_value():
            return None
        amount = raw.to_integral_value().scaleb(-5)
    # Keep exceptionally small values compact without formatting long runs of zeros.
    if amount.adjusted() < -100:
        return f"¥{amount:E}"
    whole, _, fraction = format(amount, ",f").partition(".")
    return f"¥{whole}.{fraction.rstrip('0').ljust(2, '0')}"


def _rate_limited(response, checked_at):
    retry_after = response.headers.get("Retry-After", "").strip()
    delay = RATE_LIMIT_FALLBACK_SECONDS
    try:
        if re.fullmatch(r"[0-9]+", retry_after):
            delay = max(1, int(retry_after))
        elif retry_after:
            retry_at = parsedate_to_datetime(retry_after)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = ceil((retry_at - datetime.now(timezone.utc)).total_seconds())
            if seconds > 0:
                delay = seconds
    except (ValueError, OverflowError):
        # Missing, invalid or stale hints use a conservative fixed delay.
        pass
    return BalanceResult(
        checked_at=checked_at,
        status="请求过于频繁，请稍后重试",
        retry_after_seconds=delay,
    )


def _parse_response(response, target: BalanceTarget, checked_at, fields):
    if response.status_code == 401:
        return BalanceResult(checked_at=checked_at, status="授权失效，请重新授权")
    if response.status_code == 403:
        return BalanceResult(checked_at=checked_at, status="无余额查询权限")
    if response.status_code == 429:
        return _rate_limited(response, checked_at)
    if response.status_code != 200:
        return BalanceResult(checked_at=checked_at, status=f"查询失败（HTTP {response.status_code}）")

    try:
        payload = response.json(parse_float=Decimal)
    except (ValueError, InvalidOperation, RecursionError):
        return BalanceResult(checked_at=checked_at, status="接口返回格式异常")
    if not isinstance(payload, dict):
        return BalanceResult(checked_at=checked_at, status="接口返回格式异常")
    code = payload.get("code")
    if isinstance(code, bool) or code not in (0, "0"):
        error_code = str(code)
        # Documented Ocean Engine return codes: https://open.oceanengine.com/docs/1699633774328846
        if error_code in {"40100", "40110"}:
            return _rate_limited(response, checked_at)
        if error_code in {"40102", "40104"}:
            status = "授权失效，请重新授权"
        elif error_code == "40105":
            # Legacy Ocean Engine code for invalid Access-Token.
            status = "接口授权无效（40105），请核对应用并重新授权"
        elif error_code == "40118":
            status = "无余额查询权限"
        elif error_code == "40002":
            status = "接口查询失败（40002），请检查授权和权限"
        elif re.fullmatch(r"[0-9]{1,10}", error_code):
            status = f"接口查询失败（{error_code}）"
        else:
            status = "接口返回格式异常"
        return BalanceResult(checked_at=checked_at, status=status)

    data = payload.get("data")
    if not isinstance(data, dict):
        return BalanceResult(checked_at=checked_at, status="接口返回格式异常")
    returned_id = data.get("advertiser_id")
    if returned_id is not None and str(returned_id) != target.advertiser_id:
        return BalanceResult(checked_at=checked_at, status="返回账户与查询账户不一致")
    available_field, total_field = fields
    available = _format_balance(data.get(available_field), target.balance_platform)
    total = _format_balance(data.get(total_field), target.balance_platform)
    if available is None or total is None:
        status = "接口未返回完整余额" if available is not None or total is not None else "接口未返回余额"
    else:
        status = "已更新"
    return BalanceResult(available, total, checked_at, status)


def _log_failure(data_root: Path, advertiser_id: str, result: BalanceResult):
    log_file = data_root / "rizhi" / "balance.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as stream:
            stream.write(f"[{result.checked_at}] 投放账户尾号 {advertiser_id[-4:]}：{result.status}\n")
    except OSError:
        # Report the original query result even if the log cannot be written.
        pass


def refresh_balances(targets, data_root) -> dict[tuple[str, str, str, str], BalanceResult]:
    """Read each authorized account once, with failures isolated to that row."""
    data_root = Path(data_root)
    results = {}
    for target in targets:
        if not target.enabled:
            results[target.key] = BalanceResult(status="已停用")
            continue
        if not ADVERTISER_ID.fullmatch(target.advertiser_id):
            results[target.key] = BalanceResult(status="投放账户 ID 格式无效")
            continue
        api = _BALANCE_APIS.get(target.balance_platform)
        if api is None:
            results[target.key] = BalanceResult(status="余额查询平台无效，请检查账户配置")
            continue

        try:
            token = _read_access_token(data_root / target.token_file)
        except FileNotFoundError:
            token = None
        except (OSError, ValueError, RecursionError):
            results[target.key] = BalanceResult(status="授权文件无法读取")
            continue
        if not token:
            results[target.key] = BalanceResult(status="未授权，请先获取 Token")
            continue

        url, available_field, total_field = api
        try:
            response = requests.get(
                url,
                params={"advertiser_id": target.advertiser_id},
                headers={"Access-Token": token},
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except requests.Timeout:
            result = BalanceResult(checked_at=_checked_at(), status="查询超时")
        except requests.RequestException:
            result = BalanceResult(checked_at=_checked_at(), status="网络错误，请稍后重试")
        else:
            result = _parse_response(response, target, _checked_at(), (available_field, total_field))
        if result.status != "已更新":
            _log_failure(data_root, target.advertiser_id, result)
        results[target.key] = result
    return results


def _checked_at():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
