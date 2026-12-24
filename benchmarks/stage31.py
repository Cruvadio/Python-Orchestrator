"""Read local Codex sessions and export anonymous usage aggregates."""

import argparse
import json
from pathlib import Path

from orchestrator_usage import KINDS, Reader, export, write_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions', type=Path, required=True)
    parser.add_argument('--jobs', type=Path)
    parser.add_argument('--bindings', type=Path)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--exclude', action='append', default=[])
    parser.add_argument('--project')
    parser.add_argument('--thread')
    parser.add_argument('--model')
    parser.add_argument('--kind', choices=KINDS)
    parser.add_argument('--output', type=Path)
    args = vars(parser.parse_args())
    output = args.pop('output')
    sessions = args.pop('sessions')
    bindings = args.pop('bindings')
    try:
        links = json.loads(bindings.read_bytes()) if bindings else []
        report = Reader.load(sessions).report(**args, bindings=links)
        if output:
            write_report(report, output)
        else:
            print(json.dumps(export(report), indent=2, allow_nan=False))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        parser.error('Check local directories, bindings, output and timezone-aware interval')


if __name__ == '__main__':
    main()
