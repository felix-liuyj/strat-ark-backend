"""OSS forms."""

from fastapi import Body

from libs.schema import ApiFormModel

__all__ = ("ConfirmForm", "PresignPutForm")


class PresignPutForm(ApiFormModel):
    size: int | None = Body(None, embed=True, ge=1, le=10485760, description="文件字节数")
    sha256: str | None = Body(None, embed=True, pattern="^[a-f0-9]{64}$", description="文件 SHA-256 摘要")
    filename: str = Body(..., max_length=255, embed=True, description="待上传文件名")
    contentType: str = Body("", embed=True, description="文件 MIME 类型，空则按后缀自动推断")
    directory: str = Body(
        "common",
        embed=True,
        description="OSS 存储目录：avatars / banners / common / exports / materials / reports / strategies",
    )


class ConfirmForm(ApiFormModel):
    ossPath: str = Body(..., max_length=255, embed=True, description="OSS 对象路径")
