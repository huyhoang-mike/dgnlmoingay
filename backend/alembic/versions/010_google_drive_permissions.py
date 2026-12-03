"""persist Google Drive enrollment permissions

Revision ID: 010_google_drive_permissions
Revises: 009_notifications
Create Date: 2026-11-24
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "010_google_drive_permissions"
down_revision: Union[str, None] = "009_notifications"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "payment_orders",
        sa.Column("course_id", sa.String(length=64), nullable=False, server_default="main"),
    )
    op.add_column(
        "payment_orders",
        sa.Column(
            "drive_entitlement_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "payment_orders",
        sa.Column(
            "drive_sync_status",
            sa.String(length=32),
            nullable=False,
            server_default="not_started",
        ),
    )
    op.add_column(
        "payment_orders",
        sa.Column("drive_sync_error_code", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_payment_orders_course_id", "payment_orders", ["course_id"])
    op.create_index(
        "ix_payment_orders_drive_sync_status",
        "payment_orders",
        ["drive_sync_status"],
    )

    op.create_table(
        "drive_permissions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("course_id", sa.String(length=64), nullable=False),
        sa.Column("folder_id", sa.String(length=255), nullable=False),
        sa.Column("permission_id", sa.String(length=255), nullable=True),
        sa.Column("app_created", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sync_status", sa.String(length=32), nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "course_id", "folder_id",
            name="uq_drive_permission_user_course_folder",
        ),
    )
    op.create_index("ix_drive_permissions_user_id", "drive_permissions", ["user_id"])
    op.create_index("ix_drive_permissions_course_id", "drive_permissions", ["course_id"])

    op.execute(
        """
        UPDATE payment_orders
        SET drive_entitlement_active = TRUE
        WHERE status = 'paid' OR (status = 'paid_waiting_email' AND paid_at IS NOT NULL)
        """
    )
    op.execute(
        """
        UPDATE payment_orders
        SET drive_sync_status = 'pending'
        WHERE status = 'paid' AND user_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_drive_permissions_course_id", table_name="drive_permissions")
    op.drop_index("ix_drive_permissions_user_id", table_name="drive_permissions")
    op.drop_table("drive_permissions")
    op.drop_index("ix_payment_orders_drive_sync_status", table_name="payment_orders")
    op.drop_index("ix_payment_orders_course_id", table_name="payment_orders")
    op.drop_column("payment_orders", "drive_sync_error_code")
    op.drop_column("payment_orders", "drive_sync_status")
    op.drop_column("payment_orders", "drive_entitlement_active")
    op.drop_column("payment_orders", "course_id")
