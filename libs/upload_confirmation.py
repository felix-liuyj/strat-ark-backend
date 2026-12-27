"""仅签发人可以确认本次上传，业务绑定前复查同一个对象的版本。"""

import hashlib
import json
from typing import Any

from starlette.concurrency import run_in_threadpool

from libs import redis_cache
from libs.ctrl.cloud.oss import AliCloudOssBucketController
from libs.upload_rules import validate_object_key_directory, validate_oss_url

UPLOAD_TTL = 600
_MAX_BYTES = 10 * 1024 * 1024
_INVALID = "上传已过期或文件发生变化，请重新选择文件"


def _key(oss: AliCloudOssBucketController, owner: str, path: str) -> str:
    return f"stratark:upload:v1:{oss.expected_host}:{owner}:{path}"


async def remember_upload(
    oss: AliCloudOssBucketController,
    owner: str,
    path: str,
    mime: str,
    size: int | None,
    digest: str | None,
) -> None:
    payload = json.dumps({"mime": mime, "size": size, "digest": digest})
    if not await redis_cache.set(_key(oss, owner, path), payload, ex=UPLOAD_TTL + 120, nx=True):
        raise ValueError("上传请求未生效，请重试")


async def _record(oss: AliCloudOssBucketController, owner: str, path: str) -> dict[str, Any]:
    value = await redis_cache.get(_key(oss, owner, path))
    if not value:
        raise ValueError(_INVALID)
    return json.loads(value)


def _check_image(mime: str, data: bytes) -> None:
    signatures = {
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    if mime in signatures and not signatures.get(mime):
        raise ValueError("图片格式与文件内容不符，请重新选择")


def _check_object(oss: AliCloudOssBucketController, path: str, intent: dict[str, Any]) -> str:
    head = oss.head_object(path)
    size = head.content_length
    if not head.etag or size is None or not 0 < size <= _MAX_BYTES or intent["size"] not in (None, size):
        raise ValueError(_INVALID)
    if head.content_type != intent["mime"] or intent.get("etag", head.etag) != head.etag:
        raise ValueError(_INVALID)
    if "etag" not in intent:
        obj = oss.get_object(path, headers={"If-Match": f'"{head.etag}"'})
        data = obj.read(size + 1)
        if len(data) != size or (intent["digest"] and hashlib.sha256(data).hexdigest() != intent["digest"]):
            raise ValueError(_INVALID)
        _check_image(intent["mime"], data)
    return head.etag


async def confirm_upload(oss: AliCloudOssBucketController, owner: str, path: str) -> None:
    path = validate_object_key_directory(path)
    intent = await _record(oss, owner, path)
    etag = await run_in_threadpool(_check_object, oss, path, intent)
    if "etag" in intent:
        return
    await oss.confirm_object_acl(path)
    saved = json.dumps(intent | {"etag": etag})
    if not await redis_cache.set(_key(oss, owner, path), saved, ex=86400, xx=True):
        raise ValueError(_INVALID)


async def require_avatar(owner: str, url: str) -> None:
    async with AliCloudOssBucketController() as oss:
        path = validate_oss_url(url, oss.expected_host)
        if not path.startswith("avatars/"):
            raise ValueError("请重新上传头像")
        intent = await _record(oss, owner, path)
        if not intent.get("etag"):
            raise ValueError(_INVALID)
        await run_in_threadpool(_check_object, oss, path, intent)
