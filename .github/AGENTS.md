## Code Review Rules

- Flag a path that can make a code PR pass `baseline` without the selected portable and desktop checks. Only documentation-only changes may skip both. Check renames, cancellations, stale reports and new commits on a reviewed PR.
- Flag new write permissions, private runners, credentials or unbounded logs available to fork code. Repository administration belongs in trusted local setup.
- Keep the owner’s review exception separate from mandatory checks. Show which contributor and event would be affected by a proposed change.
