## Code Review Rules

- For seat, lock or focus changes, trace held keys and buttons through handoff, cancellation, disconnect and unlock. Explain how any unexpected input reaches a window.
- For output changes, check that presented frames, pointer coordinates and window hit testing agree during resize and scale changes.
- Treat changes to existing Wayland request or event ordering as a compatibility regression. Require a focused test for an externally visible behavior change.
