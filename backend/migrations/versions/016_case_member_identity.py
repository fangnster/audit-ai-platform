"""Require one role per user and case; never silently choose among duplicates."""

from alembic import op

revision = "016_case_member_identity"
down_revision = "015_audit_task_flow"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    duplicate = connection.exec_driver_sql(
        "SELECT 1 FROM case_members GROUP BY case_id,user_id HAVING count(*)>1 LIMIT 1"
    ).first()
    if duplicate:
        raise RuntimeError("Resolve duplicate case memberships before revision 016")
    op.create_unique_constraint(
        "uq_case_member_user", "case_members", ["case_id", "user_id"]
    )


def downgrade():
    op.drop_constraint("uq_case_member_user", "case_members", type_="unique")
