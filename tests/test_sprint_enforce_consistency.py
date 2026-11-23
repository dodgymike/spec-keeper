"""SPRINT-14: the DynamoDB adapter really sends ``ConsistentRead=True`` for
``get_project/get_task/get_epic(consistent=True)`` (and False by default).

Observed with a botocore ``before-call`` hook on the backend's own client,
registered and unregistered inside the test: the shared backend is not patched.
"""
from __future__ import annotations

import json

import pytest

from tests.test_sprint_enforce import SLUG, _epic, _task

_EVENT = "before-call.dynamodb.GetItem"


@pytest.fixture
def get_item_log(app):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: asserts on the boto GetItem request.")
    events = app.storage._resource.meta.client.meta.events
    log = []

    def hook(params, **_kw):
        body = params["body"]
        body = json.loads(body.decode() if isinstance(body, bytes) else body)
        key = body["Key"]
        log.append((key["PK"]["S"], key["SK"]["S"], body.get("ConsistentRead", False)))

    events.register(_EVENT, hook)
    try:
        yield log
    finally:
        events.unregister(_EVENT, hook)


def _reads(log, sk_prefix):
    return [c for _pk, sk, c in log if sk.startswith(sk_prefix)]


def test_consistent_flag_reaches_dynamodb_get_item(app, client, project, get_item_log):
    t = _task(client, "T-1")
    _epic(client, "E-1")
    be = app.storage
    with app.app_context():
        get_item_log.clear()
        be.get_project(SLUG)
        assert _reads(get_item_log, "META") == [False]  # default unchanged

        get_item_log.clear()
        be.get_project(SLUG, consistent=True)
        assert _reads(get_item_log, "META") == [True]

        get_item_log.clear()
        be.get_task(SLUG, "T-1", consistent=True)
        assert _reads(get_item_log, "TASK#") == [True]
        be.get_task(SLUG, t["public_id"], consistent=True)
        assert all(_reads(get_item_log, "TASK#"))

        get_item_log.clear()
        be.get_task(SLUG, "T-1")
        assert _reads(get_item_log, "TASK#") == [False]

        get_item_log.clear()
        be.get_epic(SLUG, "E-1", consistent=True)
        assert _reads(get_item_log, "EPIC#") == [True]

        get_item_log.clear()
        be.get_epic(SLUG, "E-1")
        assert _reads(get_item_log, "EPIC#") == [False]
