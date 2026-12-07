import argparse
from pathlib import Path
import sqlite3

from . import demo, handout, replay, store
from .input import Conflict, InputError, dump, load


def emit(value):
    print(dump(value))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='platformlab', description='站隙微场离线实验台')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('init', 'seed', 'step', 'drive', 'wave', 'egress', 'show', 'audit', 'demo',
                 'handout-issue', 'handout-show'):
        command = commands.add_parser(name)
        if name != 'demo':
            command.add_argument('--db', required=True, type=Path)
        if name in ('seed', 'step', 'drive', 'wave', 'egress', 'handout-issue'):
            command.add_argument('--file', required=True, type=Path)
        if name in ('show', 'audit'):
            command.add_argument('--scene', required=True)
        if name == 'handout-show':
            command.add_argument('--handout', required=True)
        if name == 'show':
            command.add_argument('--tick', type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == 'demo':
            demo.run(emit)
        elif args.command == 'init':
            store.init(args.db)
            emit(dict(ok=True, schema_version=store.SCHEMA_VERSION))
        elif args.command == 'show':
            emit(store.show(args.db, args.scene, args.tick))
        elif args.command == 'audit':
            result = replay.audit(args.db, args.scene)
            emit(result)
            return 0 if result['ok'] else 5
        elif args.command == 'handout-issue':
            try:
                request = load(args.file.read_text(encoding='utf-8'))
            except UnicodeError as error:
                raise InputError('INVALID_JSON_ENCODING') from error
            emit(handout.issue(args.db, request))
        elif args.command == 'handout-show':
            emit(handout.show(args.db, args.handout))
        else:
            try:
                request = load(args.file.read_text(encoding='utf-8'))
            except UnicodeError as error:
                raise InputError('INVALID_JSON_ENCODING') from error
            emit(store.apply(args.db, args.command, request))
    except (InputError, Conflict, store.StorageError, handout.HandoutError, sqlite3.Error,
            OSError, AssertionError) as error:
        status = (2 if isinstance(error, InputError) else 3 if isinstance(error, Conflict)
                  else 5 if isinstance(error, AssertionError) else 4)
        emit(dict(ok=False, error=str(error), status=status))
        return status
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
