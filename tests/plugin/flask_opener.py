"""Test helper (CCPLUGIN-7): route the plugin client's urllib requests into a Flask test client.

This lets each CLI verb be tested against the real Spec Server app on BOTH storage backends (the ``app`` fixture is
parametrised over postgres and dynamodb) with no network and no port.
"""
from __future__ import annotations

import email.message
import io
import urllib.error
import urllib.parse


class _Resp(io.BytesIO):
    def __init__(self, status, body, headers):
        super().__init__(body)
        self.status = status
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def make_opener(client, calls=None):
    def opener(req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        path = u.path + (("?" + u.query) if u.query else "")
        hdrs = {k: v for k, v in req.header_items()}
        if calls is not None:
            calls.append({"method": req.get_method(), "path": path, "headers": hdrs,
                          "body": req.data, "timeout": timeout})
        r = client.open(path, method=req.get_method(), data=req.data, headers=hdrs)
        msg = email.message.Message()
        for k, v in r.headers.items():
            msg[k] = v
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, r.status, msg, io.BytesIO(r.data))
        return _Resp(r.status_code, r.data, msg)
    return opener
