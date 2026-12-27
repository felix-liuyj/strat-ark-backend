"""导航菜单聚合响应模型。"""

from pydantic import Field

from libs.schema import ApiResponseModel

__all__ = ("NavigationCountsResponseData",)


class NavigationCountsResponseData(ApiResponseModel):
    """侧边导航菜单计数。"""

    signals: int = Field(..., description="待处理信号数量")
    bots: int = Field(..., description="运行中机器人数量")
    notifications: int = Field(..., description="未读通知数量")
    latestUnreadId: int = Field(0, description="最新可见未读通知，没有时为零")
    desktopAlerts: bool = Field(False, description="桌面提醒已开启")
    soundAlerts: bool = Field(False, description="声音提醒已开启")
