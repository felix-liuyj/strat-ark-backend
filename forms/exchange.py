"""交易所账户请求表单（camelCase Body）。"""

from fastapi import Body

from libs.schema import ApiFormModel
from models.exchange import ExchangeProviderEnum

__all__ = (
    "ExchangeAccountCreateForm",
    "ExchangeAccountUpdateForm",
    "ExchangeConnectionTestForm",
)


class ExchangeAccountCreateForm(ApiFormModel):
    name: str = Body(..., embed=True, max_length=120, description="账户名称，例如 主账户")
    provider: ExchangeProviderEnum = Body(..., embed=True, description="交易所：binance / bybit / okx")
    apiKey: str = Body(..., embed=True, description="API Key（加密存储，不明文回显）")
    apiSecret: str = Body(..., embed=True, description="API Secret（加密存储，不明文回显）")
    passphrase: str | None = Body(None, embed=True, description="OKX API 密码")
    ipWhitelist: str | None = Body(
        None, embed=True, max_length=255, description="IP 白名单备注（可选），例如 10.0.0.0/24"
    )


class ExchangeAccountUpdateForm(ApiFormModel):
    name: str | None = Body(None, embed=True, max_length=120, description="账户名称")
    apiKey: str | None = Body(None, embed=True, description="新 API Key（留空则不更新）")
    apiSecret: str | None = Body(None, embed=True, description="新 API Secret（留空则不更新）")
    passphrase: str | None = Body(None, embed=True, description="OKX API 密码")
    ipWhitelist: str | None = Body(None, embed=True, max_length=255, description="IP 白名单备注")


class ExchangeConnectionTestForm(ApiFormModel):
    """未保存账户的交易所连接测试表单。"""

    provider: ExchangeProviderEnum = Body(..., embed=True, description="交易所：binance / bybit / okx")
    apiKey: str = Body(..., embed=True, description="API Key（仅用于本次测试）")
    apiSecret: str = Body(..., embed=True, description="API Secret（仅用于本次测试）")
    passphrase: str | None = Body(None, embed=True, description="OKX API 密码")
