# lock_alarms.tf
# =============================================================================
# Alarm on the three ANOMALOUS resource-lease transitions.
#
# `app/storage/locks.py` emits exactly one JSON object per lease transition via
# `log_lock_event()`:
#
#     _log.log(LOCK_EVENT_LEVELS.get(event, logging.INFO), "%s", json.dumps(record))
#
# where `record` always carries a `lock_event` field. `LOCK_EVENT_LEVELS` puts
# three of those events — and only three — at WARNING:
#
#     lock_stolen  — a DIFFERENT holder took over an expired lease. Two agents
#                    were candidates for one resource and the first is
#                    unaccounted for. The collision case.
#     lock_broken  — an admin force-broke a live lease. Always a human decision,
#                    and per the agent contract it should be rare enough that
#                    every occurrence is worth a look.
#     lock_expired — a lease lapsed without being released: the holder died, or
#                    paused past its TTL and may still be mutating the resource.
#
# Everything else (`lock_acquired`, `lock_recovered`, `lock_released`,
# `lock_reaped`) is INFO and `lock_reacquired`/`lock_renewed` are DEBUG —
# deliberately, so the three signals above are not drowned in routine traffic.
#
# WHY THIS WORKS TODAY: nothing in `app/` calls logging.basicConfig/dictConfig,
# so the effective root level in the deployed Lambda is WARNING. That is exactly
# the level of the three events above, so they DO reach stderr -> CloudWatch
# Logs, while the INFO/DEBUG transitions are dropped before emission. This alarm
# therefore watches only events that are actually observable in the live log
# group. (Verified against /aws/lambda/spec-server-dev-api: app-code
# `_log.warning(...)` lines are present; no `[INFO]` line from app code exists
# anywhere in the group.) If log levels are ever made configurable and INFO is
# turned on, this filter still matches only the three WARNING events, because it
# keys off the `lock_event` VALUE and not the level.
#
# Cost: metric filters themselves are free. The alarm is ~$0.10/month. The
# metric deliberately has NO `default_value`, so it publishes a datapoint ONLY
# when an anomaly actually occurs — in a quiet month it emits nothing and is not
# billed as a custom metric at all. `treat_missing_data = "notBreaching"` is what
# makes that safe: no datapoints reads as OK, not INSUFFICIENT_DATA.
# =============================================================================

# ---------------------------------------------------------------------------
# Metric filter — matches the $.lock_event JSON FIELD, never a substring.
# ---------------------------------------------------------------------------
# SECURITY (the crux of this file). A bare substring pattern such as
# `"lock_stolen"` matches the RAW TEXT of the log line, and several fields in
# that line are caller-controlled: `resource` and `holder` come straight off the
# lease request (`resource` up to 500 chars, `holder` up to 200). With a
# substring pattern an agent that can merely NAME a lease could:
#
#   * FORGE the signal — acquire `preview-env:lock_stolen` and every routine,
#     benign `lock_acquired` line for it trips the alarm, until the operator
#     mutes it;
#   * and thereby SUPPRESS the real one — an alarm that has been muted, or that
#     an operator has been trained to ignore, does not fire when a genuine steal
#     happens. Alert fatigue is the attack.
#
# A JSON field pattern is immune: CloudWatch parses the embedded JSON object and
# compares only the VALUE bound to the top-level `lock_event` key. Text sitting
# inside `resource`/`holder`/`note` — including a fully escaped `\"lock_event\":
# \"lock_stolen\"` smuggled into a resource name, which `json.dumps` renders as
# an escaped string INSIDE a JSON string and never as a second key — is data, not
# structure, and cannot match. This was verified with `aws logs
# test-metric-filter` (read-only): the genuine events match; `lock_acquired` with
# `resource = "preview-env:lock_stolen"`, `holder = "lock_broken"`, a
# `lock_released` whose `note` names all three, and the escaped-quote injection
# above all return ZERO matches.
#
# The pattern also tolerates the Lambda runtime's TEXT log format, which prefixes
# each record with `[WARNING]\t<timestamp>\t<request-id>\t` before the JSON:
# CloudWatch locates the embedded JSON object regardless of the prefix (verified
# the same way, against both the prefixed and the bare form). So this keeps
# working whether the record is emitted through the runtime's handler or through
# `logging.lastResort`.
resource "aws_cloudwatch_log_metric_filter" "lock_anomalies" {
  name = "${local.name_prefix}-lock-anomalies"

  # All three events originate in the storage adapters
  # (app/storage/postgres.py, app/storage/dynamo.py), which run ONLY inside the
  # API function — so this one log group is the complete source. The reaper
  # Lambda is the preview-env teardown reaper and does not touch leases.
  log_group_name = aws_cloudwatch_log_group.lambda.name

  pattern = "{ $.lock_event = \"lock_stolen\" || $.lock_event = \"lock_broken\" || $.lock_event = \"lock_expired\" }"

  metric_transformation {
    name      = "LockAnomalies"
    namespace = "SpecServer/${local.name_prefix}"
    value     = "1"
    unit      = "Count"

    # No `default_value`. Setting it to 0 would publish a 0 datapoint on every
    # ingest interval, which keeps the metric permanently alive and therefore
    # permanently billable as a custom metric, to buy nothing that
    # `treat_missing_data = "notBreaching"` below does not already buy.
  }
}

# ---------------------------------------------------------------------------
# Alarm — one occurrence is worth knowing about.
# ---------------------------------------------------------------------------
# These three events should be RARE: a healthy agent releases its lease in a
# finally-equivalent path and heartbeats at TTL/3. So the threshold is 1 over a
# single 5-minute period — alert on the first occurrence rather than waiting for
# a pattern, because the failure this detects (two agents mutating one resource,
# or a paused holder waking up past expiry and mutating anyway — the lease is
# ADVISORY and does not stop it) is not one you want to learn about on the
# second occurrence.
resource "aws_cloudwatch_metric_alarm" "lock_anomalies" {
  alarm_name  = "${local.name_prefix}-lock-anomalies"
  alarm_description = join(" ", [
    "One or more anomalous resource-lease transitions (lock_stolen / lock_broken / lock_expired)",
    "were logged by the Spec Server API Lambda. lock_stolen means two agents were candidates for the",
    "same resource; lock_expired means a holder lapsed without releasing and may still be mutating it;",
    "lock_broken means an admin force-broke a live lease. Inspect the API log group and filter on",
    "lock_event to see the resource, holder and fence.",
  ])

  namespace   = aws_cloudwatch_log_metric_filter.lock_anomalies.metric_transformation[0].namespace
  metric_name = aws_cloudwatch_log_metric_filter.lock_anomalies.metric_transformation[0].name

  # Sum, not Average/Maximum: the filter publishes a 1 per matching line, so the
  # Sum over the period is the literal number of anomalous transitions.
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"

  # The metric only publishes when an anomaly occurs (no default_value above),
  # so "no data" is the normal, healthy state and must read as OK — otherwise
  # the alarm would sit in INSUFFICIENT_DATA forever and be ignored.
  treat_missing_data = "notBreaching"

  # Reuse the EXISTING cost-alerts topic rather than creating a new topic +
  # subscription: a new topic would need a new email subscription and therefore
  # an outward-facing confirmation the owner has to click.
  #
  # The publish grant this depends on now EXISTS. The topic's access policy
  # (aws_sns_topic_policy.cost_alerts, budgets.tf) REPLACES the SNS default
  # policy and retains no account-owner statement, so every publisher must be
  # named explicitly; the AllowCloudWatchAlarmPublish statement added there with
  # the owner's sign-off grants SNS:Publish to cloudwatch.amazonaws.com and is
  # what makes this alarm action deliver.
  #
  # What was actually MEASURED when that grant went in, stated precisely because a
  # future reader will otherwise treat it as proof and not re-test: a forced
  # set-alarm-state drove this alarm to ALARM, the alarm's history recorded its
  # SNS action as succeeded, and the topic's SNS delivery metrics moved
  # accordingly. That is strong evidence that SNS ACCEPTED and dispatched the
  # publish — i.e. the policy grant works. It is a METRIC, not an observed inbox
  # arrival: no delivered message was ever read. Spam filtering, and a human
  # actually seeing the mail, remain UNPROVEN by that check.
  #
  # That statement was subsequently NARROWED with an aws:SourceAccount condition
  # (security P1), and the narrowing was re-verified live on 2026-08-15 rather
  # than reasoned about: with the condition applied, a forced set-alarm-state
  # recorded "Successfully executed action" in this alarm's history and moved the
  # topic's SNS metrics (Published 1, Delivered 1, Failed 0). So the condition
  # does NOT break the CloudWatch -> SNS path — CloudWatch does populate
  # aws:SourceAccount with the alarm's own account. The same METRIC-not-inbox
  # caveat above still applies to that re-check.
  #
  # !! Do not remove, or narrow, that statement while this alarm_actions line !!
  # !! exists, without re-verifying delivery.                                 !!
  # The failure mode is SILENT: the publish is denied, the notification is
  # dropped, and the alarm still shows ALARM in the console — it looks monitored
  # and is not. depends_on below makes the ordering explicit so the grant is in
  # place before the alarm can fire.
  alarm_actions = [aws_sns_topic.cost_alerts.arn]

  depends_on = [aws_sns_topic_policy.cost_alerts]

  # No ok_actions: these events are one-shot, so the alarm self-clears after one
  # quiet period and an OK email per occurrence is pure noise.

  tags = local.tags
}
