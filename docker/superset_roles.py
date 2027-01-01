"""Runs inside the Superset container after the dashboards exist: one login per branch, which may open and export that branch's dataset only.

Usage: python /app/superset_roles.py B001 B002
"""
import os
import sys

from superset.app import create_app

EXPORTS = (("can_csv", "Superset"), ("can_export", "Chart"))


def grant(security, role, permission, view):
    found = security.find_permission_view_menu(permission, view)

    if found is not None:
        security.add_permission_role(role, found)


def main(branches):
    with create_app().app_context():
        from superset import db, security_manager as security
        from superset.connectors.sqla.models import SqlaTable

        for branch in branches:
            role = security.add_role(f"branch_{branch}") or security.find_role(f"branch_{branch}")

            for dataset in db.session.query(SqlaTable).filter(SqlaTable.table_name.like(f"%{branch}")):
                grant(security, role, "datasource_access", dataset.perm)

            for permission, view in EXPORTS:
                grant(security, role, permission, view)

            name = f"manager_{branch.lower()}"

            if security.find_user(username=name) is None:
                security.add_user(name, "Branch", branch, f"{name}@bitpay.invalid", [security.find_role("Gamma"), role], password=os.environ["SUPERSET_BRANCH_PASSWORD"])

        db.session.commit()


main(sys.argv[1:])
