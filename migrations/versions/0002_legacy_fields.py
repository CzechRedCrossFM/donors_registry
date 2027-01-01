"""Preserve historical SQLite values that exceed today's import limits."""

from alembic import op
from sqlalchemy import inspect

revision = "mssql_0002"
down_revision = "mssql_0001"
branch_labels = None
depends_on = None

tables = (
    "records",
    "ignored_donors",
    "awarded_medals",
    "award_eligibility_snapshots",
    "donors_overview",
    "notes",
    "donors_override",
)


def resize_columns(identifier, postal, insurer):
    for table in tables:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN rodne_cislo NVARCHAR({identifier}) NOT NULL"
        )
        if table in ("records", "donors_overview", "donors_override"):
            nullable = "NULL" if table == "donors_override" else "NOT NULL"
            op.execute(
                f"ALTER TABLE {table} ALTER COLUMN postal_code NVARCHAR({postal}) {nullable}"
            )
            op.execute(
                f"ALTER TABLE {table} ALTER COLUMN kod_pojistovny NVARCHAR({insurer}) {nullable}"
            )


def upgrade():
    resize_columns(32, 32, 32)


def downgrade():
    # SQL Server requires dropping dependent keys and indexes before narrowing.
    inspector = inspect(op.get_bind())
    keys = {}
    for table in tables:
        condition = "DATALENGTH(rodne_cislo) > 20"
        if table in ("records", "donors_overview", "donors_override"):
            condition += (
                " OR DATALENGTH(postal_code) > 10 OR DATALENGTH(kod_pojistovny) > 6"
            )
        if (
            op.get_bind()
            .exec_driver_sql(f"SELECT TOP 1 1 FROM {table} WHERE {condition}")
            .scalar()
        ):
            raise ValueError(
                f"Cannot narrow historical fields in {table} without data loss"
            )
        key = inspector.get_pk_constraint(table)
        if "rodne_cislo" in key["constrained_columns"]:
            keys[table] = key

    for table in ("records", "awarded_medals"):
        op.drop_index(f"ix_{table}_rodne_cislo", table_name=table)
    for table, key in keys.items():
        op.drop_constraint(key["name"], table, type_="primary")
    resize_columns(10, 5, 3)
    for table, key in keys.items():
        op.create_primary_key(key["name"], table, key["constrained_columns"])
    for table in ("records", "awarded_medals"):
        op.create_index(f"ix_{table}_rodne_cislo", table, ["rodne_cislo"])
