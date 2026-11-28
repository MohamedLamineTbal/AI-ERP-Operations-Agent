"""SQLAlchemy engines and PostgreSQL login checks.

``engine`` runs the application's own queries and approved actions.
``readonly_engine`` runs model-generated SQL as a login that can only read
the ERP tables. ``create_checkpointer`` stores graph state for approvals.
"""

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.engine import Engine

from config import DATABASE_URL, READONLY_DATABASE_URL


engine: Engine = create_engine(DATABASE_URL, pool_pre_ping=True)
readonly_engine: Engine = create_engine(READONLY_DATABASE_URL, pool_pre_ping=True)

# Created by PostgresSaver.setup(), which seed.py runs as the admin login.
CHECKPOINT_TABLES = (
    "checkpoint_migrations",
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
)


def psycopg_conninfo(url: str) -> str:
    """The SQLAlchemy URL as a plain libpq URL, for psycopg itself."""
    return make_url(url).set(drivername="postgresql").render_as_string(
        hide_password=False
    )


def create_checkpointer() -> PostgresSaver:
    """Graph checkpoints in PostgreSQL, shared by every worker and restart."""
    pool = ConnectionPool(
        psycopg_conninfo(DATABASE_URL),
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    return PostgresSaver(pool)


def check_database_connection() -> bool:
    """Return True when PostgreSQL successfully executes a simple query."""
    with engine.connect() as connection:
        result = connection.execute(text("SELECT 1"))
        return result.scalar_one() == 1


def check_app_login(app_engine: Engine = engine) -> None:
    """Refuse a login with admin rights or ownership of the ERP tables.

    Owners can drop or alter their tables, so the app must not be one.
    Raises RuntimeError naming what is wrong.
    """
    with app_engine.connect() as connection:
        privileged, owns_tables = connection.execute(
            text(
                "SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb "
                "OR r.rolreplication OR r.rolbypassrls, "
                "EXISTS (SELECT 1 FROM pg_tables t WHERE t.schemaname = 'public' "
                "AND pg_has_role(current_user, t.tableowner, 'MEMBER')) "
                "FROM pg_roles r WHERE r.rolname = current_user"
            )
        ).one()
    if privileged or owns_tables:
        raise RuntimeError(
            "DATABASE_URL uses a login with admin rights or that owns the ERP "
            "tables. Point it at the app login seed.py creates, and put the "
            "admin login in DATABASE_ADMIN_URL."
        )
