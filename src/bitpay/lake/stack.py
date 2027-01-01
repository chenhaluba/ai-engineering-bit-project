"""Starts and prepares the analytics containers of this project, and nothing else. Adapted from my assignment 3.

Not run yet in this repository: docs/verify-with-docker.md lists the order and the expected results.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

import requests

from ..config import ROOT, SECRETS_DIR, setting
from ..journal import ENTITIES_TOPIC, OPERATIONS_TOPIC
from . import clients
from .clients import doris, polaris, url, wait_for

COMPOSE = ["docker", "compose", "-f", str(ROOT / "compose.yaml")]
GROUPS = (("postgres", "minio"), ("polaris",), ("kafka", "jobmanager", "taskmanager"), ("doris",), ("ontop",))
TOPICS = (OPERATIONS_TOPIC, ENTITIES_TOPIC, "rejected-events")
PARTITIONS = 3
TABLES = ("raw_messages", "rejected_records", "operation_events", "operation_current", "ledger_entries", "entity_current")
PRINCIPALS_FILE = SECRETS_DIR / "polaris.json"
CATALOG, NAMESPACE, BUCKET = "bitpay", "bitpay", "lake"
MANAGEMENT, TABLES_PATH = "/api/management/v1", f"/api/catalog/v1/{CATALOG}/namespaces"
CONFLICT = 409
S3_READ = ("s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation")
S3_WRITE = (*S3_READ, "s3:PutObject", "s3:DeleteObject", "s3:ListBucketMultipartUploads", "s3:ListMultipartUploadParts", "s3:AbortMultipartUpload")
STORAGE_USERS = {"bitpay-flink": ("S3_FLINK_SECRET", S3_WRITE), "bitpay-polaris": ("S3_POLARIS_SECRET", S3_WRITE), "bitpay-doris": ("S3_DORIS_SECRET", S3_READ)}
CATALOG_ROLES = {
    "flink_writer": ("TABLE_CREATE", "TABLE_LIST", "TABLE_READ_PROPERTIES", "TABLE_WRITE_PROPERTIES", "TABLE_READ_DATA", "TABLE_WRITE_DATA", "NAMESPACE_READ_PROPERTIES"),
    "doris_reader": ("TABLE_LIST", "TABLE_READ_PROPERTIES", "TABLE_READ_DATA", "NAMESPACE_READ_PROPERTIES", "VIEW_LIST"),
}
STREAMING = (f"SET 'execution.runtime-mode' = 'streaming';\nSET 'table.local-time-zone' = 'UTC';\nSET 'pipeline.name' = '{clients.JOB_NAME}';\n"
             "SET 'execution.checkpointing.interval' = '10s';\nSET 'execution.checkpointing.mode' = 'EXACTLY_ONCE';\nSET 'table.exec.source.idle-timeout' = '30s';\n")
BATCH = "SET 'execution.runtime-mode' = 'batch';\nSET 'table.dml-sync' = 'true';\nSET 'table.local-time-zone' = 'UTC';\n"


def compose(*arguments: str, script: str | None = None, timeout: int = 1800) -> str:
    done = subprocess.run([*COMPOSE, *arguments], cwd=ROOT, input=script, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)
    output = done.stdout + done.stderr

    if done.returncode:
        raise RuntimeError(f"docker compose {arguments[0]} failed:\n{output[-4000:]}")

    return output


def start() -> None:
    """Start in groups, so that one computer is not loaded with everything at once. Cube and Superset start in bootstrap()."""
    for group in GROUPS:
        print("starting", ", ".join(group), flush=True)

        if group == ("polaris",):
            bootstrap_realm()
            compose("up", "-d", *group)
            wait_for(lambda: requests.get(url("POLARIS_HEALTH_PORT") + "/q/health", timeout=5).ok, "Polaris")
        else:
            compose("up", "-d", "--wait", "--wait-timeout", "420", *group)


def bootstrap_realm() -> None:
    """Create the catalog's realm once. On a later start the tool refuses an existing realm, which is fine."""
    try:
        compose("run", "--rm", "polaris-bootstrap")
    except RuntimeError as problem:
        if "already" not in str(problem).lower():
            raise


def bootstrap() -> None:
    """Accounts, catalog, topics, tables, the streaming job and the readers. Every part may be repeated."""
    steps = (("storage accounts", prepare_storage), ("catalog and its accounts", prepare_catalog), ("topics", create_topics), ("Iceberg tables", create_tables),
             ("streaming job", submit_job), ("Doris catalog and reader", prepare_doris))

    for title, step in steps:
        print(title, flush=True)
        step()

    print("Cube and Superset", flush=True)
    compose("up", "-d", "--wait", "--wait-timeout", "420", "cube", "superset")


# ------------------------------------------------------------------ storage and catalog
def prepare_storage() -> None:
    from minio import Minio, MinioAdmin
    from minio.credentials import StaticProvider

    endpoint, user, password = f"127.0.0.1:{setting('MINIO_PORT')}", setting("MINIO_ROOT_USER"), setting("MINIO_ROOT_PASSWORD")
    storage = Minio(endpoint, user, password, secure=False)

    if not storage.bucket_exists(BUCKET):
        storage.make_bucket(BUCKET)

    administration = MinioAdmin(endpoint, StaticProvider(user, password), secure=False)

    for name, (secret_name, actions) in STORAGE_USERS.items():
        administration.user_add(name, setting(secret_name))
        _attach_policy(administration, name, actions)


def _attach_policy(administration: object, name: str, actions: tuple[str, ...]) -> None:
    from minio.error import MinioAdminException

    statement = {"Effect": "Allow", "Action": list(actions), "Resource": [f"arn:aws:s3:::{BUCKET}", f"arn:aws:s3:::{BUCKET}/*"]}

    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "policy.json"
        file.write_text(json.dumps({"Version": "2012-10-17", "Statement": [statement]}), encoding="utf-8")
        administration.policy_add(f"{name}-policy", str(file))

    try:
        administration.policy_set(f"{name}-policy", user=name)
    except MinioAdminException as problem:
        if "already" not in str(problem).lower():  # attaching it a second time is not a failure
            raise


def _manage(method: str, path: str, accepted: tuple[int, ...] = (), **arguments: object) -> requests.Response:
    answer = polaris(method, path, **arguments)

    if not answer.ok and answer.status_code not in accepted:
        raise RuntimeError(f"Polaris {method} {path}: {answer.status_code} {answer.text[:600]}")

    return answer


def prepare_catalog() -> None:
    location = f"s3://{BUCKET}/"

    if polaris("GET", f"{MANAGEMENT}/catalogs/{CATALOG}").status_code == 404:
        _manage("POST", f"{MANAGEMENT}/catalogs", json={"catalog": {
            "name": CATALOG, "type": "INTERNAL", "properties": {"default-base-location": location},
            "storageConfigInfo": {"storageType": "S3", "allowedLocations": [location], "endpoint": "http://minio:9000", "endpointInternal": "http://minio:9000",
                                  "pathStyleAccess": True, "region": "us-east-1", "stsUnavailable": True}}})

    _manage("PUT", f"{MANAGEMENT}/catalogs/{CATALOG}/catalog-roles/catalog_admin/grants", (CONFLICT,), json={"grant": {"type": "catalog", "privilege": "CATALOG_MANAGE_CONTENT"}})
    _manage("PUT", f"{MANAGEMENT}/principal-roles/service_admin/catalog-roles/{CATALOG}", (CONFLICT,), json={"catalogRole": {"name": "catalog_admin"}})
    _manage("POST", TABLES_PATH, (CONFLICT,), json={"namespace": [NAMESPACE]})

    for name, privileges in CATALOG_ROLES.items():
        _ensure_principal(name)
        _grant(name, privileges)


def principals() -> dict[str, dict]:
    return json.loads(PRINCIPALS_FILE.read_text(encoding="utf-8")) if PRINCIPALS_FILE.exists() else {}


def _ensure_principal(name: str) -> None:
    """Polaris shows a secret once. If ours was lost, the account is made again."""
    known = principals()
    exists = polaris("GET", f"{MANAGEMENT}/principals/{name}").status_code == 200

    if exists and name not in known:
        _manage("DELETE", f"{MANAGEMENT}/principals/{name}")

    if not exists or name not in known:
        made = _manage("POST", f"{MANAGEMENT}/principals", json={"principal": {"name": name, "properties": {}}, "credentialRotationRequired": False}).json()
        PRINCIPALS_FILE.parent.mkdir(exist_ok=True)
        PRINCIPALS_FILE.write_text(json.dumps({**known, name: made["credentials"]}), encoding="utf-8")


def _grant(name: str, privileges: tuple[str, ...]) -> None:
    roles, grants = f"{MANAGEMENT}/catalogs/{CATALOG}/catalog-roles", f"{MANAGEMENT}/catalogs/{CATALOG}/catalog-roles/{name}_cr/grants"
    _manage("POST", f"{MANAGEMENT}/principal-roles", (CONFLICT,), json={"principalRole": {"name": f"{name}_pr", "properties": {}}})
    _manage("POST", roles, (CONFLICT,), json={"catalogRole": {"name": f"{name}_cr", "properties": {}}})

    for privilege in ("CATALOG_READ_PROPERTIES", "NAMESPACE_LIST"):
        _manage("PUT", grants, (CONFLICT,), json={"grant": {"type": "catalog", "privilege": privilege}})

    for privilege in privileges:
        _manage("PUT", grants, (CONFLICT,), json={"grant": {"type": "namespace", "namespace": [NAMESPACE], "privilege": privilege}})

    _manage("PUT", f"{MANAGEMENT}/principals/{name}/principal-roles", (CONFLICT,), json={"principalRole": {"name": f"{name}_pr"}})
    _manage("PUT", f"{MANAGEMENT}/principal-roles/{name}_pr/catalog-roles/{CATALOG}", (CONFLICT,), json={"catalogRole": {"name": f"{name}_cr"}})


# ------------------------------------------------------------------ Kafka and Flink
def _kafka_administration() -> object:
    from confluent_kafka.admin import AdminClient

    return AdminClient({"bootstrap.servers": f"127.0.0.1:{setting('KAFKA_PORT')}"})


def create_topics() -> None:
    from confluent_kafka.admin import NewTopic

    administration = _kafka_administration()
    existing = administration.list_topics(timeout=30).topics
    missing = [NewTopic(topic, num_partitions=PARTITIONS, replication_factor=1) for topic in TOPICS if topic not in existing]

    if missing:
        for created in administration.create_topics(missing).values():
            created.result(30)


def delete_topics() -> None:
    administration = _kafka_administration()
    present = [topic for topic in TOPICS if topic in administration.list_topics(timeout=30).topics]

    if present:
        for deleted in administration.delete_topics(present).values():
            deleted.result(60)

    wait_for(lambda: not set(TOPICS) & set(administration.list_topics(timeout=30).topics), "topic deletion")
    time.sleep(2)  # the broker finishes the deletion shortly after it stops listing the topic


def render(name: str) -> str:
    writer = principals()["flink_writer"]
    text = (ROOT / "flink" / name).read_text(encoding="utf-8")

    for marker, secret in {"FLINK_CLIENT_ID": writer["clientId"], "FLINK_CLIENT_SECRET": writer["clientSecret"], "S3_FLINK_SECRET": setting("S3_FLINK_SECRET")}.items():
        text = text.replace("${" + marker + "}", secret)

    return text


def run_sql(script: str, title: str) -> None:
    """Pipe SQL to the Flink client. The rendered file holds credentials, so it is private and removed at once."""
    command = "umask 077; cat > /tmp/job.sql; /opt/flink/bin/sql-client.sh -f /tmp/job.sql; code=$?; rm -f /tmp/job.sql; exit $code"
    output = compose("exec", "-T", "jobmanager", "bash", "-c", command, script=script, timeout=900)

    if "[ERROR]" in output:
        problem = output[output.index("[ERROR]"):][:5000]

        for secret in (setting("S3_FLINK_SECRET"), principals()["flink_writer"]["clientSecret"]):
            problem = problem.replace(secret, "[removed]")

        raise RuntimeError(f"Flink SQL '{title}' failed: {problem}")


def create_tables() -> None:
    run_sql(BATCH + render("catalog.sql") + render("tables.sql"), "tables")


def submit_job() -> None:
    if clients.running_job() is None:
        run_sql(STREAMING + render("catalog.sql") + render("pipeline.sql"), "pipeline")

    job = wait_for(clients.running_job, "the streaming job")
    wait_for(lambda: clients.completed_checkpoints(job) >= 1, "the first checkpoint")


def cancel_job() -> None:
    job = clients.running_job()

    if job is not None:
        requests.patch(url("FLINK_PORT") + f"/jobs/{job}?mode=cancel", timeout=30).raise_for_status()
        wait_for(lambda: clients.running_job() is None, "the job to stop")


def empty_lake() -> None:
    """Delete this project's topics and lake tables and start again. The ledger is not touched."""
    cancel_job()
    delete_topics()

    for table in TABLES:
        _manage("DELETE", f"{TABLES_PATH}/{NAMESPACE}/tables/{table}", (404,))

    create_topics()
    create_tables()
    submit_job()
    doris("REFRESH CATALOG lake")


def wait_until_stored() -> None:
    """Every message that Kafka holds is in raw_messages, and two later checkpoints have committed the derived tables."""
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({"bootstrap.servers": f"127.0.0.1:{setting('KAFKA_PORT')}", "group.id": "bitpay-offset-check"})
    partitions = [TopicPartition(topic, number) for topic in (OPERATIONS_TOPIC, ENTITIES_TOPIC) for number in range(PARTITIONS)]
    ends = {(partition.topic, partition.partition): consumer.get_watermark_offsets(partition, timeout=30)[1] for partition in partitions}
    consumer.close()

    def stored() -> bool:
        rows = doris(f"SELECT topic, kafka_partition, MAX(kafka_offset) + 1 AS next_offset FROM {clients.LAKE}.raw_messages GROUP BY topic, kafka_partition")
        arrived = {(row["topic"], row["kafka_partition"]): row["next_offset"] for row in rows}

        return all(arrived.get(partition, 0) >= end for partition, end in ends.items())

    wait_for(stored, "the events to reach the lake")
    job = clients.running_job()
    target = clients.completed_checkpoints(job) + 2
    wait_for(lambda: clients.completed_checkpoints(job) >= target, "the derived tables")


# ------------------------------------------------------------------ Doris
def prepare_doris() -> None:
    reader = principals()["doris_reader"]
    wait_for(lambda: doris("SELECT 1 AS ready"), "Doris")
    doris("DROP CATALOG IF EXISTS lake")
    doris("""CREATE CATALOG lake PROPERTIES (
        'type'='iceberg', 'iceberg.catalog.type'='rest', 'iceberg.rest.uri'='http://polaris:8181/api/catalog', 'warehouse'='bitpay',
        'iceberg.rest.security.type'='oauth2', 'iceberg.rest.oauth2.credential'=%s, 'iceberg.rest.oauth2.server-uri'='http://polaris:8181/api/catalog/v1/oauth/tokens',
        'iceberg.rest.oauth2.scope'='PRINCIPAL_ROLE:ALL', 'iceberg.rest.vended-credentials-enabled'='false', 's3.endpoint'='http://minio:9000', 's3.region'='us-east-1',
        's3.access_key'='bitpay-doris', 's3.secret_key'=%s, 'use_path_style'='true', 'meta.cache.iceberg.table.ttl-second'='0', 'meta.cache.iceberg.schema.ttl-second'='0')""",
          (f"{reader['clientId']}:{reader['clientSecret']}", setting("S3_DORIS_SECRET")))
    doris("CREATE USER IF NOT EXISTS 'cube_reader' IDENTIFIED BY %s", (setting("DORIS_CUBE_PASSWORD"),))
    doris(f"GRANT SELECT_PRIV ON {clients.LAKE}.* TO 'cube_reader'")
