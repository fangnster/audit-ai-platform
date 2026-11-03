"""Add opt-in PostgreSQL task-flow storage without rewriting legacy task states."""

from alembic import op
from app.taskflow.schema import SCHEMA_SQL

revision = "015_audit_task_flow"
down_revision = "014_document_blob_fallback"
branch_labels = None
depends_on = None


def upgrade():
    op.get_bind().exec_driver_sql(SCHEMA_SQL)


def downgrade():
    if (
        op.get_bind()
        .exec_driver_sql("SELECT count(*) FROM audit_flow.tasks")
        .scalar_one()
    ):
        raise RuntimeError(
            "Export task history before downgrading nonempty task-flow storage"
        )
    op.get_bind().exec_driver_sql("DROP SCHEMA audit_flow CASCADE")
