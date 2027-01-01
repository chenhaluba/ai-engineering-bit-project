"""Small clients for the containers, adapted from my assignment 3. Everything is on 127.0.0.1."""
from __future__ import annotations

import time
from collections.abc import Callable

import pymysql
import requests

from ..config import setting

JOB_NAME = "bitpay-lake"
FINISHED_JOBS = ("CANCELED", "FAILED", "FINISHED")
LAKE = "lake.bitpay"
POLARIS_ADMIN, REALM = "root", "POLARIS"


def url(port_name: str) -> str:
    return f"http://127.0.0.1:{setting(port_name)}"


def wait_for(probe: Callable[[], object], what: str, timeout: float = 240, every: float = 3) -> object:
    deadline, seen = time.monotonic() + timeout, None

    while not seen:
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {what}")

        try:
            seen = probe()
        except (requests.RequestException, pymysql.Error):
            seen = None

        if not seen:
            time.sleep(every)

    return seen


def doris(sql: str, parameters: tuple = ()) -> list[dict]:
    """Administrator access inside this computer. Reports never use it; they read through Cube's own account."""
    connection = pymysql.connect(host="127.0.0.1", port=int(setting("DORIS_MYSQL_PORT")), user="root", password="", charset="utf8mb4", connect_timeout=10,
                                 read_timeout=180, cursorclass=pymysql.cursors.DictCursor)

    with connection, connection.cursor() as cursor:
        cursor.execute(sql, parameters or None)

        return list(cursor.fetchall())


def polaris(method: str, path: str, **arguments: object) -> requests.Response:
    granted = requests.post(url("POLARIS_PORT") + "/api/catalog/v1/oauth/tokens", timeout=30, data={
        "grant_type": "client_credentials", "client_id": POLARIS_ADMIN, "client_secret": setting("POLARIS_ROOT_SECRET"), "scope": "PRINCIPAL_ROLE:ALL"})
    granted.raise_for_status()

    return requests.request(method, url("POLARIS_PORT") + path, timeout=60,
                            headers={"Authorization": f"Bearer {granted.json()['access_token']}", "Polaris-Realm": REALM}, **arguments)


def running_job() -> str | None:
    jobs = requests.get(url("FLINK_PORT") + "/jobs/overview", timeout=30).json()["jobs"]
    live = [job["jid"] for job in jobs if job["name"] == JOB_NAME and job["state"] not in FINISHED_JOBS]

    if len(live) > 1:
        raise RuntimeError(f"more than one {JOB_NAME} job is running: {live}")

    return live[0] if live else None


def completed_checkpoints(job_id: str) -> int:
    return requests.get(url("FLINK_PORT") + f"/jobs/{job_id}/checkpoints", timeout=30).json().get("counts", {}).get("completed", 0)
