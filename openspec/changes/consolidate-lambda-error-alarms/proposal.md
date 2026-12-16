# Proposal

## Why

The account carries 13 CloudWatch alarms (11 in us-east-1, 2 in us-west-2) against a 10-alarm free tier, costing roughly $0.20/month. Five of them are near-identical per-function `Errors` alarms for background Lambdas that all route to the same SNS topic and the same Discord channel. Consolidating them removes the billable overage.

## What Changes

- Replace the five prod us-east-1 per-function Lambda `Errors` alarms (onboarder, processor, league-refresh, league-reaper, sleeper-player-metadata) with **one** alarm on the dimensionless `AWS/Lambda` `Errors` metric (all functions in the account and region).
- Keep unchanged: API Lambda error alarms (east + west), API Gateway 5xx alarms (east + west), both DLQ depth alarms, both DynamoDB spike alarms, and the ECS task-failure EventBridge rules.
- Net alarm count: 13 → 9.
- Accepted trade-offs: dev Lambda errors (same account and region) also trip the alarm; the alert identifies the region, not the function; `discord-notifier` and `admin-report` errors are newly covered.

## Capabilities

### New Capabilities
- `backend/lambda-error-alerting`: how Lambda failures across the platform raise an alert to the shared alerts topic.

### Modified Capabilities
<!-- None: existing specs only say "the error alarm fires", which remains true. -->

## Impact

- `infrastructure/regional/main.tf`: remove five `aws_cloudwatch_metric_alarm` resources, add one.
- No application code, API, or data-model changes. No frontend impact.
- Terraform apply destroys five alarms and creates one in prod us-east-1; alerts for background failures keep flowing through SNS → Discord notifier.
