# etag_alarms.tf
# =============================================================================
# Alarm on the 412 (Precondition Failed) share of writes to the two routes that
# are guarded by an If-Match ETag: PUT /me/project-folders and the four task
# routes that honour If-Match (PATCH /projects/<slug>/tasks/<ident>, and POST
# .../tasks/<ident>/complete, /release, /status; app/blueprints/tasks.py).
#
# WHY (task f62c125e, follow-up from 6496d010): the weak-ETag regression
# surfaced only through user reports. Cloudflare brotli-compressed responses and
# weakened the RESPONSE ETag to W/"v<n>"; our own client echoed it back in
# If-Match and app/helpers.py expected_version_from_request did not strip the
# `W/`, so nearly every write 412'd (AGENT_LOG.md ~16277-16283). A handful of
# 412s is NORMAL: racing agents and stale tabs lose optimistic-lock races by
# design. A regression in ETag/If-Match handling makes nearly EVERY write 412,
# so the 412 share of writes goes to ~1. On-call: look FIRST at
# app/helpers.py expected_version_from_request (shared by both route groups),
# then app/blueprints/me.py / app/blueprints/tasks.py.
#
# SOURCE: the API Gateway access-log group (aws_cloudwatch_log_group.apigw_access,
# apigw.tf). Its format is a jsonencode'd object; keys are emitted alphabetically,
# `status` is a STRING and is the LAST key; `path` is $context.path (no query).
#
# SECURITY / FORGERY: JSON field patterns compare the VALUE of a top-level key,
# never a substring of the line. `path` is caller-controlled, but a path that
# smuggles `","status":"412` is JSON-escaped inside the string and is data, not
# structure. A raw duplicate `"status":"412"` key placed BEFORE the genuine
# trailing status did not match (last key wins, and API GW writes status last).
#
# VERIFIED 2026-11-29 with read-only `aws logs test-metric-filter` (eu-west-1)
# against synthetic lines in the real access-log format:
#   folders_412 matched only PUT 412 (not GET 412, PUT 428, /project-folders/x,
#     200); folders_2xx only PUT 200.
#   tasks_412 matched PATCH /tasks/abc 412 and POST .../release 412 only.
#   tasks_2xx matched PATCH /tasks/abc 200, POST complete 200 and POST status 200,
#     and NOT renew 200, claim-next 200, notes 201, DELETE 204, PATCH
#     /tasks/abc/relations 200, GET 412, POST /tasks (create) 201, /completeX,
#     /complete/x, POST /tasks/abc 412, or PATCH 401.
#   `*` spans `/` (PATCH /projects/a/b/tasks/abc matches); harmless, slugs cannot
#   contain `/` and such a path 404s.
# The task denominator is deliberately limited to routes that CAN 412: notes,
# relations, renew, claim-next, commits and DELETE ignore If-Match and (notes
# alone were 63% of task 2xx over 14 days) would drown the signal. Caveat:
# PATCH/complete/release/status sent WITHOUT If-Match (it is optional) still
# count in the denominator, so the task alarm is less sensitive than folders.
# Real 412s exist in the group (PUT /api/v1/me/project-folders on 21 Nov;
# POST .../tasks/<id>/release on 17 Nov). Re-run the check whenever apigw.tf's
# access-log format changes (see infra/README.md).
#
# RATIO: the task asked for "ratio to 2xx". It is implemented as the 412 SHARE of
# (412 + 2xx) so it stays in [0,1] and cannot divide by zero. A minimum-volume
# guard (>= 3 412s in the hour) stops a single stale-tab 412 from paging.
# THRESHOLDS (folders: strict > 0.5, task mutations: >= 0.75): the UI rebase-and-retry
# (ui/src/lib/projectFolders.ts:476-493) turns each lost race into one 412 + one 200,
# so a two-writer race hour is at most 0.5 (each 412 is matched by a later 200) and a
# strict > 0.5 with the >= 3 guard keeps it out. 3+ simultaneous writers (e.g. three
# tabs: A 200, B and C 412, B retries 200, C 412 and gives up = 3 vs 2 = 0.6), a
# rebase-conflict give-up, or a retry crossing the hour boundary can read above 0.5 and
# page; no threshold separates that from the 0.6 regression hour, so keep > 0.5.
# (Task 9b8b8f02 lowered folders from 0.75 after reliability review: 0.75 missed
# the 28 Nov 13:00 regression hour.) Strict, not >= 0.55: 6/11 = 0.545 and
# 5/9 = 0.556 still fire.
# 15-day backtest of the folders alarm (clock-hour bins, to 2026-11-29 UTC), hours with
# any 412: 21 Nov 12:00 (8 vs 1 2xx, 0.889) FIRES; 23 Nov 19:00 (2 vs 0) guard, no;
# 23 Nov 20:00 (4 vs 0, 1.0) FIRES; 28 Nov 13:00 (3 vs 2, 0.6) FIRES (missed at 0.75);
# 28 Nov 16:00 (2 vs 1) guard, no (the last 412 was just after the ~16:24 wave-32 fix).
# All firing hours are inside the weak-ETag regression window; every folders PUT since
# the fix returned 200, so no hour after it fires. Task routes had only 3 412s in 14 days
# (the f62c125e figure, not part of this 15-day backtest).
#
# TWO ALARMS, not one: task mutations are high-volume agent traffic and would
# swamp a project-folders-only regression, which is exactly what 6496d010 was.
#
# COST: metric filters are free. 412 metrics publish only when a 412 occurs
# (no default_value). The 2xx metrics publish whenever a mutation succeeds, so
# they are billed as custom metrics (~$0.30/month each). Each alarm is a
# metric-math alarm with 2 metrics (~$0.20/month). Total roughly $1/month.
# =============================================================================

locals {
  etag_metric_namespace = "SpecServer/${local.name_prefix}"

  # Only the routes that honour If-Match (see header).
  etag_task_routes = "(($.httpMethod = \"PATCH\" && $.path = \"/api/v1/projects/*/tasks/*\" && $.path != \"/api/v1/projects/*/tasks/*/*\") || ($.httpMethod = \"POST\" && ($.path = \"/api/v1/projects/*/tasks/*/complete\" || $.path = \"/api/v1/projects/*/tasks/*/release\" || $.path = \"/api/v1/projects/*/tasks/*/status\")))"

  etag_filters = {
    folders_412 = {
      metric  = "ProjectFolders412"
      pattern = "{ $.status = \"412\" && $.httpMethod = \"PUT\" && $.path = \"/api/v1/me/project-folders\" }"
    }
    folders_2xx = {
      metric  = "ProjectFolders2xx"
      pattern = "{ $.status = \"2*\" && $.httpMethod = \"PUT\" && $.path = \"/api/v1/me/project-folders\" }"
    }
    tasks_412 = {
      metric  = "TaskMutation412"
      pattern = "{ $.status = \"412\" && ${local.etag_task_routes} }"
    }
    tasks_2xx = {
      metric  = "TaskMutation2xx"
      pattern = "{ $.status = \"2*\" && ${local.etag_task_routes} }"
    }
  }

  etag_alarms = {
    project_folders = {
      m412        = "ProjectFolders412"
      m2xx        = "ProjectFolders2xx"
      route       = "/api/v1/me/project-folders"
      description = "PUT"
      share_text  = "More than half of the writes"
      # Strict >0.5: a two-writer race hour (UI rebase-and-retry = 1 412 + 1 200 per race) is
      # at most 0.5 and must not fire; 6/11 or 5/9 must. 3+ writers can exceed 0.5 and page.
      threshold           = 0.5
      comparison_operator = "GreaterThanThreshold"
    }
    task_mutations = {
      m412        = "TaskMutation412"
      m2xx        = "TaskMutation2xx"
      route       = "PATCH /tasks/<ident>, POST /tasks/<ident>/complete|release|status"
      description = "If-Match task mutation routes"
      share_text  = "At least three quarters of the writes"
      # Keeps 0.75: the denominator includes If-Match-less writes (see header).
      threshold           = 0.75
      comparison_operator = "GreaterThanOrEqualToThreshold"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "etag" {
  for_each = local.etag_filters

  name           = "${local.name_prefix}-etag-${replace(each.key, "_", "-")}"
  log_group_name = aws_cloudwatch_log_group.apigw_access.name
  pattern        = each.value.pattern

  metric_transformation {
    name      = each.value.metric
    namespace = local.etag_metric_namespace
    value     = "1"
    unit      = "Count"
    # No `default_value`: publish only when a line matches (see lock_alarms.tf).
  }
}

resource "aws_cloudwatch_metric_alarm" "etag_412_share" {
  for_each = local.etag_alarms

  alarm_name = "${local.name_prefix}-etag-412-${replace(each.key, "_", "-")}"
  alarm_description = join(" ", [
    "${each.value.share_text} to the ${each.value.description} ${each.value.route} in the last hour",
    "returned 412 Precondition Failed (with at least 3 of them). A few 412s are normal optimistic-lock",
    "conflicts between racing writers; nearly all writes failing means ETag/If-Match handling regressed",
    "(6496d010: Cloudflare weakened the response ETag to W/\"v<n>\" and the client echoed it back in If-Match).",
    "Look FIRST at app/helpers.py expected_version_from_request (shared by both route groups), then",
    "app/blueprints/me.py / app/blueprints/tasks.py; filter the access-log group on status 412 for the path.",
  ])

  evaluation_periods  = 1
  threshold           = each.value.threshold
  comparison_operator = each.value.comparison_operator

  # 412 share of (412 + 2xx), 0 when fewer than 3 412s in the period (guard).
  # FILL(...,0): the metrics publish only on a match, so a quiet hour has no datapoint.
  metric_query {
    id          = "share"
    expression  = "IF(FILL(m412, 0) >= 3, FILL(m412, 0) / (FILL(m412, 0) + FILL(m2xx, 0)), 0)"
    label       = "412 share of 412+2xx"
    return_data = true
  }

  metric_query {
    id = "m412"
    metric {
      namespace   = local.etag_metric_namespace
      metric_name = each.value.m412
      period      = 3600
      stat        = "Sum"
    }
  }

  metric_query {
    id = "m2xx"
    metric {
      namespace   = local.etag_metric_namespace
      metric_name = each.value.m2xx
      period      = 3600
      stat        = "Sum"
    }
  }

  treat_missing_data = "notBreaching"

  # Cost-alerts topic; the publish grant lives in aws_sns_topic_policy.cost_alerts
  # (budgets.tf). See lock_alarms.tf for the verified-delivery caveats. No ok_actions.
  alarm_actions = [aws_sns_topic.cost_alerts.arn]

  depends_on = [aws_sns_topic_policy.cost_alerts, aws_cloudwatch_log_metric_filter.etag]

  tags = local.tags
}
