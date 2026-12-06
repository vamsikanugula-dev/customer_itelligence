"""allow raw item processing ownership updates

Revision ID: 6849d2b8f310
Revises: 2b7030c7dcf2
"""

from alembic import op

revision = "6849d2b8f310"
down_revision = "2b7030c7dcf2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        GRANT UPDATE (
            processing_workflow_id,
            processing_workflow_run_id
        )
        ON raw_items TO app_user
    """)


def downgrade() -> None:
    op.execute("""
        REVOKE UPDATE (
            processing_workflow_id,
            processing_workflow_run_id
        )
        ON raw_items FROM app_user
    """)
