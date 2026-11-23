"""Server-side handle on the shared telemetry redaction rule set (CCPLUGIN-4).

The ONE implementation lives in ``plugins/spec-keeper/lib/speckeeper/redact.py``, so the plugin (client) and the
server run the same versioned rules (``RULESET_VERSION``; CC_PLUGIN_DEEPDIVE.md §6.4). This module loads that exact
file by path and re-exports it, so there is no copy to drift. ``scripts/build_lambda.sh`` ships the file into the
Lambda zip at the same relative path. If it is missing, importing this module raises ``ImportError`` rather than
running without redaction.

Nothing in the request path imports this yet. The ingestion endpoint (TELEM-2) and the prompt blob store
(CCPLUGIN-11) will, and they MUST (security gate, CCPLUGIN-4):

* decode an opted-in body with ``decode_blob(value, MAX_BODY_BYTES)`` (the 16 KiB stored cap), not the 64 KiB default;
* re-run ``redact()`` server-side on the decoded text: a client can send anything;
* build the denylist from the process environment, ``Denylist.from_mapping(os.environ)``, with ``AWS_ACCOUNT_ID``,
  the pool id and ``COGNITO_UI_CLIENT_ID`` wired from Terraform (``data.aws_caller_identity``), never from literals.
  Without them it fails closed: no body is stored.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SHARED = Path(__file__).resolve().parent.parent / "plugins" / "spec-keeper" / "lib" / "speckeeper" / "redact.py"
_NAME = "speckeeper_shared_redact"


def _load():
    if _NAME in sys.modules:
        return sys.modules[_NAME]
    spec = importlib.util.spec_from_file_location(_NAME, _SHARED)
    if spec is None or spec.loader is None or not _SHARED.is_file():
        raise ImportError("shared redaction module not found (plugins/spec-keeper/lib/speckeeper/redact.py); "
                          "scripts/build_lambda.sh must ship it")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_NAME] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(_NAME, None)
        raise
    return mod


_mod = _load()

RULESET_VERSION = _mod.RULESET_VERSION
RULE_NAMES = _mod.RULE_NAMES
MAX_BODY_BYTES = _mod.MAX_BODY_BYTES
MAX_DECOMPRESSED_BYTES = _mod.MAX_DECOMPRESSED_BYTES
MAX_ENCODED_CHARS = _mod.MAX_ENCODED_CHARS
RedactionUnavailable = _mod.RedactionUnavailable
BlobError = _mod.BlobError
Denylist = _mod.Denylist
RedactionResult = _mod.RedactionResult
parse_env_file = _mod.parse_env_file
load_denylist = _mod.load_denylist
redact = _mod.redact
fingerprint = _mod.fingerprint
encode_blob = _mod.encode_blob
decode_blob = _mod.decode_blob
prepare_prompt = _mod.prepare_prompt

__all__ = ["RULESET_VERSION", "RULE_NAMES", "MAX_BODY_BYTES", "MAX_DECOMPRESSED_BYTES", "MAX_ENCODED_CHARS",
           "RedactionUnavailable", "BlobError", "Denylist", "RedactionResult", "parse_env_file", "load_denylist",
           "redact", "fingerprint", "encode_blob", "decode_blob", "prepare_prompt"]
