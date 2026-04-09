#!/usr/bin/env python3
import os
from pathlib import Path

try:
    from popper.sql_backend import ensure_duckdb_files
except ImportError as exc:
    raise SystemExit('Could not import Popper SQL backend: {}'.format(exc))

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / 'examples'

if __name__ == '__main__':
    if not EXAMPLES.exists():
        raise SystemExit('Examples directory not found')

    for task_dir in sorted(EXAMPLES.iterdir()):
        if not task_dir.is_dir():
            continue
        bk = task_dir / 'bk.pl'
        exs = task_dir / 'exs.pl'
        if bk.exists() and exs.exists():
            print(f'Converting {task_dir}...')
            try:
                ensure_duckdb_files(str(task_dir))
            except Exception as e:
                print(f'  Failed: {e}')
        else:
            print(f'  Skipping {task_dir}: missing bk.pl or exs.pl')
