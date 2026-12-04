from pathlib import Path
from tempfile import TemporaryDirectory

from . import replay, store
from .input import load

FIXTURES = Path(__file__).resolve().parent.parent / 'fixtures'


def requests(case):
    for file in sorted((FIXTURES / case).glob('*.json')):
        yield load(file.read_text(encoding='utf-8'))


def checks(receipt, expected):
    for path, value in expected.items():
        actual = receipt
        for component in path.split('.'):
            actual = actual[component]
        if type(actual) is not type(value) or actual != value:
            raise AssertionError(f'{receipt["scene_id"]} tick {receipt["tick"]}: {path}: {actual!r} != {value!r}')
    return len(expected)


def run(emit):
    expected = load((FIXTURES / 'expected.json').read_text(encoding='utf-8'))
    with TemporaryDirectory(prefix='platformlab-demo-') as tmp:
        db = Path(tmp) / 'demo.db'
        store.init(db)
        total = 0
        for case, frames in expected.items():
            events = iter(requests(case))
            seed = next(events)
            emit(dict(receipt=store.apply(db, 'seed', seed), assertions_passed=0))
            entry = 'step' if seed['mode'] == 'joint' else seed['mode']
            for request in events:
                receipt = store.apply(db, entry, request)
                observed = store.show(db, case, request['tick'])
                if receipt != observed:
                    raise AssertionError('REOPEN_MISMATCH')
                count = checks(observed, frames.get(str(request['tick']), {}))
                total += count
                emit(dict(receipt=observed, assertions_passed=count))
            result = replay.audit(db, case)
            if not result['ok']:
                raise AssertionError(result)
            emit(dict(audit=result))
    emit(dict(ok=True, cases=len(expected), assertions_passed=total))
