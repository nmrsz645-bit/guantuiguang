import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

from tools import account_balance


ADVERTISER_1 = "1000000000000001"
ADVERTISER_2 = "1000000000000002"
ADVERTISER_3 = "1000000000000003"


def make_response(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode("utf-8")
    return response


class BalanceTargetTests(unittest.TestCase):
    def test_saved_config_lists_each_advertiser_under_its_authorization(self):
        config = {
            "main_accounts": [
                {
                    "id": "main_01",
                    "name": "主体甲",
                    "advertiser_ids": [ADVERTISER_1, ADVERTISER_2, ADVERTISER_1],
                    "allow_close": False,
                },
                {
                    "id": "main_02",
                    "name": "主体乙",
                    "advertiser_ids": [ADVERTISER_1],
                    "token_file": "tokens/other.json",
                    "balance_platform": " OceanEngine ",
                    "enabled": False,
                },
            ]
        }

        targets = account_balance.balance_targets(config)

        self.assertEqual(
            [target.key for target in targets],
            [
                ("main_01", ADVERTISER_1, "tokens/main_01.json", "qianchuan"),
                ("main_01", ADVERTISER_2, "tokens/main_01.json", "qianchuan"),
                ("main_02", ADVERTISER_1, "tokens/other.json", "oceanengine"),
            ],
        )
        self.assertEqual([target.account_name for target in targets], ["主体甲", "主体甲", "主体乙"])
        self.assertEqual([target.enabled for target in targets], [True, True, False])

    def test_legacy_config_and_normalized_import(self):
        config = {
            "main_account_name": "旧主体",
            "advertiser_ids": [ADVERTISER_1, "填写投放账户ID"],
        }
        legacy, = account_balance.balance_targets(config)
        self.assertEqual(legacy.key, ("main_01", ADVERTISER_1, "oceanengine_tokens.json", "qianchuan"))
        self.assertEqual(legacy.account_name, "旧主体")
        selected_legacy, = account_balance.balance_targets(dict(config, balance_platform="oceanengine"))
        self.assertEqual(selected_legacy.balance_platform, "oceanengine")
        self.assertNotEqual(legacy.key, selected_legacy.key)

        self.assertEqual(account_balance.balance_targets(config, normalized_accounts=[]), [])
        config["main_accounts"] = [{
            "id": "imported",
            "advertiser_ids": [ADVERTISER_3],
            "balance_platform": "oceanengine",
            "enabled": False,
        }]
        imported = [{"id": "imported", "name": "导入主体", "advertiser_ids": [ADVERTISER_2]}]
        target, = account_balance.balance_targets(config, normalized_accounts=imported)
        self.assertEqual(target.key, ("imported", ADVERTISER_2, "tokens/imported.json", "oceanengine"))


class BalanceRefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data_root = Path(folder.name)

    def save_token(self, file_name, token):
        path = self.data_root / file_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"token_response": {"data": {"access_token": token}}}),
            encoding="utf-8-sig",
        )
        return path

    def test_queries_use_the_correct_token_and_preserve_exact_yuan_precision(self):
        path = self.save_token("tokens/a.json", "fixture-token-one")
        before = path.read_bytes()
        self.save_token("tokens/b.json", "fixture-token-two")
        one = account_balance.BalanceTarget("a", "主体甲", ADVERTISER_1, "tokens/a.json", True)
        two = account_balance.BalanceTarget("b", "主体乙", ADVERTISER_2, "tokens/b.json", True)
        responses = [
            make_response({
                "code": 0,
                "data": {
                    "advertiser_id": int(ADVERTISER_1),
                    "account_valid": 0,
                    "account_total": "123456789",
                    "shared_wallet_balance": 999999999,
                },
            }),
            make_response({
                "code": "0",
                "data": {"account_valid": 1, "account_total": "9223372036854775807"},
            }),
        ]

        with patch.object(account_balance.requests, "get", side_effect=responses) as get:
            results = account_balance.refresh_balances([one, two], self.data_root)

        self.assertEqual(get.call_count, 2)
        for request, target, token in zip(get.call_args_list, (one, two), ("fixture-token-one", "fixture-token-two")):
            self.assertEqual(
                request.args,
                ("https://api.oceanengine.com/open_api/v1.0/qianchuan/account/balance/get/",),
            )
            self.assertEqual(request.kwargs["params"], {"advertiser_id": target.advertiser_id})
            self.assertEqual(request.kwargs["headers"], {"Access-Token": token})
            self.assertEqual(request.kwargs["timeout"], (5, 8))
            self.assertFalse(request.kwargs["allow_redirects"])
            self.assertEqual(results[target.key].status, "已更新")
            self.assertRegex(results[target.key].checked_at, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(results[one.key].available, "¥0.00")
        self.assertEqual(results[one.key].total, "¥1,234.56789")
        self.assertEqual(results[two.key].available, "¥0.00001")
        self.assertEqual(results[two.key].total, "¥92,233,720,368,547.75807")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.data_root / "rizhi" / "balance.log").exists())

    def test_disabled_invalid_and_missing_authorizations_do_not_make_requests(self):
        self.save_token("fixture.json", "fixture-token")
        (self.data_root / "broken.json").write_text("{", encoding="utf-8")
        cases = (
            (ADVERTISER_1, "fixture.json", False, "已停用"),
            ("无效", "fixture.json", True, "投放账户 ID 格式无效"),
            (ADVERTISER_2, "missing.json", True, "未授权，请先获取 Token"),
            (ADVERTISER_3, "broken.json", True, "授权文件无法读取"),
        )
        targets = [
            account_balance.BalanceTarget("main_01", "主体", advertiser_id, name, enabled)
            for advertiser_id, name, enabled, _ in cases
        ]
        with patch.object(account_balance.requests, "get") as get:
            results = account_balance.refresh_balances(targets, self.data_root)

        get.assert_not_called()
        for target, (_, _, _, status) in zip(targets, cases):
            self.assertEqual(results[target.key], account_balance.BalanceResult(status=status))

    def test_marketing_queries_use_the_marketing_endpoint_and_amounts_in_yuan(self):
        path = self.save_token("fixture.json", "fixture-token")
        before = path.read_bytes()
        target = account_balance.BalanceTarget(
            "main_01", "巨量营销账户", ADVERTISER_1, "fixture.json", True, balance_platform="oceanengine"
        )
        response = make_response({
            "code": 0,
            "data": {
                "advertiser_id": int(ADVERTISER_1),
                "valid_balance": 1234.56,
                "balance": "9876.543211",
                "account_valid": 0,
                "account_total": 0,
            },
        })

        with patch.object(account_balance.requests, "get", return_value=response) as get:
            result = account_balance.refresh_balances([target], self.data_root)[target.key]

        get.assert_called_once_with(
            "https://ad.oceanengine.com/open_api/2/advertiser/fund/get/",
            params={"advertiser_id": ADVERTISER_1},
            headers={"Access-Token": "fixture-token"},
            timeout=(5, 8),
            allow_redirects=False,
        )
        self.assertEqual((result.available, result.total, result.status), ("¥1,234.56", "¥9,876.543211", "已更新"))
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_explicit_platform_does_not_make_a_request(self):
        self.save_token("fixture.json", "fixture-token")
        for platform in ("marketing", "", None):
            with self.subTest(platform=platform):
                target, = account_balance.balance_targets({"main_accounts": [{
                    "id": "main_01",
                    "advertiser_ids": [ADVERTISER_1],
                    "token_file": "fixture.json",
                    "balance_platform": platform,
                }]})
                with patch.object(account_balance.requests, "get") as get:
                    result = account_balance.refresh_balances([target], self.data_root)[target.key]
                get.assert_not_called()
                self.assertEqual(result.status, "余额查询平台无效，请检查账户配置")

    def test_marketing_invalid_token_does_not_retry_against_qianchuan(self):
        self.save_token("fixture.json", "fixture-token")
        target = account_balance.BalanceTarget(
            "main_01", "巨量营销账户", ADVERTISER_1, "fixture.json", True, balance_platform="oceanengine"
        )
        response = make_response({"code": 40105, "message": "fixture-user-secret"})
        with patch.object(account_balance.requests, "get", return_value=response) as get:
            result = account_balance.refresh_balances([target], self.data_root)[target.key]

        get.assert_called_once()
        self.assertIn("ad.oceanengine.com", get.call_args.args[0])
        self.assertEqual(result.status, "接口授权无效（40105），请核对应用并重新授权")
        self.assertIsNone(result.available)
        log = (self.data_root / "rizhi" / "balance.log").read_text(encoding="utf-8")
        self.assertNotIn("fixture-user-secret", log)

    def test_error_and_partial_rows_do_not_discard_other_accounts(self):
        self.save_token("fixture.json", "fixture-token")
        targets = [
            account_balance.BalanceTarget("main_01", "主体", value, "fixture.json", True)
            for value in (ADVERTISER_1, ADVERTISER_2, ADVERTISER_3)
        ]
        responses = [
            requests.Timeout("fixture-token"),
            make_response({"code": 0, "data": {"account_valid": 1000, "account_total": "NaN"}}),
            make_response({"code": 0, "data": {"account_valid": -125000, "account_total": 0}}),
        ]
        with patch.object(account_balance.requests, "get", side_effect=responses):
            failed, partial, updated = account_balance.refresh_balances(targets, self.data_root).values()

        self.assertEqual(failed.status, "查询超时")
        self.assertIsNone(failed.available)
        self.assertEqual(partial.status, "接口未返回完整余额")
        self.assertEqual(partial.available, "¥0.01")
        self.assertIsNone(partial.total)
        self.assertEqual((updated.available, updated.total, updated.status), ("¥-1.25", "¥0.00", "已更新"))
        log = (self.data_root / "rizhi" / "balance.log").read_text(encoding="utf-8")
        self.assertIn("投放账户尾号 0001：查询超时", log)
        self.assertIn("投放账户尾号 0002：接口未返回完整余额", log)
        self.assertNotIn("fixture-token", log)
        self.assertNotIn("fixture.json", log)
        self.assertNotIn(ADVERTISER_1, log)
        self.assertNotIn("0003", log)

    def test_rate_limit_exposes_wait_time_without_retransmitting(self):
        self.save_token("fixture.json", "fixture-token")
        target = account_balance.BalanceTarget("main_01", "主体", ADVERTISER_1, "fixture.json", True)
        now = datetime(2026, 12, 1, 12, 0, 0, 250000, tzinfo=timezone.utc)
        cases = (
            (429, None, None, 60),
            (429, None, "invalid", 60),
            (429, None, "-1", 60),
            (429, None, "0", 1),
            (429, None, "23", 23),
            (429, None, "Tue, 01 Dec 2026 12:01:15 GMT", 75),
            (429, None, "Tue, 01 Dec 2026 11:59:15 GMT", 60),
            (200, 40100, "45", 45),
            (200, "40110", None, 60),
        )
        for status, code, retry_after, delay in cases:
            with self.subTest(status=status, code=code, retry_after=retry_after):
                response = make_response({"code": code}, status=status)
                if retry_after is not None:
                    response.headers["Retry-After"] = retry_after
                with (
                    patch.object(account_balance, "datetime", wraps=datetime) as clock,
                    patch.object(account_balance.requests, "get", return_value=response) as get,
                ):
                    clock.now.return_value = now
                    result = account_balance.refresh_balances([target], self.data_root)[target.key]
                get.assert_called_once()
                self.assertEqual(result.status, "请求过于频繁，请稍后重试")
                self.assertEqual(result.retry_after_seconds, delay)

    def test_checks_returned_id_and_keeps_response_error_details_private(self):
        self.save_token("fixture.json", "fixture-token")
        target = account_balance.BalanceTarget("main_01", "主体", ADVERTISER_1, "fixture.json", True)
        cases = (
            (make_response({"code": 0, "data": {"advertiser_id": ADVERTISER_2, "account_valid": 99}}), "返回账户与查询账户不一致"),
            (make_response({"message": "fixture-user-secret"}, status=401), "授权失效，请重新授权"),
            (make_response({"message": "fixture-user-secret"}, status=403), "无余额查询权限"),
            (make_response({"code": 40102, "message": "fixture-user-secret"}), "授权失效，请重新授权"),
            (make_response({"code": 40104, "message": "fixture-user-secret"}), "授权失效，请重新授权"),
            (make_response({"code": 40118, "message": "fixture-user-secret"}), "无余额查询权限"),
            (make_response({"code": 50000, "message": "fixture-user-secret"}), "接口查询失败（50000）"),
        )
        for response, expected_status in cases:
            with self.subTest(expected_status=expected_status):
                with patch.object(account_balance.requests, "get", return_value=response):
                    result = account_balance.refresh_balances([target], self.data_root)[target.key]
                self.assertEqual(result.status, expected_status)
                self.assertEqual(result.retry_after_seconds, 0)
                self.assertIsNone(result.available)
                self.assertIsNone(result.total)
        log = (self.data_root / "rizhi" / "balance.log").read_text(encoding="utf-8")
        self.assertNotIn("fixture-user-secret", log)


if __name__ == "__main__":
    unittest.main()
