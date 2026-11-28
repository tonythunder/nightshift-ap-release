"""Verify the exported JSONL against both its hashes and the committed SQLite audit."""
import hashlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def encoded(row):
    return json.dumps(row, sort_keys=True, separators=(',',':'), ensure_ascii=True).encode('ascii')


def stamp(row, prev):
    item = {**row, 'prev_hash': prev}
    return {**item,'event_sha256':hashlib.sha256(encoded(item)).hexdigest()}


def emit(root, rows):
    rid = rows[0]['run_id']
    folder = root/'traces'
    folder.mkdir(exist_ok=True)
    path = folder/(rid+'.jsonl')
    prev = '0'*64
    with path.with_suffix('.partial').open('xb') as stream:
        for row in rows:
            item = stamp({**row,'detail':json.loads(row['detail'])}, prev)
            stream.write(encoded(item)+b'\n')
            prev = item['event_sha256']
    path.with_suffix('.partial').rename(path)
    return path


def recover_exports(root, db):
    """Called under the writer lock after SQLite recovery, before the next run."""
    finished = db.execute("SELECT DISTINCT run_id FROM audit WHERE event IN ('RUN_COMPLETED','RUN_KILLED','RUN_FAILED')").fetchall()
    for row in finished:
        rid=row[0]
        if len(rid)!=32 or any(c not in '0123456789abcdef' for c in rid):
            raise ValueError('invalid run identity in audit')
        path=root/'traces'/(rid+'.jsonl')
        if path.exists():
            continue
        partial=path.with_suffix('.partial')
        if partial.is_symlink():
            raise ValueError('redirected trace recovery path')
        partial.unlink(missing_ok=True)
        rows=[dict(r) for r in db.execute('SELECT * FROM audit WHERE run_id=? ORDER BY seq',(rid,))]
        emit(root,rows)


def verify_run(path, rows):
    """Validate one complete run against its committed audit, returning its seal."""
    lines = path.read_bytes().splitlines()
    if not rows or len(lines) != len(rows):
        raise ValueError('trace length differs from ledger audit')
    prev = '0'*64
    for raw, row in zip(lines, rows):
        expected = stamp({**dict(row), 'detail':json.loads(row['detail'])}, prev)
        if raw != encoded(expected):
            raise ValueError('trace differs from committed event or preceding hash')
        prev = expected['event_sha256']
    return prev


def replay(root):
    root = Path(root).resolve()
    with closing(sqlite3.connect((root/'sandbox.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        reference = {row[0] for row in db.execute('SELECT DISTINCT run_id FROM audit')}
        paths = sorted((root/'traces').glob('*.jsonl'))
        if not reference or reference != {p.stem for p in paths}:
            raise ValueError('missing or additional run trace')
        committed_events = 0
        for path in paths:
            rows = db.execute('SELECT * FROM audit WHERE run_id=? ORDER BY seq',(path.stem,)).fetchall()
            verify_run(path,rows)
            committed_events += len(rows)
    return {'verified_runs':len(paths),'committed_events':committed_events}
