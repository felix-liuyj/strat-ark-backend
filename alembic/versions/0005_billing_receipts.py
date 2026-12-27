"""增加结账幂等记录和 Stripe Webhook 处理记录。"""

from alembic import op
from models.billing import CheckoutAttempt, StripeReceipt

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 空库基线使用当前 metadata，旧库只补建新增表。
    bind = op.get_bind()
    for model in (CheckoutAttempt, StripeReceipt):
        model.__table__.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    # 旧版本忽略新增表。保留已处理事件，防止再升级时重复结账或发放权益。
    pass
