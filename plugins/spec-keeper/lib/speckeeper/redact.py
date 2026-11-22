"""Redaction, hashing and blob encoding shared by the spec-keeper plugin and the Spec Server (CCPLUGIN-4).

Standard library only and self-contained: the server loads this exact file by path
(``app/telemetry_redact.py``), so it has no package-relative imports. One versioned rule set,
``RULESET_VERSION``, runs on both sides (CC_PLUGIN_DEEPDIVE.md §6.4).

**It never logs, prints or echoes a value it redacts.** Results carry rule names and counts only.
Exception messages name the env KEY or the rule, never a value. There is no ``logging`` import.

Rules, applied in this order (each match becomes ``[REDACTED:<rule>]`` and is counted):

1. **Literal denylist** (a generalisation of ``scripts/redaction_guard.sh``), read at runtime from the gitignored
   env file, or from a mapping such as ``os.environ``:
   - ``aws-account-id``: ``AWS_ACCOUNT_ID``;
   - ``cognito-pool-id``: ``POOL_ID`` and/or ``COGNITO_USER_POOL_ID``, plus the bare suffix after ``_``, as the
     guard does;
   - ``cognito-client-id``: ``COGNITO_UI_CLIENT_ID``, plus ``COGNITO_CLIENT_ID`` and ``ENROLL_COGNITO_CLIENT_ID``
     when set;
   - ``extra``: every non-empty ``SPECKEEPER_REDACT_*`` value.

   Required keys are AWS_ACCOUNT_ID, the pool id and COGNITO_UI_CLIENT_ID, the same set the guard requires.
   **Fail closed:** a missing file, a missing or empty required key, a value that is not a bare identifier, or a
   value shorter than 6 characters raises ``RedactionUnavailable``. Callers then send NO body, only the hash
   (``prepare_prompt`` does this for you), mirroring the guard's exit 2.
2. **Patterns:** ``pem``, ``jwt``, ``bearer``, ``basic``, ``credential-flag`` (``--password X``), ``url-userinfo``,
   ``credential-assignment``, ``aws-access-key-id``, ``aws-account-id`` (12 digits, plain, dashed or spaced, after
   ``arn:`` or ``account``) and ``email``. Every pattern is linear-time; a test pins that on adversarial input.

**Known limits** (documented, not handled): base64- or unicode-escaped secrets; zero-width or fullwidth characters
inside a literal; a raw AWS secret access key with no label; non-ASCII e-mail domains; a JWT segment longer than
8192 characters (not matched); ``basic`` followed by a long word over-redacts that word (the safe direction); ``SPECKEEPER_REDACT_*``
values must be bare identifiers (one that is not makes the whole denylist fail closed). The plugin trusts
``<project>/.env``, so a cloned repo's own dummy ``.env`` would make body mode look available: set
``SPECKEEPER_ENV_FILE`` explicitly for projects that opt in to storing prompt text.
"""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import os
import re
import zlib
from dataclasses import dataclass, field

RULESET_VERSION = 1
#: Post-redaction cap on stored prompt text (H-P1: 16 KiB), in UTF-8 bytes.
MAX_BODY_BYTES = 16 * 1024
#: Hard cap on decompressed output (zip-bomb defence on the server).
MAX_DECOMPRESSED_BYTES = 64 * 1024
#: Hard cap on an encoded field before it is even decoded.
MAX_ENCODED_CHARS = 4 * ((MAX_DECOMPRESSED_BYTES + 2) // 3) + 1024
_MIN_LITERAL_LEN = 6

REQUIRED_KEYS = ("AWS_ACCOUNT_ID", "POOL_ID|COGNITO_USER_POOL_ID", "COGNITO_UI_CLIENT_ID")
_OPTIONAL_CLIENT_KEYS = ("COGNITO_CLIENT_ID", "ENROLL_COGNITO_CLIENT_ID")
_EXTRA_PREFIX = "SPECKEEPER_REDACT_"
_BARE = re.compile(r"[A-Za-z0-9_-]+")
_B64URL = re.compile(r"[A-Za-z0-9_-]*")


class RedactionUnavailable(RuntimeError):
    """The denylist could not be loaded: fail closed (send the hash only, never a body)."""


class BlobError(ValueError):
    """An encoded blob is malformed or exceeds a cap. The message never contains blob content."""


# ----------------------------------------------------------------------------------- env loading
def parse_env_file(path: str) -> dict[str, str]:
    """Parse a dotenv file with the guard's semantics: ``[export ]KEY=value``, the last assignment
    wins, surrounding quotes and trailing whitespace/CR are stripped. Values are returned, never
    printed. Raises ``RedactionUnavailable`` if the file cannot be read."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        raise RedactionUnavailable("env file not readable") from None
    out: dict[str, str] = {}
    rx = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
    for line in lines:
        m = rx.match(line)
        if not m:
            continue
        v = m.group(2).replace("\r", "")
        if v[:1] in ('"', "'"):
            v = v[1:]
        v = v.rstrip()
        if v[-1:] in ('"', "'"):
            v = v[:-1]
        out[m.group(1)] = v.rstrip()
    return out


def resolve_env_file(project_dir: str | None = None) -> str | None:
    """``$SPECKEEPER_ENV_FILE`` if set, else ``<project_dir>/.env`` if it exists, else None."""
    explicit = os.environ.get("SPECKEEPER_ENV_FILE")
    if explicit:
        return explicit
    if project_dir:
        cand = os.path.join(project_dir, ".env")
        if os.path.isfile(cand):
            return cand
    return None


@dataclass(frozen=True)
class Denylist:
    """Literal values to redact, each tagged with its rule name. ``repr`` shows counts only."""

    literals: tuple[tuple[str, str], ...]  # (rule, value), longest value first

    def __repr__(self) -> str:  # never show values
        return f"Denylist(<{len(self.literals)} literals>)"

    @classmethod
    def from_mapping(cls, env) -> "Denylist":
        """Build from a mapping (``os.environ`` on the server, a parsed env file in the plugin)."""
        def get(k):
            v = env.get(k)
            return v.strip() if isinstance(v, str) else ""

        items: list[tuple[str, str]] = []

        def add(rule, key, value, *, required):
            if not value:
                if required:
                    raise RedactionUnavailable(f"missing or empty {key}")
                return
            if not _BARE.fullmatch(value):
                raise RedactionUnavailable(f"{key} is not a bare identifier")
            if len(value) < _MIN_LITERAL_LEN:
                raise RedactionUnavailable(f"{key} is implausibly short")
            items.append((rule, value))

        acct = get("AWS_ACCOUNT_ID")
        add("aws-account-id", "AWS_ACCOUNT_ID", acct, required=True)
        if len(acct) == 12 and acct.isdigit():  # the console's dashed and spaced spellings of the same id
            for sep in ("-", " "):
                items.append(("aws-account-id", sep.join((acct[:4], acct[4:8], acct[8:]))))
        pools = [p for p in dict.fromkeys([get("POOL_ID"), get("COGNITO_USER_POOL_ID")]) if p]
        if not pools:
            raise RedactionUnavailable("missing or empty POOL_ID|COGNITO_USER_POOL_ID")
        for p in pools:
            add("cognito-pool-id", "POOL_ID|COGNITO_USER_POOL_ID", p, required=True)
            suffix = p.split("_", 1)[1] if "_" in p else ""
            if suffix:
                add("cognito-pool-id", "the pool id suffix", suffix, required=True)
        add("cognito-client-id", "COGNITO_UI_CLIENT_ID", get("COGNITO_UI_CLIENT_ID"), required=True)
        for k in _OPTIONAL_CLIENT_KEYS:
            add("cognito-client-id", k, get(k), required=False)
        for k in sorted(env):
            if isinstance(k, str) and k.startswith(_EXTRA_PREFIX):
                add("extra", k, get(k), required=False)
        uniq = {v: r for r, v in items}
        ordered = sorted(((r, v) for v, r in uniq.items()), key=lambda rv: -len(rv[1]))
        return cls(tuple(ordered))


def load_denylist(env_file: str | None) -> Denylist:
    """Load the denylist from ``env_file``. None or an unreadable file raises ``RedactionUnavailable``."""
    if not env_file:
        raise RedactionUnavailable("no env file")
    return Denylist.from_mapping(parse_env_file(env_file))


# ------------------------------------------------------------------------------------- patterns
_PATTERNS: tuple[tuple[str, re.Pattern, int], ...] = (
    # (rule, regex, group to replace: 0 = whole match)
    ("pem", re.compile(r"-----BEGIN [A-Z0-9 ]{1,64}-----(?:.*?-----END [A-Z0-9 ]{1,64}-----|.*\Z)", re.S), 0),
    # Bounded segments and a lookbehind over the token alphabet: "\b" held between "-" and "e", so a run of
    # "eyJ-eyJ-..." retried at every "eyJ" and scanned to the end each time (quadratic; security gate P0-2).
    ("jwt", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,8192}\.[A-Za-z0-9_-]{4,8192}\.[A-Za-z0-9_-]{0,8192}"),
     0),
    # A placeholder left by a literal counts as part of the token, so the rest of the token is redacted too.
    ("bearer", re.compile(r"(?i)(\bbearer[ \t]+)((?:[A-Za-z0-9._~+/=-]|\[REDACTED:[a-z-]+\]){8,})"), 2),
    ("basic", re.compile(r"(?i)(\bbasic[ \t]+)((?:[A-Za-z0-9+/=]|\[REDACTED:[a-z-]+\]){8,})"), 2),
    ("credential-flag", re.compile(
        r"(?i)((?<![A-Za-z0-9_-])--?(?:password|passwd|secret|token|api[_-]?key)(?:=|[ \t]+))"
        r"(\"[^\"\n]{1,512}\"|'[^'\n]{1,512}'|[^\s\"']{1,512})"), 2),
    ("url-userinfo", re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,31}://)([^\s/@:]{1,256}(?::[^\s/@]{0,256})?)@"), 2),
    # Anchored on the KEYWORD (no leading name class): a bounded prefix class backtracked at every position and
    # took 13 s on 1 MB of "a.". DB_PASSWORD= still matches, at "PASSWORD".
    # Keyword anywhere in the key (accessToken, clientSecret, dbpassword). An all-digit value is a COUNT, not a secret,
    # ONLY for the token family ("tokens: 5000", "max_tokens=4096"); any other key's digits are redacted (_keep_digits).
    ("credential-assignment", re.compile(
        r"(?i)((?:password|passwd|secret|token|api[_-]?key|access[_-]?key)[A-Za-z0-9_.-]{0,64}"
        r"[\"']?[ \t]*[:=][ \t]*)(\"[^\"\n]{1,512}\"|'[^'\n]{1,512}'|[^\s,;&\"']{1,512})"), 2),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b"), 0),
    # One whitespace run around an OPTIONAL separator (two runs around an optional one split a long run of spaces
    # every possible way: 8.8 s on 20 KB, security gate P0-1). Accepts 1111-2222-3333, 1111 2222 3333 and the
    # quoted JSON form ("Account": "444455556666").
    ("aws-account-id", re.compile(
        r"(?i)((?:\barn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:|\baccount(?:[ _-]?(?:id|number|no))?[\"']?[ \t]*"
        r"(?:[:=#][ \t]*)?[\"']?))(\d{4}[ -]?\d{4}[ -]?\d{4})(?![0-9])"), 2),
)
# E-mail is matched from each "@" outward (see _redact_emails), never by a leading local-part class: that class was
# tried at every position and cost O(64 n) on text such as "a.a.a.".
_EMAIL_LOCAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")
_EMAIL_DOMAIN = re.compile(r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}\b")
RULE_NAMES = ("aws-account-id", "cognito-pool-id", "cognito-client-id", "extra") + tuple(
    r for r, _, _ in _PATTERNS if r != "aws-account-id") + ("email",)


def _redact_emails(text: str, counts: dict) -> str:
    out, last, i = [], 0, text.find("@")
    while i != -1:
        j = i
        while j > last and i - j < 64 and text[j - 1] in _EMAIL_LOCAL:
            j -= 1
        m = _EMAIL_DOMAIN.match(text, i + 1) if j < i else None
        if m and (j == 0 or not text[j - 1].isalnum()):
            out.append(text[last:j])
            out.append(_placeholder("email"))
            counts["email"] = counts.get("email", 0) + 1
            last = m.end()
            i = text.find("@", last)
        else:
            i = text.find("@", i + 1)
    out.append(text[last:])
    return "".join(out)


_PLACEHOLDER_MARK = "[REDACTED:"
_ONLY_PLACEHOLDERS = re.compile(r"(?:\[REDACTED:[a-z-]+\])+")


def _keep_digits(key: str, value: str) -> bool:
    """An all-digit value after a TOKEN-family key is a count ("tokens: 5000"), left alone. After any other key
    (password, secret, api_key, access_key) digits are a secret: over-redaction is the safe direction."""
    v = value.strip("\"'")
    return v.isdigit() and "token" in key.lower()


def _placeholder(rule: str) -> str:
    return f"[REDACTED:{rule}]"


@dataclass
class RedactionResult:
    """Redacted text plus per-rule match counts. ``repr`` hides the text."""

    text: str
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def __repr__(self) -> str:
        return f"RedactionResult(<{len(self.text)} chars>, counts={self.counts!r})"


def redact(text: str, denylist: Denylist | None) -> RedactionResult:
    """Apply the full rule set. ``denylist=None`` raises ``RedactionUnavailable`` (fail closed):
    pattern-only redaction is never offered, because it would silently miss the literal ids."""
    if denylist is None:
        raise RedactionUnavailable("no denylist")
    if not isinstance(text, str):
        raise TypeError("text must be str")
    counts: dict[str, int] = {}
    out = text
    if denylist.literals:
        # ONE pass over an alternation of every literal, longest first: a later, shorter literal can never match
        # inside a placeholder an earlier one wrote (e.g. SPECKEEPER_REDACT_X=REDACTED).
        # Case-insensitive: the ids are alphanumeric and a pasted or retyped id may differ in case.
        rule_of = {v.lower(): r for r, v in denylist.literals}
        rx = re.compile("|".join(re.escape(v) for _, v in denylist.literals), re.IGNORECASE)

        def lit(m):
            r = rule_of[m.group(0).lower()]
            counts[r] = counts.get(r, 0) + 1
            return _placeholder(r)
        out = rx.sub(lit, out)
    for rule, rx, grp in _PATTERNS:
        def sub(m, rule=rule, grp=grp):
            if rule == "credential-assignment" and _keep_digits(m.group(1), m.group(2)):
                return m.group(0)
            if _ONLY_PLACEHOLDERS.fullmatch(m.group(grp)):
                return m.group(0)  # already fully redacted by an earlier rule: never count or wrap it twice
            # Anything else in the group is secret material, even if a literal inside it was already replaced:
            # the WHOLE group becomes this rule's placeholder.
            counts[rule] = counts.get(rule, 0) + 1
            if grp == 0:
                return _placeholder(rule)
            s, e = m.span(grp)
            ms = m.start()
            whole = m.group(0)
            return whole[: s - ms] + _placeholder(rule) + whole[e - ms:]
        out = rx.sub(sub, out)
    out = _redact_emails(out, counts)
    return RedactionResult(out, counts)


# --------------------------------------------------------------------------------- hash & encode
def fingerprint(text: str) -> dict:
    """``{"sha256": hex of the UTF-8 text, "length": characters}``. This is what every run sends by default (H-P1 a).

    It hashes the ORIGINAL text, so it needs no denylist and works when redaction fails closed. Identical prompts
    line up by hash. Like any unsalted hash, it lets someone who can guess a short prompt confirm the guess.
    """
    data = text.encode("utf-8", "replace")  # the same error mode as encode_blob: hash and body agree
    return {"sha256": hashlib.sha256(data).hexdigest(), "length": len(text)}


def _cap_utf8(s: str, limit: int) -> tuple[bytes, bool]:
    b = s.encode("utf-8", "replace")
    if len(b) <= limit:
        return b, False
    b = b[:limit]
    # Drop a partial trailing code point; errors='ignore' only trims the incomplete tail.
    return b.decode("utf-8", "ignore").encode("utf-8"), True


def encode_blob(text: str, max_bytes: int = MAX_BODY_BYTES) -> dict:
    """Cap ``text`` at ``max_bytes`` UTF-8 bytes (on a code-point boundary), gzip it (mtime 0, so deterministic)
    and base64url it without padding. The alphabet is ``A-Z a-z 0-9 - _`` only, so no WAF shell signature can
    match (§6.4). Returns ``{"body_gz_b64", "bytes", "truncated"}``. Callers must redact FIRST: this function
    does not."""
    raw, truncated = _cap_utf8(text, max_bytes)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(raw)
    enc = base64.urlsafe_b64encode(buf.getvalue()).rstrip(b"=").decode("ascii")
    return {"body_gz_b64": enc, "bytes": len(raw), "truncated": truncated}


def decode_blob(enc: str, max_out: int = MAX_DECOMPRESSED_BYTES) -> str:
    """Inverse of ``encode_blob`` with hard caps: the encoded size is checked before decoding, and decompression
    stops at ``max_out`` bytes (``BlobError`` if exceeded, a zip-bomb defence). Only the base64url alphabet is
    accepted, and the output must be UTF-8. Error messages never include content."""
    if not isinstance(enc, str):
        raise BlobError("blob must be a string")
    if len(enc) > MAX_ENCODED_CHARS:
        raise BlobError("encoded blob exceeds cap")
    if not _B64URL.fullmatch(enc):
        raise BlobError("blob is not base64url")
    try:
        comp = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))
    except (binascii.Error, ValueError):
        raise BlobError("blob is not base64url") from None
    d = zlib.decompressobj(wbits=31)  # gzip container only
    try:
        out = d.decompress(comp, max_out + 1)
    except zlib.error:
        raise BlobError("blob is not valid gzip") from None
    if len(out) > max_out or d.unconsumed_tail:
        raise BlobError("decompressed blob exceeds cap")
    if not d.eof:
        raise BlobError("blob is truncated")
    if d.unused_data:
        raise BlobError("trailing data after gzip stream")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        raise BlobError("blob is not UTF-8") from None


def prepare_prompt(text: str, denylist: Denylist | None, *, store_body: bool) -> dict:
    """The contract's ``prompt`` object (§5.1). Always returns ``sha256`` and ``length``.

    With ``store_body`` (the project opted in, H-P1 b) and a loaded denylist, it adds ``redactions``,
    ``body_gz_b64``, ``truncated`` and ``ruleset``. If redaction is unavailable, it FAILS CLOSED: no body, and
    ``redaction_unavailable: true``."""
    out = dict(fingerprint(text), hash_of="original")
    if not store_body:
        return out
    try:
        res = redact(text, denylist)
    except RedactionUnavailable:
        out["redaction_unavailable"] = True  # fail closed: hash of the original, no body
        return out
    blob = encode_blob(res.text)
    # With a body stored, the hash is of the REDACTED text: the original's hash next to the redacted body would let
    # anyone holding both brute-force a low-entropy redacted value back (security gate P1-2, DECISIONS.md).
    out.update(fingerprint(res.text))
    out.update({"hash_of": "redacted", "redactions": res.total, "body_gz_b64": blob["body_gz_b64"],
                "truncated": blob["truncated"], "ruleset": RULESET_VERSION})
    return out
