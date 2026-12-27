"""仅在本地生成签名，文件和缓存均在内存中。"""

import hashlib
import io
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from forms.common.oss import PresignPutForm
from libs.ctrl.cloud.oss import AliCloudOssBucketController
from libs.upload_confirmation import confirm_upload, remember_upload, require_avatar
from models.account import UserTypeEnum
from view_models.common.oss import CreatePresignPutViewModel


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        settings = SimpleNamespace(
            ALI_OSS_REGION="cn-shanghai", ALI_OSS_BUCKET_NAME="example",
            ALI_OSS_ACCESS_KEY=secrets.token_hex(), ALI_OSS_ACCESS_SECRET=secrets.token_hex(),
        )
        self.enterContext(patch("libs.ctrl.cloud.oss.get_settings", return_value=settings))
        self.records: dict[str, str] = {}
        self.cache = AsyncMock()
        self.cache.get.side_effect = self.records.get
        self.cache.set.side_effect = self._store
        self.enterContext(patch("libs.upload_confirmation.redis_cache", self.cache))
        self.oss = await self.enterAsyncContext(AliCloudOssBucketController())
        self.enterContext(patch("libs.upload_confirmation.AliCloudOssBucketController", return_value=self.oss))
        self.data = b"\x89PNG\r\n\x1a\npayload"
        self.path = "avatars/test.png"
        self.url = self.oss.public_url(self.path)
        self.head = SimpleNamespace(content_type="image/png", content_length=len(self.data), etag="original")
        self.oss.head_object = MagicMock(return_value=self.head)
        self.oss.get_object = MagicMock(side_effect=lambda *a, **kw: io.BytesIO(self.data))
        self.oss.put_object_acl = MagicMock()

    def _store(self, key: str, value: str, *, ex: int, nx: bool = False, xx: bool = False) -> bool:
        self.assertEqual(ex, 720 if nx else 86400)
        self.assertNotEqual(nx, xx)
        if (key in self.records) != xx:
            return False
        self.records[key] = value
        return True

    async def _issue(self, legacy: bool = False) -> None:
        size = None if legacy else len(self.data)
        digest = None if legacy else hashlib.sha256(self.data).hexdigest()
        await remember_upload(self.oss, "1", self.path, "image/png", size, digest)

    async def test_signing(self) -> None:
        for size in (None, len(self.data)):
            url, public, path, mime = await self.oss.generate_presign_put("a.png", directory="avatars", size=size)
            query = parse_qs(urlparse(url).query)
            self.assertEqual(query["x-oss-expires"], ["600"])
            self.assertEqual(query.get("x-oss-additional-headers"), ["content-length"] if size else None)
            self.assertEqual(public, self.oss.public_url(path))
            self.assertEqual(mime, "image/png")

    async def test_guest(self) -> None:
        checker = MagicMock(user_id="2", user_type=UserTypeEnum.GUEST)
        vm = CreatePresignPutViewModel(MagicMock(), checker=checker, form=PresignPutForm(filename="a.png"))
        with patch.object(vm, "forbidden") as reject:
            await vm.before()
            reject.assert_called_once()
        self.cache.set.assert_not_called()

    async def test_confirmation(self) -> None:
        await self._issue()
        with self.assertRaises(ValueError):
            await require_avatar("1", self.url)
        with self.assertRaises(ValueError):
            await confirm_upload(self.oss, "2", self.path)
        for _ in range(2):
            await confirm_upload(self.oss, "1", self.path)
        self.oss.put_object_acl.assert_called_once_with(self.path, "public-read")
        await require_avatar("1", self.url)
        for owner, url in (("2", self.url), ("1", self.url + "?a"), ("1", self.url.replace("/avatars", "//avatars"))):
            with self.assertRaises(ValueError):
                await require_avatar(owner, url)
        self.head.etag = "changed"
        with self.assertRaises(ValueError):
            await require_avatar("1", self.url)
        self.records.clear()
        with self.assertRaises(ValueError):
            await confirm_upload(self.oss, "1", self.path)

    async def test_integrity(self) -> None:
        await self._issue()
        for size, mime in ((None, "image/png"), (0, "image/png"), (1, "image/png"), (len(self.data), "image/jpeg")):
            self.head.content_length, self.head.content_type = size, mime
            with self.assertRaises(ValueError):
                await confirm_upload(self.oss, "1", self.path)
        self.head.content_type = "image/png"
        self.data = self.data[:-1] + b"x"
        with self.assertRaises(ValueError):
            await confirm_upload(self.oss, "1", self.path)
        self.records.clear()
        self.data = b"x" * len(self.data)
        await self._issue(legacy=True)
        with self.assertRaises(ValueError):
            await confirm_upload(self.oss, "1", self.path)
        self.oss.put_object_acl.assert_not_called()

    async def test_acl_retry(self) -> None:
        await self._issue(legacy=True)
        self.oss.put_object_acl.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await confirm_upload(self.oss, "1", self.path)
        with self.assertRaises(ValueError):
            await require_avatar("1", self.url)
        self.oss.put_object_acl.side_effect = None
        await confirm_upload(self.oss, "1", self.path)
        await require_avatar("1", self.url)
