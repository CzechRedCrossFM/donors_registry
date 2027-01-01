# donors_registry

Registry of blood donors for Czech Red Cross in Frýdek-Místek.

## Development

With Docker Compose 2.22 or newer, run the following from the project root.
Copy the example only if you do not already have a local `.env`.

```bash
test -f .env || cp .env.example .env
docker compose up --build -d --wait
```

Open [the registry](http://127.0.0.1:8000). Compose starts SQL Server, creates
the development database, applies migrations and initializes the reference lists
before starting Flask. The development image uses the site icon as placeholder
artwork. Python, ODBC and Flask run inside the container.

Create your account once. Replace the example credentials with your own.

```bash
docker compose exec web flask create-user developer@example.com 'your-local-password'
```

Optionally run `docker compose exec web flask install-test-data` once on a fresh
database. For live code updates run `docker compose up --build --watch` in the
foreground. Rebuild after changing dependencies and restart the web service
after adding migrations.

To run Flask on the host instead, install Python 3.13 and Microsoft ODBC Driver
18, then install `requirements/dev.txt` in a virtual environment. Run
`docker compose up -d --wait db` and `docker compose run --rm init-db`, followed
by `flask db upgrade`, `flask init-reference-data` and `flask run`. The host
uses the localhost database URLs in `.env`. Compose connects to `db` internally.

Database files live in the named Docker volume `mssql-data`. Stopping the container
keeps them. **Do not run `docker compose down -v` unless you intend to delete local data.**
The database port is published on localhost only. Self-signed certificate acceptance
in `.env.example` is for the local container; Azure uses certificate validation and
managed identity instead of these development passwords.

## Tests

Run `docker compose exec web python -m pytest -q tests/` in the running stack.
Host tests require Python 3.13, tox, ODBC Driver 18 and the Czech UTF-8 locale
(`cs_CZ.utf8`) for sorting tests. Tox uses `DONORS_TEST_SERVER_URL` from the
project's `.env` unless the shell already exports it. Use `127.0.0.1:1433/master`
in that URL. The hostname `db` only works inside Compose. Clear any stale shell
override first.

```bash
unset DONORS_TEST_SERVER_URL
docker compose up -d --wait db
tox -e py313
```

`DONORS_TEST_SERVER_URL` must target the `master` database of a disposable local SQL
Server. Tests create their own randomly named database, reset synthetic data between
tests, and drop that database afterward. They do not use the `donors` development DB.
The login needs permission to create/drop databases. Interrupted runs may leave a
`donors_test_*` database to remove manually after confirming it is not in use.

The complete suite runs against MSSQL in GitHub Actions too. Azure and Blob calls
are mocked; database queries, migrations and backup/restore use real SQL Server.

Keep Python imports at module scope by default. Use local imports only when
needed, such as for dependencies available only in certain environments.

Run lint checks with `tox -e lint`. To enable checks before commits, install the
extra dependencies and run `pre-commit install`.

## Azure SQL bootstrap

Before migrations or cutover, set `DATABASE_URL` to the target database without
SQL credentials and `SQL_ACCESS_TOKEN` to the Entra SQL administrator's token.
Set `AZURE_CLIENT_ID` to the runtime managed identity's **client ID**. Its
principal (object) ID is a different UUID and will prevent runtime login.

```bash
python -m registry.bootstrap_sql "$AZURE_CLIENT_ID"
```

Keep the administrator token out of the web container. After migration, verify
that the app connects using the same `AZURE_CLIENT_ID` with `SQL_ACCESS_TOKEN` unset.

## Backups

`flask backup-database` writes a consistent, verified `.jsonl.gz` data archive to
private Blob storage. `flask restore-database /path/to/backup.jsonl.gz` restores into
an empty database with the same migration revision. It validates schema, row counts
and checksums, preserves IDs and password hashes, and rolls back failed restores.
The backup must be paired with this application's migration history and artwork.

## Importing the previous database

SQLite is not an application, development, test-database or backup backend. The
separate `tools/import_legacy_sqlite.py` tool accepts a frozen, read-only snapshot
from the previous release solely for the one-time cutover. It requires source
revision `72e643ad5b8c` and an empty, migrated MSSQL target:

```bash
FLASK_DEBUG=false python -m tools.import_legacy_sqlite /secure/path/to/cutover.sqlite
```

The tool validates every table and refuses to discard unknown tables or columns.
It is excluded from production images. Existing legacy data must be migrated before
starting this version; this application cannot open the old database directly.

## Web container readiness

Set `ASSET_CONTAINER_URL` to the private artwork container for web deployments.
The entrypoint downloads `stamps/*.png` and `signatures/*.png` using the runtime
identity. Configure the liveness probe at `/healthz` and readiness at `/readyz`.
Readiness requires the current Alembic revision, the expected medal and donation
center slugs, and nonempty artwork files in both directories.
