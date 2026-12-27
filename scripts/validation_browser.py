"""Identify the headless browser started for a private desktop verification."""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path


def browser_sources(root):
    source = root/'scripts/validation_browser.py'
    assert source.samefile(__file__)
    return {source.name: hashlib.sha256(source.read_bytes()).hexdigest()}


def direct_children(pid):
    children = set()
    for task in Path('/proc', str(pid), 'task').iterdir():
        try:
            children.update(map(int, (task/'children').read_text().split()))
        except FileNotFoundError:
            continue
    return children


@contextmanager
def browser_driver(sync_playwright):
    owner = os.getpid()
    existing = direct_children(owner)
    with sync_playwright() as driver:
        driver_pid, = direct_children(owner) - existing
        yield driver, driver_pid


@contextmanager
def headless_browser(driver, driver_pid, home, kind, executable):
    home.mkdir(mode=0o700)
    environment = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home/'config'),
                       XDG_CACHE_HOME=str(home/'cache'), XDG_DATA_HOME=str(home/'data'))
    prior = direct_children(driver_pid)
    if kind == 'chromium':
        browser = driver.chromium.launch(executable_path=executable, chromium_sandbox=True,
                                         args=['--disable-gpu', '--disable-background-networking'], env=environment)
    elif kind == 'firefox':
        browser = driver.firefox.launch(executable_path=executable, env=environment)
    else:
        raise ValueError('Unsupported headless browser')
    with closing(browser):
        # A launcher script can exec another binary. Measure the new running child.
        browser_pid, = direct_children(driver_pid) - prior
        assert browser.browser_type.name == kind
        with Path('/proc', str(browser_pid), 'exe').open('rb') as binary:
            digest = hashlib.file_digest(binary, 'sha256').hexdigest()
        yield browser, digest
