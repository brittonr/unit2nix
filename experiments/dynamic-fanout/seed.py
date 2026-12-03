#!/usr/bin/env python3
"""Seed a private store with the realized direct inputs of a cold trial."""
import argparse
import json
from pathlib import Path
import subprocess


def measured(key):
    name = key.split('-', 1)[1]
    return name.startswith(('rust_', 'fanout-')) or name == 'unit2nix-build-plan.drv'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('target', type=Path, help='unused private store root')
    p.add_argument('inventory', type=Path, help='output path manifest')
    p.add_argument('--graph', action='append', required=True, type=Path,
                   help='Nix 2.36 recursive derivation JSON for the IFD aggregate and all producers')
    p.add_argument('--source', action='append', default=[], help='realized snapshot, flake inputs, or workspace source')
    args = p.parse_args()
    args.target.mkdir(parents=True, exist_ok=False)
    graphs = {}
    for path in args.graph:
        graphs.update(json.loads(path.read_text())['derivations'])
    seed = set(args.source)
    for key, drv in graphs.items():
        if not measured(key):
            continue
        seed.update('/nix/store/' + src for src in drv['inputs']['srcs'])
        for dep, required in drv['inputs']['drvs'].items():
            if measured(dep):
                continue
            outputs = graphs[dep]['outputs']
            for out in required['outputs']:
                if path := outputs[out].get('path'):
                    seed.add('/nix/store/' + path)
                elif len(outputs) == 1:
                    path = subprocess.check_output(['nix-store', '-q', '--outputs', '/nix/store/' + dep], text=True).strip()
                    seed.add(path)
                else:
                    p.error(f'cannot resolve input {dep}^{out}')
    missing = [path for path in sorted(seed) if not Path(path).exists()]
    if missing:
        p.error('realize missing inputs before seeding: ' + ', '.join(missing))
    args.inventory.write_text(''.join(path + '\n' for path in sorted(seed)))
    target = 'local?root=' + str(args.target.resolve())
    subprocess.run(['nix', 'copy', '--to', target, *sorted(seed)], check=True)
    # Closure copying must not populate any measured outputs, even transitively.
    known = subprocess.check_output(['nix', 'path-info', '--store', target, '--all'], text=True).splitlines()
    unexpected = [path for path in known if not path.endswith('.drv') and measured(Path(path).name + '.drv')]
    if unexpected:
        p.error('seed unexpectedly contains measured outputs: ' + ', '.join(unexpected))


if __name__ == '__main__':
    main()
