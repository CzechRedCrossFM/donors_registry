"""One-time cutover tool. SQLite is read-only input, never an application backend.

Run from the application checkout: python -m tools.import_legacy_sqlite SNAPSHOT
Use --replace-dev only to overwrite the local development database.
This tool and the source snapshot are deliberately excluded from production images.
"""

import os
import sqlite3
from pathlib import Path

import click
from dotenv import load_dotenv
from sqlalchemy import Integer, LargeBinary, Unicode, select

from registry.app import create_app
from registry.extensions import db
from registry.transfer import check_schema, decode_row, digest, require_empty


def validate_legacy_row(table, row):
    values = decode_row(table, list(row))
    for column in table.columns:
        value = values[column.name]
        if value is None:
            continue
        kind = column.type
        if isinstance(kind, Unicode) and kind.length:
            valid = len(value.encode("utf-16-le")) // 2 <= kind.length
        elif isinstance(kind, LargeBinary) and kind.length:
            valid = len(value) <= kind.length
        elif isinstance(kind, Integer):
            valid = isinstance(value, int) and -2147483648 <= value <= 2147483647
        else:
            continue
        if not valid:
            raise click.ClickException(
                f"Legacy value exceeds SQL Server limits for {table.name}.{column.name}."
            )
    return values


def require_dev_database(connection):
    url = connection.engine.url
    if url.host not in ("127.0.0.1", "localhost", "db") or url.database != "donors":
        raise click.ClickException("Replacement requires the local donors database.")
    name, edition = connection.exec_driver_sql(
        "SELECT DB_NAME(), SERVERPROPERTY('Edition')"
    ).one()
    if name != "donors" or not edition.startswith("Developer Edition"):
        raise click.ClickException("Replacement requires SQL Server Developer Edition.")


def import_snapshot(path, *, replace_dev=False):
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as source:
        source.execute("BEGIN")
        if source.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise click.ClickException("Source integrity check failed.")
        revision = source.execute("SELECT version_num FROM alembic_version").fetchone()
        if revision != ("72e643ad5b8c",):
            raise click.ClickException("Upgrade the legacy source before cutover.")
        names = {
            row[0]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            )
        } - {"alembic_version"}
        if names != set(db.metadata.tables):
            raise click.ClickException(
                "Legacy source schema does not match the application."
            )
        with db.engine.begin() as destination:
            if replace_dev:
                require_dev_database(destination)
                check_schema(destination)
                for table in reversed(db.metadata.sorted_tables):
                    destination.execute(table.delete())
            else:
                require_empty(destination)
            for table in db.metadata.sorted_tables:
                columns = {
                    row[1]
                    for row in source.execute(f'PRAGMA table_info("{table.name}")')
                }
                if columns != set(table.columns.keys()):
                    raise click.ClickException(f"Unexpected columns in {table.name}.")
                sql = (
                    "SELECT "
                    + ", ".join(f'"{column.name}"' for column in table.columns)
                    + f' FROM "{table.name}"'
                )
                batch_size = max(1, 2000 // len(table.columns))
                cursor = source.execute(sql)
                while rows := cursor.fetchmany(batch_size):
                    destination.execute(
                        table.insert(),
                        [validate_legacy_row(table, row) for row in rows],
                    )
                original = digest(
                    list(decode_row(table, list(row)).values())
                    for row in source.execute(sql)
                )
                copied = digest(destination.execute(select(table)))
                if original != copied:
                    raise click.ClickException(f"Verification failed for {table.name}.")
                click.echo(f"{table.name}: {original['count']} rows verified")


@click.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--replace-dev",
    is_flag=True,
    help="Replace all local donors data, including users.",
)
def main(path, replace_dev):
    if replace_dev:
        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        os.environ["FLASK_DEBUG"] = "false"
    with create_app().app_context():
        import_snapshot(path, replace_dev=replace_dev)


if __name__ == "__main__":
    main()
