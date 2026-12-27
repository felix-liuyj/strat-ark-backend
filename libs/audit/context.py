"""Audit context helpers."""

from contextvars import ContextVar
from dataclasses import dataclass, field

from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum, AuditStatusEnum

__all__ = (
    "AuditContext",
    "clear_audit_context",
    "get_audit_context",
    "set_audit_context",
)

SENSITIVE_FIELDS = frozenset(
    {
        "password",
        "oldPassword",
        "passwordHash",
        "authorization",
        "cookie",
        "apiSecret",
        "secretCipher",
        "passphrase",
        "code",
        "codeVerifier",
        "challenge",
        "totpCode",
        "newPassword",
        "otp",
        "token",
        "accessToken",
        "refreshToken",
        "secret",
        "apiKey",
        "privateKey",
        "sessionKey",
    }
)


@dataclass
class AuditContext:
    category: AuditCategoryEnum = AuditCategoryEnum.SYSTEM
    message: str = ""
    action: AuditActionEnum | None = None
    resource: str | None = None
    resource_id: str | None = None
    actor_type: ActorTypeEnum | None = None
    actor_id: str | None = None
    actor_name: str | None = None
    endpoint: str | None = None
    method: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    changes: dict | None = None
    metadata: dict = field(default_factory=dict)
    status: AuditStatusEnum = AuditStatusEnum.SUCCESS
    error_message: str | None = None
    enabled: bool = True

    def set_changes(self, changes: dict | None) -> None:
        self.changes = None if changes is None else self.sanitize_dict(changes)

    def add_metadata(self, key: str, value: object) -> None:
        self.metadata.update(self.sanitize_dict({key: value}))

    def mark_failed(self, error_message: str) -> None:
        self.status = AuditStatusEnum.FAILED
        self.error_message = error_message

    @staticmethod
    def sanitize_dict(data: dict) -> dict:
        sensitive = {field.lower() for field in SENSITIVE_FIELDS}

        def clean(value: object) -> object:
            if isinstance(value, dict):
                return AuditContext.sanitize_dict(value)
            if isinstance(value, (list, tuple)):
                return [clean(item) for item in value]
            return value

        return {k: "***" if str(k).replace("_", "").lower() in sensitive else clean(v) for k, v in data.items()}


_audit_context_var: ContextVar[AuditContext | None] = ContextVar("audit_context", default=None)


def get_audit_context() -> AuditContext | None:
    return _audit_context_var.get()


def set_audit_context(context: AuditContext) -> None:
    _audit_context_var.set(context)


def clear_audit_context() -> None:
    _audit_context_var.set(None)
