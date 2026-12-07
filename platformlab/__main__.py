import argparse
from pathlib import Path
import sqlite3

from . import demo, motor_calibration, replay, store
from .input import Conflict, InputError, dump, load


def emit(value):
    print(dump(value))


CALIBRATE_COMMANDS = ('calibrate', 'motor-calibrate', 'motor_calibration',
                      'motor-calibration', 'calibration')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='platformlab', description='站隙微场离线实验台')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('init', 'seed', 'step', 'drive', 'wave', 'egress', 'show', 'audit', 'demo'):
        command = commands.add_parser(name)
        if name != 'demo':
            command.add_argument('--db', required=True, type=Path)
        if name in ('seed', 'step', 'drive', 'wave', 'egress'):
            command.add_argument('--file', required=True, type=Path)
        if name in ('show', 'audit'):
            command.add_argument('--scene', required=True)
        if name == 'show':
            command.add_argument('--tick', type=int)
    calibrate = commands.add_parser(
        'calibrate', aliases=CALIBRATE_COMMANDS[1:],
        description='用试车单核定左右额定速度可装集合')
    calibrate.add_argument('--file', required=True, type=Path)
    calibrate.add_argument('--left', type=int, help='指定待判定左扇额定速度 (1..600 mm/s)')
    calibrate.add_argument('--right', type=int, help='指定待判定右扇额定速度 (1..600 mm/s)')
    calibrate.add_argument('--list', action='store_true', help='输出全部合格速度对')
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
        elif args.command in CALIBRATE_COMMANDS:
            emit(motor_calibration.query_file(args.file, left=args.left,
                                              right=args.right, list_pairs=args.list))
        else:
            try:
                request = load(args.file.read_text(encoding='utf-8'))
            except UnicodeError as error:
                raise InputError('INVALID_JSON_ENCODING') from error
            emit(store.apply(args.db, args.command, request))
    except motor_calibration.InstallRejected as error:
        emit(dict(ok=False, error=str(error), status=2, code=error.code,
                  detail=error.detail, reasons=error.reasons))
        return 2
    except (InputError, Conflict, store.StorageError, sqlite3.Error, OSError, AssertionError) as error:
        status = (2 if isinstance(error, InputError) else 3 if isinstance(error, Conflict)
                  else 5 if isinstance(error, AssertionError) else 4)
        emit(dict(ok=False, error=str(error), status=status))
        return status
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
