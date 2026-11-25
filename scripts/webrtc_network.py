"""Run the browser on a separate private link with a loopback HTTP forward."""

import asyncio
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import select
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


ADDRESS = '198.18.0.1'
BROWSER_ADDRESS = '198.18.0.2'
DESKTOP_INTERFACE = 'luma-media'
BROWSER_INTERFACE = 'luma-peer'
TURN_DESKTOP = '198.18.0.2'
TURN_BROWSER = '198.18.0.6'
TURN_BROWSER_NAME = 'luma-relay.test'
TURN_CLIENT = '198.18.0.5'
TURN_LISTENER_PORT = 34780
TURN_TLS_PORT = 53490
TURN_PORTS = (55000, 55099)


def make_turn_certificate(output, browser_host):
    ca = output / 'turn-ca.pem'
    ca_key = output / 'turn-ca.key'
    cert = output / 'turn-server.pem'
    key = output / 'turn-server.key'
    request = output / 'turn-server.csr'
    extensions = output / 'turn-cert.conf'
    browser_san = f'IP:{TURN_BROWSER}' if browser_host == TURN_BROWSER else f'DNS:{browser_host}'
    extensions.write_text(f'subjectAltName=IP:{TURN_DESKTOP},{browser_san}\n'
                          'extendedKeyUsage=serverAuth\nkeyUsage=digitalSignature,keyEncipherment\n')
    with (output / 'turn-certificate.log').open('wb') as log:
        for command in (
            ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=Luma TURN Test CA',
             '-addext', 'basicConstraints=critical,CA:TRUE', '-keyout', ca_key, '-out', ca],
            ['req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=Luma Test Relay',
             '-keyout', key, '-out', request],
            ['x509', '-req', '-in', request, '-CA', ca, '-CAkey', ca_key, '-CAcreateserial',
             '-days', '1', '-extfile', extensions, '-out', cert],
        ):
            subprocess.run(['openssl', *command], check=True, stdout=log, stderr=subprocess.STDOUT)
    return ca


def install_turn_test_ca(output, store):
    store.mkdir(mode=0o700, parents=True)
    db = ['certutil', '-d', f'sql:{store}']
    subprocess.run([*db, '-N', '--empty-password'], check=True)
    subprocess.run([*db, '-A', '-t', 'C,,', '-n', 'Luma TURN Test CA', '-i', output / 'turn-ca.pem'], check=True)


def turn_test_config(output, transport='udp', *, browser_dns=False):
    path = output / 'turn.json'
    port = TURN_TLS_PORT if transport == 'tls' else TURN_LISTENER_PORT
    browser_host = TURN_BROWSER_NAME if browser_dns and transport == 'tls' else TURN_BROWSER
    content = {'address': TURN_DESKTOP, 'ports': TURN_PORTS, 'secret': secrets.token_urlsafe(32),
               'desktop': f'{TURN_DESKTOP}:{port}', 'browser': f'{browser_host}:{port}', 'transport': transport}
    if transport == 'tls':
        content['desktop_ca'] = str(make_turn_certificate(output, browser_host))
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
        json.dump(content, stream)
    return path


def shape_link(interface, rate, prefix=()):
    subprocess.run([*prefix, 'tc', 'qdisc', 'add', 'dev', interface, 'root', 'netem',
                    'delay', '20ms', 'loss', '1%', 'rate', f'{rate}kbit'], check=True)


def queue_stats(interface, prefix=()):
    result = subprocess.run([*prefix, 'tc', '-s', '-j', 'qdisc', 'show', 'dev', interface],
                            capture_output=True, text=True, check=False)
    return json.loads(result.stdout) if result.returncode == 0 else None


@contextmanager
def interrupted_media_link():
    subprocess.run(['ip', 'link', 'set', DESKTOP_INTERFACE, 'down'], check=True)
    try:
        yield
    finally:
        subprocess.run(['ip', 'link', 'set', DESKTOP_INTERFACE, 'up'], check=True)


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@contextmanager
def relay_process(command, log):
    with log.open('wb') as diagnostics:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=diagnostics, text=True)
        try:
            yield process
        finally:
            stop_process(process)
            process.stdin.close()
            process.stdout.close()


def relay_ready(process, expected):
    if (not select.select([process.stdout], [], [], 5)[0]
            or process.stdout.readline().strip() != expected):
        raise RuntimeError(f'HTTP forwarding process did not signal {expected}')


def ip_run(*arguments, prefix=()):
    subprocess.run([*prefix, 'ip', *arguments], check=True)


def configure_link(interface, address, prefix):
    ip_run('addr', 'add', f'{address}/30', 'dev', interface, prefix=prefix)
    ip_run('link', 'set', interface, 'up', prefix=prefix)


def turn_network(stack, output, browser, prefix, fixture, test_config):
    daemon = fixture / 'usr/bin/turnserver'
    env = dict(os.environ, LD_LIBRARY_PATH=str(fixture / 'usr/lib/x86_64-linux-gnu'))
    hold = stack.enter_context(relay_process(
        ['unshare', '--net', sys.executable, '-c', 'import sys; print("namespace", flush=True); sys.stdin.read()'],
        output / 'turn-namespace.log'))
    relay_ready(hold, 'namespace')
    relay = ['nsenter', '-t', str(hold.pid), '-n']
    assert len({os.readlink(f'/proc/{pid}/ns/net') for pid in (os.getpid(), browser.pid, hold.pid)}) == 3
    ip_run('route', 'del', 'default', 'dev', DESKTOP_INTERFACE)
    ip_run('link', 'set', BROWSER_INTERFACE, 'netns', str(hold.pid))
    ip_run('link', 'add', 'luma-turn', 'type', 'veth', 'peer', 'name', 'luma-browser')
    ip_run('link', 'set', 'luma-turn', 'netns', str(hold.pid))
    ip_run('link', 'set', 'luma-browser', 'netns', str(browser.pid))
    ip_run('link', 'set', 'lo', 'up', prefix=relay)
    configure_link(BROWSER_INTERFACE, TURN_DESKTOP, relay)
    configure_link('luma-turn', TURN_BROWSER, relay)
    configure_link('luma-browser', TURN_CLIENT, prefix)
    # Gecko needs a default route when choosing an interface for relay-only ICE.
    # Keep the desktop explicitly unreachable from the browser namespace.
    ip_run('route', 'add', 'unreachable', f'{ADDRESS}/32', prefix=prefix)
    ip_run('route', 'add', 'default', 'via', TURN_BROWSER, prefix=prefix)
    for source, target in (((), TURN_CLIENT), (prefix, ADDRESS)):
        result = subprocess.run([*source, 'ip', 'route', 'get', target], capture_output=True)
        assert result.returncode != 0, f'Unexpected direct route to {target}'
    settings = json.loads(test_config.read_text())
    transport = settings['transport']
    tls = transport == 'tls'
    port = TURN_TLS_PORT if tls else TURN_LISTENER_PORT
    config = output / 'coturn.conf'
    fields = [
        f'listening-ip={TURN_DESKTOP}', f'listening-ip={TURN_BROWSER}', f'relay-ip={TURN_DESKTOP}',
        f'listening-port={TURN_LISTENER_PORT}', f'min-port={TURN_PORTS[0]}', f'max-port={TURN_PORTS[1]}',
        'realm=luma-test.invalid', 'use-auth-secret', f'static-auth-secret={settings["secret"]}',
        'no-dtls', 'no-cli', 'no-tcp-relay', 'relay-threads=1', 'user-quota=4', 'verbose',
        f'userdb={output / "coturn.db"}', f'pidfile={output / "coturn.pid"}', 'log-file=stdout',
    ]
    if transport != 'tcp':
        fields.append('no-tcp')
    if transport != 'udp':
        fields.append('no-udp')
    if tls:
        fields.extend((f'tls-listening-port={TURN_TLS_PORT}', f'cert={output / "turn-server.pem"}',
                       f'pkey={output / "turn-server.key"}'))
    else:
        fields.append('no-tls')
    with os.fdopen(os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
        stream.write('\n'.join(fields) + '\n')
    log = stack.enter_context((output / 'coturn.log').open('wb'))
    daemon_process = subprocess.Popen([*relay, daemon, '-c', config], env=env,
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(stop_process, daemon_process)
    for _ in range(40):
        if daemon_process.poll() is not None:
            break
        family = '-Hlun' if transport == 'udp' else '-Hltn'
        sockets = subprocess.check_output([*relay, 'ss', family, f'sport = :{port}'], text=True)
        if all(f'{address}:{port}' in sockets for address in (TURN_DESKTOP, TURN_BROWSER)):
            if transport != 'udp':
                assert not subprocess.check_output([*relay, 'ss', '-Hlun', f'sport = :{port}'], text=True).strip()
            return 'luma-browser'
        time.sleep(.1)
    raise RuntimeError('Private coturn listeners did not start; see coturn.log')


@contextmanager
def browser_network(link, output, executable, turn_fixture=None, turn_config=None):
    port = str(urlsplit(link).port)
    rate = os.environ.get('LUMA_WEBRTC_TEST_RATE_KBIT')
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='luma-webrtc-')))
        tunnel = str(directory / 'http.sock')
        command = [sys.executable, str(Path(__file__).resolve())]
        desktop = stack.enter_context(relay_process([*command, 'desktop', tunnel, port],
                                                    output / 'desktop-forward.log'))
        relay_ready(desktop, 'listening')
        hostname = json.loads(turn_config.read_text())['browser'].split(':')[0] if turn_config else None
        browser_command = ['unshare', '--net']
        mount_args = []
        if hostname == TURN_BROWSER_NAME:
            hosts = directory / 'hosts'
            hosts.write_text(f'127.0.0.1 localhost\n::1 localhost\n{TURN_BROWSER} {hostname}\n')
            nscd = directory / 'empty-nscd'
            nscd.mkdir()
            browser_command.extend(('--mount', '--propagation', 'private'))
            mount_args = [hosts, nscd]
        peer = stack.enter_context(relay_process([*browser_command, *command, 'browser', tunnel, port, *mount_args],
                                                 output / 'browser-forward.log'))
        relay_ready(peer, 'namespace')
        desktop_ns = os.readlink('/proc/self/ns/net')
        peer_ns = os.readlink(f'/proc/{peer.pid}/ns/net')
        assert peer_ns != desktop_ns
        prefix = ['nsenter', '-t', str(peer.pid), '-n']
        ip_run('link', 'set', 'lo', 'up', prefix=prefix)
        interface, client_address = BROWSER_INTERFACE, BROWSER_ADDRESS
        if turn_fixture:
            interface = turn_network(stack, output, peer, prefix, turn_fixture, turn_config)
            client_address = TURN_CLIENT
        else:
            ip_run('link', 'set', BROWSER_INTERFACE, 'netns', str(peer.pid))
            configure_link(BROWSER_INTERFACE, BROWSER_ADDRESS, prefix)
            ip_run('route', 'add', 'default', 'dev', BROWSER_INTERFACE, prefix=prefix)
        if rate:
            shape_link(interface, rate, prefix)
        if mount_args:
            prefix.append('-m')
            resolved = subprocess.check_output([*prefix, 'getent', 'ahostsv4', hostname], text=True)
            assert {line.split()[0] for line in resolved.splitlines()} == {TURN_BROWSER}
        peer.stdin.write('listen\n')
        peer.stdin.flush()
        relay_ready(peer, 'listening')
        launcher = output / 'browser-peer'
        pid_file = output / 'browser-peer.pid'
        # nsenter keeps the launcher's PID when entering only a network namespace.
        launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$$" > ' + shlex.quote(str(pid_file))
                            + '\nexec ' + shlex.join([*prefix, str(executable)]) + ' "$@"\n')
        launcher.chmod(0o700)
        report = {'desktop': ADDRESS, 'browser': client_address, 'separate_namespaces': True,
                  'http_forwarded_between_loopbacks': True}
        if turn_fixture:
            report.update(turn_relay=TURN_DESKTOP, direct_route=False, network_namespaces=3)
        if mount_args:
            report['browser_turn_dns'] = {'name': hostname, 'address': TURN_BROWSER}
        try:
            yield launcher, pid_file, peer_ns, report
        finally:
            if rate:
                report['desktop_qdisc'] = queue_stats(DESKTOP_INTERFACE)
                report['browser_qdisc'] = queue_stats(interface, prefix)


async def forward(reader, writer, connect):
    async def pipe(source, destination):
        while chunk := await source.read(65536):
            destination.write(chunk)
            await destination.drain()
        destination.write_eof()

    other = None
    tasks = []
    try:
        incoming, other = await connect()
        tasks = [asyncio.create_task(pipe(reader, other)), asyncio.create_task(pipe(incoming, writer))]
        await asyncio.gather(*tasks)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        writer.close()
        if other is not None:
            other.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(side, tunnel, port):
    if side == 'desktop':
        server = await asyncio.start_unix_server(
            lambda reader, writer: forward(reader, writer, lambda: asyncio.open_connection('127.0.0.1', port)),
            path=tunnel)
    else:
        server = await asyncio.start_server(
            lambda reader, writer: forward(reader, writer, lambda: asyncio.open_unix_connection(tunnel)),
            host='127.0.0.1', port=port)
    async with server:
        print('listening', flush=True)
        await server.serve_forever()


if __name__ == '__main__':
    name, path, local_port, *mount_args = sys.argv[1:]
    if name == 'browser':
        if mount_args:
            hosts, nscd = mount_args
            subprocess.run(['mount', '--bind', hosts, '/etc/hosts'], check=True)
            if Path('/run/nscd/socket').is_socket():
                # Resolve the private name inside this namespace, not via the host resolver cache.
                subprocess.run(['mount', '--bind', nscd, '/run/nscd'], check=True)
        print('namespace', flush=True)
        if sys.stdin.readline() != 'listen\n':
            raise SystemExit(1)
    asyncio.run(serve(name, path, int(local_port)))
