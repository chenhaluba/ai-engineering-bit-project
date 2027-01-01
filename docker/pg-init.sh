#!/bin/bash
# First start only: the Polaris catalog database, and a read-only account for the knowledge graph.
# The `kg` schema and its grants are created later, by `uv run bitpay setup`.
set -euo pipefail
psql --set ON_ERROR_STOP=1 --set polaris_password="$POLARIS_DB_PASSWORD" --set ontop_password="$ONTOP_DB_PASSWORD" -U "$POSTGRES_USER" -d postgres <<'SQL'
CREATE ROLE polaris LOGIN PASSWORD :'polaris_password';
CREATE DATABASE polaris OWNER polaris;
CREATE ROLE ontop_ro LOGIN PASSWORD :'ontop_password';
\connect polaris
CREATE SCHEMA IF NOT EXISTS polaris_schema AUTHORIZATION polaris;
SQL
