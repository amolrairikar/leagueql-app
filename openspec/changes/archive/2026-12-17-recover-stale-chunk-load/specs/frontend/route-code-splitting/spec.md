## ADDED Requirements

### Requirement: Reload once to recover from a failed page load
When code loaded on demand fails to load while the browser is online, the app SHALL reload the
current URL automatically, and SHALL NOT reload automatically more than once within 60 seconds in
the same tab.

#### Scenario: Stale tab recovers after a deployment
- **WHEN** a user with a tab opened before a deployment navigates to a page whose old code no
  longer exists
- **THEN** the app reloads at that page's URL and the page renders from the current deployment

#### Scenario: Failure persists after the reload
- **WHEN** page code fails to load again within 60 seconds of an automatic reload
- **THEN** the app does not reload and shows the error fallback

#### Scenario: A later deployment in the same tab
- **WHEN** page code fails to load more than 60 seconds after the last automatic reload
- **THEN** the app reloads again

#### Scenario: Offline
- **WHEN** page code fails to load while the browser reports it is offline
- **THEN** the app does not reload

#### Scenario: Reload history cannot be stored
- **WHEN** page code fails to load and the browser does not allow the app to record the reload
- **THEN** the app does not reload automatically

## MODIFIED Requirements

### Requirement: Surface a failed page load
If a route's code fails to load and the app does not reload automatically, the app SHALL show an
error fallback rather than a blank screen, and SHALL recover when the user navigates to another
route. While the browser is online the fallback SHALL say that a new version is available, offer a
Reload button and omit the raw error message. While offline it SHALL be the error boundary's
generic fallback with its retry control.

#### Scenario: Chunk load fails
- **WHEN** a route's page code fails to load, the browser is online and no automatic reload is
  allowed
- **THEN** the fallback shows "A new version is available" and a Reload button, and no raw error
  message

#### Scenario: User reloads from the fallback
- **WHEN** the user presses Reload on that fallback
- **THEN** the current page is reloaded

#### Scenario: Chunk load fails while offline
- **WHEN** a route's page code fails to load while the browser is offline
- **THEN** the generic error fallback with its retry control is shown

#### Scenario: Other errors are unchanged
- **WHEN** a page throws an error unrelated to loading its code
- **THEN** the generic error fallback shows the error message and its retry control

#### Scenario: Recover by navigating
- **WHEN** the error fallback is shown for a failed in-app page and the user navigates to a
  different in-app route
- **THEN** the error state clears and the new page loads
