"""Linux: compare fresh CLI processes against two read-only Lasso gateway paths."""

import argparse
import json
import os
import random
import statistics
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
# Resolve the reference URL inside Python, not in the OS-visible command line.
PYTHON = [str(ROOT / 'build/reference/bin/python'), '-c',
          'import sys,os,mcp2cli; sys.argv[2]=os.environ["BENCH_URL"]; mcp2cli.main()']
CLIENTS = {'python': PYTHON, **{name: [str(ROOT / 'build' / name)]
                               for name in ('go', 'rust', 'jit', 'aot')}}
CASES = {
    'startup': (None, ['--help']),
    'discover': ('mailcal', ['--list', '--compact']),
    'schema': ('automation', ['--schema', 'dagu-read']),
    'call': ('automation', ['dagu-read', '--target', 'references']),
}


def invoke(name, server, args, directory):
    env = dict(PATH=os.defpath, HOME=directory, LC_ALL='C.UTF-8',
               MCP2CLI_CACHE_DIR=directory, MCP2CLI_CONFIG_DIR=directory,
               BENCH_URL='', NO_PROXY='localhost,127.0.0.1,::1')
    if name == 'python':
        env['PYTHONPATH'] = str(ROOT / 'src')
    cmd = CLIENTS[name].copy()
    if server:
        url = urlsplit(server['url'])
        if url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('Expected a local Lasso gateway')
        env['BENCH_URL'] = server['url']
        cmd += ['--mcp', 'env:BENCH_URL', '--transport', 'streamable', '--refresh', '--json']
        for index, (key, value) in enumerate(server['headers'].items()):
            var = f'BENCH_HEADER_{index}'
            env[var] = value
            cmd += ['--auth-header', f'{key}:env:{var}']
    elif name == 'python':
        cmd[-1] = 'import mcp2cli; mcp2cli.main()'
    # Never log credentials or upstream data, even on timeout.
    with tempfile.TemporaryFile() as metrics:
        fd = metrics.fileno()
        proc = subprocess.run([ROOT / 'build/measure', str(fd), *cmd, *args],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env, pass_fds=(fd,), timeout=30)
        if proc.returncode:
            raise RuntimeError(f'{name} {args}: exit {proc.returncode}')
        metrics.seek(0)
        return proc.stdout, tuple(map(float, metrics.read().split()))


def validate(case, payload):
    if case == 'startup':
        if b'--mcp' not in payload:
            raise ValueError('missing usage')
        return
    value = json.loads(payload)
    if case == 'discover' and 'accounts-list' in value and 'search-emails' in value:
        return sorted(value)
    if case == 'schema' and value['name'] == 'dagu_read':
        return value['inputSchema']
    if case == 'call' and not value.get('isError') and value['content'][0]['text']:
        uris = sorted(item['uri'] for item in value['structuredContent']['data']['items'])
        if 'dagu://reference/authoring' in uris:
            return uris
    raise ValueError(f'unexpected {case} response')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--config', type=Path, default=ROOT / '.omp/.mcp.json')
    parser.add_argument('--clients', nargs='+', choices=CLIENTS, default=list(CLIENTS))
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('rounds must be positive')
    servers = json.loads(args.config.read_text())['mcpServers']
    rng = random.Random(42)
    for case, (target, flags) in CASES.items():
        samples = {name: [] for name in args.clients}
        expected = None
        for iteration in range(args.rounds + 1):  # one excluded warmup
            for name in rng.sample(args.clients, len(args.clients)):
                with tempfile.TemporaryDirectory() as directory:
                    data, metrics = invoke(name, servers[target] if target else None, flags, directory)
                actual = validate(case, data)
                if expected is not None and actual != expected:
                    raise ValueError(f'{name}: inconsistent {case} result')
                expected = actual
                if iteration:
                    samples[name].append(metrics)
        for name, rows in samples.items():
            wall, cpu, rss = map(statistics.median, zip(*rows))
            print(f'{case:10} {name:7} {wall:8.2f} ms wall {cpu:8.2f} ms CPU {rss:6.2f} MiB RSS', flush=True)


if __name__ == '__main__':
    main()
