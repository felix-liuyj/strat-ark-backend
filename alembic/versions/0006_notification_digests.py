"""增加邮件摘要批次和投递状态。"""

from alembic import op
from models.notification import NotificationDigest

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    NotificationDigest.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    # 旧版本不处理摘要，回退时保留历史投递状态和排队记录。
    pass
