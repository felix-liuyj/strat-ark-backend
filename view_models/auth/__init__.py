"""Authentication view models."""

import hashlib
import re
import secrets
from contextlib import suppress
from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from forms.auth import (
    ChangePasswordForm,
    LoginForm,
    LoginVerificationForm,
    OAuthExchangeForm,
    RefreshTokenForm,
    RegisterForm,
    ResetPasswordForm,
    SendVerificationCodeForm,
    SendVerificationPurposeEnum,
    UpdateProfileForm,
)
from libs import redis_cache
from libs.auth.jwt import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
)
from libs.auth.permissions import PermissionChecker
from libs.auth.session import (
    block_legacy_refresh,
    consume_refresh_jti,
    register_refresh_jti,
)
from libs.crypto import decrypt_text
from libs.ctrl.cloud.oss import AliCloudOssBucketController
from libs.custom import render_template
from libs.email import EmailController
from libs.integrations.oauth_login import VerifiedOAuthIdentity, exchange_oauth_code
from libs.response import ResponseStatusCodeEnum
from libs.sso import AUTH_INVALID_MESSAGE
from libs.totp import verify_code
from libs.upload_rules import validate_oss_url
from models.account import UserTypeEnum
from models.oauth_identity import OAuthIdentity
from models.user import User
from models.user_center import OAuthBinding, OAuthProviderEnum, UserSession
from responses.auth import AuthTokenResponseData, LoginChallengeData, UserProfileResponseData
from view_models.common.base import BaseViewModel
from view_models.user_center import _load_two_factor

__all__ = (
    "ChangePasswordViewModel",
    "GetCurrentUserViewModel",
    "LoginVerificationViewModel",
    "LoginViewModel",
    "LogoutViewModel",
    "OAuthExchangeViewModel",
    "RefreshTokenViewModel",
    "RegisterViewModel",
    "ResetPasswordViewModel",
    "SendVerificationCodeViewModel",
    "UpdateProfileViewModel",
)

_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
_MIN_PASSWORD_LENGTH = 6


def _set_error_state(view_model: BaseViewModel, code: ResponseStatusCodeEnum, message: str) -> None:
    view_model.status_code = code
    view_model.message = message
    view_model.data = None


def _resolve_registration_user_type(email: str) -> UserTypeEnum:
    return UserTypeEnum.ADMIN if get_settings().is_admin_email(email) else UserTypeEnum.CLIENT


def _build_user_profile(user: User) -> UserProfileResponseData:
    return UserProfileResponseData(
        id=user.id,
        email=user.email,
        displayName=user.display_name,
        userType=user.user_type,
        plan=user.plan,
        isAdmin=user.user_type == UserTypeEnum.ADMIN,
        isVerified=user.is_verified,
        avatarUrl=user.avatar_url,
    )


async def _issue_session(
    user: User, db: AsyncSession, request: Request, session: UserSession | None = None
) -> AuthTokenResponseData:
    """登录创建设备会话，轮换时沿用原会话，凭据与设备同时生效。"""
    if session is None:
        agent = request.headers.get("user-agent", "").lower()
        mobile = any(name in agent for name in ("mobile", "android", "iphone", "ipad"))
        browser = next((name for name in ("Edge", "Firefox", "Chrome", "Safari") if name.lower() in agent), "Web")
        session = UserSession(
            user_id=user.id, device=browser, device_kind="mobile" if mobile else "desktop",
            ip_address=request.client.host if request.client else None,
        )
        db.add(session)
    session.last_active_at = datetime.now(UTC).replace(tzinfo=None)
    await db.flush()
    access_token = create_access_token(
        user_id=str(user.id),
        user_type=user.user_type,
        sid=session.id,
    )
    refresh_token, jti, ttl_seconds = create_refresh_token(
        user_id=str(user.id),
        user_type=user.user_type,
        sid=session.id,
    )
    await register_refresh_jti(str(user.id), jti, ttl_seconds)
    await db.commit()
    return AuthTokenResponseData(
        accessToken=access_token,
        refreshToken=refresh_token,
        user=_build_user_profile(user),
    )


def _oauth_display_name(identity: VerifiedOAuthIdentity) -> str:
    if identity.name:
        return identity.name[:100]
    if identity.email and "@" in identity.email:
        return identity.email.split("@", 1)[0][:100]
    return f"{identity.provider}-{identity.subject[:12]}"


def _oauth_email(identity: VerifiedOAuthIdentity) -> str | None:
    return identity.email.strip().lower() if identity.email else None


def _random_oauth_password() -> str:
    return secrets.token_urlsafe(32)


class SendVerificationCodeViewModel(BaseViewModel):
    """发送验证码"""

    def __init__(self, request: Request, db: AsyncSession, form: SendVerificationCodeForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    @staticmethod
    def _generate_otp_code() -> str:
        return "".join(secrets.choice("0123456789") for _ in range(BaseViewModel.OTP_CODE_LENGTH))

    async def _send_otp_email(self, email: str, purpose: str) -> None:
        from libs import redis_cache
        from libs.logger import logger

        settings = get_settings()
        if not settings.SMTP_HOST or not settings.SMTP_USERNAME or not settings.SMTP_PASSWORD:
            raise RuntimeError("SMTP 配置不完整，无法发送验证码邮件")

        code = self._generate_otp_code()
        code_key = self._otp_code_key(purpose, email)
        limit_key = self._otp_limit_key(email)

        subject_map = {"register": "注册验证码", "reset": "密码重置验证码"}
        subject = f"{settings.APP_NAME} - {subject_map.get(purpose, '验证码')}"
        html_body = render_template(
            "verification_code.html",
            code=code,
            purpose=subject_map.get(purpose, "验证"),
            expire_minutes=self.OTP_EXPIRE_SECONDS // 60,
            app_name=settings.APP_NAME,
            # 从配置（OSS bucket + region + BRAND_LOGO_OSS_PATH）拼出 logo URL；
            # OSS 字段缺失时返回 None，模板层留空 logo 区域。
            logo_url=settings.brand_logo_url,
        )

        attempt = secrets.token_urlsafe()
        if not await redis_cache.set(limit_key, attempt, ex=self.OTP_RATE_LIMIT_SECONDS, nx=True):
            _set_error_state(self, ResponseStatusCodeEnum.AUTH_VERIFICATION_CODE_RATE_LIMITED, "请稍后再获取验证码")
            return
        try:
            await redis_cache.set(code_key, code, ex=self.OTP_EXPIRE_SECONDS)
            controller = EmailController(
                from_email=settings.SMTP_SENDER or settings.SMTP_USERNAME,
                to_email=email,
                subject=subject,
                email_body=html_body,
                use_tls=settings.SMTP_USE_SSL,
            )
            success = await controller.send_email_with_ssl()
            if not success:
                raise RuntimeError("SMTP 发送返回失败")
        except Exception as exc:
            with suppress(Exception):
                await redis_cache.eval(
                    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1], KEYS[2]) end",
                    2, limit_key, code_key, attempt,
                )
            logger.error("验证码邮件发送失败；已回滚验证码与限流状态")
            raise RuntimeError("验证码邮件发送失败，请稍后重试") from exc

    async def before(self) -> None:
        await super().before()
        from libs import redis_cache

        email = self.form.email.strip().lower()
        purpose = self.form.purpose

        if not _EMAIL_RE.match(email):
            self.illegal_parameters("邮箱格式不正确")
            return

        existing_limit = await redis_cache.get(self._otp_limit_key(email))
        if existing_limit is not None:
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_VERIFICATION_CODE_RATE_LIMITED,
                "验证码发送过于频繁，请 60 秒后重试",
            )
            return

        if purpose == SendVerificationPurposeEnum.REGISTER:
            existing = await self.db.scalar(select(User).where(User.email == email))
            if existing is not None:
                _set_error_state(
                    self,
                    ResponseStatusCodeEnum.AUTH_EMAIL_ALREADY_REGISTERED,
                    "该邮箱已注册",
                )
                return

        if purpose == SendVerificationPurposeEnum.RESET:
            existing = await self.db.scalar(select(User).where(User.email == email))
            if existing is None:
                _set_error_state(
                    self,
                    ResponseStatusCodeEnum.AUTH_ACCOUNT_NOT_FOUND,
                    "该邮箱尚未注册",
                )
                return

        try:
            await self._send_otp_email(email, purpose.value)
        except RuntimeError:
            self.operating_failed("验证码暂时无法发送，请稍后重试")


class RegisterViewModel(BaseViewModel):
    """注册"""

    def __init__(self, request: Request, db: AsyncSession, form: RegisterForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        email = self.form.email.strip().lower()
        password = self.form.password
        display_name = self.form.displayName.strip()
        code = self.form.otp.strip()

        if not _EMAIL_RE.match(email):
            self.illegal_parameters("邮箱格式不正确")
            return

        if len(password) < _MIN_PASSWORD_LENGTH:
            self.illegal_parameters(f"密码长度不能少于 {_MIN_PASSWORD_LENGTH} 位")
            return

        if not display_name:
            self.illegal_parameters("显示名称不能为空")
            return

        existing = await self.db.scalar(select(User).where(User.email == email))
        if existing is not None:
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_EMAIL_ALREADY_REGISTERED,
                "该邮箱已注册",
            )
            return

        if not await self._verify_otp(email, code, "register"):
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_VERIFICATION_CODE_INVALID,
                "验证码无效或已过期",
            )
            return

        user = User(
            email=email,
            display_name=display_name,
            user_type=_resolve_registration_user_type(email),
            is_active=True,
            is_verified=True,
        )
        user.set_password(password)
        self.db.add(user)
        await self.db.commit()
        await self.db.refresh(user)

        await _complete_login(self, user, self.db)


def _challenge_key(challenge: str) -> str:
    # 仅保存随机挑战对应的用户，最多保留 3 分钟，单次消费。
    return f"{get_settings().APP_ENV}:stratark:auth:challenge:{challenge}"


def _login_stamp(user: User, state: dict) -> str:
    return hashlib.sha256(f"{user.hashed_password}:{state.get('secretCipher')}".encode()).hexdigest()


async def _complete_login(
    vm: BaseViewModel, user: User, db: AsyncSession, identity: VerifiedOAuthIdentity | None = None
) -> None:
    state = await _load_two_factor(db, user.id)
    if not state.get("totpEnabled"):
        vm.operating_successfully(await _issue_session(user, db, vm.request))
        return
    challenge = secrets.token_urlsafe(32)
    source = f"{identity.provider}:{identity.subject}" if identity else ":"
    value = f"{user.id}:{_login_stamp(user, state)}:{source}"
    await redis_cache.set(_challenge_key(challenge), value, ex=180)
    vm.status_code = ResponseStatusCodeEnum.AUTH_VERIFICATION_REQUIRED
    vm.data = LoginChallengeData(challenge=challenge)


class LoginVerificationViewModel(BaseViewModel):
    def __init__(self, request: Request, db: AsyncSession, form: LoginVerificationForm) -> None:
        super().__init__(request=request)
        self.db = db
        self.form = form

    async def before(self) -> None:
        await super().before()
        record = await redis_cache.getdel(_challenge_key(self.form.challenge))
        if not record:
            self.unauthorized("验证已过期，请重新登录")
            return
        user_id, stamp, provider, subject = record.split(":", 3)
        user = await self.db.get(User, int(user_id), with_for_update=True)
        if not user or not user.is_active:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        state = await _load_two_factor(self.db, user.id)
        if not secrets.compare_digest(stamp, _login_stamp(user, state)):
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        if provider and not await self.db.scalar(select(OAuthIdentity.id).where(
            OAuthIdentity.user_id == user.id, OAuthIdentity.provider == provider, OAuthIdentity.subject == subject
        )):
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        secret = decrypt_text(state.get("secretCipher"))
        if not state.get("totpEnabled") or not secret or not verify_code(secret, self.form.totpCode):
            self.unauthorized("验证码无效，请重新登录")
            return
        used = hashlib.sha256(f"{user.id}:{stamp}:{self.form.totpCode}".encode()).hexdigest()
        if not await redis_cache.set(_challenge_key(f"used:{used}"), "1", nx=True, ex=90):
            self.unauthorized("该验证码已使用，请等待下一个验证码后重新登录")
            return
        self.operating_successfully(await _issue_session(user, self.db, self.request))


class LoginViewModel(BaseViewModel):
    """登录"""

    def __init__(self, request: Request, db: AsyncSession, form: LoginForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        email = self.form.email.strip().lower()
        password = self.form.password

        user = await self.db.scalar(select(User).where(User.email == email).with_for_update())
        if user is None:
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_ACCOUNT_NOT_FOUND,
                "该邮箱尚未注册",
            )
            return

        if not user.verify_password(password):
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_PASSWORD_INCORRECT,
                "密码错误，请重新输入",
            )
            return

        if not user.is_active:
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_ACCOUNT_DISABLED,
                "账号已被禁用",
            )
            return

        await _complete_login(self, user, self.db)


class OAuthExchangeViewModel(BaseViewModel):
    """OAuth 授权码换取自家 session。"""

    def __init__(self, request: Request, db: AsyncSession, form: OAuthExchangeForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        identity = await self._exchange_identity()
        if identity is None:
            return
        user = await self._resolve_user(identity)
        if user is None:
            return
        await self._sync_binding(user, identity)
        await self.db.commit()
        await self.db.refresh(user)
        await _complete_login(self, user, self.db, identity)

    async def _exchange_identity(self) -> VerifiedOAuthIdentity | None:
        try:
            return await exchange_oauth_code(
                self.form.provider.value,
                self.form.code,
                self.form.redirectUri,
                self.form.codeVerifier,
            )
        except ValueError as exc:
            self.illegal_parameters(str(exc))
            return None

    async def _resolve_user(self, identity: VerifiedOAuthIdentity) -> User | None:
        oauth_identity = await self._get_oauth_identity(identity)
        if oauth_identity is not None:
            return await self._resolve_existing_user(oauth_identity, identity)
        return await self._create_oauth_user(identity)

    async def _get_oauth_identity(self, identity: VerifiedOAuthIdentity) -> OAuthIdentity | None:
        return await self.db.scalar(
            select(OAuthIdentity).where(
                OAuthIdentity.provider == identity.provider,
                OAuthIdentity.subject == identity.subject,
            )
        )

    async def _resolve_existing_user(self, row: OAuthIdentity, identity: VerifiedOAuthIdentity) -> User | None:
        user = await self.db.get(User, row.user_id)
        if user is None or not user.is_active:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return None
        if identity.provider == "microsoft" and row.raw_claims.get("tid") != identity.raw_claims.get("tid"):
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return None
        self._refresh_oauth_identity(row, identity)
        self._refresh_user_profile(user, identity)
        return user

    async def _create_oauth_user(self, identity: VerifiedOAuthIdentity) -> User | None:
        email = _oauth_email(identity)
        if not email or not identity.email_verified:
            self.illegal_parameters("请先通过邮箱注册，再从账号安全绑定第三方登录")
            return None
        if await self.db.scalar(select(User).where(User.email == email)) is not None:
            self.illegal_parameters("该邮箱已被其它登录方式使用，请先用原方式登录后绑定第三方账号")
            return None
        user = self._new_oauth_user(identity, email)
        self.db.add(user)
        await self.db.flush()
        self.db.add(self._new_oauth_identity(user.id, identity))
        return user

    @staticmethod
    def _new_oauth_user(identity: VerifiedOAuthIdentity, email: str) -> User:
        user = User(
            email=email,
            display_name=_oauth_display_name(identity),
            user_type=UserTypeEnum.CLIENT,
            is_active=True,
            is_verified=identity.email_verified,
            avatar_url=identity.picture,
        )
        user.set_password(_random_oauth_password())
        return user

    @staticmethod
    def _new_oauth_identity(user_id: int, identity: VerifiedOAuthIdentity) -> OAuthIdentity:
        now = datetime.now(UTC)
        return OAuthIdentity(
            user_id=user_id,
            provider=identity.provider,
            subject=identity.subject,
            profile_email=_oauth_email(identity),
            display_name=identity.name,
            avatar_url=identity.picture,
            raw_claims=identity.raw_claims,
            linked_at=now,
            refreshed_at=now,
        )

    @staticmethod
    def _refresh_oauth_identity(row: OAuthIdentity, identity: VerifiedOAuthIdentity) -> None:
        row.profile_email = _oauth_email(identity)
        row.display_name = identity.name
        row.avatar_url = identity.picture
        row.raw_claims = identity.raw_claims
        row.refreshed_at = datetime.now(UTC)

    @staticmethod
    def _refresh_user_profile(user: User, identity: VerifiedOAuthIdentity) -> None:
        if identity.name:
            user.display_name = _oauth_display_name(identity)
        if identity.picture:
            user.avatar_url = identity.picture

    async def _sync_binding(self, user: User, identity: VerifiedOAuthIdentity) -> None:
        provider = OAuthProviderEnum(identity.provider)
        binding = await self.db.scalar(
            select(OAuthBinding).where(OAuthBinding.user_id == user.id, OAuthBinding.provider == provider)
        )
        if binding is None:
            self.db.add(self._new_binding(user.id, provider, identity))
            return
        binding.bound = True
        binding.account_label = identity.email or identity.subject

    @staticmethod
    def _new_binding(user_id: int, provider: OAuthProviderEnum, identity: VerifiedOAuthIdentity) -> OAuthBinding:
        return OAuthBinding(
            user_id=user_id,
            provider=provider,
            bound=True,
            account_label=identity.email or identity.subject,
            linked_at=datetime.now(UTC),
        )


class RefreshTokenViewModel(BaseViewModel):
    """刷新 token（rotation：旧 jti 校验白名单后立即吊销，签发新对；旧 token 重放即被拦）。"""

    def __init__(self, request: Request, db: AsyncSession, form: RefreshTokenForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        refresh_token = self.form.refreshToken

        payload = decode_refresh_token(refresh_token)
        if payload is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        user = await self.db.get(User, int(payload.user_id), with_for_update=True)
        if user is None or not user.is_active:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        session = None
        if payload.sid is not None:
            session = await self.db.get(UserSession, payload.sid, with_for_update=True)
            if not session or session.user_id != user.id or not session.active:
                self.unauthorized(AUTH_INVALID_MESSAGE)
                return
        elif (await _load_two_factor(self.db, user.id)).get("totpEnabled"):
            self.unauthorized("请重新登录并完成两步验证")
            return
        if not await consume_refresh_jti(payload.user_id, payload.jti, legacy=payload.sid is None):
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        self.operating_successfully(await _issue_session(user, self.db, self.request, session))


class LogoutViewModel(BaseViewModel):
    """登出：同时关闭设备会话并吊销 refresh token。

    幂等：token 无效 / 已过期 / 已吊销均返回成功，不暴露 token 状态。
    """

    def __init__(self, request: Request, db: AsyncSession, form: RefreshTokenForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        payload = decode_refresh_token(self.form.refreshToken)
        if payload is not None:
            if payload.sid is not None:
                await self.db.execute(update(UserSession).where(
                    UserSession.id == payload.sid, UserSession.user_id == int(payload.user_id)
                ).values(active=False))
                await self.db.commit()
            await consume_refresh_jti(payload.user_id, payload.jti, legacy=payload.sid is None)
        self.operating_successfully()


class ResetPasswordViewModel(BaseViewModel):
    """重置密码"""

    def __init__(self, request: Request, db: AsyncSession, form: ResetPasswordForm) -> None:
        super().__init__(request=request)
        self.form = form
        self.db = db

    async def before(self) -> None:
        await super().before()
        email = self.form.email.strip().lower()
        code = self.form.otp.strip()
        new_password = self.form.newPassword

        if len(new_password) < _MIN_PASSWORD_LENGTH:
            self.illegal_parameters(f"密码长度不能少于 {_MIN_PASSWORD_LENGTH} 位")
            return

        user = await self.db.scalar(select(User).where(User.email == email).with_for_update())
        if user is None:
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_ACCOUNT_NOT_FOUND,
                "该邮箱尚未注册",
            )
            return

        if not await self._verify_otp(email, code, "reset"):
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_VERIFICATION_CODE_INVALID,
                "验证码无效或已过期",
            )
            return

        user.set_password(new_password)
        await self.db.execute(update(UserSession).where(UserSession.user_id == user.id).values(active=False))
        await block_legacy_refresh(str(user.id))
        await self.db.commit()
        self.operating_successfully()


class ChangePasswordViewModel(BaseViewModel):
    """修改密码（需登录）"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: ChangePasswordForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        old_password = self.form.oldPassword
        new_password = self.form.newPassword

        if len(new_password) < _MIN_PASSWORD_LENGTH:
            self.illegal_parameters(f"密码长度不能少于 {_MIN_PASSWORD_LENGTH} 位")
            return

        user = await self.db.get(User, int(self.checker.user_id), with_for_update=True)
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        if not user.verify_password(old_password):
            _set_error_state(
                self,
                ResponseStatusCodeEnum.AUTH_PASSWORD_INCORRECT,
                "当前密码错误",
            )
            return

        user.set_password(new_password)
        await self.db.execute(update(UserSession).where(
            UserSession.user_id == user.id, UserSession.id != self.checker.session_id
        ).values(active=False))
        await block_legacy_refresh(str(user.id))
        await self.db.commit()
        self.operating_successfully()


class GetCurrentUserViewModel(BaseViewModel):
    """获取当前登录用户信息"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        self.operating_successfully(_build_user_profile(user))


class UpdateProfileViewModel(BaseViewModel):
    """更新用户资料（昵称 + 头像 URL）"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: UpdateProfileForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        display_name = self.form.displayName.strip()
        if not display_name:
            self.illegal_parameters("显示名称不能为空")
            return

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        # 头像入库校验：空 → 置空；与现值相同（含 OAuth 第三方头像）→ 保持不动；
        # 新值必须是当前 OSS Bucket avatars 目录下的对象（经签名直传产生的 publicUrl）。
        avatar_url = (self.form.avatarUrl or "").strip()
        new_avatar: str | None = None
        if avatar_url:
            if avatar_url == (user.avatar_url or ""):
                new_avatar = user.avatar_url
            else:
                try:
                    object_path = validate_oss_url(avatar_url, AliCloudOssBucketController().expected_host)
                    if not object_path.startswith("avatars/"):
                        raise ValueError("头像必须上传到 avatars 目录")
                except ValueError as exc:
                    self.illegal_parameters(str(exc))
                    return
                except RuntimeError:
                    # ALI_OSS_* 未配置时无法校验归属，也不接受任意外部 URL。
                    self.illegal_parameters("对象存储未配置，暂不支持更换头像")
                    return
                new_avatar = avatar_url

        user.display_name = display_name
        user.avatar_url = new_avatar
        await self.db.commit()
        await self.db.refresh(user)
        self.operating_successfully(_build_user_profile(user))


class ListUsersViewModel(BaseViewModel):
    """管理员查看全部用户 (id / 邮箱 / 显示名 / 用户类型 / 头像)。

    用于 ProjectList 首张卡片"用户文件夹"九宫格 + 所有用户弹窗的数据源。
    返回字段沿用 UserProfileResponseData, 与 /auth/me 同 schema。
    """

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        if self.checker.user_type != UserTypeEnum.ADMIN:
            self.forbidden("仅管理员可查看用户列表")
            return
        users = (await self.db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id.asc()))).all()
        self.operating_successfully([_build_user_profile(u) for u in users])
