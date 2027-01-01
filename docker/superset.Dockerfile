# Official Apache Superset image, pinned by digest, plus the PostgreSQL driver that Cube's SQL API needs.
FROM apache/superset:6.1.0@sha256:16b50bbef6648912a79e3293d418fefa743ce555d36c5af6b85d859119ed7f88
USER root
RUN uv pip install --no-cache --python /app/.venv/bin/python psycopg2-binary==2.9.10
COPY superset_config.py /app/pythonpath/superset_config.py
COPY superset_roles.py /app/superset_roles.py
USER superset
# Schema, admin (password from the environment) and roles are applied on every start; all are repeatable.
CMD ["sh", "-c", "test -n \"$SUPERSET_SECRET_KEY\" && test -n \"$SUPERSET_ADMIN_PASSWORD\" || { echo 'missing secrets: run `uv run bitpay init`'; exit 1; }; superset db upgrade && superset fab create-admin --username admin --firstname Bitpay --lastname Admin --email admin@bitpay.invalid --password \"$SUPERSET_ADMIN_PASSWORD\" && superset init && exec /app/docker/entrypoints/run-server.sh"]
