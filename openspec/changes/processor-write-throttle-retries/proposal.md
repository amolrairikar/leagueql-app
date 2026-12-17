# Proposal

## Why

A full-history onboard writes several thousand write units to one `LEAGUE#{id}` partition in seconds, past DynamoDB's per-partition limit. In prod, two first-time Yahoo onboards exhausted the default 3 attempts and were marked failed; Lambda's retries rewrote everything and failed the same way.

## What Changes

- The processor retries throttled DynamoDB requests longer and adapts its request rate, so a temporary throttle no longer fails the job.

## Capabilities

### New Capabilities

### Modified Capabilities
- `backend/data-processing-pipeline`: processing rides out transient DynamoDB write throttling.

## Impact

`src/processor/handler.py` (its DynamoDB clients only). The shared `RETRY_CONFIG`, table schema, infrastructure and APIs are unchanged. A throttled run takes longer, within the 300s Lambda timeout.
