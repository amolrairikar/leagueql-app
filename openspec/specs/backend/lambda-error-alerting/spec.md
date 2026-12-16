# lambda-error-alerting Specification

## Purpose
Defines how Lambda execution errors across the platform raise an alert to the shared alerts topic, so operators learn about failed background and API jobs without per-function alarm sprawl.

## Requirements

### Requirement: Account-wide Lambda error alarm
In prod us-east-1, a single CloudWatch alarm on the account-wide Lambda `Errors` metric SHALL notify the shared alerts topic when any Lambda function in the region reports at least one error in a five-minute window, and again when it returns to OK.

#### Scenario: Background Lambda fails
- **WHEN** any background Lambda (onboarder, processor, league-refresh, league-reaper, sleeper-player-metadata) errors at least once in a five-minute period
- **THEN** the alarm enters ALARM and publishes to the shared alerts topic, which the Discord notifier forwards

#### Scenario: Errors stop
- **WHEN** a subsequent five-minute period has no Lambda errors
- **THEN** the alarm returns to OK and publishes the OK notification to the shared alerts topic

#### Scenario: No invocations
- **WHEN** no Lambda emits the `Errors` metric for a period
- **THEN** the alarm treats missing data as not breaching and stays OK

### Requirement: Dedicated API error alarms retained
The API Lambda in each region SHALL keep its own per-function error alarm so user-facing failures are alerted by name, independent of the account-wide alarm.

#### Scenario: API Lambda errors
- **WHEN** the API Lambda in east or west errors at least once in a five-minute period
- **THEN** its dedicated `leagueql-api-prod-<region>-errors` alarm fires to the shared alerts topic
