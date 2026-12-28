# Reporting a security issue

Please keep the details private. If the repository offers **Security →
Report a vulnerability**, use [GitHub's private reporting form](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).
If that option is unavailable, ask a maintainer for a private contact channel.
An issue requesting contact should contain only that request. Wait for a
private channel before sending a description, attachments or reproduction steps.

Include the commit or bundle version, platform, session mode, enabled options
and the effect you observed. For example, say whether a lock, reconnect or
permission change was involved. Use synthetic data and indicate which
application or viewer should have had access.

Keep session URLs, tokens, passwords, cookies, profiles, full logs, recordings,
clipboard contents and personal files out of reports. A screenshot can include
an address bar or an unrelated window. Prefer a short redacted description.

## Preview scope

Luma is under active development. There is no stable support window yet.
Identify the affected revision even if it is an older build. When reporting
an issue with a bundled dependency, include its version if known.

For testing, use an isolated session with a fresh profile and disposable
documents. Keep the remote viewer on the local machine or use a private SSH
tunnel. The generated viewer link contains credentials. Stop the launcher
when finished. Closing the viewer can leave the desktop running.
