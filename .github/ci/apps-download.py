"""Fetch only this shard's verified vendor packages. Never install them on the runner."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile


def browser_download(name, target):
    # These sites distribute Linux packages through a web download button.
    # Use a disposable browser context. Never visit a sign-in or accept terms.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel='chrome', chromium_sandbox=True)
        try:
            page = browser.new_page(accept_downloads=True, viewport={'width': 1600, 'height': 960})
            page.set_default_timeout(60000)
            print(f'Loading official download page for {name}', flush=True)
            if name == 'wps-office':
                page.goto('https://linux.wps.cn/', wait_until='domcontentloaded')
                page.locator('#banner_btn').click()
                button = page.locator('.pop a[onclick*=".deb"]').first
            else:
                page.goto('https://im.qq.com/linuxqq/index.shtml', wait_until='domcontentloaded')
                # The x86-64 package formats are shown only while the menu is open.
                page.get_by_text('X86 版下载', exact=True).filter(visible=True).first.hover()
                button = page.get_by_text('deb', exact=True).filter(visible=True).first
            button.wait_for(state='visible')
            print(f'Requesting {name} from the Linux package selector', flush=True)
            with page.expect_download(timeout=60000) as download:
                button.click()
            download.value.save_as(target)
        finally:
            browser.close()


def download(name, expected, url, folder):
    with tempfile.TemporaryDirectory(dir=folder) as work:
        archive = Path(work) / 'download.deb'
        result = subprocess.run(['curl', '-fsSL', '--proto', '=https', '--retry', '2', '--max-time', '360',
                                 '--retry-max-time', '420', '--max-filesize', '800000000', '-o', archive, url])
        if result.returncode and name in ('wps-office', 'linuxqq'):
            archive.unlink(missing_ok=True)
            browser_download(name, archive)
        else:
            result.check_returncode()
        with archive.open('rb') as data:
            if hashlib.file_digest(data, 'sha256').hexdigest() != expected:
                raise ValueError('Unexpected vendor archive')
        if subprocess.check_output(['dpkg-deb', '-f', archive, 'Package'], text=True).strip() != name:
            raise ValueError('Unexpected package name')
        archive.replace(folder / (name + '.deb'))


def main(folder):
    packages = set(sys.stdin.read().splitlines())
    vendors = Path(__file__).with_name('apps-vendors.txt').read_text().splitlines()
    missing = []
    for line in vendors:
        name, digest, url = line.split()
        if name not in packages:
            continue
        packages.remove(name)
        try:
            download(name, digest, url, folder)
        except Exception as exc:
            # Continue testing other apps, but keep missing binaries red.
            print(f'::warning::Cannot prepare {name} ({type(exc).__name__})', flush=True)
            missing.append(name)
        else:
            print(f'Verified {name} {digest}', flush=True)
    (folder / 'unavailable').write_text(''.join(name + '\n' for name in missing))
    (folder / 'packages').write_text(''.join(name + '\n' for name in sorted(packages)))


if __name__ == '__main__':
    main(Path(sys.argv[1]))
