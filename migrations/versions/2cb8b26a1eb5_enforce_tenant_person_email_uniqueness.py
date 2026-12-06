"""enforce tenant person email uniqueness

Revision ID: 2cb8b26a1eb5
Revises: 0002
"""

from alembic import op

revision = "2cb8b26a1eb5"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE UNIQUE INDEX uq_persons_tenant_email
        ON persons (tenant_id, email)
        WHERE email IS NOT NULL;
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX IF EXISTS uq_persons_tenant_email;
    """)
