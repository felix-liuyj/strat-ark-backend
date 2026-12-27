"""仅使用合成 HTTP 回执检查交易所隔离、估值及实盘门槛。"""

import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

from libs.exchange_accounts import decrypt_credentials, live_permissions_verified, set_credentials
from libs.integrations import exchange as api
from models.bot import BotTradeModeEnum
from models.exchange import ExchangeAccount
from view_models.exchanges import _build_account_data


class ExchangeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key = secrets.token_hex()
        self.secret = secrets.token_hex()
        self.password = secrets.token_hex()
        self.auth = (self.key, self.secret)
        self.read_only = {
            "enableReading": True,
            "enableSpotAndMarginTrading": False,
            "enableFutures": False,
            "enableWithdrawals": False,
            "ipRestrict": False,
        }
        settings = SimpleNamespace(
            ENCRYPT_KEY=Fernet.generate_key().decode(), EXCHANGE_API_BASE="https://api.binance.com"
        )
        self.enterContext(patch("libs.crypto.get_settings", return_value=settings))
        self.enterContext(patch("libs.integrations.exchange_http.get_settings", return_value=settings))
        self.get = self.enterContext(patch.object(httpx.Client, "get"))

    def respond(self, *values: object) -> None:
        self.get.side_effect = [
            httpx.Response(200, json=value, request=httpx.Request("GET", "https://example.invalid")) for value in values
        ]

    def test_private_headers_stay_on_selected_exchange(self) -> None:
        self.respond(
            self.read_only,
            {
                "retCode": 0,
                "result": {"readOnly": 0, "permissions": {"Spot": ["SpotTrade"], "Wallet": []}, "ips": ["*"]},
            },
            {"code": "0", "data": [{"perm": "read_only,trade,withdraw", "ip": "192.0.2.2"}]},
        )
        self.assertFalse(api.fetch_permissions("binance", *self.auth).can_trade)
        bybit = api.fetch_permissions("bybit", *self.auth)
        self.assertTrue(bybit.spot and not bybit.ip_whitelisted)
        okx = api.test_connection("okx", *self.auth, self.password)
        self.assertTrue(okx.ok and not okx.permission_safe)
        targets = [
            ("api.binance.com", "/sapi/v1/account/apiRestrictions", "X-MBX-APIKEY"),
            ("api.bybit.com", "/v5/user/query-api", "X-BAPI-API-KEY"),
            ("www.okx.com", "/api/v5/account/config", "OK-ACCESS-KEY"),
        ]
        for call, (host, path, header) in zip(self.get.call_args_list, targets, strict=True):
            url = httpx.URL(call.args[0])
            self.assertEqual((url.host, url.path), (host, path))
            self.assertTrue(call.kwargs["headers"][header] == self.key)
            self.assertNotIn(self.secret, str(url))

    def test_fail_closed_on_missing_or_invalid_permission_data(self) -> None:
        for provider in ("okx", "other"):
            with self.assertRaises(api.ExchangeCredentialsError):
                api.fetch_permissions(provider, *self.auth)
        self.get.assert_not_called()
        self.respond({"canWithdraw": False}, self.read_only | {"enableWithdrawals": "false"}, {"retCode": 10003})
        for provider in ("binance", "binance", "bybit"):
            self.assertFalse(api.test_connection(provider, *self.auth).ok)

    def test_binance_prices_cross_rates_and_public_headers(self) -> None:
        self.respond(
            {
                "balances": [
                    {"asset": "USDT", "free": "5", "locked": "1"},
                    {"asset": "ETH", "free": "2", "locked": "1"},
                    {"asset": "USDC", "free": "10", "locked": "0"},
                ]
            },
            [
                {"symbol": "ETHBTC", "price": "0.04"},
                {"symbol": "BTCUSDT", "price": "50000"},
                {"symbol": "USDCUSDT", "price": "0.98"},
            ],
        )
        balance = api.fetch_balance("binance", *self.auth)
        self.assertEqual((balance.total_usdt, balance.available_usdt), (6015.8, 4014.8))
        self.assertEqual(self.get.call_args.kwargs["headers"], {})

    def test_balance_rejects_unpriced_and_nonfinite_assets(self) -> None:
        for free in ("2", "NaN", "-1", "1e999"):
            self.respond({"balances": [{"asset": "XYZ", "free": free, "locked": "0"}]}, [])
            with self.assertRaises(api.ExchangeRequestError):
                api.fetch_balance("binance", *self.auth)

    def test_bybit_and_okx_balances(self) -> None:
        self.respond(
            {
                "retCode": 0,
                "result": {
                    "list": [
                        {
                            "accountType": "UNIFIED",
                            "coin": [{"coin": "ETH", "walletBalance": "3", "locked": "1", "spotBorrow": "1"}],
                        }
                    ]
                },
            },
            {"retCode": 0, "result": {"list": [{"symbol": "ETHUSDT", "lastPrice": "1000"}]}},
            {"code": "0", "data": [{"details": [{"ccy": "ETH", "cashBal": "2", "availBal": "1"}]}]},
            {"code": "0", "data": [{"instId": "ETH-USDT", "last": "1000"}]},
        )
        for result in [api.fetch_balance("bybit", *self.auth), api.fetch_balance("okx", *self.auth, self.password)]:
            self.assertEqual((result.total_usdt, result.available_usdt), (2000, 1000))

    async def test_key_rotation_invalidates_balance_and_rechecks_actual_market(self) -> None:
        account = ExchangeAccount(
            id=1,
            name="测试",
            provider="binance",
            ip_whitelist="192.0.2.2",
            last_synced_at="2026-12-01 12:00",
            balance_usdt=123,
            is_default=True,
        )
        trade = self.read_only | {"enableSpotAndMarginTrading": True}
        self.respond(self.read_only, trade, trade, trade | {"enableWithdrawals": True})
        await set_credentials(account, *self.auth, None)
        response = _build_account_data(account)
        self.assertFalse(account.ip_whitelist_enabled)
        self.assertEqual(response.permission, "read_only")
        self.assertIsNone(response.lastSyncedAt)
        self.assertTrue(await live_permissions_verified(account, BotTradeModeEnum.SPOT))
        self.assertFalse(await live_permissions_verified(account, BotTradeModeEnum.FUTURES))
        self.assertFalse(await live_permissions_verified(account, BotTradeModeEnum.SPOT))

    async def test_okx_passphrase_encrypted_and_never_returned(self) -> None:
        account = ExchangeAccount(id=1, name="测试", provider="okx", ip_whitelist="", is_default=False)
        self.respond({"code": "0", "data": [{"perm": "read_only", "ip": ""}]})
        await set_credentials(account, *self.auth, self.password)
        self.assertTrue(decrypt_credentials(account) == (*self.auth, self.password))
        for value in (*self.auth, self.password):
            self.assertFalse(value in _build_account_data(account).model_dump_json())
            self.assertFalse(value in account.api_secret_cipher)
