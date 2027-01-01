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

Use a fresh SQL Server database for each rehearsal and for cutover. The importer
requires the current schema with **empty application tables**. Skip
`flask init-reference-data`, `flask create-user` and `flask install-test-data`.
The normal Compose web command seeds reference lists automatically. Keep it
pointed at `donors`.

### Prepare the SQLite snapshot

On the legacy host, use the [SQLite CLI](https://www.sqlite.org/cli.html) to
create a consistent copy in a new, protected location outside the repository.

```bash
umask 077
sqlite3 -readonly /path/to/legacy.sqlite ".backup '/secure/cutover.sqlite'"
sqlite3 -readonly /secure/cutover.sqlite 'SELECT version_num FROM alembic_version;'
```

The revision must be `72e643ad5b8c`. If it is older, upgrade a copy using the
legacy application's migrations and check again. Keep the original unchanged.
Use a sanitized copy for routine development. A full snapshot includes donor
identifiers, contact details, notes and password hashes. Only use it on an
authorized, isolated machine with protected storage and private credentials.
Remember that the local SQL volume retains the imported data.

### Rehearse locally

These Bash commands assume the local `.env` described above, the Python
environment from `tox -e py313` and the Compose development image. Run them
from the repository root in a fresh shell. The new database is on the same
local SQL Server as `donors`. Creation fails if the name is already in use.

```bash
set -e
source .tox/py313/bin/activate
source .env
unset AZURE_CLIENT_ID SQL_ACCESS_TOKEN
export FLASK_DEBUG=false SMTP_SERVER=127.0.0.1 SMTP_PORT=1
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export DATABASE_URL="mssql+pyodbc://sa:${MSSQL_SA_PASSWORD}@127.0.0.1:1433/donors_rehearsal?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes"

docker compose up -d --wait db
docker compose exec -T db sh -c '
  export SQLCMDPASSWORD="$MSSQL_SA_PASSWORD"
  /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -Q "CREATE DATABASE donors_rehearsal COLLATE Czech_100_CI_AS_SC_UTF8" &&
  /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -Q "ALTER DATABASE donors_rehearsal SET ALLOW_SNAPSHOT_ISOLATION ON"
'
flask db upgrade
python -m tools.import_legacy_sqlite /secure/cutover.sqlite
```

Wait for successful completion. The importer reads SQLite in read-only mode,
checks integrity, revision, tables, columns and field sizes, then verifies
row counts and checksums inside a single destination transaction. Any failure
rolls back the imported rows. Fix the issue and retry against the empty target.

Start a separate web process from the same shell. This overrides the seeding
command and uses the development image's placeholder artwork. The snapshot
stays on the host. SMTP points at an unused local port.

```bash
DATABASE_URL="${DATABASE_URL/@127.0.0.1:/@db:}" \
docker compose run --rm --no-deps -p 127.0.0.1:8001:8000 \
  -e DATABASE_URL -e SECRET_KEY -e FLASK_DEBUG -e SMTP_SERVER -e SMTP_PORT \
  web gunicorn --bind 0.0.0.0:8000 app:app
```

Open [the rehearsal](http://127.0.0.1:8001) and sign in with an imported
account. Compare totals, notes, awards and eligibility snapshots with the
source. After recording the baseline, run `flask refresh-overview` in the
same host environment and compare again. Stop the process with Ctrl+C.
To resume later, reuse the environment setup and web command only. Remove
the rehearsal database and snapshot when no longer needed. Avoid
`docker compose down -v`, which also deletes the ordinary development database.

### First Azure cutover

1. Rehearse against a separate Azure SQL database first. Provision the final
   empty database with the same collation as development. Keep the new web
   app and jobs stopped. Confirm SQL connectivity from a trusted migration host.
2. Use the exact release checkout on that host with Python 3.13, ODBC Driver
   18 and `requirements/azure.txt`. The production image excludes the import
   tool. Supply the required app settings, including a private `SECRET_KEY`
   and SMTP settings. Sign in to the correct Azure tenant and subscription
   with an Entra SQL administrator account.
3. Stop writes in the legacy app, make a **new final snapshot** as above,
   verify its revision and transfer it securely to the migration host.
   Never promote the database used for manual testing.
4. In a separate shell, replace the example values below. Check the target
   server and database before running the commands.

```bash
set -e
export FLASK_DEBUG=false
export DATABASE_URL='mssql+pyodbc://SERVER.database.windows.net:1433/DATABASE?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&TrustServerCertificate=no'
export AZURE_CLIENT_ID='RUNTIME-MANAGED-IDENTITY-CLIENT-ID'
SQL_ACCESS_TOKEN=$(az account get-access-token --resource https://database.windows.net/ --query accessToken -o tsv)
export SQL_ACCESS_TOKEN
python -m registry.bootstrap_sql "$AZURE_CLIENT_ID"
flask db upgrade
python -m tools.import_legacy_sqlite /secure/cutover.sqlite
unset SQL_ACCESS_TOKEN
```

5. Check every verification result. Start the new release with its managed
   identity, private artwork container and **no administrator token**. Check
   `/readyz`, login, totals, awards and document rendering before opening
   traffic. Verify backups and rehearse a restore into a separate database.
6. Retain the frozen SQLite database for rollback. Before new writes, traffic
   can return to the old release. After new writes, reconcile them before
   switching back to avoid losing updates.

For subsequent Azure releases, back up the existing Azure SQL database and
apply the release's `flask db upgrade` once with a migration identity. Deploy
the compatible web release and check readiness. The SQLite import is a one-time
operation. `flask restore-database` accepts this application's MSSQL archives.

## Web container readiness

Set `ASSET_CONTAINER_URL` to the private artwork container for web deployments.
The entrypoint downloads `stamps/*.png` and `signatures/*.png` using the runtime
identity. Configure the liveness probe at `/healthz` and readiness at `/readyz`.
Readiness requires the current Alembic revision, the expected medal and donation
center slugs, and nonempty artwork files in both directories.
