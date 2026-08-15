# budgets.tf
# Cost guardrails — load-bearing. This service MUST stay cheap and surface any
# surprise spend loudly.
#
#   1. SNS topic + email subscription for all cost alerts.
#   2. AWS Budgets monthly cost budget at var.budget_monthly_usd, alerting at
#      80% and 100% of FORECASTed spend (forecast, so we hear about it before
#      the money is gone).
#   3. AWS Cost Anomaly Detection monitor (whole account, by service) + a daily
#      subscription that pushes anomalies to the same SNS topic.
#
# NOTE: Budgets + Cost Anomaly Detection are global/us-east-1-scoped services.
# Cost data is only available in us-east-1; keep this stack there (default).

# --- SNS topic for cost alerts ------------------------------------------------
resource "aws_sns_topic" "cost_alerts" {
  name = "${local.name_prefix}-cost-alerts"
}

resource "aws_sns_topic_subscription" "cost_alerts_email" {
  topic_arn = aws_sns_topic.cost_alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# Allow AWS Budgets, Cost Explorer (anomaly detection) and CloudWatch alarms to
# publish to the topic.
#
# This document REPLACES the SNS default access policy — there is no
# account-owner fallback statement — so any principal that needs to publish here
# must be granted explicitly. A service that is not listed below has its publish
# DENIED, and (for an alarm action) the failure is silent: the alarm still shows
# ALARM in the console while the notification is dropped.
data "aws_iam_policy_document" "cost_alerts_publish" {
  statement {
    sid     = "AllowBudgetsPublish"
    effect  = "Allow"
    actions = ["SNS:Publish"]

    principals {
      type        = "Service"
      identifiers = ["budgets.amazonaws.com"]
    }

    resources = [aws_sns_topic.cost_alerts.arn]
  }

  statement {
    sid     = "AllowCostAnomalyPublish"
    effect  = "Allow"
    actions = ["SNS:Publish"]

    principals {
      type        = "Service"
      identifiers = ["costalerts.amazonaws.com"]
    }

    resources = [aws_sns_topic.cost_alerts.arn]
  }

  # CloudWatch alarm actions. Required by aws_cloudwatch_metric_alarm.lock_anomalies
  # (lock_alarms.tf), which reuses this topic rather than standing up a second
  # topic + a second email subscription the owner would have to confirm. Without
  # this statement that alarm's notification is denied and silently dropped.
  #
  # SCOPED to this account, because this topic's ARN is PUBLIC-DERIVABLE and so
  # confers no obscurity whatsoever: github.com/dodgymike/spec-keeper is a public
  # repo, CLAUDE.md on origin/main names both the account and the region, and the
  # topic name is "${local.name_prefix}-cost-alerts" — local.name_prefix is at
  # variables.tf:55 and the name is at line 17 of this file. The ARN reconstructs
  # from the repository's own contents with zero reconnaissance.
  #
  # Unscoped, a grant to cloudwatch.amazonaws.com is therefore exploitable by any
  # party holding nothing but an AWS account: create an eu-west-1 alarm in THEIR
  # account with alarm_actions pointing at this topic, then call set-alarm-state
  # to push attacker-chosen AlarmName / AlarmDescription / NewStateReason text
  # (~1KB) at the owner — free, instant, requiring no real metric, and arriving
  # from genuine SNS infrastructure that passes SPF/DKIM/DMARC into an inbox
  # trained to trust this topic. That is a phishing channel first and alarm
  # fatigue second; the fatigue path reconstructs the exact "looked monitored and
  # was not" failure this grant was added to FIX, disguised as the owner's own
  # decision to mute a noisy topic.
  #
  # aws:SourceAccount, NOT aws:SourceArn, deliberately. SourceArn would need an
  # edit for every new alarm that targets this topic, and a forgotten edit fails
  # SILENTLY — publish denied, notification dropped, alarm still showing ALARM in
  # the console — which is precisely the trap this statement exists to close.
  # Account scope needs no per-alarm edit and still excludes every third-party
  # account, which is the actual threat here.
  #
  # The two statements ABOVE are NOT yet scoped, and that is not an endorsement of
  # leaving them so. They are genuinely lower-consequence — Budgets and Cost
  # Anomaly fire off this account's own billing state with templated content and
  # cannot be triggered on demand by an outsider — whereas this statement is the
  # only one with an instant, free, arbitrary-text trigger. Narrowing them risks
  # silently breaking COST alerting, which (unlike an alarm) cannot be
  # force-triggered to confirm. They need their own change with its own
  # verification; do not assume this one covered them.
  statement {
    sid     = "AllowCloudWatchAlarmPublish"
    effect  = "Allow"
    actions = ["SNS:Publish"]

    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }

    resources = [aws_sns_topic.cost_alerts.arn]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "cost_alerts" {
  arn    = aws_sns_topic.cost_alerts.arn
  policy = data.aws_iam_policy_document.cost_alerts_publish.json
}

# --- Monthly cost budget ------------------------------------------------------
resource "aws_budgets_budget" "monthly" {
  name         = "${local.name_prefix}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_monthly_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # Scope the budget to spec-server spend ONLY, not the whole shared account.
  # `project` is an Active cost-allocation tag account-wide, so no extra Billing
  # activation is needed. Format is "user:<tagkey>$<tagvalue>".
  cost_filter {
    name   = "TagKeyValue"
    values = ["user:project$spec-server"]
  }

  # Alert at 80% of the FORECAST for the month.
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_sns_topic_arns  = [aws_sns_topic.cost_alerts.arn]
    subscriber_email_addresses = [var.alert_email]
  }

  # Alert at 100% of the FORECAST for the month.
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_sns_topic_arns  = [aws_sns_topic.cost_alerts.arn]
    subscriber_email_addresses = [var.alert_email]
  }
}

# --- Cost Anomaly Detection ---------------------------------------------------
# Cost Explorer / Cost Anomaly Detection is a us-east-1-only API, so these
# resources are pinned to the us_east_1 aliased provider regardless of the
# stack's primary region (var.aws_region), which may be e.g. eu-west-1.
# Gated off by default: AWS caps dimensional anomaly monitors per account, and
# this account may already have one (e.g. from another stack). The Budget above
# already provides cost alerting; enable this only where a free monitor slot
# exists (set enable_cost_anomaly = true).
resource "aws_ce_anomaly_monitor" "service" {
  count             = var.enable_cost_anomaly ? 1 : 0
  provider          = aws.us_east_1
  name              = "${local.name_prefix}-anomaly-monitor"
  monitor_type      = "DIMENSIONAL"
  monitor_dimension = "SERVICE"
}

resource "aws_ce_anomaly_subscription" "daily" {
  count     = var.enable_cost_anomaly ? 1 : 0
  provider  = aws.us_east_1
  name      = "${local.name_prefix}-anomaly-sub"
  frequency = "DAILY"

  monitor_arn_list = [aws_ce_anomaly_monitor.service[0].arn]

  subscriber {
    type    = "SNS"
    address = aws_sns_topic.cost_alerts.arn
  }

  # Only alert on anomalies whose total impact clears this small USD threshold,
  # so day-to-day noise stays quiet on a pennies-scale service.
  threshold_expression {
    dimension {
      key           = "ANOMALY_TOTAL_IMPACT_ABSOLUTE"
      match_options = ["GREATER_THAN_OR_EQUAL"]
      values        = ["5"]
    }
  }

  depends_on = [aws_sns_topic_policy.cost_alerts]
}
