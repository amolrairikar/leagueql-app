# Design

## Context

Alarms are defined in `infrastructure/regional/main.tf`, gated on `local.region == "east" && var.environment == "prod"`, all publishing to `aws_sns_topic.lambda_alerts`. Alarm count is billed account-wide with a 10-alarm free tier; metric-math alarms are billed per referenced metric, so merging via math saves nothing. See proposal.md for motivation.

## Goals / Non-Goals

**Goals:**
- Get total alarms to ≤10 with the least loss of alert fidelity.

**Non-Goals:**
- Changing DLQ, DynamoDB, API Gateway, or API Lambda alarms.
- Filtering dev functions out of the alarm (CloudWatch offers no way on the dimensionless metric).

## Decisions

- **Dimensionless `AWS/Lambda Errors`, Sum ≥ 1, 300s, 1 period, `notBreaching`**: mirrors the existing per-function alarms exactly, only dropping the `FunctionName` dimension. Alternative: metric-math sum over five function metrics, rejected since it is billed per metric and saves nothing.
- **Keep API alarms separate**: user-facing, region-specific, and named; the extra duplicate notification on API errors is acceptable.
- **Resource name** `lambda_errors_all` (alarm `leagueql-lambda-errors-${environment}-east`), `count` gated like its predecessors.

## Risks / Trade-offs

- [Dev Lambda errors page the prod channel] → Accepted; dev errors are infrequent. Revisit with per-function alarms if noisy.
- [Alert doesn't name the function] → Use Better Stack traces / the Lambda log groups to locate it; alarm description says so.
- [Newly covers `discord-notifier`, `admin-report`] → Treated as a benefit.
- [Brief gap during apply while old alarms are destroyed and the new one is created] → Negligible; Terraform creates and destroys in one apply.
