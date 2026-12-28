"""Session proxy defaults and per-process desktop compatibility."""

PROXY_NAMES = ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')


def proxy_environment(source):
    """Copy only the standard proxy variables, preserving explicit empty values."""
    proxies = {}
    for name in PROXY_NAMES:
        upper = name.upper()
        if upper in source:
            proxies[upper] = source[upper]
            # Some clients only read lower case. A CGI HTTP_PROXY may come
            # from a request header, so never promote it to http_proxy.
            if name != 'http_proxy' or 'REQUEST_METHOD' not in source:
                proxies[name] = source[upper]
        if name in source:
            proxies[name] = source[name]
    return proxies


def application_environment(session, entry, executable, *, browser_gtk):
    """Keep the GTK experiment local to the installed browser executable."""
    environment = dict(session)
    if (browser_gtk and session.get('XDG_CURRENT_DESKTOP') == 'Luma'
            and entry.public().get('system_browser_launcher')
            and executable == entry.command.split()[0]):
        # Chromium selects GTK for both hints. GNOME's GSettings can select
        # direct networking ahead of the session's proxy environment.
        environment['XDG_CURRENT_DESKTOP'] = (
            'Luma:XFCE' if proxy_environment(session) else 'Luma:GNOME')
    return environment
