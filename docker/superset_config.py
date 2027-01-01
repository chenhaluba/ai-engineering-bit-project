"""Superset settings. Metadata stays in SQLite on the superset-home volume.

No caching anywhere: a chart must show the update on the first read after it."""
import os

from sqlalchemy import event
from sqlalchemy.pool import Pool

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]
_NO_CACHE = {"CACHE_TYPE": "NullCache"}
CACHE_CONFIG = _NO_CACHE
DATA_CACHE_CONFIG = _NO_CACHE
FILTER_STATE_CACHE_CONFIG = {"CACHE_TYPE": "SimpleCache"}  # UI filter state, not query results
EXPLORE_FORM_DATA_CACHE_CONFIG = {"CACHE_TYPE": "SimpleCache"}


@event.listens_for(Pool, "connect")
def cube_no_cache(dbapi_connection, _record):
    """Every connection to Cube's SQL API: pushed-down SQL ignores queryRewrite, so the session must say it."""
    parameters = getattr(dbapi_connection, "get_dsn_parameters", None)
    if not parameters or parameters().get("port") != "15432":
        return
    autocommit = dbapi_connection.autocommit
    dbapi_connection.autocommit = True
    with dbapi_connection.cursor() as cursor:
        cursor.execute("SET cube_cache = 'no-cache'")
    dbapi_connection.autocommit = autocommit
