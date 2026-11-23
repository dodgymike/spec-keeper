# client_alarms.tf
# =============================================================================
# Alarms on the client-portal log lines. Everything here must be applied BEFORE
# `aws_cognito_user_group.clients` (cognito.tf): the first alarm is the only way
# an operator learns that a user was put in `spec-clients` by mistake (every
# route then answers 404 for them, admins included). Runbook: infra/README.md
# "Client group rollout and the client alarms".
#
# Entries (all logged by the API Lambda only, so its one log group is the whole
# source):
#
#   confined (aece19bb)  app/helpers.py `_confine_client`, WARNING, plain text:
#                          client_confined endpoint=<flask endpoint> method=<METHOD>
#                        A VERIFIED client-group token hit a route off the client
#                        allow-list and got the unknown-URL 404. `endpoint=None`
#                        is an unrouted URL. A real client can trip it too (a stale
#                        tab, a typed URL), so a single hit is not proof of a
#                        mis-grouped user.
#   scope_bypass         app/scoped_reads.py `_client_event`, ERROR, one compact
#     (ae2e0b02)         JSON object, `client_event` the first key:
#                          client_unscoped_read  - a scoped storage read without
#                                                  the verified client scope;
#                          client_storage_denied - any other storage call
#                                                  refused in a client request;
#                          client_scope_unused   - a client 2xx with no facade
#                                                  read, replaced by a 404.
#                        A portal route bypassed the facade and a real client got
#                        a 404. Reads of `client_billing_inputs` are subtracted
#                        (metric math), so they alert only as billing_denied.
#   billing_denied       The same refusal with `read` = `client_billing_inputs`
#     (ae2e0b02)         (storage_denied OR unscoped_read: the guard in
#                        `install_scope_guard` logs a wrong-scope call of a
#                        SCOPED_READS method as client_unscoped_read). The
#                        client's billing summary was refused.
#   history_unknown      app/storage/clients.py `log_history_unknown`, WARNING:
#     (ae2e0b02)           {"client_event":"client_history_unknown","read":"<m>"}
#                        A client read found no client-attach marker and showed
#                        no history (scripts/backfill_client_markers.py).
#
#   audit_refused        app/storage/dynamo.py, ERROR, plain text, two emitters:
#     (ccc4bf34)           client audit Put refused (entry <id>): never retried
#                          rate audit Put refused (entry <id>): never retried
#                        The audit-row Put, the LAST action of the portal-settings
#                        (client) or rate write TransactWriteItems, was cancelled by
#                        its condition: the write was NOT saved (503). Audit
#                        integrity is in question. Highest priority; email only.
#
# Not alarmed: `client_write_exhausted` (WARNING; a 503 the client may retry).
# Every emitter above is on main (b3082f4); the v3 pattern check used their
# formats there. Re-run the test-metric-filter check whenever one changes.
#
# LEVELS: the root logger is set to LOG_LEVEL (default INFO; lambda.tf sets no
# override) by app/__init__.py, which keeps the Lambda runtime's handler, so
# every line keeps the runtime's TEXT prefix `[LEVEL]\t<timestamp>\t<request-id>\t`.
# Every line alarmed here is WARNING or ERROR, so it is emitted whatever LOG_LEVEL is
# below ERROR.
#
# Cost: metric filters are free; each alarm is ~$0.10/month. No `default_value`:
# a metric publishes only when its line appears. `treat_missing_data =
# "notBreaching"` makes "no data" read as OK.
# =============================================================================

# ---------------------------------------------------------------------------
# Patterns: SPACE-DELIMITED and POSITIONAL, anchored to the start of the event.
# Never a substring, never a JSON field pattern, and never a %regex%.
# ---------------------------------------------------------------------------
# SECURITY. Many WARNING/ERROR lines in this group carry caller-controlled text
# (lease resources, project slugs, exception messages, a request path in Flask's
# `Exception on <path>` line). A bare substring would let a caller FORGE an
# alarm, and alert fatigue then SUPPRESSES the real one.
#
# A JSON field pattern (`{ $.client_event = ... }`) is NOT safe either: CloudWatch
# parses a JSON object that ENDS a text message, so a WARNING text line whose
# caller-controlled tail is a raw `{"client_event":...}` object matches. Verified
# with `aws logs test-metric-filter` on 2026-11-23 (a lock_event field pattern has
# the same hole: task 290b5215).
#
# WHY NOT %regex% (v2): CloudWatch Logs allows at most 5 metric filters that use
# regex per log group (LimitExceededException, wave 26). v2 needed 8. Space-
# delimited patterns are not regex and use none of those 5 slots (this group's
# only other filter, lock_alarms.tf, is a JSON pattern and uses none either).
#
# HOW IT ANCHORS. A space-delimited pattern splits the event on whitespace (tabs
# included) and tests the fields BY POSITION; the brackets of `[LEVEL]` are
# stripped. The runtime prefix is `[LEVEL]\t<timestamp>\t<request-id>\t`, so field
# 1 is the level, 2 the timestamp, 3 the request id, and field 4 is the FIRST
# token of the message. A caller's text never opens a message (every emitter
# here starts with a literal), so the message's first tokens are compared at
# position 4, at the right level: the phrase mid-line, in a traceback, or as a
# JSON object at the end of a line sits at some later position and never matches.
#
# `ts="20*Z"` and `rid="*-*-*-*-*"` are load-bearing: the runtime's own uncaught-
# exception line is `[ERROR] <Type>: <message>` (spaces, no timestamp or request
# id), so without them `[ERROR] ValueError: x client audit Put refused` matches,
# with `ValueError:` read as the timestamp.
#
# JSON lines are compact (`separators=(",", ":")`), so the whole object is field
# 4, compared as a quoted value with `\"` for each JSON quote. `*` is allowed only
# where it follows the event name's CLOSING quote, so `client_unscoped_reads` does
# not match `client_unscoped_read`. `||` inside one field is the alternation (one
# filter per metric). json.dumps escapes a quote inside a value as `\"`, so a value
# cannot fake the `","read":"` that follows the first key.
#
# Verified with `aws logs test-metric-filter` (read-only, eu-west-1, 2026-11-23):
# every genuine line matches its filter only (billing refusals ALSO count as scope
# refusals, by design), and 28 forgeries match nothing: the v2 set (the phrase in
# a JSON field, at INFO, in a traceback, mid-line, and as an object mid-line or at
# the end of a WARNING/ERROR text line: the acquire_lock `resource=%r` line, the
# Jira sync failure line, Flask's `Exception on`) plus the wrong level, near-miss
# tokens (`clients`, `Client`, `refusedX`, `client_confinedX`), `client_event` not
# the first key, the runtime's uncaught-exception line, and a newline plus a forged
# prefix inside one event.
# RESIDUAL (true of the v2 regexes too): a WHOLE event written raw to stdout with
# a hand-built `[LEVEL] <ts> <uuid>` prefix would match. Only a print() or
# sys.stdout write of caller text can produce one; app/ has none. Keep it so.
# Re-run that check whenever an emitter's format changes (infra/README.md).
# If the function ever moves to JSON log format these stop matching and must be
# redone in the same change.
locals {
  # Alarm key => metric name and the alarm description (its runbook).
  # scope_bypass is NOT here: it is a metric-math alarm (below).
  client_alarms = {
    confined = {
      metric = "ClientConfined"
      description = [
        "A client-group (spec-clients) token reached a route off the client allow-list and got a 404",
        "(client_confined WARN line, app/helpers.py _confine_client). Runbook: filter the API log group on",
        "client_confined for the endpoint and method. If it is a staff user, they are in spec-clients by",
        "mistake: remove them from the group (aws cognito-idp admin-remove-user-from-group) and have them",
        "sign in again (groups apply only when the access token is refreshed, within 1 h). A real client",
        "can trip it too (endpoint=None is an unrouted URL, e.g. a typed or stale link): repeated hits from",
        "one client on a portal page are a portal UI bug.",
      ]
    }
    billing_denied = {
      metric = "ClientBillingDenied"
      description = [
        "The client billing summary read was refused (client_event = client_storage_denied or",
        "client_unscoped_read with read = client_billing_inputs, app/scoped_reads.py). The client got a 404",
        "on GET /api/v1/portal/projects/{slug}/billing. Runbook: filter the API log group on",
        "client_billing_inputs for the endpoint; the billing route did not pass the verified client scope.",
        "No figures were returned.",
      ]
    }
    audit_refused = {
      metric = "AuditPutRefused"
      description = [
        "HIGHEST PRIORITY (email only, shared cost-alerts inbox): a client portal-settings or rate write was",
        "cancelled because its audit-row Put was refused (ERROR line 'client audit Put refused' or 'rate",
        "audit Put refused', app/storage/dynamo.py). The write was NOT saved and the caller got a 503; an",
        "audit entry was refused by its condition, which should never happen. Runbook: filter the API log",
        "group on 'audit Put refused' for the entry id, look the entry up in the data table, and check for",
        "a duplicate audit id or a concurrent writer before anyone retries. Do not disable this alarm.",
      ]
    }
    history_unknown = {
      metric = "ClientHistoryUnknown"
      description = [
        "A client-scoped read found no client-attach marker, so the client is shown no history",
        "(client_event = client_history_unknown, app/storage/clients.py). Runbook: filter the API log group",
        "on client_history_unknown for the read; run scripts/backfill_client_markers.py as a dry run, then",
        "with --apply, for the client's projects.",
      ]
    }
  }

  # Space-delimited building blocks (rendered values in the trailing comments).
  # q is one JSON double quote inside a quoted pattern value: `\"`.
  q = "\\\""
  # `level="ERROR", ts="20*Z", rid="*-*-*-*-*"`: fields 1-3, the runtime prefix.
  client_prefix_error   = "level=\"ERROR\", ts=\"20*Z\", rid=\"*-*-*-*-*\""
  client_prefix_warning = "level=\"WARNING\", ts=\"20*Z\", rid=\"*-*-*-*-*\""
  # `event="{\"client_event\":\"<name>\"*"`: field 4 opens with that exact first
  # key and value; `*` only after the value's closing quote.
  client_json_event = "event=\"{${local.q}client_event${local.q}:${local.q}%s${local.q}*\""
  # The same with `read` as the second key (scoped_reads._refuse emits
  # client_event, read, endpoint, method in that order).
  client_json_read = "event=\"{${local.q}client_event${local.q}:${local.q}%s${local.q},${local.q}read${local.q}:${local.q}%s${local.q}*\""

  # Filter key => the metric it publishes to, and its anchored pattern: ONE filter
  # per metric, alternation as `||` within field 4. None of them is a regex.
  client_alarm_filters = {
    confined = {
      metric  = "ClientConfined"
      pattern = "[${local.client_prefix_warning}, event=\"client_confined\", endpoint=\"endpoint=*\", ...]"
    }
    scope_refusals = {
      metric = "ClientScopeRefusals"
      pattern = "[${local.client_prefix_error}, ${join(" || ", [
        for e in ["client_unscoped_read", "client_storage_denied", "client_scope_unused"] :
        format(local.client_json_event, e)
      ])}, ...]"
    }
    billing_denied = {
      metric = "ClientBillingDenied"
      pattern = "[${local.client_prefix_error}, ${join(" || ", [
        for e in ["client_storage_denied", "client_unscoped_read"] :
        format(local.client_json_read, e, "client_billing_inputs")
      ])}, ...]"
    }
    audit_refused = {
      metric  = "AuditPutRefused"
      pattern = "[${local.client_prefix_error}, table=\"client\" || table=\"rate\", w2=\"audit\", w3=\"Put\", w4=\"refused\", ...]"
    }
    history_unknown = {
      metric  = "ClientHistoryUnknown"
      pattern = "[${local.client_prefix_warning}, ${format(local.client_json_event, "client_history_unknown")}, ...]"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "client_alarms" {
  for_each = local.client_alarm_filters

  name           = "${local.name_prefix}-client-${replace(each.key, "_", "-")}"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = each.value.pattern

  metric_transformation {
    name      = each.value.metric
    namespace = "SpecServer/${local.name_prefix}"
    value     = "1"
    unit      = "Count"
    # No `default_value`, as in lock_alarms.tf.
  }
}

# One occurrence is worth knowing about: in a healthy deployment none of these
# lines is logged, so the threshold is 1 in one 5-minute period.
resource "aws_cloudwatch_metric_alarm" "client_alarms" {
  for_each = local.client_alarms

  alarm_name        = "${local.name_prefix}-client-${replace(each.key, "_", "-")}"
  alarm_description = join(" ", each.value.description)

  namespace   = "SpecServer/${local.name_prefix}"
  metric_name = each.value.metric

  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  # The existing cost-alerts topic, as in lock_alarms.tf: the only topic with a
  # confirmed human (email) subscription. Its AllowCloudWatchAlarmPublish
  # statement (budgets.tf, aws:SourceAccount-scoped) covers every alarm in this
  # account, so no policy edit is needed; depends_on keeps the grant first.
  # Email only: there is no pager.
  alarm_actions = [aws_sns_topic.cost_alerts.arn]

  depends_on = [aws_sns_topic_policy.cost_alerts, aws_cloudwatch_log_metric_filter.client_alarms]

  tags = local.tags
}

# scope_bypass (ae2e0b02): every confinement refusal EXCEPT billing reads.
# A billing refusal line is counted by BOTH ClientScopeRefusals (unscoped_read or
# storage_denied) and ClientBillingDenied, so the difference is the non-billing
# count and one event sends one email. (A space-delimited pattern cannot say
# "read is anything but X" for a field inside the JSON token, so the exclusion
# cannot live in the pattern.) FILL makes "no data"
# a 0, never a missing point.
resource "aws_cloudwatch_metric_alarm" "client_scope_bypass" {
  alarm_name = "${local.name_prefix}-client-scope-bypass"
  alarm_description = join(" ", [
    "A client portal request was refused by the confinement backstop (client_event = client_unscoped_read,",
    "client_storage_denied or client_scope_unused, app/scoped_reads.py), billing reads excepted. A portal",
    "route bypassed the scoped-read facade and a real client got a 404. Runbook: filter the API log group",
    "on client_event for the read, endpoint and method; the route is the bug (it must read through",
    "scoped_reads). No client data was returned: the backstop answered 404.",
  ])

  metric_query {
    id          = "bypass"
    expression  = "FILL(refusals, 0) - FILL(billing, 0)"
    label       = "ClientScopeBypass"
    return_data = true
  }

  metric_query {
    id = "refusals"
    metric {
      namespace   = "SpecServer/${local.name_prefix}"
      metric_name = "ClientScopeRefusals"
      period      = 300
      stat        = "Sum"
    }
  }

  metric_query {
    id = "billing"
    metric {
      namespace   = "SpecServer/${local.name_prefix}"
      metric_name = "ClientBillingDenied"
      period      = 300
      stat        = "Sum"
    }
  }

  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = [aws_sns_topic.cost_alerts.arn]

  depends_on = [aws_sns_topic_policy.cost_alerts, aws_cloudwatch_log_metric_filter.client_alarms]

  tags = local.tags
}
