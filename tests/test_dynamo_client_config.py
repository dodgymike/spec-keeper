"""The DynamoDB adapter's boto3 client and resource carry explicit timeouts
and standard retries (8c8c563d), so one hung call cannot outlive the 15 s API
Lambda. Postgres has no equivalent client; this is DynamoDB-only."""
from __future__ import annotations

import pytest


def test_dynamo_client_and_resource_have_explicit_timeouts_and_retries(app):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: the setting is on the boto3 client.")
    import app.storage.dynamo as dyn
    st = app.storage
    for client in (st._client, st.table.meta.client):
        cfg = client.meta.config
        assert cfg.connect_timeout == dyn._BOTO_CONNECT_TIMEOUT_S == 2
        assert cfg.read_timeout == dyn._BOTO_READ_TIMEOUT_S == 5
        assert cfg.retries["mode"] == "standard"
        assert cfg.retries["total_max_attempts"] == dyn._BOTO_MAX_ATTEMPTS == 3


def test_dynamo_client_makes_three_attempts_in_all(app, monkeypatch):
    """A call that keeps failing with a retryable error is sent 3 times in all
    (the first try plus 2 retries), then surfaces."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only.")
    import botocore.awsrequest
    from botocore.exceptions import ClientError
    client = app.storage._client
    sends = {"n": 0}

    def throttled(request, **kw):
        sends["n"] += 1
        return botocore.awsrequest.AWSResponse(
            request.url, 400, {"x-amzn-ErrorType": "ThrottlingException"},
            _Raw(b'{"__type":"ThrottlingException","message":"slow down"}'))
    client.meta.events.register_first("before-send.dynamodb.DescribeTable", throttled)
    try:
        with pytest.raises(ClientError):
            client.describe_table(TableName=app.storage.table_name)
    finally:
        client.meta.events.unregister("before-send.dynamodb.DescribeTable", throttled)
    assert sends["n"] == 3


class _Raw:
    def __init__(self, body):
        self._body = body

    def stream(self, **kw):
        yield self._body

    def read(self, *a, **kw):
        return self._body

