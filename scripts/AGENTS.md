## Code Review Rules

- Trace collaboration commands through live session, focus and ownership changes. A stale target must not edit a new window, and a reconnect must not replay commands.
- Flag verifiers that can pass after an omitted scenario, a failed assertion, a stale result or a retry that hides the first failure. Keep private diagnostics out of public artifacts.
- Check that release validation uses the intended revision in an isolated store. Upgrading or rolling back must preserve existing sessions and user documents.
