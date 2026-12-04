#!/usr/bin/env python3
"""Measure one route against one pre-seeded Nix store; retain raw events and status."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('snapshot', type=Path)
    p.add_argument('sources', type=Path)
    p.add_argument('evidence', type=Path)
    p.add_argument('--route', choices=('ifd', 'dynamic', 'shared'), required=True)
    p.add_argument('--count', type=int, choices=(1, 2, 4), default=4)
    p.add_argument('--workload', help='named fan-out workload (overrides --count)')
    p.add_argument('--producer-mode', choices=('control', 'lean'), default='control')
    p.add_argument('--profile-producer', action='store_true', help='keep shared producer phase logs')
    p.add_argument('--store', default='daemon')
    p.add_argument('--seed-paths', type=Path,
                   help='require this full valid-path inventory before timing a private store')
    p.add_argument('--mode', choices=('build', 'eval', 'cache-only'), default='build')
    p.add_argument('--cache', type=Path)
    p.add_argument('--jobs', type=int, default=8)
    args = p.parse_args()
    if args.route != 'shared' and (args.producer_mode != 'control' or args.profile_producer):
        p.error('producer options require the shared route')
    if args.mode == 'cache-only' and (args.cache is None or not args.store.startswith('local?root=')):
        p.error('cache-only requires a private local store and --cache')
    if args.cache is not None and args.mode != 'cache-only':
        p.error('--cache is only used in cache-only mode')
    if args.jobs < 1:
        p.error('--jobs must be positive')
    if args.seed_paths is not None and not args.store.startswith('local?root='):
        p.error('--seed-paths requires a private local store')
    args.evidence.mkdir(parents=True, exist_ok=False)
    command = ['nix', 'eval' if args.mode == 'eval' else 'build',
               '--store', args.store, '--impure', '--option', 'builders', '',
               '--option', 'allow-import-from-derivation', 'true' if args.route == 'ifd' else 'false',
               '--arg', 'count', str(args.count), '--argstr', 'sourceManifest', str(args.sources.resolve()),
               '-f', str(args.snapshot / 'experiments/dynamic-fanout/default.nix'), '--log-format', 'internal-json']
    if args.workload is not None:
        command += ['--argstr', 'workload', args.workload]
    if args.producer_mode != 'control':
        command += ['--argstr', 'producerMode', args.producer_mode]
    if args.profile_producer:
        command += ['--arg', 'profileProducer', 'true', '--print-build-logs']
    if args.store != 'daemon':
        command += ['--option', 'secret-key-files', '', '--option', 'substituters',
                    args.cache.resolve().as_uri() if args.cache else '']
    if args.mode == 'cache-only':
        command += ['--option', 'require-sigs', 'false', '--max-jobs', '0']
    else:
        command += ['--max-jobs', str(args.jobs), '--cores', '2']
    command += ['--raw', args.route + '.drvPath'] if args.mode == 'eval' else ['--no-link', '--print-out-paths', args.route]
    (args.evidence / 'command.json').write_text(json.dumps(command) + '\n')
    (args.evidence / 'sources.json').write_bytes(args.sources.read_bytes())
    if args.seed_paths is not None:
        expected = sorted(args.seed_paths.read_text().splitlines())
        actual = sorted(subprocess.check_output(
            ['nix', 'path-info', '--store', args.store, '--all'], text=True).splitlines())
        (args.evidence / 'initial-store.paths').write_text(''.join(path + '\n' for path in actual))
        if actual != expected:
            p.error(f'seed inventory differs from {args.seed_paths}; see initial-store.paths')
    first_crate = None
    events = []
    with (args.evidence / 'output').open('wb') as output, (args.evidence / 'events.jsonl').open('w') as log:
        start = time.monotonic()
        with subprocess.Popen(command, stdout=output, stderr=subprocess.PIPE, env={**os.environ, 'LC_ALL': 'C'}) as proc:
            for raw in proc.stderr:
                elapsed = time.monotonic() - start
                line = raw.decode(errors='replace').rstrip('\n')
                log.write(json.dumps({'seconds': elapsed, 'line': line}) + '\n')
                if line.startswith('@nix '):
                    event = json.loads(line[5:])
                    text = event.get('text', '')
                    if event.get('action') == 'start' and text.startswith('building '):
                        events.append({'seconds': elapsed, 'text': text})
                        if first_crate is None and '-rust_' in text:
                            first_crate = elapsed
            code = proc.wait()
        total = time.monotonic() - start
    result = {'status': code, 'totalSeconds': total, 'firstCrateSeconds': first_crate, 'buildStarts': events}
    (args.evidence / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({key: val for key, val in result.items() if key != 'buildStarts'}))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
