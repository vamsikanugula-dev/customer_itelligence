"""add raw item processing ownership

Revision ID: 2b7030c7dcf2
Revises: 4e8f2a6c1d90
"""

from alembic import op

revision = "2b7030c7dcf2"
down_revision = "4e8f2a6c1d90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE raw_items
        ADD COLUMN processing_workflow_id text,
        ADD COLUMN processing_workflow_run_id text
    """)

    op.execute("""
        ALTER TABLE raw_items
        ADD CONSTRAINT ck_raw_item_processing_owner_pair
        CHECK (
            (processing_workflow_id IS NULL)
            = (processing_workflow_run_id IS NULL)
        )
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE raw_items
        DROP CONSTRAINT ck_raw_item_processing_owner_pair
    """)

    op.execute("""
        ALTER TABLE raw_items
        DROP COLUMN processing_workflow_id,
        DROP COLUMN processing_workflow_run_id
    """)
