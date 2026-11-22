"""CCPLUGIN-4: the shared redaction, hashing and blob-encoding library.

plugins/spec-keeper/lib/speckeeper/redact.py, also loaded by the server as app/telemetry_redact.py. Every
"secret" below is INVENTED for the test; none is a real id. No database, no network.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import os
import random
import subprocess
import sys
import zlib

import pytest

from tests.plugin import REPO, load_speckeeper

R = load_speckeeper("redact")

ACCOUNT = "111122223333"
POOL = "eu-west-1_AbCdEfGh1"
POOL_SUFFIX = "AbCdEfGh1"
UI_CLIENT = "0a1b2c3d4e5f6g7h8i9j0k1l2m"
ENV = {"AWS_ACCOUNT_ID": ACCOUNT, "COGNITO_USER_POOL_ID": POOL, "COGNITO_UI_CLIENT_ID": UI_CLIENT}
SECRET_VALUES = [ACCOUNT, POOL, POOL_SUFFIX, UI_CLIENT]


@pytest.fixture
def deny():
    return R.Denylist.from_mapping(ENV)


def _red(text, deny):
    return R.redact(text, deny)


# ------------------------------------------------------------- literal denylist: positive + negative
@pytest.mark.parametrize("rule,value", [("aws-account-id", ACCOUNT), ("cognito-pool-id", POOL),
                                        ("cognito-pool-id", POOL_SUFFIX), ("cognito-client-id", UI_CLIENT)])
def test_literal_values_are_redacted(deny, rule, value):
    r = _red(f"see {value} here", deny)
    assert value not in r.text and f"[REDACTED:{rule}]" in r.text and r.counts == {rule: 1}


def test_literal_negative_similar_values_are_kept(deny):
    text = "111122223334 eu-west-1_Other999 0a1b2c3d4e5f"
    assert _red(text, deny).text == text


def test_optional_client_ids_and_extras_are_redacted():
    env = dict(ENV, COGNITO_CLIENT_ID="agentsclient0001", ENROLL_COGNITO_CLIENT_ID="enrollclient0001",
               SPECKEEPER_REDACT_CUSTOMER="acmecorp-internal", SPECKEEPER_REDACT_EMPTY="", POOL_ID="eu-west-1_Second001")
    d = R.Denylist.from_mapping(env)
    r = R.redact("agentsclient0001 enrollclient0001 acmecorp-internal eu-west-1_Second001 Second001", d)
    assert r.counts == {"cognito-client-id": 2, "extra": 1, "cognito-pool-id": 2}
    for v in ("agentsclient0001", "enrollclient0001", "acmecorp-internal", "Second001"):
        assert v not in r.text


def test_longest_literal_wins_so_the_full_pool_id_is_one_match(deny):
    r = _red(f"pool {POOL}", deny)
    assert r.text == "pool [REDACTED:cognito-pool-id]" and r.counts == {"cognito-pool-id": 1}


# ------------------------------------------------------------------------- patterns: + and -
POSITIVE = {
    "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIEfake\nlines\n-----END RSA PRIVATE KEY-----",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl",
    "bearer": "Authorization: Bearer abcDEF123456xyz",
    "url-userinfo": "https://alice:hunter2@example.test/path",
    "credential-assignment": "DB_PASSWORD=correcthorse",
    "aws-access-key-id": "AKIAABCDEFGHIJKLMNOP",
    "aws-account-id": "arn:aws:sns:eu-west-1:444455556666:alerts",
    "email": "contact alice.smith+x@example.test today",
    "basic": "Authorization: Basic dXNlcjpwYXNzd29yZA==",
    "credential-flag": "deploy --token abcdef123456 now",
}
NEGATIVE = {
    "pem": "BEGIN RSA PRIVATE KEY without the dashes",
    "jwt": "eyJ is a prefix but eyJabc.def is not a token",
    "bearer": "the bearer of bad news",
    "url-userinfo": "https://example.test/path?user=alice",
    "credential-assignment": "the password policy changed; rotate tokens weekly",
    "aws-access-key-id": "AKIA-is-a-prefix AKIAshort",
    "aws-account-id": "order number 444455556666 shipped",
    "email": "alice at example dot test, @mention",
    "basic": "a basic idea",
    "credential-flag": "see --token-file for details",
}


@pytest.mark.parametrize("rule", sorted(POSITIVE))
def test_pattern_positive(deny, rule):
    r = _red(POSITIVE[rule], deny)
    assert r.counts.get(rule) == 1, r.counts
    assert f"[REDACTED:{rule}]" in r.text


@pytest.mark.parametrize("rule", sorted(NEGATIVE))
def test_pattern_negative(deny, rule):
    r = _red(NEGATIVE[rule], deny)
    assert rule not in r.counts and r.text == NEGATIVE[rule]


def test_patterns_keep_context_and_drop_only_the_secret(deny):
    r = _red("Bearer abcDEF123456xyz https://alice:pw@example.test api_key: 'sk-test-123' account 444455556666", deny)
    assert r.text.startswith("Bearer [REDACTED:bearer] https://[REDACTED:url-userinfo]@example.test")
    assert "api_key: [REDACTED:credential-assignment]" in r.text and "account [REDACTED:aws-account-id]" in r.text
    for v in ("abcDEF123456xyz", "alice:pw", "sk-test-123", "444455556666"):
        assert v not in r.text


def test_unterminated_pem_is_redacted_to_the_end(deny):
    r = _red("key:\n-----BEGIN PRIVATE KEY-----\nMIIEfake\nmore", deny)
    assert r.text == "key:\n[REDACTED:pem]"


def test_placeholders_are_never_redacted_twice(deny):
    r = _red(f"token=Bearer abcdefghijklmnop secret={ACCOUNT}", deny)
    assert r.text.count("[REDACTED:") == 3 and "[REDACTED:credential-assignment]" in r.text
    assert r.counts == {"aws-account-id": 1, "bearer": 1, "credential-assignment": 1}


def test_counts_cover_every_match(deny):
    r = _red(f"{ACCOUNT} {ACCOUNT} a@b.test c@d.test", deny)
    assert r.counts == {"aws-account-id": 2, "email": 2} and r.total == 4


def test_every_rule_name_is_documented():
    assert set(POSITIVE) | {"cognito-pool-id", "cognito-client-id", "extra"} == set(R.RULE_NAMES)


# ---------------------------------------------------------------------------------- fail closed
@pytest.mark.parametrize("missing", ["AWS_ACCOUNT_ID", "COGNITO_USER_POOL_ID", "COGNITO_UI_CLIENT_ID"])
def test_missing_required_key_fails_closed(missing):
    with pytest.raises(R.RedactionUnavailable) as e:
        R.Denylist.from_mapping({k: v for k, v in ENV.items() if k != missing})
    assert not any(v in str(e.value) for v in SECRET_VALUES)


@pytest.mark.parametrize("bad", ["", "   ", "has space1", "quote'd1234", "$OTHER_VAR", "short"])
def test_malformed_or_short_value_fails_closed(bad):
    with pytest.raises(R.RedactionUnavailable):
        R.Denylist.from_mapping(dict(ENV, AWS_ACCOUNT_ID=bad))


def test_missing_env_file_fails_closed(tmp_path):
    with pytest.raises(R.RedactionUnavailable):
        R.load_denylist(str(tmp_path / "absent.env"))
    with pytest.raises(R.RedactionUnavailable):
        R.load_denylist(None)


def test_redact_without_a_denylist_refuses():
    with pytest.raises(R.RedactionUnavailable):
        R.redact("anything", None)


def test_prepare_prompt_fails_closed_to_hash_only():
    out = R.prepare_prompt("prompt mentioning 111122223333", None, store_body=True)
    assert set(out) == {"sha256", "length", "hash_of", "redaction_unavailable"} and out["redaction_unavailable"] is True
    assert out["hash_of"] == "original"


def test_env_file_parsing_matches_the_guard(tmp_path):
    f = tmp_path / ".env"
    f.write_text(f"# comment\nexport AWS_ACCOUNT_ID=000000000000\nAWS_ACCOUNT_ID = \"{ACCOUNT}\"  \r\n"
                 f"COGNITO_USER_POOL_ID='{POOL}'\nCOGNITO_UI_CLIENT_ID={UI_CLIENT}\nNOT A LINE\n")
    d = R.load_denylist(str(f))
    r = R.redact(f"{ACCOUNT} 000000000000", d)
    assert r.text.startswith("[REDACTED:aws-account-id] ")  # the LAST assignment wins
    assert "000000000000" in r.text


def test_resolve_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SPECKEEPER_ENV_FILE", raising=False)
    assert R.resolve_env_file(str(tmp_path)) is None
    (tmp_path / ".env").write_text("X=1\n")
    assert R.resolve_env_file(str(tmp_path)) == str(tmp_path / ".env")
    monkeypatch.setenv("SPECKEEPER_ENV_FILE", "/fixture/explicit.env")
    assert R.resolve_env_file(str(tmp_path)) == "/fixture/explicit.env"


# ------------------------------------------------------------------------------ never echo values
def test_reprs_and_errors_never_contain_values(deny):
    assert not any(v in repr(deny) for v in SECRET_VALUES)
    r = _red(f"x {ACCOUNT}", deny)
    assert ACCOUNT not in repr(r)
    with pytest.raises(R.RedactionUnavailable) as e:
        R.Denylist.from_mapping(dict(ENV, COGNITO_UI_CLIENT_ID="bad value!"))
    assert "bad value" not in str(e.value)


def test_module_never_logs_or_prints():
    """Structural check: no print() call, no logging/warnings import, no sys.stdout/stderr or os.write use."""
    import ast
    tree = ast.parse((REPO / "plugins" / "spec-keeper" / "lib" / "speckeeper" / "redact.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) else [])
            assert not {"logging", "warnings", "sys"} & {str(n).split(".")[0] for n in names}
        if isinstance(node, ast.Attribute) and node.attr in ("stdout", "stderr", "write") and \
                isinstance(node.value, ast.Name) and node.value.id in ("sys", "os"):
            raise AssertionError("writes to a stream")


# --------------------------------------------------------------------------- hashing and blobs
def test_fingerprint_is_sha256_and_length_of_the_original():
    t = "héllo wörld"
    assert R.fingerprint(t) == {"sha256": hashlib.sha256(t.encode()).hexdigest(), "length": len(t)}


def test_blob_round_trip_and_alphabet():
    text = "line 1\n$(rm -rf /); echo 'x' | sh — ünïcode"
    enc = R.encode_blob(text)
    assert enc["truncated"] is False and enc["bytes"] == len(text.encode())
    assert set(enc["body_gz_b64"]) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert R.decode_blob(enc["body_gz_b64"]) == text
    assert R.encode_blob(text) == enc  # deterministic (gzip mtime 0)


def test_blob_is_capped_after_redaction_on_a_code_point_boundary():
    text = "é" * (R.MAX_BODY_BYTES)  # 2 bytes each
    enc = R.encode_blob(text)
    assert enc["truncated"] is True and enc["bytes"] <= R.MAX_BODY_BYTES
    out = R.decode_blob(enc["body_gz_b64"])
    assert out == "é" * (R.MAX_BODY_BYTES // 2)


def _gz_b64(raw: bytes) -> str:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(raw)
    return base64.urlsafe_b64encode(buf.getvalue()).rstrip(b"=").decode()


def test_decode_rejects_a_zip_bomb():
    bomb = _gz_b64(b"A" * (R.MAX_DECOMPRESSED_BYTES + 1))
    with pytest.raises(R.BlobError):
        R.decode_blob(bomb)
    assert R.decode_blob(_gz_b64(b"A" * R.MAX_DECOMPRESSED_BYTES)) == "A" * R.MAX_DECOMPRESSED_BYTES
    huge = _gz_b64(b"\0" * (50 * 1024 * 1024))  # 50 MiB of zeros compresses to ~50 KB
    with pytest.raises(R.BlobError):
        R.decode_blob(huge)


@pytest.mark.parametrize("bad", ["not base64!", "QUJD+/==", "AAAA", _gz_b64(b"\xff\xfe"), 123,
                                 "A" * (R.MAX_ENCODED_CHARS + 1)])
def test_decode_rejects_malformed_input_without_echoing_it(bad):
    with pytest.raises(R.BlobError) as e:
        R.decode_blob(bad)
    assert str(bad)[:12] not in str(e.value) or str(bad)[:12] in ("123",)


def test_decode_rejects_trailing_data_and_truncation():
    good = R.encode_blob("hello")["body_gz_b64"]
    raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    with pytest.raises(R.BlobError):
        R.decode_blob(base64.urlsafe_b64encode(raw + raw).rstrip(b"=").decode())
    with pytest.raises(R.BlobError):
        R.decode_blob(base64.urlsafe_b64encode(raw[:-6]).rstrip(b"=").decode())


def test_prepare_prompt_default_and_opt_in(deny):
    text = f"deploy to account {ACCOUNT} as alice@example.test"
    default = R.prepare_prompt(text, deny, store_body=False)
    assert default == dict(R.fingerprint(text), hash_of="original")
    opt = R.prepare_prompt(text, deny, store_body=True)
    assert opt["redactions"] == 2 and opt["ruleset"] == R.RULESET_VERSION and opt["truncated"] is False
    body = R.decode_blob(opt["body_gz_b64"])
    assert ACCOUNT not in body and "alice@example.test" not in body and "[REDACTED:email]" in body
    # With a body, the hash is of the REDACTED body (no oracle); without, of the original (DECISIONS.md, CCPLUGIN-4).
    assert opt["hash_of"] == "redacted" and opt["sha256"] == hashlib.sha256(body.encode()).hexdigest()


# ---------------------------------------------------------------- proposed additions (gate: test-engineer)
def test_literal_length_boundary_is_six_characters():
    R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_X="abcdef"))  # 6: accepted
    with pytest.raises(R.RedactionUnavailable):
        R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_X="abcde"))  # 5: refused


def test_env_values_are_stripped_before_matching():
    d = R.Denylist.from_mapping(dict(ENV, AWS_ACCOUNT_ID=f"  {ACCOUNT} \t"))
    assert R.redact(f"x{ACCOUNT}y", d).counts == {"aws-account-id": 1}


def test_pool_suffix_is_the_part_after_the_first_underscore_only():
    d = R.Denylist.from_mapping(dict(ENV, COGNITO_USER_POOL_ID="eu-west-1_Ab_Cd-Ef9"))
    r = R.redact("a Ab_Cd-Ef9 b eu-west-1 c", d)  # the suffix goes; the region prefix alone is not a secret
    assert r.text == "a [REDACTED:cognito-pool-id] b eu-west-1 c"


def test_contract_constants_are_pinned():
    assert (R.MAX_BODY_BYTES, R.MAX_DECOMPRESSED_BYTES, R.RULESET_VERSION) == (16 * 1024, 64 * 1024, 1)
    assert R.MAX_ENCODED_CHARS == 88_408  # 4 * ceil(64 KiB / 3) + 1 KiB of slack


def test_prepare_prompt_opt_in_shape(deny):
    out = R.prepare_prompt("hello", deny, store_body=True)
    assert set(out) == {"sha256", "length", "hash_of", "redactions", "body_gz_b64", "truncated", "ruleset"}


def test_body_cap_boundary_is_inclusive_and_exact():
    n = 16 * 1024
    ok, cut = R.encode_blob("a" * n), R.encode_blob("a" * (n + 1))
    assert (ok["bytes"], ok["truncated"]) == (n, False)
    assert (cut["bytes"], cut["truncated"]) == (n, True)
    assert R.decode_blob(cut["body_gz_b64"]) == "a" * n


def test_cap_never_splits_a_code_point_and_honours_max_bytes():
    e = R.encode_blob("aé" * 10, max_bytes=5)  # a(1) é(2) a(1) = 4; the next é would cross 5 mid-character
    assert (e["bytes"], e["truncated"]) == (4, True)
    assert R.decode_blob(e["body_gz_b64"]) == "aéa"


def test_gzip_header_mtime_is_zero():
    enc = R.encode_blob("x")["body_gz_b64"]
    raw = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))
    assert raw[:2] == b"\x1f\x8b" and raw[4:8] == b"\x00\x00\x00\x00"


def test_decode_encoded_cap_is_checked_before_decoding_and_admits_the_worst_case():
    n = R.MAX_ENCODED_CHARS
    with pytest.raises(R.BlobError, match="exceeds cap"):
        R.decode_blob("A" * (n + 1))
    with pytest.raises(R.BlobError) as e:  # at the cap it is NOT the size check that refuses it
        R.decode_blob("A" * n)
    assert "exceeds cap" not in str(e.value)
    worst = random.Random(0).randbytes(R.MAX_DECOMPRESSED_BYTES)  # incompressible: gzip adds framing
    enc = _gz_b64(worst)
    assert len(enc) <= n
    with pytest.raises(R.BlobError, match="UTF-8"):  # accepted by every cap; only the UTF-8 check refuses it
        R.decode_blob(enc)


def test_decode_bounds_zlib_output_by_max_out_plus_one(monkeypatch):
    seen, real = [], zlib.decompressobj

    class Spy:
        def __init__(self, d):
            self._d = d

        def decompress(self, data, max_length=0):
            seen.append(max_length)
            return self._d.decompress(data, max_length)

        def __getattr__(self, name):
            return getattr(self._d, name)

    monkeypatch.setattr(R.zlib, "decompressobj", lambda **kw: Spy(real(**kw)))
    R.decode_blob(_gz_b64(b"hi"))
    R.decode_blob(_gz_b64(b"hi"), max_out=10)
    assert seen == [R.MAX_DECOMPRESSED_BYTES + 1, 11]


def test_decode_accepts_only_the_gzip_container():
    z = base64.urlsafe_b64encode(zlib.compress(b"hello")).rstrip(b"=").decode()
    with pytest.raises(R.BlobError):
        R.decode_blob(z)


@pytest.mark.parametrize("suffix", ["\n", " ", "!", "pad"])
def test_decode_rejects_whitespace_junk_and_padding(suffix):
    good = next(e for e in (R.encode_blob("a" * k)["body_gz_b64"] for k in range(1, 9)) if len(e) % 4)
    bad = good + ("=" * (-len(good) % 4) if suffix == "pad" else suffix)
    with pytest.raises(R.BlobError, match="not base64url"):
        R.decode_blob(bad)


def test_redact_rejects_non_str(deny):
    with pytest.raises(TypeError):
        R.redact(b"bytes", deny)


def test_a_short_pool_suffix_fails_closed():
    with pytest.raises(R.RedactionUnavailable):
        R.Denylist.from_mapping(dict(ENV, COGNITO_USER_POOL_ID="eu-west-1_Ab"))


def test_env_file_export_prefix_and_unreadable_bytes(tmp_path):
    f = tmp_path / "exp.env"
    f.write_text(f"export AWS_ACCOUNT_ID={ACCOUNT}\nexport POOL_ID={POOL}\nexport COGNITO_UI_CLIENT_ID={UI_CLIENT}\n")
    assert R.redact(ACCOUNT, R.load_denylist(str(f))).counts == {"aws-account-id": 1}
    bad = tmp_path / "bad.env"
    bad.write_bytes(b"AWS_ACCOUNT_ID=\xff\xfe\n")
    with pytest.raises(R.RedactionUnavailable):
        R.load_denylist(str(bad))


def test_result_repr_hides_the_text(deny):
    assert "hunter2plain" not in repr(_red("hunter2plain", deny))


@pytest.mark.parametrize("text", ["x" * 70 + "@example.test", "user@host.c", "a@b"])
def test_email_negatives_overlong_local_part_and_one_letter_tld(deny, text):
    assert "email" not in _red(text, deny).counts


@pytest.mark.parametrize("key", ["AKIA", "ASIA", "ABIA", "ACCA"])
def test_aws_key_prefixes(deny, key):
    assert _red(f"k {key}ABCDEFGHIJKLMNOP.", deny).counts == {"aws-access-key-id": 1}


@pytest.mark.parametrize("text", ["xAKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOPQ", "xeyJabcd.abcd.abcd",
                                  "account 4444555566667", "arn:aws:sns:eu-west-1:4444555566667:t"])
def test_boundary_negatives(deny, text):
    assert _red(text, deny).text == text


@pytest.mark.parametrize("kw", ["password", "passwd", "secret", "token", "api_key", "api-key", "apikey",
                                "access_key", "access-key", "accesskey"])
@pytest.mark.parametrize("val", ["plainvalue1", '"two words"', "'single q'"])
def test_credential_keywords_and_quoting(deny, kw, val):
    r = _red(f"{kw}={val} next", deny)
    assert r.counts == {"credential-assignment": 1} and r.text == f"{kw}=[REDACTED:credential-assignment] next"


# --------------------------------------------------------------------------------- server import
def test_server_imports_the_same_module():
    from app import telemetry_redact
    assert telemetry_redact.RULESET_VERSION == R.RULESET_VERSION
    assert telemetry_redact.redact.__code__.co_filename == R.redact.__code__.co_filename
    d = telemetry_redact.Denylist.from_mapping(ENV)
    assert telemetry_redact.redact(ACCOUNT, d).text == "[REDACTED:aws-account-id]"


def test_server_module_loads_standalone_in_a_fresh_interpreter():
    code = "import app.telemetry_redact as t; print(t.RULESET_VERSION)"
    out = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == str(R.RULESET_VERSION)


def test_lambda_build_ships_the_shared_module():
    build = (REPO / "scripts" / "build_lambda.sh").read_text(encoding="utf-8")
    assert "plugins/spec-keeper/lib/speckeeper/redact.py" in build


# ------------------------------------------------------------------------------- ReDoS (linear)
@pytest.mark.parametrize("unit", ["a.", "x-y_z.", "eyJabc.", "a@", "token=", "arn:aws:", "account ", "http://",
                                  "-----BEGIN A-----", "1"])
def test_redaction_is_linear_on_adversarial_text(deny, unit):
    """A pattern that backtracks per position (the first draft took 13 s on 1 MB of "a.") is caught as SCALING, so
    a loaded host cannot flake it: 10x the input must cost far less than a quadratic's 100x."""
    import time

    def best_of(text):
        out = None
        for _ in range(5):  # best of 5 on CPU time: a descheduled sample on a loaded host cannot fail it
            t = time.process_time()
            R.redact(text, deny)
            took = time.process_time() - t
            out = took if out is None else min(out, took)
        return out

    def best(n):
        return best_of(unit * (n // len(unit)))

    small, big = best(20_000), best(200_000)
    assert big < 40 * max(small, 5e-3), (unit, small, big)  # linear ~10x; a per-position backtrack ~100x+
    # Scaling cannot see a CONSTANT-factor blow-up: a bounded `{0,64}` prefix class backtracked per position is still
    # linear in n, yet cost ~30x benign text (13 s on 1 MB). Compare to benign prose of the same size on the same
    # host, so load cancels: measured adversarial/benign is <= ~3x, the historic bug ~30x.
    prose = ("the quick brown fox jumps over the lazy dog, then reviews a pull request. " * 3000)[:200_000]
    benign = best_of(prose)
    assert big < 12 * benign, (unit, big, benign)


def _lambda_layout(tmp_path, *, ship_shared=True):
    """The zip layout scripts/build_lambda.sh produces: an EMPTY-ish app package plus the one shared file."""
    import shutil
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")  # NOT the real app/__init__.py: no flask, no db
    shutil.copy(REPO / "app" / "telemetry_redact.py", tmp_path / "app" / "telemetry_redact.py")
    if ship_shared:
        dst = tmp_path / "plugins" / "spec-keeper" / "lib" / "speckeeper"
        dst.mkdir(parents=True)
        shutil.copy(REPO / "plugins" / "spec-keeper" / "lib" / "speckeeper" / "redact.py", dst / "redact.py")
    return tmp_path


_PROBE = (
    "import sys; sys.path.insert(0, sys.argv[1])\n"
    "import app.telemetry_redact as t\n"
    "d = t.Denylist.from_mapping({'AWS_ACCOUNT_ID': '%s', 'COGNITO_USER_POOL_ID': '%s', 'COGNITO_UI_CLIENT_ID': '%s'})\n"
    "print(t.redact('acct %s', d).text, t.RULESET_VERSION)\n"
    "print(sys.modules['speckeeper_shared_redact'].__file__)\n" % (ACCOUNT, POOL, UI_CLIENT, ACCOUNT))


def test_server_module_works_from_the_lambda_zip_layout_with_only_stdlib(tmp_path):
    root = _lambda_layout(tmp_path)
    out = subprocess.run([sys.executable, "-I", "-c", _PROBE, str(root)], cwd=str(root), capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-500:]
    first, second = out.stdout.splitlines()
    assert first == f"acct [REDACTED:aws-account-id] {R.RULESET_VERSION}"
    assert second.startswith(str(root))  # loaded the shipped file, not the repo's


def test_server_module_refuses_to_import_without_the_shared_file(tmp_path):
    root = _lambda_layout(tmp_path, ship_shared=False)
    out = subprocess.run([sys.executable, "-I", "-c", _PROBE, str(root)], cwd=str(root), capture_output=True,
                         text=True, timeout=60)
    assert out.returncode != 0 and "ImportError" in out.stderr  # never silently runs without redaction


# --------------------------------------------------------------------- reviewer P1/P2 (CCPLUGIN-4 gate)
@pytest.mark.parametrize("text,gone", [
    (f"password=hunter2SECRETPART{ACCOUNT}moresecret", ["hunter2", "moresecret"]),
    (f"https://alice:pw0rdLEAK{ACCOUNT}@example.test/", ["alice", "pw0rdLEAK"]),
    (f"Bearer abcDEF{POOL}xyz123", ["abcDEF", "xyz123"]),
])
def test_a_secret_containing_a_literal_is_redacted_whole(deny, text, gone):
    r = _red(text, deny)
    for g in gone + SECRET_VALUES:
        assert g not in r.text, (g, r.text)


def test_a_literal_never_matches_inside_a_placeholder():
    d = R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_A="REDACTED", SPECKEEPER_REDACT_B="account"))
    r = R.redact(f"id {ACCOUNT}", d)
    assert r.text == "id [REDACTED:aws-account-id]" and r.counts == {"aws-account-id": 1}


@pytest.mark.parametrize("text", ["tokens: 5000 used", "max_tokens=4096", "TOKEN = 3", "input_tokens: 1200"])
def test_numeric_counts_are_not_credentials(deny, text):
    assert _red(text, deny).text == text


def test_fingerprint_and_blob_agree_on_lone_surrogates():
    t = "a\\udc80b"
    fp = R.fingerprint(t)
    body = R.decode_blob(R.encode_blob(t)["body_gz_b64"])
    assert fp["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------ security gate (CCPLUGIN-4)
@pytest.mark.parametrize("make", [lambda n: "account" + " " * n + "x", lambda n: "eyJ-" * (n // 4),
                                  lambda n: "Account:" + "\t" * n, lambda n: "arn:aws:" + "a" * n])
def test_a_single_long_run_is_linear(deny, make):
    """One long run (not a repeated unit): the quadratic patterns hid behind repeated-keyword inputs."""
    import time

    def best(n):
        text = make(n)
        out = None
        for _ in range(5):
            t = time.process_time()
            R.redact(text, deny)
            took = time.process_time() - t
            out = took if out is None else min(out, took)
        return out

    small, big = best(20_000), best(200_000)
    assert big < 40 * max(small, 5e-3), (small, big)


@pytest.mark.parametrize("text", ["acct 1111-2222-3333 here", "acct 1111 2222 3333 here", '"Account": "444455556666"',
                                  "Account: 4444-5555-6666", "ACCOUNT_ID=444455556666"])
def test_account_ids_in_common_spellings_are_redacted(deny, text):
    r = _red(text, deny)
    assert "aws-account-id" in r.counts and not any(ch.isdigit() for ch in r.text.split("[REDACTED")[0][-5:])


def test_literals_match_case_insensitively(deny):
    r = _red(f"client {UI_CLIENT.upper()} pool {POOL_SUFFIX.lower()}", deny)
    assert UI_CLIENT.upper() not in r.text and POOL_SUFFIX.lower() not in r.text


@pytest.mark.parametrize("text,rule", [("Authorization: Basic dXNlcjpwYXNzd29yZA==", "basic"),
                                       ("mycli --password hunter22 -x", "credential-flag"),
                                       ("mycli -password='a b c' -x", "credential-flag")])
def test_basic_auth_and_cli_flag_credentials(deny, text, rule):
    r = _red(text, deny)
    assert r.counts.get(rule) == 1 and "hunter22" not in r.text and "dXNlcjpw" not in r.text


def test_basic_and_flag_negatives(deny):
    for text in ("a basic idea", "use --passwords-file to rotate", "--password"):
        assert _red(text, deny).text == text


def test_body_mode_hashes_the_redacted_text_so_body_plus_hash_is_no_oracle(deny):
    text = "login with password=hunter2"
    out = R.prepare_prompt(text, deny, store_body=True)
    body = R.decode_blob(out["body_gz_b64"])
    assert out["hash_of"] == "redacted" and out["sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert out["sha256"] != R.fingerprint(text)["sha256"]
    default = R.prepare_prompt(text, deny, store_body=False)
    assert default["hash_of"] == "original" and default["sha256"] == R.fingerprint(text)["sha256"]


# ----------------------------------------------------------- mutation re-verification of ccf56eb (CCPLUGIN-4)
def test_literal_that_is_a_prefix_of_a_longer_literal_never_leaves_a_tail():
    """Longest first: with the shorter alternative first, the longer secret's tail would survive."""
    d = R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_A="Sh0rtPrefix", SPECKEEPER_REDACT_B="Sh0rtPrefixTAILxyz"))
    r = R.redact("v Sh0rtPrefixTAILxyz end", d)
    assert r.text == "v [REDACTED:extra] end" and r.counts == {"extra": 1}


def test_a_group_with_a_placeholder_FIRST_and_a_tail_is_still_whole_redacted():
    """fullmatch, not match: an already-placed placeholder at the START must not exempt the secret after it."""
    d = R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_A="Pre1234"))
    r = R.redact("Bearer Pre1234tailSECRETtail99", d)
    assert "tailSECRET" not in r.text and r.text == "Bearer [REDACTED:bearer]" and r.counts.get("bearer") == 1


def test_a_group_of_two_adjacent_placeholders_is_not_counted_twice():
    d = R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_A="Pre1234", SPECKEEPER_REDACT_B="Post5678"))
    r = R.redact("password=Pre1234Post5678 end", d)  # (a bearer group needs 8+ items, so use an assignment)
    assert r.text == "password=[REDACTED:extra][REDACTED:extra] end" and r.counts == {"extra": 2}


def test_two_pem_blocks_leave_the_text_between_them():
    pem = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    r = R.redact(f"one {pem} KEEPME {pem} two", R.Denylist.from_mapping(ENV))
    assert r.text == "one [REDACTED:pem] KEEPME [REDACTED:pem] two" and r.counts == {"pem": 2}


@pytest.mark.parametrize("tok", ["eyJhbGciOi.eyJzdWIiOi.", "eyJhbGciOi.eyJzdWIiOiJ4.c2ln", "eyJabcd.abcd.sig"])
def test_jwt_shapes(deny, tok):
    r = _red(f"t {tok} end", deny)
    assert r.text == "t [REDACTED:jwt] end", r.text


@pytest.mark.parametrize("tok", ["eyJabc.abcd.sig", "eyJabcd.abc.sig", "xeyJabcd.abcd.sig", "-eyJabcd.abcd.sig",
                                 "_eyJabcd.abcd.sig", "1eyJabcd.abcd.sig"])
def test_jwt_negatives(deny, tok):
    assert "jwt" not in _red(tok, deny).counts


def test_jwt_segment_bounds(deny):
    ok = "eyJ" + "A" * 8189 + "." + "B" * 8192 + "." + "C" * 8192
    assert _red(ok, deny).text == "[REDACTED:jwt]"
    r = _red("eyJ" + "A" * 8193 + ".bbbb.cccc", deny)  # header over the cap: never one whole-token match
    assert r.text != "[REDACTED:jwt]"


@pytest.mark.parametrize("text,gone", [
    ("Bearer abc/def+ghi==", "abc/def+ghi=="), ("Bearer abc.def.ghi_jk", "abc.def.ghi_jk"),
    ("Bearer\tzqxwvuts1", "zqxwvuts1"), ("BEARER zqxwvuts1", "zqxwvuts1"), ("bearer ab-cd~ef12", "ab-cd~ef12"),
    ("xx bearer abcdefgh", "abcdefgh"), ("Bearer abcdefgh", "abcdefgh"), ("Bearer abcdefghijkl", "abcdefghijkl"),
])
def test_bearer_token_alphabet(deny, text, gone):
    r = _red(text, deny)
    assert gone not in r.text and r.counts == {"bearer": 1}, r.text
    assert r.text.endswith("[REDACTED:bearer]"), r.text  # the WHOLE token incl. any "=" padding, no tail left


@pytest.mark.parametrize("text", ["Bearer short7c", "xbearer zqxwvuts1", "bearer: zqxwvuts1"])
def test_bearer_negatives(deny, text):
    assert "bearer" not in _red(text, deny).counts


@pytest.mark.parametrize("text,gone", [
    ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"), ("BASIC dXNlcjpwYXNz", "dXNlcjpwYXNz"), ("basic\tdXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("Basic YWJjZ+/8=", "YWJjZ+/8="), ("Basic YWJjZGVmZ2g=", "YWJjZGVmZ2g="), ("Basic YWJjZGVmZ2g", "YWJjZGVmZ2g"),
    ("Basic abc+defghij", "abc+defghij"), ("Basic abc/defghij", "abc/defghij"), ("x Basic ABCDEFGHIJ", "ABCDEFGHIJ"),
])
def test_basic_alphabet_and_padding(deny, text, gone):
    r = _red(text, deny)
    assert gone not in r.text and r.counts == {"basic": 1} and "=" not in r.text.split("]")[-1], r.text


@pytest.mark.parametrize("text", ["Basic abcdefg", "xbasic abcdefghij", "basically abcdefghij"])
def test_basic_negatives(deny, text):
    assert _red(text, deny).text == text


def test_basic_padding_is_consumed_fully(deny):
    assert _red("Basic YWJjZGVmZw==", deny).text == "Basic [REDACTED:basic]"


@pytest.mark.parametrize("text,gone", [
    ("run --password hunter22", "hunter22"), ("run -PASSWORD hunter22", "hunter22"), ("run --passwd hunter22", "hunter22"),
    ("run --secret hunter22", "hunter22"), ("run --token hunter22", "hunter22"), ("run --api-key hunter22", "hunter22"),
    ("run --api_key hunter22", "hunter22"), ("run --apikey hunter22", "hunter22"), ("run --password=hunter22", "hunter22"),
    ("run --password\thunter22", "hunter22"), ("run --password \"two words\"", "two words"),
    ("run --password 'two words'", "two words"),
    ("run --password " + "q" * 600, "q" * 600), ("x=-token hunter22", "hunter22"),
])
def test_credential_flag_forms(deny, text, gone):
    r = _red(text, deny)
    assert gone not in r.text and r.counts.get("credential-flag") == 1, r.text


def test_credential_flag_value_is_capped_not_unbounded(deny):
    r = _red("run --password " + "q" * 600 + " tail", deny)
    assert r.text.endswith(" tail") is True and r.counts == {"credential-flag": 1}


def test_credential_flag_must_not_follow_a_word_or_dash(deny):
    for text in ("my--password hunter22", "a-b--password hunter22", "foo_--token abcdef12", "word-password hunter22"):
        assert "credential-flag" not in _red(text, deny).counts, text


def test_credential_flag_newline_in_quotes_stops(deny):
    r = _red('x --password "abc\ndef" y', deny)
    assert "def" in r.text  # a double-quoted value never spans lines


@pytest.mark.parametrize("text,gone", [
    ("https://alice:pw@example.test/", "alice"), ("HTTPS://alice:pw@example.test/", "alice"),
    ("https://alice@example.test/", "alice"), ("postgresql+psycopg://u:p@h/db", "u:p"),
    ("ssh://root@host", "root"),
])
def test_url_userinfo(deny, text, gone):
    r = _red(text, deny)
    assert gone not in r.text and r.counts == {"url-userinfo": 1}, r.text
    assert "://[REDACTED:url-userinfo]@" in r.text


def test_url_userinfo_no_password_negative_and_tail_kept(deny):
    r = _red("https://alice:pw@example.test/path?x=1", deny)
    assert r.text == "https://[REDACTED:url-userinfo]@example.test/path?x=1"
    assert _red("https://example.test/a@b", deny).text == "https://example.test/a@b"


@pytest.mark.parametrize("text,gone", [
    ("password=hunter22", "hunter22"), ("PASSWORD=hunter22", "hunter22"), ("passwd: hunter22", "hunter22"),
    ("db_password=hunter22", "hunter22"), ("API_KEY=abc123xyz", "abc123xyz"), ("api-key = abc123xyz", "abc123xyz"),
    ("apikey: abc123xyz", "abc123xyz"), ("access_key=abc123xyz", "abc123xyz"), ("accesskey=abc123xyz", "abc123xyz"),
    ("password_hash.v2=abc123xyz", "abc123xyz"), ('"password": "hunter22"', "hunter22"), ("'secret': 'hunter22'", "hunter22"),
    ('token="two words"', "two words"), ("token='two words'", "two words"), ("secret\t=\thunter22", "hunter22"),
    ("secret: 12abc", "12abc"), ("secret = 12.5x", "12.5x"), ("token=abc,def", "abc"), ("token=abc;def", "abc"),
    ("token=abc&x=1", "abc"), ("token=5000abc", "5000abc"),
])
def test_credential_assignment_forms(deny, text, gone):
    r = _red(text, deny)
    assert gone not in r.text and r.counts.get("credential-assignment") == 1, r.text


def test_credential_assignment_stops_at_delimiters(deny):
    assert _red("token=abc,def", deny).text.endswith(",def")
    assert _red("token=abc;def", deny).text.endswith(";def")
    assert _red("token=abc&x=1", deny).text.endswith("&x=1")
    assert _red("token=" + "z" * 600 + " tail", deny).text.endswith(" tail")


@pytest.mark.parametrize("text", ["tokens: 5000", "secret 5000", "password hunter22"])
def test_credential_assignment_negatives(deny, text):
    assert _red(text, deny).text == text


def test_credential_assignment_keyword_after_any_character_is_matched(deny):
    """The keyword may follow a letter too (camelCase and compound keys; reviewer and security gates)."""
    for text in ("1password=hunter22", "_password=hunter22", "-token=hunter22", ".secret=hunter22",
                 "mypassword=hunter22", "xtoken: hunter22"):
        assert "hunter22" not in _red(text, deny).text, text


def test_numeric_value_prefix_of_a_longer_value_is_a_secret(deny):
    assert "credential-assignment" in _red("token=123abc", deny).counts
    assert _red("token=123", deny).text == "token=123"
    assert _red("token=123,abc", deny).text == "token=123,abc"
    assert _red("token=123 abc", deny).text == "token=123 abc"


@pytest.mark.parametrize("key", ["AKIA", "ASIA", "ABIA", "ACCA"])
def test_aws_access_key_prefixes(deny, key):
    k = key + "QWERTYUI12345678"
    r = _red(f"id {k} end", deny)
    assert r.text == "id [REDACTED:aws-access-key-id] end"


def test_aws_access_key_boundaries(deny):
    for t in ("xAKIAQWERTYUI12345678", "AKIAQWERTYUI12345678x", "AKIAQWERTYUI1234567", "AKIAzqxwvuts12345678"):
        assert "aws-access-key-id" not in _red(t, deny).counts, t
    assert "aws-access-key-id" in _red("AKIAQWERTYUI12345678.", deny).counts


@pytest.mark.parametrize("text", [
    "arn:aws:iam::111122220000:root", "arn:aws-cn:iam::111122220000:root", "ARN:AWS:iam::111122220000:root",
    "account 111122220000", "ACCOUNT 111122220000", "account id 111122220000", "account_id: 111122220000",
    "account-number=111122220000", "account no 111122220000", "account# 111122220000", "account=111122220000",
    "account:111122220000", "account '111122220000'", 'account:"111122220000"', "account\t111122220000",
    "account 1111-2222-0000", "account 1111 2222 0000", "account 1111 22220000", "account 11112222-0000",
    "account 11112222 0000", "account id: 1111-2222-0000",
])
def test_account_pattern_matrix(deny, text):
    r = _red(text, deny)
    assert r.counts == {"aws-account-id": 1}, (text, r.text)
    assert "1111" not in r.text and "2222" not in r.text.replace("[REDACTED", "")


@pytest.mark.parametrize("text", ["account 11112222000", "account 1111222200001", "account 1111-2222-00001",
                                  "xaccount 111122220000", "narn:aws:iam::111122220000:root", "acc 111122220000",
                                  "id 111122220000", "account 1111-2222-000", "account 1111--2222-0000"])
def test_account_pattern_negatives(deny, text):
    assert _red(text, deny).text == text


def test_dashed_and_spaced_literal_variants_without_a_keyword(deny):
    for t in ("x 1111-2222-3333 y", "x 1111 2222 3333 y", "x 111122223333 y"):
        assert _red(t, deny).text == "x [REDACTED:aws-account-id] y" and _red(t, deny).counts == {"aws-account-id": 1}
    assert _red("x 1111-2222-3334 y", deny).text == "x 1111-2222-3334 y"
    assert _red("x 1111 2222 3334 y", deny).text == "x 1111 2222 3334 y"


def test_literal_variants_only_for_twelve_digit_accounts():
    d = R.Denylist.from_mapping(dict(ENV, AWS_ACCOUNT_ID="abcdefghijkl"))
    assert _red("abcd-efgh-ijkl", d).text == "abcd-efgh-ijkl"
    d = R.Denylist.from_mapping(dict(ENV, AWS_ACCOUNT_ID="12345678901"))
    assert _red("1234-5678-901", d).text == "1234-5678-901"


def test_account_literal_rule_name_and_count():
    d = R.Denylist.from_mapping(ENV)
    r = R.redact(f"{ACCOUNT} {ACCOUNT[:4]}-{ACCOUNT[4:8]}-{ACCOUNT[8:]}", d)
    assert r.counts == {"aws-account-id": 2}
    assert sorted(v for r_, v in d.literals if r_ == "aws-account-id") == sorted(
        [ACCOUNT, "1111-2222-3333", "1111 2222 3333"])


@pytest.mark.parametrize("text,n", [("a@b.co", 1), ("x a.b+c_d%e-f@sub.example.org y", 1), ("a@b.c", 0),
                                    ("a@b.coM", 1), ("@b.co", 0), ("a@b.co c@d.io", 2)])
def test_email_matrix(deny, text, n):
    assert _red(text, deny).counts.get("email", 0) == n, text


def test_email_local_part_cap_and_guard(deny):
    assert _red("x" * 70 + "@b.co", deny).text == "x" * 70 + "@b.co"  # local over the 64 cap: not an address
    assert _red("x" * 64 + "@b.co", deny).text == "[REDACTED:email]"
    assert _red("é" + "a@b.co", deny).text == "é" + "a@b.co"
    assert _red("1a@b.co", deny).text == "[REDACTED:email]"


def test_email_local_chars_each_redacted(deny):
    for ch in "._%+-":
        assert _red(f"a{ch}b@c.co", deny).text == "[REDACTED:email]", ch


def test_email_adjacent_addresses_both_counted(deny):
    r = _red("a@b.co,c@d.io", deny)
    assert r.text == "[REDACTED:email],[REDACTED:email]" and r.counts == {"email": 2}


def test_prepare_prompt_failed_closed_shape_and_enabled_shape(deny):
    f = R.prepare_prompt("hi", None, store_body=True)
    assert f == dict(R.fingerprint("hi"), hash_of="original", redaction_unavailable=True)
    o = R.prepare_prompt("mail a@b.co", deny, store_body=True)
    assert o["redactions"] == 1 and o["truncated"] is False and o["ruleset"] == R.RULESET_VERSION
    assert "a@b.co" not in R.decode_blob(o["body_gz_b64"])
    big = R.prepare_prompt("x" * 20000, deny, store_body=True)
    assert big["truncated"] is True


def test_fingerprint_counts_characters_not_bytes():
    assert R.fingerprint("é€")["length"] == 2


@pytest.mark.parametrize("v", ["abcde", "abcdef"])
def test_literal_min_length_boundary(v):
    env = dict(ENV, SPECKEEPER_REDACT_X=v)
    if len(v) < 6:
        with pytest.raises(R.RedactionUnavailable):
            R.Denylist.from_mapping(env)
    else:
        assert R.redact(f"a {v} b", R.Denylist.from_mapping(env)).text == "a [REDACTED:extra] b"


def test_rule_name_of_each_literal_kind():
    d = R.Denylist.from_mapping(dict(ENV, COGNITO_CLIENT_ID="CliEntIdAbc12", ENROLL_COGNITO_CLIENT_ID="EnrollIdAbc12",
                                     SPECKEEPER_REDACT_X="extra-val-12", POOL_ID="eu-west-1_Other1234"))
    for text, rule in ((POOL, "cognito-pool-id"), (POOL_SUFFIX, "cognito-pool-id"), ("eu-west-1_Other1234", "cognito-pool-id"),
                       ("Other1234", "cognito-pool-id"), (UI_CLIENT, "cognito-client-id"),
                       ("CliEntIdAbc12", "cognito-client-id"), ("EnrollIdAbc12", "cognito-client-id"),
                       ("extra-val-12", "extra"), (ACCOUNT, "aws-account-id")):
        assert R.redact(f"q {text} q", d).counts == {rule: 1}, text


def test_email_local_part_64_is_the_cap_exactly(deny):
    assert _red("x" * 65 + "@b.co", deny).text == "x" * 65 + "@b.co"


def test_email_domain_label_limit(deny):
    assert _red("a@" + ".".join(["b"] * 9) + ".co", deny).text == "[REDACTED:email]"
    assert _red("a@b.c.d.co", deny).text == "[REDACTED:email]"


def test_fingerprint_and_blob_agree_on_a_REAL_lone_surrogate():
    t = "a\udc80b"  # the earlier test wrote "\\udc80", a literal backslash sequence, which is plain ASCII
    fp = R.fingerprint(t)
    body = R.decode_blob(R.encode_blob(t)["body_gz_b64"])
    assert fp["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest() and fp["length"] == 3


def test_credential_flag_value_cap_is_512(deny):
    r = _red("run --password " + "q" * 600 + " tail", deny)
    assert r.text == "run --password [REDACTED:credential-flag]" + "q" * 88 + " tail"


def test_account_followed_by_a_dash_digit_is_still_redacted(deny):
    assert _red("account 111122220000-5", deny).text == "account [REDACTED:aws-account-id]-5"


def test_redact_rejects_non_str(deny):
    with pytest.raises(TypeError):
        R.redact(b"bytes", deny)


@pytest.mark.parametrize("text,secret", [
    ('"accessToken": "ghp_abcdefghijklmnop"', "ghp_abcdefghijklmnop"), ("clientSecret=s3cr3tvalue", "s3cr3tvalue"),
    ("refreshToken: opaque-xyz-123", "opaque-xyz-123"), ('githubToken="ghp_zzz"', "ghp_zzz"),
    ("dbpassword=hunter2", "hunter2"), ("password=84736251", "84736251"), ("PASSWORD: 12345678", "12345678"),
    ("DB_PASSWORD=correcthorse", "correcthorse"), ("authtoken: opaque999abc", "opaque999abc"),
    ("secret: 24681357", "24681357"), ("secret: 12", ": 12")])
def test_compound_camelcase_and_numeric_credentials_are_redacted(deny, text, secret):
    r = _red(text, deny)
    assert secret not in r.text and r.counts.get("credential-assignment") == 1, r.text


def test_basic_with_a_literal_inside_is_redacted_whole():
    d = R.Denylist.from_mapping(dict(ENV, SPECKEEPER_REDACT_X="midliteral1"))
    r = R.redact("Authorization: Basic dXNlcjpwmidliteral1YXNzd29yZA==", d)
    assert "YXNzd29yZA" not in r.text and "dXNlcjpw" not in r.text

