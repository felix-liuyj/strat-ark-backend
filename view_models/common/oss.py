"""OSS view models."""

from fastapi import Request

from forms.common.oss import ConfirmForm, PresignPutForm
from libs.auth.permissions import PermissionChecker
from libs.ctrl.cloud.oss import AliCloudOssBucketController
from libs.logger import logger
from libs.upload_confirmation import UPLOAD_TTL, confirm_upload, remember_upload
from libs.upload_rules import validate_object_key_directory, validate_upload_request
from models.account import UserTypeEnum
from responses.common.oss import PresignPutResponseData
from view_models.common.base import BaseViewModel

__all__ = ("ConfirmViewModel", "CreatePresignPutViewModel")


class CreatePresignPutViewModel(BaseViewModel):
    def __init__(
        self,
        request: Request,
        *,
        form: PresignPutForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        if not self.checker.user_id or self.checker.user_type in (None, UserTypeEnum.GUEST):
            self.forbidden("请使用正式账户上传文件")
            return

        try:
            upload = validate_upload_request(
                self.form.directory,
                self.form.filename,
                self.form.contentType,
            )
        except ValueError as exc:
            self.illegal_parameters(str(exc))
            return

        if (self.form.size is None) != (self.form.sha256 is None):
            self.illegal_parameters("请重新选择文件并上传")
            return
        try:
            async with AliCloudOssBucketController() as oss:
                uploadUrl, fileUrl, ossPath, contentType = await oss.generate_presign_put(
                    upload.filename,
                    content_type=upload.content_type,
                    directory=upload.directory,
                    expire=UPLOAD_TTL,
                    size=self.form.size,
                )
                await remember_upload(oss, self.checker.user_id, ossPath, contentType, self.form.size, self.form.sha256)
        except Exception as exc:
            logger.warning("申请上传未完成 %s", type(exc).__name__)
            self.operating_failed("暂时无法上传，请稍后重试")
            return

        self.operating_successfully(
            PresignPutResponseData(
                expiresIn=UPLOAD_TTL,
                forbidOverwrite=self.form.size is not None,
                objectKey=ossPath,
                uploadUrl=uploadUrl,
                publicUrl=fileUrl,
                fileUrl=fileUrl,
                ossPath=ossPath,
                contentType=contentType,
            )
        )


class ConfirmViewModel(BaseViewModel):
    def __init__(
        self,
        request: Request,
        *,
        form: ConfirmForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        if not self.checker.user_id or self.checker.user_type in (None, UserTypeEnum.GUEST):
            self.forbidden("请使用正式账户上传文件")
            return

        try:
            oss_path = validate_object_key_directory(self.form.ossPath)
        except ValueError as exc:
            self.illegal_parameters(str(exc))
            return

        try:
            async with AliCloudOssBucketController() as oss:
                await confirm_upload(oss, self.checker.user_id, oss_path)
        except Exception as exc:
            logger.warning("文件确认未完成 %s", type(exc).__name__)
            self.operating_failed("无法确认上传，请检查文件后重试")
            return

        self.operating_successfully(None)
