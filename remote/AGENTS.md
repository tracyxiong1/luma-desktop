## Code Review Rules

- Trace viewer input to the receiving application. Flag dropped or duplicated input, stuck keys or drags, and any path that turns a preview into control without consent.
- Check refusal, revocation, lock, tab closure and reconnect. A former viewer must lose both input and any revoked preview. A new connection needs fresh authority.
- Check keyboard focus and visible recovery controls at 390 px and across 1× and 2× displays. Explain the user action and observed failure with synthetic data. Keep private frames, connection links and clipboard data out of reports.
