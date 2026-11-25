#!/usr/bin/env python3
"""Exercise sealed RGBA delivery through two private PipeWire graphs."""
from array import array
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import tempfile
import time
import traceback

from screencast_runtime import ROOT, compile_client, digest, environment, extract_packages, verify
from validation import wait


def retire(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if process.stdout is not None:
        process.stdout.close()


def line(process):
    if not select.select([process.stdout], [], [], 5)[0]:
        raise TimeoutError('The live PipeWire process did not report its node or frame')
    result = process.stdout.readline().decode().strip()
    if not result:
        raise RuntimeError(f'The PipeWire process quit before it reported its node or frame ({process.poll()})')
    return result


def send_frame(channel, contents, *, sealed=True):
    descriptor = os.memfd_create('luma-cast-frame', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    with os.fdopen(descriptor, 'wb', buffering=0) as file:
        assert file.write(contents) == len(contents)
        if sealed:
            seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
            fcntl.fcntl(file, fcntl.F_ADD_SEALS, seals)
        channel.sendmsg([b'F'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array('i', [descriptor]))])


def checksum(contents):
    value = 14695981039346656037
    for byte in contents:
        value = ((value ^ byte) * 1099511628211) & 0xffffffffffffffff
    return f'{value:016x}'


def main():
    runtime = verify()
    run = ROOT/'.local/verification'/f'screencast-transport-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, mode=0o700)
    executable = runtime/'bin/publish'
    fixture = ROOT/'tests/clients/screencast_frames.c'
    manifest = json.loads((runtime/'manifest.json').read_bytes())
    report = dict(checks=[], passed=False, sources={**manifest['inputs'],
                  str(fixture.relative_to(ROOT)): digest(fixture),
                  'scripts/screencast_runtime.py': digest(ROOT/'scripts/screencast_runtime.py'),
                  str(Path(__file__).resolve().relative_to(ROOT)): digest(Path(__file__))},
                  publisher_sha256=digest(executable))
    processes = []
    work = None

    def record(name):
        report['checks'].append(name)
        print(name, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-pipewire-', dir='/tmp') as temp, ExitStack() as stack:
            work = Path(temp)
            host_config = work/'config'; host_config.mkdir()
            cache = work/'debs'; cache.mkdir()
            extract_packages(work/'sdk', cache, sdk_only=True)
            compile_client(fixture, work/'probe', work/'sdk')
            tool_log = stack.enter_context((run/'tools.log').open('wb'))

            def launch(name, arguments, env, *, pipe=False, pass_fds=()):
                log = stack.enter_context((run/f'{name}.log').open('wb'))
                process = subprocess.Popen(arguments, stdout=subprocess.PIPE if pipe else log,
                                           stderr=log, env=env, bufsize=0, pass_fds=pass_fds)
                processes.append(process)
                stack.callback(retire, process)
                return process

            def daemon(name):
                directory = work/name; directory.mkdir(mode=0o700)
                # An inherited remote/config override must not redirect a private graph.
                base = dict(os.environ, XDG_CONFIG_HOME=str(host_config), PIPEWIRE_REMOTE='unused-host-socket',
                            PIPEWIRE_CONFIG_DIR=str(host_config))
                env = environment(base, runtime, directory)
                process = launch(name, [runtime/'usr/bin/pipewire', '-c', 'pipewire.conf'], env)

                def ready():
                    if process.poll() is not None:
                        raise RuntimeError(f'The private PipeWire daemon exited, see {name}.log')
                    return (directory/'luma-screencast').is_socket()

                wait(ready, 'private PipeWire socket', 5)
                return env

            def graph(env):
                return json.loads(subprocess.check_output([runtime/'usr/bin/pw-dump'], env=env, timeout=5,
                                                          stderr=tool_log))

            first = daemon('first')
            second = daemon('second')
            channel, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with channel, peer:
                publisher = launch('publisher', [executable, str(peer.fileno()), '64', '32'], first,
                                   pipe=True, pass_fds=(peer.fileno(),))
                peer.close()
                publisher_id = int(line(publisher))
                subscriber = launch('subscriber', [work/'probe'], first, pipe=True)
                receiver_id = int(line(subscriber).removeprefix('node '))
                first_graph = graph(first)
                second_graph = graph(second)
                node_type = 'PipeWire:Interface:Node'
                assert any(row['id'] == publisher_id and row['type'] == node_type for row in first_graph)
                assert not any(row['info']['props'].get('node.name') == 'luma-screencast'
                               for row in second_graph if row['type'] == node_type)
                report['nodes'] = {'publisher': publisher_id, 'receiver': receiver_id}
                record('publisher and receiver appear in one private PipeWire graph only')

                def port(owner, direction):
                    return next(row['id'] for row in first_graph if row['type'] == 'PipeWire:Interface:Port'
                                and row['info']['props'].get('node.id') == owner
                                and row['info']['direction'] == direction)

                subprocess.run([runtime/'usr/bin/pw-link', str(port(publisher_id, 'output')),
                                str(port(receiver_id, 'input'))], env=first, check=True, timeout=5, stderr=tool_log)
                def link():
                    info = next((row['info'] for row in graph(first) if row['type'] == 'PipeWire:Interface:Link'
                         and row['info']['output-node-id'] == publisher_id and row['info']['input-node-id'] == receiver_id), None)
                    report['link'] = info
                    return info and info['state'] == 'active'

                wait(link, 'PipeWire link becomes active', 5)
                frames = [bytes((red, 42, 101, 255)) * (64*32) for red in (24, 187)]
                send_frame(channel, frames[0], sealed=False)
                send_frame(channel, b'wrong size')
                assert not select.select([subscriber.stdout], [], [], .2)[0]
                record('mutable or incorrectly sized frame handles deliver no video')
                report['received'] = []
                channel.settimeout(5)
                for frame in frames:
                    send_frame(channel, frame)
                    assert channel.recv(2) == b'A'
                    result = line(subscriber)
                    assert result == f'frame {len(frame)} {64*4} {checksum(frame)}', result
                    report['received'].append(result)
                record('a real PipeWire consumer received both distinct RGBA frames byte for byte')

            assert publisher.wait(timeout=5) == 0
            assert not any(row['id'] == publisher_id and row['type'] == node_type for row in graph(first))
            record('closing the producer capability retires the original PipeWire video node')
        report['passed'] = all(process.poll() is not None for process in processes)
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        report['cleanup'] = all(process.poll() is not None for process in processes) and (work is None or not work.exists())
        (run/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        print(run, flush=True)
    return 0 if report['passed'] and report.get('cleanup') else 1


if __name__ == '__main__':
    raise SystemExit(main())
