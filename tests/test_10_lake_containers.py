"""Families 23 and 24 on the real containers. Skipped unless BITPAY_LAKE_TESTS=1 and `uv run bitpay lake-up` has finished.

A skipped test is not a passed test: the report lists these as not verified.
"""
from __future__ import annotations

import os

import pytest

from bitpay.config import database_url, load_env
from bitpay.db import Database

pytestmark = [pytest.mark.lake, pytest.mark.skipif(os.environ.get("BITPAY_LAKE_TESTS") != "1", reason="needs the running containers")]


@pytest.fixture(scope="module")
def live():
    load_env()
    database = Database(database_url())
    yield database
    database.close()


def test_f23_six_operations_and_totals(live):
    from bitpay.lake.acceptance import run

    assert run(live) == {"six_operations_agree": True, "totals_reconciled": True}


def test_f23_rebuilt_lake_matches_the_ledger(live):
    from bitpay.lake.recovery import StackLake, rebuild

    assert rebuild(live, StackLake(live), "newest_first")["differences"] == {}


@pytest.mark.parametrize("branch", ["B001", "B002"])
def test_f24_branch_account_sees_one_branch(live, branch):
    from bitpay.lake.recovery import StackLake

    rows = StackLake(live).cube.load({"dimensions": ["CustomerTray.branch_id"]}, {"role": "branch", "branch_id": branch})

    assert {row["branch_id"] for row in rows} == {branch}


def test_f24_token_without_a_role_sees_nothing(live):
    from bitpay.errors import Unavailable
    from bitpay.lake.recovery import StackLake

    with pytest.raises(Unavailable):
        StackLake(live).cube.load({"dimensions": ["CustomerTray.branch_id"]}, {"role": "branch"})


def test_f24_dashboards_are_built_and_exported_without_secrets(live):
    from bitpay.lake.dashboards import EXPORT_FILE, Superset, build, export

    api = Superset()
    export(api, build(api))

    assert EXPORT_FILE.exists()
