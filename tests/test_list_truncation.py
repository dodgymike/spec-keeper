"""List-truncation headers (LIST-TRUNC): ``X-Has-More`` / ``X-Total-Count`` /
``Link`` on ``GET .../tasks`` and ``GET .../events``.

Both list endpoints keep a bare JSON array body (four external consumers parse
it as one) and signal truncation entirely via headers (``app.helpers.
list_page_response``). These tests run through the HTTP API only, so the
backend-parametrised ``client``/``project`` fixtures (``tests/conftest.py``)
exercise BOTH the Postgres and DynamoDB adapters -- the SLS-8 parity rule.
"""
from __future__ import annotations


BASE = "/api/v1/projects/demo"


def _mk_task(client, key, **extra):
    payload = {"title": key, "key": key}
    payload.update(extra)
    r = client.post(f"{BASE}/tasks", json=payload)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _mk_event(client, message, **extra):
    payload = {"event_type": "note", "message": message}
    payload.update(extra)
    r = client.post(f"{BASE}/events", json=payload)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


# --------------------------------------------------------------------------- #
# 1. Headline regression: a backlog bigger than the default limit must say so
# --------------------------------------------------------------------------- #
def test_bare_tasks_call_over_default_limit_signals_truncation_via_headers(client, project):
    """The bug this task fixes: a backlog of 205 tasks used to come back as a
    bare 200-item array with NOTHING indicating 5 more existed -- a caller who
    didn't already know to paginate believed 200 was the whole backlog."""
    n = 205
    for i in range(n):
        _mk_task(client, f"T-{i}", position=i)

    r = client.get(f"{BASE}/tasks")
    assert r.status_code == 200
    body = r.get_json()
    assert isinstance(body, list)
    assert len(body) == 200  # default limit, unchanged
    assert r.headers["X-Has-More"] == "true"
    assert r.headers["X-Total-Count"] == str(n)


# --------------------------------------------------------------------------- #
# 2. A complete result: has-more false, correct total, no Link
# --------------------------------------------------------------------------- #
def test_complete_task_result_has_no_more_and_no_link(client, project):
    n = 5
    for i in range(n):
        _mk_task(client, f"T-{i}", position=i)

    r = client.get(f"{BASE}/tasks?limit=50")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body) == n
    assert r.headers["X-Has-More"] == "false"
    assert r.headers["X-Total-Count"] == str(n)
    assert "Link" not in r.headers


def test_complete_events_result_has_no_more_and_no_link(client, project):
    n = 5
    for i in range(n):
        _mk_event(client, f"E-{i}")

    r = client.get(f"{BASE}/events?limit=50")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body) == n
    assert r.headers["X-Has-More"] == "false"
    assert "Link" not in r.headers


# --------------------------------------------------------------------------- #
# 3. limit=500 no longer 500s (measured: 500 tasks * 16 KB descriptions ~9 MB)
# --------------------------------------------------------------------------- #
def test_limit_500_no_longer_500s(client, project):
    big_description = "x" * (16 * 1024)
    n = 500
    for i in range(n):
        _mk_task(client, f"T-{i}", position=i, description=big_description)

    r = client.get(f"{BASE}/tasks?limit=500")
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    body = r.get_json()
    assert isinstance(body, list)
    assert len(body) <= 500
    # The byte budget is real: with 16 KB descriptions * 500 tasks (~9 MB
    # serialized), the page must have been trimmed by LIST_MAX_BYTES.
    assert r.headers["X-Has-More"] == "true"


# --------------------------------------------------------------------------- #
# 4/5. Paging via offset reaches every item exactly once; Link is correct
# --------------------------------------------------------------------------- #
def _walk_tasks(client, page_limit=30):
    """Follow the Link header from offset 0 to the end. Returns
    (list of public_ids seen, list of X-Total-Count values, list of Link
    offsets asserted correct along the way)."""
    seen = []
    totals = []
    url = f"{BASE}/tasks?limit={page_limit}"
    seen_urls = set()
    while True:
        assert url not in seen_urls, f"loop detected re-fetching {url}"
        seen_urls.add(url)
        r = client.get(url)
        assert r.status_code == 200
        body = r.get_json()
        seen.extend(t["public_id"] for t in body)
        totals.append(r.headers["X-Total-Count"])
        if r.headers["X-Has-More"] == "false":
            assert "Link" not in r.headers
            break
        link = r.headers["Link"]
        # RFC 8288 relative-URI target, e.g. </api/v1/...?limit=30&offset=30>; rel="next"
        assert link.startswith("<"), link
        target = link[1:link.index(">")]
        assert target.startswith("/api/v1/"), "Link must be a relative URI-reference"
        assert not target.lower().startswith(("http://", "https://", "//")), (
            "Link must never be an absolute URL built from client-controlled Host"
        )
        # The Link's offset must be exactly the offset that yields the next
        # unseen item: following it literally is a correct walk.
        from urllib.parse import urlsplit, parse_qs
        qs = parse_qs(urlsplit(target).query)
        assert int(qs["offset"][0]) == len(seen)
        url = target
    return seen, totals


def test_task_offset_pagination_reaches_every_item_exactly_once(client, project):
    n = 97
    created = [_mk_task(client, f"T-{i}", position=i) for i in range(n)]
    expected_ids = {t["public_id"] for t in created}

    seen, totals = _walk_tasks(client, page_limit=30)

    assert len(seen) == n
    assert len(set(seen)) == n  # no duplicates
    assert set(seen) == expected_ids  # no omissions
    assert all(t == str(n) for t in totals)


def test_event_offset_pagination_reaches_every_item_exactly_once(client, project):
    n = 97
    for i in range(n):
        _mk_event(client, f"walk-event-{i}")

    seen = []
    seen_urls = set()
    url = f"{BASE}/events?limit=30"
    while True:
        assert url not in seen_urls, f"loop detected re-fetching {url}"
        seen_urls.add(url)
        r = client.get(url)
        assert r.status_code == 200
        body = r.get_json()
        seen.extend(e["message"] for e in body)
        if r.headers["X-Has-More"] == "false":
            assert "Link" not in r.headers
            break
        assert "X-Total-Count" not in r.headers
        link = r.headers["Link"]
        assert link.startswith("<"), link
        target = link[1:link.index(">")]
        assert target.startswith("/api/v1/")
        from urllib.parse import urlsplit, parse_qs
        qs = parse_qs(urlsplit(target).query)
        assert int(qs["offset"][0]) == len(seen)
        url = target

    expected = {f"walk-event-{i}" for i in range(n)}
    assert len(seen) == n
    assert len(set(seen)) == n
    assert set(seen) == expected


# --------------------------------------------------------------------------- #
# 6. X-Total-Count respects filters, not the project total
# --------------------------------------------------------------------------- #
def test_total_count_respects_status_filter(client, project):
    for i in range(3):
        _mk_task(client, f"TODO-{i}", position=i)
    for i in range(4):
        t = _mk_task(client, f"DONE-{i}", position=100 + i)
        r = client.patch(f"{BASE}/tasks/{t['key']}", json={"status": "done"},
                          headers={"If-Match": f'"v{t["version"]}"'})
        assert r.status_code == 200, r.get_json()

    r = client.get(f"{BASE}/tasks?status=todo")
    assert r.status_code == 200
    body = r.get_json()
    assert len(body) == 3
    assert r.headers["X-Total-Count"] == "3"  # matches filter, not project total (7)
    assert r.headers["X-Has-More"] == "false"

    r2 = client.get(f"{BASE}/tasks?status=done")
    assert r2.headers["X-Total-Count"] == "4"


# --------------------------------------------------------------------------- #
# 7. Byte budget trims items but the walk still reaches everything
# --------------------------------------------------------------------------- #
def test_byte_budget_trims_page_but_walk_still_complete(client, project, monkeypatch):
    n = 20
    for i in range(n):
        _mk_task(client, f"T-{i}", position=i, description="d" * 500)

    # Small enough that a single page of `limit` can't fit, big enough that
    # more than one item still does -> a genuine "dropped from the end" trim,
    # not the single-item-413 path (case 8).
    monkeypatch.setitem(client.application.config, "LIST_MAX_BYTES", 3000)

    r = client.get(f"{BASE}/tasks?limit={n}")
    assert r.status_code == 200
    body = r.get_json()
    assert 0 < len(body) < n
    assert r.headers["X-Has-More"] == "true"

    # The walk (small page requests, well under the byte budget) must still
    # reach every item exactly once even with LIST_MAX_BYTES this small.
    seen = []
    seen_urls = set()
    url = f"{BASE}/tasks?limit=5"
    while True:
        assert url not in seen_urls
        seen_urls.add(url)
        r = client.get(url)
        assert r.status_code == 200
        page = r.get_json()
        seen.extend(t["public_id"] for t in page)
        if r.headers["X-Has-More"] == "false":
            break
        from urllib.parse import urlsplit, parse_qs
        target = r.headers["Link"][1:r.headers["Link"].index(">")]
        qs = parse_qs(urlsplit(target).query)
        assert int(qs["offset"][0]) == len(seen)
        url = target
    assert len(seen) == n
    assert len(set(seen)) == n


# --------------------------------------------------------------------------- #
# 8. A single oversize item -> a page of ONE, not a 413. 413ing here would be
#    a PERMANENT dead end: the Link offset would advance onto the oversize
#    item and every subsequent request would 413 again, making every task
#    after it unreachable at any `limit`, forever. So the walk must be able
#    to step past it.
# --------------------------------------------------------------------------- #
def test_single_item_over_byte_budget_is_a_page_of_one_not_413(client, project, monkeypatch):
    big = _mk_task(client, "BIG", description="d" * 5000, position=0)
    after = _mk_task(client, "AFTER", position=1)

    monkeypatch.setitem(client.application.config, "LIST_MAX_BYTES", 100)

    r = client.get(f"{BASE}/tasks?limit=10")
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    body = r.get_json()
    assert len(body) == 1
    assert body[0]["public_id"] == big["public_id"]
    assert r.headers["X-Has-More"] == "true"

    # Following Link steps PAST the oversize item and reaches what comes
    # after it -- the walk is not permanently stuck.
    link = r.headers["Link"]
    target = link[1:link.index(">")]
    r2 = client.get(target)
    assert r2.status_code == 200, r2.get_data(as_text=True)[:400]
    body2 = r2.get_json()
    assert any(t["public_id"] == after["public_id"] for t in body2)


# --------------------------------------------------------------------------- #
# 9. Regression: the pre-existing oversize REQUEST body 413 is untouched.
#    (tests/test_ports.py::test_import_oversize_body_is_413 already asserts
#    this; nothing to add here, see PR notes / test run summary.)
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 10. Non-breaking: bare array bodies; events never emit X-Total-Count
# --------------------------------------------------------------------------- #
def test_tasks_body_stays_bare_array(client, project):
    _mk_task(client, "T-1")
    r = client.get(f"{BASE}/tasks")
    assert isinstance(r.get_json(), list)
    assert "X-Has-More" in r.headers
    assert "X-Total-Count" in r.headers


def test_events_body_stays_bare_array_and_omits_total_count(client, project):
    _mk_event(client, "hello")
    r = client.get(f"{BASE}/events")
    assert isinstance(r.get_json(), list)
    assert "X-Has-More" in r.headers
    assert "X-Total-Count" not in r.headers


# --------------------------------------------------------------------------- #
# 11. Regression: the byte budget must stay under the Lambda response cap.
#
# Deployed, the app runs behind Mangum on Lambda: for `application/json`
# responses Mangum embeds the body as a JSON STRING inside the Lambda
# response envelope (`{"statusCode": ..., "body": "<body>"}`), which the
# runtime then re-`json.dumps`s -- every `"` becomes `\"` and every `\`
# becomes `\\`, which can nearly DOUBLE the body (a body of only quotes and
# backslashes is the worst case). The 2.0x ceiling used below is TIGHT, not
# a rough guess: Flask's JSON provider uses `ensure_ascii=True`, so no raw
# control character or non-ASCII byte ever reaches the wire to be
# re-escaped a second time -- only `"` -> `\"` and `\` -> `\\` can expand
# it, and both are exactly one extra byte each. Lambda's synchronous
# response cap is 6 MiB (6 * 1024 * 1024 = 6,291,456 bytes).
#
# Pure config assertion, no fixtures: without it, someone raises
# LIST_MAX_BYTES back toward 5,000,000 in a year, the rest of the suite
# stays green (nothing else manufactures a worst-case quote/backslash body
# at exactly LIST_MAX_BYTES), and it ships a production 500 on an otherwise
# perfectly valid query.
# --------------------------------------------------------------------------- #
def test_list_max_bytes_stays_under_lambda_response_cap():
    from app.config import Config

    framing_allowance = 8192  # headroom for the envelope's own statusCode/headers/etc
    assert 2 * Config.LIST_MAX_BYTES + framing_allowance < 6 * 1024 * 1024


# --------------------------------------------------------------------------- #
# 12. Regression: the list body must stay byte-identical to jsonify's
# formatting (compact separators, trailing newline). helpers.py's per-item
# `+1` byte accounting in the byte-budget fallback path is only EXACT
# because the separators are compact (a single-byte `,`/`:`) -- dropping
# `separators=(",", ":")` would silently turn the hard byte bound back into
# a soft one and reopen the Lambda 500 LIST_MAX_BYTES exists to close.
# --------------------------------------------------------------------------- #
def test_list_body_uses_compact_separators_like_jsonify(client, project):
    _mk_task(client, "T-1", description='has "quotes" and a \\backslash')
    r = client.get(f"{BASE}/tasks")
    assert r.status_code == 200
    raw = r.get_data()
    assert raw.endswith(b"\n")
    assert b'", "' not in raw  # default (non-compact) item separator
    assert b'": "' not in raw  # default (non-compact) key separator


# --------------------------------------------------------------------------- #
# 13. Regression: the `Link` percent-encoding is a security control -- pin
# it, so a future refactor to `request.full_path` or an f-string can't
# silently reinstate response-header injection with a green suite.
# --------------------------------------------------------------------------- #
def test_link_header_percent_encodes_a_hostile_slug(app, client):
    from urllib.parse import quote

    hostile_slug = 'p1>; rel="preconnect"; x=<a'
    # ``ProjectIn`` now refuses this slug on create (d02c8c45), but a LEGACY
    # project created before that rule (or copied by ``copy_backend``) can still
    # carry it, so the header control is still needed: seed it as a legacy row.
    r = client.post("/api/v1/projects", json={"slug": hostile_slug, "name": "Hostile"})
    assert r.status_code == 422, r.get_json()
    with app.app_context():
        app.storage.create_project({"slug": hostile_slug, "name": "Hostile",
                                    "default_branch": "main"})

    encoded_slug = quote(hostile_slug, safe="")
    base = f"/api/v1/projects/{encoded_slug}"
    for i in range(2):
        r = client.post(f"{base}/tasks", json={"title": f"H-{i}", "key": f"H-{i}"})
        assert r.status_code == 201, r.get_json()

    r = client.get(f"{base}/tasks?limit=1")
    assert r.status_code == 200
    links = r.headers.getlist("Link")
    assert len(links) == 1
    link = links[0]
    # The dangerous characters from the slug must appear ONLY in percent-encoded
    # form (%3E for '>', %3B for ';') -- never raw.
    assert "%3E%3B" in link
    target = link[1:link.index(">")]
    assert '"' not in target


def test_link_header_is_safe_for_a_crlf_bearing_slug(app, client):
    """If a CRLF ever reaches the app in a slug, the response must stay a clean
    200 with no injected header -- never a raw newline breaking the header, and
    never a forged extra header line. ``ProjectIn`` refuses such a slug on
    create (d02c8c45), so it is seeded as a LEGACY row through the storage
    layer, the way a pre-rule or ``copy_backend``-copied project would exist."""
    from urllib.parse import quote

    crlf_slug = "crlf\r\nX-Injected: evil"
    r = client.post("/api/v1/projects", json={"slug": crlf_slug, "name": "CRLF"})
    assert r.status_code == 422, r.get_json()
    with app.app_context():
        app.storage.create_project({"slug": crlf_slug, "name": "CRLF",
                                    "default_branch": "main"})

    encoded_slug = quote(crlf_slug, safe="")
    base = f"/api/v1/projects/{encoded_slug}"
    for i in range(2):
        rr = client.post(f"{base}/tasks", json={"title": f"C-{i}", "key": f"C-{i}"})
        assert rr.status_code == 201, rr.get_json()

    r = client.get(f"{base}/tasks?limit=1")
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    assert "X-Injected" not in r.headers
    for name, value in r.headers.items():
        assert "\r" not in value and "\n" not in value


# --------------------------------------------------------------------------- #
# 14. Regression: `urlencode(params)` -- the OTHER half of the Link injection
# control (test 13 above only pins `quote(request.path, ...)`). `q`/`tag`/
# `epic` are unconstrained ``fields.Str`` with no charset validator, so
# encoding is the ONLY thing standing between a hostile filter value and a
# forged `Link` structure (`rel="preconnect"` smuggled in as a link-param) or
# a raw-CRLF 500. A naive ``"&".join(f"{k}={v}" ...)`` in place of
# ``urlencode`` would leave `quote()` guarding the path untouched and still
# pass every other test in this file.
# --------------------------------------------------------------------------- #
def test_link_header_percent_encodes_a_hostile_free_text_query(client, project):
    hostile_q = 'x>; rel="preconnect"; y=<z'
    _mk_task(client, "T-0", title=f"needle {hostile_q} one")
    _mk_task(client, "T-1", title=f"needle {hostile_q} two")

    r = client.get(f"{BASE}/tasks", query_string={"limit": "1", "q": hostile_q})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    links = r.headers.getlist("Link")
    assert len(links) == 1
    link = links[0]
    # The dangerous characters from `q` ('>' then ';') must appear ONLY in
    # percent-encoded form -- never raw, which would let the value smuggle a
    # forged `rel="preconnect"` link-param past the real `rel="next"`.
    assert "%3E%3B" in link
    target = link[1:link.index(">")]
    assert '"' not in target


def test_link_header_is_safe_for_a_crlf_bearing_free_text_query(client, project):
    """A raw CRLF in `q` reaching an unescaped Link header would either raise
    ValueError -> 500 (breaking the response outright) or forge an extra
    header line. Must stay a clean 200 with no injected header."""
    hostile_q = "needle\r\nX-Injected: evil"
    _mk_task(client, "T-0", title=f"a {hostile_q} b")
    _mk_task(client, "T-1", title=f"a {hostile_q} c")

    r = client.get(f"{BASE}/tasks", query_string={"limit": "1", "q": hostile_q})
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    assert "X-Injected" not in r.headers
    for name, value in r.headers.items():
        assert "\r" not in value and "\n" not in value


# --------------------------------------------------------------------------- #
# 15. Regression: the `Link` header must retain an active filter across the
# WHOLE walk, not just echo it once. No existing test emits a `Link` for a
# filtered query at all (the pagination-walk tests use no filter; the filter
# test never truncates), so a change that silently drops the filter from the
# `Link` params -- e.g. building them from something other than the
# validated `flt` -- would still pass every other test in this file while
# corrupting the result set mid-walk (a caller who trusts `Link` would start
# seeing non-matching items, or lose matching ones, from page 2 onward).
# --------------------------------------------------------------------------- #
def test_link_header_retains_filter_across_pagination_walk(client, project):
    from urllib.parse import urlsplit, parse_qs

    n_todo = 5
    todo_ids = set()
    for i in range(n_todo):
        t = _mk_task(client, f"TODO-{i}", position=i)
        todo_ids.add(t["public_id"])
    for i in range(3):
        t = _mk_task(client, f"DONE-{i}", position=100 + i)
        r = client.patch(
            f"{BASE}/tasks/{t['key']}",
            json={"status": "done"},
            headers={"If-Match": f'"v{t["version"]}"'},
        )
        assert r.status_code == 200, r.get_json()

    seen = []
    seen_urls = set()
    url = f"{BASE}/tasks?status=todo&limit=2"
    while True:
        assert url not in seen_urls, f"loop detected re-fetching {url}"
        seen_urls.add(url)
        r = client.get(url)
        assert r.status_code == 200
        body = r.get_json()
        # If the filter were ever dropped from the Link, a later page would
        # come back carrying `done` tasks -- catch that here, not just at
        # the end, so the failure points at the exact page it broke on.
        assert all(t["status"] == "todo" for t in body), (url, body)
        seen.extend(t["public_id"] for t in body)
        if r.headers["X-Has-More"] == "false":
            assert "Link" not in r.headers
            break
        link = r.headers["Link"]
        target = link[1:link.index(">")]
        qs = parse_qs(urlsplit(target).query)
        assert qs.get("status") == ["todo"], (
            f"Link dropped/changed the status filter: {target}"
        )
        url = target

    assert len(seen) == n_todo
    assert len(set(seen)) == n_todo  # no duplicates
    assert set(seen) == todo_ids  # exactly the todo tasks, no others
