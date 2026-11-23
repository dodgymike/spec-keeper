"""Portal settings per (client, project) pair (task 18b3aaaf)

Revision ID: v24portalpp
Revises: u23sprintpolicy
Create Date: 2026-11-23

Migration number reserved via the Spec Server (``POST /reservations``, namespace
``migration``, value 24) for task 18b3aaaf-6f5c-41a4-9b2a-10c19112c703. The
number came from the server, not from reading the max and adding one.

CHAIN. This revises ``u23sprintpolicy``, ``main``'s single head once the
sprint programme landed (``s18clientaudit`` -> ``q19tasksprints`` ->
``r20epicsprints`` -> ``t22claimsprint`` -> ``u23sprintpolicy``). It was written
on ``s18clientaudit`` and re-chained when it merged ``main`` after that landing
(``tests/test_migrations_single_head.py``). The revision letters are not an
order; ``down_revision`` is.

Human decision 2026-11-22: the H3 opt-in (``show_hours``, ``show_amounts``)
applies per (client, project) pair. A newly attached project starts hidden until
a manager or billing holder on THAT project opts in, audited on that project.

SCHEMA + DATA. Adds ``project_clients.portal_settings`` (nullable JSONB, NULL =
the defaults = hidden) with the ``ck_project_clients_portal_settings_object``
backstop CHECK, then copies each client's CURRENT ``clients.portal_settings``
onto every project it is attached to, so nothing visible changes. The copy is
one ``UPDATE ... FROM`` over ``project_clients`` (small: one row per
attachment). ``clients.portal_settings`` is left in place, unread and unwritten
by the new image, because the rollback image reads it.

The DynamoDB twin needs no DDL and no backfill: an attachment item (``PCLIENT#``)
written before this change has no ``portal_settings`` attribute and the new code
reads the client item's (now frozen) value for it, which is the same "inherit
the value at migration time"; every attach from the new image writes the
attribute explicitly (``{}``, hidden). See ``clients.PCLIENT_SETTINGS_ATTR``.

ROLLBACK is the previous image with the column left in place. It reads and
writes the CLIENT-level value, so per-project settings changed after this
migration are not seen by it (it shows the client-level value from migration
time on every project, including projects attached since). Before rolling the
Postgres server back run ``alembic stamp u23sprintpolicy`` FROM THE NEW IMAGE,
before the swap (from the old image use ``alembic stamp --purge
u23sprintpolicy``), and before rolling forward again let ``upgrade()`` run: on a
column that already exists it does NOT re-copy; it NARROWS, fail closed, each
attachment's flags to those on in BOTH the attachment and the client (an opt-out
the old image made while rolled back then holds on roll-forward; an opt-in it
made does not carry, and is re-done per project). The narrowing ALSO turns off a
per-project opt-in the NEW image made before the rollback wherever the client
level is off (fail closed: re-do it per project). It writes no audit entry; it
is an operator recovery step. The column-exists branch also (re)creates the
CHECK if it is missing. It assumes the column only ever appears through this
migration (``create_all`` adds no column to an existing table; a database built
fresh by ``create_all`` and stamped has only NULLs, so narrowing is a no-op).
``downgrade()`` drops the column and loses every per-project setting.

DynamoDB rollback caveat (it DIFFERS from Postgres, and can FAIL OPEN): the old
image writes settings only on the client item, and its ``attach_client`` re-puts
the whole ``PCLIENT#`` item WITHOUT the attribute (fresh attach, re-attach that
clears a ``detaching`` mark, stranded replace). On roll-forward every such item
inherits the client-level value again, so an opt-IN the old image made, or any
attach it did, can turn hours ON for a project, including one a manager had
explicitly opted out of after the deploy. Postgres does not carry either
(attachments made while rolled back are NULL, and narrowing turns nothing on).
Fail-closed roll-forward step for DynamoDB, run once the new image is serving
and the Lambda timeout has passed since the swap. Select every ``PCLIENT#`` item
WITHOUT ``portal_settings`` that EITHER has a ``created_at`` later than this
change's first deploy (attached since) OR belongs to a (client, project) pair
with a ``client`` audit entry on that project since the first deploy (the new
image wrote its settings; an old-image re-attach that cleared a ``detaching``
mark keeps the OLD ``created_at`` and drops them, and moves no client
``updated_at``, so only the audit log finds it). For each, conditionally
``SET portal_settings = {}`` (hidden; ``ConditionExpression
attribute_not_exists(portal_settings)``, so a write by the new image is never
overwritten); restoring the pair's latest audit ``after`` instead is equally
safe. Then have a manager re-check every project of every client whose client
item ``updated_at`` moved while rolled back. This writes no audit entry; it is
an operator recovery step.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "v24portalpp"
down_revision = "u23sprintpolicy"
branch_labels = None
depends_on = None

_TABLE = "project_clients"
_COLUMN = "portal_settings"
_CHECK = "ck_project_clients_portal_settings_object"

#: The inheritance copy (first run). Only a JSON object is copied: the clients
#: CHECK already guarantees that; the filter keeps the new CHECK safe anyway.
COPY_SQL = (
    "UPDATE project_clients AS pc SET portal_settings = c.portal_settings "
    "FROM clients AS c WHERE c.id = pc.client_id "
    "AND c.portal_settings IS NOT NULL "
    "AND jsonb_typeof(c.portal_settings) = 'object'"
)

#: The roll-forward narrowing (column already present): a flag stays on only
#: when it is exactly ``true`` on BOTH the attachment and the client, and
#: amounts only with hours. Never turns anything on.
_ON = "COALESCE(({a} -> '{k}') = 'true'::jsonb, false)"
_HOURS = (_ON.format(a="pc.portal_settings", k="show_hours") + " AND "
          + _ON.format(a="c.portal_settings", k="show_hours"))
_AMOUNTS = (_ON.format(a="pc.portal_settings", k="show_amounts") + " AND "
            + _ON.format(a="c.portal_settings", k="show_amounts"))
NARROW_SQL = (
    "UPDATE project_clients AS pc SET portal_settings = jsonb_build_object("
    f"'show_hours', ({_HOURS}), 'show_amounts', ({_HOURS}) AND ({_AMOUNTS})) "
    "FROM clients AS c WHERE c.id = pc.client_id AND pc.portal_settings IS NOT NULL"
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}:
        op.execute(NARROW_SQL)  # roll-forward after a rollback: fail closed
        # After narrowing (every non-NULL value is now an object), so it holds.
        if _CHECK not in {c["name"] for c in inspector.get_check_constraints(_TABLE)}:
            op.create_check_constraint(
                _CHECK, _TABLE,
                "portal_settings IS NULL OR jsonb_typeof(portal_settings) = 'object'")
        return
    op.add_column(_TABLE, sa.Column(_COLUMN, JSONB, nullable=True))
    op.create_check_constraint(
        _CHECK, _TABLE, "portal_settings IS NULL OR jsonb_typeof(portal_settings) = 'object'")
    op.execute(COPY_SQL)


def downgrade():
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
