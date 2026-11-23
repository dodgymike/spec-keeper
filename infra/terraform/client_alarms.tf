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
# Patterns: regexes ANCHORED to the start of the event, never a substring and
# never a JSON field pattern.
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
# So every pattern is a `%regex%` anchored at `^` to the runtime prefix and the
# level, with the message's own first characters right after it. The phrase must
# open the message, at the right level. CloudWatch regex rejects `"` and `(...)`
# groups in a term, so `.` stands in for each double quote, and an alternation
# is written as separate filters on one metric.
#
# Verified with `aws logs test-metric-filter` (read-only, eu-west-1, 2026-11-23):
# every genuine line matches, and none of the forgeries does. The forgeries
# tested: the phrase in a JSON field, at INFO, in a traceback, mid-line, and as
# an object mid-line or at the end of a WARNING/ERROR text line (the acquire_lock
# `resource=%r` line, the Jira sync failure line, Flask's `Exception on`).
# Re-run that check whenever an emitter's format changes (infra/README.md).
# If the function ever moves to JSON log format these stop matching and must be
# redone in the same change.
locals {
  # Alarm key => metric name and the alarm description (its runbook).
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
  }

  # Filter key => the alarm whose metric it feeds, and its anchored pattern.
  client_alarm_filters = {
    confined = {
      alarm   = "confined"
      pattern = "%^\\[WARNING\\]\\t\\S+\\t\\S+\\tclient_confined endpoint=%"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "client_alarms" {
  for_each = local.client_alarm_filters

  name           = "${local.name_prefix}-client-${replace(each.key, "_", "-")}"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = each.value.pattern

  metric_transformation {
    name      = local.client_alarms[each.value.alarm].metric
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
