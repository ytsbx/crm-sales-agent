"""Index frequently queried scalar values without changing the upstream JSON."""
from alembic import op
import sqlalchemy as sa

revision = "121dec17a003"
down_revision = "121dec17a002"
branch_labels = depends_on = None

FIELDS = {
    "jst_orders": ("payload", ("original_order_id", "status", "channel", "order_type",
                              "service_parent_id", "service_case_id", "replacement_only",
                              "is_split", "split_receipt", "source_group")),
    "jst_shipments": ("raw", ("created", "l_id", "currency")),
}
INDEXES = {"jst_orders": ("q_original_order_id", "q_service_parent_id"),
           "jst_shipments": ("o_id", "q_created", "q_l_id")}


def upgrade():
    for table, (source, fields) in FIELDS.items():
        # One rewrite per table, even when adding several computed fields.
        columns = []
        for field in fields:
            expr = f"{source} ->> '{field}'"
            kind = "text"
            if field == "original_order_id":
                kind, expr = "bigint", f"CAST(({expr}) AS bigint)"
            columns.append(f"ADD COLUMN q_{field} {kind} GENERATED ALWAYS AS ({expr}) STORED")
        op.execute(f"ALTER TABLE {table} " + ", ".join(columns))
        for column in INDEXES[table]:
            op.create_index(f"ix_{table}_{column}", table, [column])
        op.execute(f"ANALYZE {table}")


def downgrade():
    for table, (_, fields) in FIELDS.items():
        for column in INDEXES[table]:
            op.drop_index(f"ix_{table}_{column}", table_name=table)
        op.execute(f"ALTER TABLE {table} " + ", ".join(f"DROP COLUMN q_{key}" for key in fields))
