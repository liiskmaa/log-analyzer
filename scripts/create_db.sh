#!/usr/bin/env bash
# Create the PostgreSQL role and database. Run as a user that can reach psql as
# a superuser (e.g. `sudo -u postgres ./scripts/create_db.sh`).
set -euo pipefail

DB_NAME="${DB_NAME:-loganalyzer}"
DB_USER="${DB_USER:-loganalyzer}"
DB_PASS="${DB_PASS:-changeme}"

psql -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
   IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${DB_USER}') THEN
      CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
   END IF;
END
\$\$;
SQL

if ! psql -tAc "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'" | grep -q 1; then
  createdb -O "${DB_USER}" "${DB_NAME}"
  echo "Created database ${DB_NAME} owned by ${DB_USER}"
else
  echo "Database ${DB_NAME} already exists"
fi

echo "DSN: postgresql://${DB_USER}:<password>@localhost:5432/${DB_NAME}"
