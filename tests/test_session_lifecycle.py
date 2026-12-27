"""设备、两步登录及第三方绑定的业务回归。"""

import secrets
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from forms.auth import LoginVerificationForm
from forms.user_center import BindOAuthForm, UnbindOAuthForm
from libs.auth.jwt import create_access_token, create_refresh_token, decode_access_token
from libs.auth.permissions import PermissionChecker, get_permission_checker
from libs.auth.session import consume_refresh_jti
from libs.integrations.oauth_login import VerifiedOAuthIdentity, _microsoft_identity
from libs.response import ResponseStatusCodeEnum
from models.account import UserTypeEnum
from models.oauth_identity import OAuthIdentity
from models.settings import SystemConfig, SystemConfigGroupEnum
from models.user import User
from models.user_center import OAuthBinding, OAuthProviderEnum
from view_models.auth import LoginVerificationViewModel, _complete_login
from view_models.common.base import BaseViewModel
from view_models.settings import _load_group
from view_models.user_center import BindOAuthViewModel, UnbindOAuthViewModel


class SessionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
        self.user = User(id=3, is_active=True, user_type=UserTypeEnum.CLIENT)
        self.db = MagicMock(spec=AsyncSession)
        self.db.scalars.return_value = MagicMock()
        self.db.get.return_value = self.user
        self.checker = PermissionChecker()
        self.checker.user_id = "3"
        self.checker.is_authenticated = True
        self.form = BindOAuthForm(
            userId=3, provider="google", code=secrets.token_urlsafe(),
            codeVerifier=secrets.token_urlsafe(48), redirectUri="https://example.invalid/callback",
        )
        self.identity = VerifiedOAuthIdentity("google", "subject", None, False, "Name", None, {})

    async def test_refresh_is_not_access_and_revoked_device_cannot_authorize(self) -> None:
        with patch.object(get_settings(), "JWT_SECRET_KEY", secrets.token_urlsafe(48)):
            refresh, _, _ = create_refresh_token("3", UserTypeEnum.CLIENT, sid=7)
            self.assertIsNone(decode_access_token(refresh))
            access = create_access_token("3", UserTypeEnum.CLIENT, sid=7)
            self.request.scope["headers"] = [(b"authorization", f"Bearer {access}".encode())]
            self.db.scalar.return_value = None
            with self.assertRaises(HTTPException) as ctx:
                await get_permission_checker(self.request, self.db)
            self.assertEqual(ctx.exception.status_code, 401)

    async def test_rotation_uses_atomic_consumption(self) -> None:
        with patch("libs.auth.session.redis_cache.delete", AsyncMock(side_effect=[1, 0])):
            self.assertTrue(await consume_refresh_jti("3", "once"))
            self.assertFalse(await consume_refresh_jti("3", "once"))

    async def test_settings_never_expose_authenticator_state(self) -> None:
        self.db.scalars.return_value.all.return_value = [SystemConfig(key="twoFactor", value={"totpEnabled": True})]
        self.assertNotIn("twoFactor", await _load_group(self.db, 3, SystemConfigGroupEnum.GENERAL))

    async def test_totp_challenge_does_not_issue_session_until_verified(self) -> None:
        vm = BaseViewModel(self.request)
        with (
            patch("view_models.auth._load_two_factor", return_value={"totpEnabled": True}),
            patch("view_models.auth.redis_cache.set", AsyncMock()) as store,
            patch("view_models.auth._issue_session") as issue,
        ):
            await _complete_login(vm, self.user, self.db)
            self.assertEqual(vm.status_code, ResponseStatusCodeEnum.AUTH_VERIFICATION_REQUIRED)
            self.assertEqual(store.await_args.kwargs["ex"], 180)
            form = LoginVerificationForm(challenge=vm.data.challenge, totpCode="123456")
            with (
                patch("view_models.auth.redis_cache.getdel", AsyncMock(side_effect=[store.await_args.args[1], None])),
                patch("view_models.auth.decrypt_text", return_value="test"),
                patch("view_models.auth.consume_code", return_value=True),
            ):
                issue.assert_not_awaited()
                await LoginVerificationViewModel(self.request, self.db, form).before()
                replay = LoginVerificationViewModel(self.request, self.db, form)
                await replay.before()
                self.assertEqual(replay.status_code, ResponseStatusCodeEnum.UNAUTHORIZED)
                issue.assert_awaited_once()

    async def test_changed_password_cancels_challenge(self) -> None:
        vm = BaseViewModel(self.request)
        with (
            patch("view_models.auth._load_two_factor", return_value={"totpEnabled": True}),
            patch("view_models.auth.redis_cache.set", AsyncMock()) as store,
            patch("view_models.auth._issue_session") as issue,
        ):
            await _complete_login(vm, self.user, self.db)
            form = LoginVerificationForm(challenge=vm.data.challenge, totpCode="123456")
            self.user.hashed_password = secrets.token_urlsafe()
            with patch("view_models.auth.redis_cache.getdel", AsyncMock(return_value=store.await_args.args[1])):
                login = LoginVerificationViewModel(self.request, self.db, form)
                await login.before()
                self.assertEqual(login.status_code, ResponseStatusCodeEnum.UNAUTHORIZED)
                issue.assert_not_awaited()

    def test_login_name_is_not_verified_email(self) -> None:
        identity = _microsoft_identity({"preferred_username": "test@example.invalid", "sub": "example"})
        self.assertFalse(identity.email_verified)

    async def test_provider_label_is_not_proof_and_account_switch_aborts(self) -> None:
        with self.assertRaises(ValidationError):
            BindOAuthForm.model_validate({"provider": "google", "accountLabel": "Name"})
        self.checker.user_id = "4"
        with patch("view_models.user_center.exchange_oauth_code") as exchange:
            vm = BindOAuthViewModel(self.request, self.db, self.form, self.checker)
            await vm.before()
            self.assertEqual(vm.status_code, ResponseStatusCodeEnum.FORBIDDEN)
            exchange.assert_not_awaited()

    async def test_link_writes_login_and_display_in_one_transaction(self) -> None:
        self.db.scalar.return_value = None
        with patch("view_models.user_center.exchange_oauth_code", return_value=self.identity):
            vm = BindOAuthViewModel(self.request, self.db, self.form, self.checker)
            await vm.before()
        rows = [call.args[0] for call in self.db.add.call_args_list]
        self.assertEqual({type(r) for r in rows}, {OAuthIdentity, OAuthBinding})
        self.assertTrue(all(row.user_id == 3 for row in rows))
        self.assertTrue(vm.data.bound)
        self.db.commit.assert_awaited_once()

    async def test_cannot_transfer_another_users_identity(self) -> None:
        self.db.scalar.side_effect = [OAuthIdentity(user_id=4, subject="subject"), None]
        vm = BindOAuthViewModel(self.request, self.db, self.form, self.checker)
        await vm._link(3, self.identity)
        self.assertEqual(vm.status_code, ResponseStatusCodeEnum.ILLEGAL_PARAMETERS)
        self.db.commit.assert_not_awaited()

    async def test_unlink_last_provider_requires_confirmed_password(self) -> None:
        binding = OAuthBinding(user_id=3, provider="google", bound=True)
        self.db.scalar.return_value = binding
        self.db.scalars.return_value.all.return_value = [OAuthIdentity(user_id=3, provider="google")]
        vm = UnbindOAuthViewModel(self.request, self.db, OAuthProviderEnum.GOOGLE, self.checker)
        await vm.before()
        self.db.execute.assert_not_awaited()
        self.assertTrue(binding.bound)
        vm.form = UnbindOAuthForm(password=secrets.token_urlsafe())
        with patch.object(User, "verify_password", return_value=True):
            await vm.before()
        self.db.execute.assert_awaited_once()
        self.db.commit.assert_awaited_once()
        self.assertFalse(binding.bound)
