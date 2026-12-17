# Spec Delta

## ADDED Requirements

### Requirement: Ride out transient write throttling
The processor SHALL retry DynamoDB requests rejected for throttling, with backoff, well beyond the default three attempts, so that temporary throttling does not fail the job.

#### Scenario: Temporary throttling during onboarding
- **WHEN** a write of precomputed views is throttled several times in a row and then accepted
- **THEN** processing completes and the job is marked completed

#### Scenario: Persistent throttling
- **WHEN** a write is still throttled after all retry attempts
- **THEN** processing fails and the job is marked failed
