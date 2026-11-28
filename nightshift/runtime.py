"""A single sandbox transaction, live progress, and a preemptive STOP/deadline watcher."""
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from .monitor import Monitor
from .trace import emit, recover_exports


DEFAULT_MAX_STEPS = 10_000
DEFAULT_MAX_SECONDS = 300.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY, run_id TEXT, event TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS audit_run_event ON audit(run_id,event);
CREATE TABLE IF NOT EXISTS ledger(vendor TEXT, number TEXT, fingerprint TEXT, po TEXT, cents INTEGER NOT NULL, lines TEXT NOT NULL, PRIMARY KEY(vendor,number));
CREATE TABLE IF NOT EXISTS review(vendor TEXT, number TEXT, fingerprint TEXT, reason TEXT, PRIMARY KEY(vendor,number,fingerprint));
"""


def prepare_sandbox(root):
    root = Path(root).absolute()
    if root.resolve() != root:
        raise ValueError('redirected sandbox root')
    root.mkdir(parents=True, exist_ok=True)
    for entry in root.iterdir():
        if entry.resolve() != entry or entry.is_symlink():
            raise ValueError('redirected sandbox entry')
    return root


def stop_path(root, value):
    candidate = Path(value)
    if '..' in candidate.parts or (candidate.anchor and not candidate.is_absolute()):
        raise ValueError('STOP path must stay inside the selected sandbox')
    if candidate.is_absolute():
        path = candidate
    elif (candidate.parts and candidate.parts[0].casefold() == 'sandbox'
          and root.is_relative_to(Path.cwd() / 'sandbox')):
        path = candidate.absolute()
    else:
        path = root / candidate
    if not path.is_relative_to(root) or path == root or path.resolve() != path:
        raise ValueError('STOP path must be a regular file inside the selected sandbox')
    parts = path.relative_to(root).parts
    reserved = {'traces', 'outputs', 'monitor.json', 'run-report.md', 'exceptions.csv', 'exceptions.xlsx'}
    for part in parts:
        if (not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}', part) or part.endswith('.')
                or PureWindowsPath(part).is_reserved() or part.casefold() in reserved
                or '.sqlite' in part.casefold()):
            raise ValueError('invalid or reserved STOP path')
    if path.exists() and not path.is_file():
        raise ValueError('STOP marker must be a regular file')
    return path


def validate_limits(max_steps, max_seconds):
    if type(max_steps) is not int or not 1 <= max_steps <= 1_000_000:
        raise ValueError('max_steps must be an integer in 1..1000000')
    if (type(max_seconds) not in (int, float) or not 0 < max_seconds <= 86400
            or not math.isfinite(max_seconds)):
        raise ValueError('max_seconds must be positive and at most 86400')


class Stopped(Exception):
    pass


@contextmanager
def connection(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=60)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        db.close()


@contextmanager
def fence(root, filename='control.sqlite'):
    with connection(root / filename) as control:
        control.execute('BEGIN IMMEDIATE')
        try:
            yield
        finally:
            control.rollback()


def request_stop(root, stop_file='STOP'):
    root = prepare_sandbox(root)
    with fence(root):
        marker = stop_path(root, stop_file)
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            with marker.open('xb'):
                pass
        except FileExistsError:
            stop_path(root, stop_file)
    # Acknowledgement waits for the active run to publish its rollback, trace and panel.
    with fence(root, 'runlock.sqlite'):
        pass


class RunGuard:
    def __init__(self, db, marker, max_steps, max_seconds):
        self.db = db
        self.marker = marker
        self.max_steps = max_steps
        self.started = time.monotonic()
        self.deadline = self.started + max_seconds
        self.steps = 0
        self.reason = None
        self.lock = threading.RLock()
        self.finished = threading.Event()
        self.watcher = threading.Thread(target=self._watch, name='nightshift-watchdog', daemon=True)

    def _poll(self):
        if not self.reason:
            if self.marker.exists():
                self.reason = 'STOP_FILE'
            elif time.monotonic() >= self.deadline:
                self.reason = 'MAX_SECONDS'
        return self.reason

    def _watch(self):
        while not self.finished.wait(0.01):
            with self.lock:
                if self.finished.is_set():
                    return
                if self._poll():
                    # sqlite3_interrupt is explicitly supported across threads.
                    self.db.interrupt()
                    return

    def check(self):
        with self.lock:
            if self._poll():
                raise Stopped(self.reason)

    def next_step(self):
        with self.lock:
            self.check()
            if self.steps >= self.max_steps:
                self.reason = 'MAX_STEPS'
                raise Stopped(self.reason)
            self.steps += 1

    def close(self):
        self.finished.set()
        self.watcher.join()
        self.db.set_progress_handler(None, 0)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def business_counts(db):
    return tuple(db.execute('SELECT (SELECT count(*) FROM ledger),(SELECT count(*) FROM review)').fetchone())


def rollback_evidence(before, after):
    if before != after:
        raise AssertionError('business rows changed after rollback')
    return dict(ledger_delta=0, review_delta=0, ledger_before=before[0], ledger_after=after[0],
                review_before=before[1], review_after=after[1], new_business_writes=0,
                rollback_assertion='PASS')


def recover_intents(db):
    # The caller holds the cross-process run lock. Any abandoned SQLite business
    # transaction has rolled back by the time this connection can take its lock.
    db.execute('BEGIN IMMEDIATE')
    pending = db.execute("""
        SELECT started.run_id, started.detail FROM audit AS started
        WHERE started.event='RUN_STARTED' AND NOT EXISTS (
            SELECT 1 FROM audit AS terminal WHERE terminal.run_id=started.run_id
            AND terminal.event IN ('RUN_COMPLETED','RUN_KILLED','RUN_FAILED'))
        ORDER BY started.seq
    """).fetchall()
    for rid, raw in pending:
        intent = json.loads(raw)
        evidence = rollback_evidence((intent['ledger_before'], intent['review_before']), business_counts(db))
        detail = dict(**evidence, at_utc=timestamp(), reason_code='RECOVERED_INTERRUPTED_RUN',
                      recovery='verified abandoned run against durable starting counts')
        db.execute('INSERT INTO audit(run_id,event,detail) VALUES(?,?,?)',
                   (rid, 'RUN_KILLED', json.dumps(detail, sort_keys=True)))
    db.commit()


def run(root, work, *, stop_file='STOP', max_steps=DEFAULT_MAX_STEPS,
        max_seconds=DEFAULT_MAX_SECONDS, monitor_stream=None):
    validate_limits(max_steps, max_seconds)
    root = prepare_sandbox(root)
    marker = stop_path(root, stop_file)
    rid = uuid.uuid4().hex
    panel = Monitor(root, rid, monitor_stream)
    history = []
    with fence(root, 'runlock.sqlite'), connection(root / 'sandbox.sqlite') as db:
        db.executescript(SCHEMA)
        recover_intents(db)
        recover_exports(root, db)
        db.execute('BEGIN IMMEDIATE')
        before = business_counts(db)
        intent = dict(max_steps=max_steps, max_seconds=max_seconds, at_utc=timestamp(),
                      ledger_before=before[0], review_before=before[1],
                      stop_file=marker.relative_to(root).as_posix())
        db.execute('INSERT INTO audit(run_id,event,detail) VALUES(?,?,?)',
                   (rid, 'RUN_STARTED', json.dumps(intent, sort_keys=True)))
        db.commit()
        db.execute('BEGIN IMMEDIATE')
        db.execute('SAVEPOINT batch')
        guard = RunGuard(db, marker, max_steps, max_seconds)

        def record(event, fields, publish=True):
            fields['at_utc'] = timestamp()
            history.append((rid, event, json.dumps(fields, sort_keys=True)))
            if publish:
                panel.update(event, fields, guard.steps)

        def audit(event, **fields):
            guard.next_step()
            record(event, fields)

        def save_audit():
            db.executemany('INSERT INTO audit(run_id,event,detail) VALUES(?,?,?)', history)

        error = None
        guard.watcher.start()
        # A cancel landing just before a SQL statement starts must also interrupt the VM.
        db.set_progress_handler(lambda: int(guard.reason is not None), 500)
        try:
            panel.update('RUN_STARTED', intent, 0)
            guard.check()
            work(db, guard.check, audit)
            with fence(root):
                guard.check()
                after = business_counts(db)
                record('RUN_COMPLETED', dict(ledger_delta=after[0] - before[0],
                                             review_delta=after[1] - before[1]), publish=False)
                save_audit()
                # Linearize STOP publication and the watchdog at the durable commit.
                with guard.lock:
                    guard.check()
                    db.commit()
                    guard.finished.set()
        except Exception as exc:
            error = exc
        finally:
            guard.close()

        if error is not None:
            # Normally the rollback and kill evidence commit together. Interrupted
            # bulk DML can auto-rollback the outer transaction and erase its savepoint.
            if db.in_transaction:
                db.execute('ROLLBACK TO batch')
                db.execute('RELEASE batch')
                rollback_scope = 'BATCH_SAVEPOINT'
            else:
                db.execute('BEGIN IMMEDIATE')
                rollback_scope = 'SQLITE_IMPLICIT_TRANSACTION_ROLLBACK'
            after = business_counts(db)
            evidence = rollback_evidence(before, after)
            history[:] = [(run_id, event, json.dumps({**json.loads(detail), 'rolled_back': True}, sort_keys=True))
                          for run_id, event, detail in history if event != 'RUN_COMPLETED']
            if guard.reason or isinstance(error, Stopped):
                reason = guard.reason or 'STOP_FILE'
                controls = dict(reason_code=reason, steps=guard.steps, max_steps=max_steps,
                                max_seconds=max_seconds, elapsed_seconds=round(time.monotonic()-guard.started, 4))
                if reason in ('MAX_STEPS', 'MAX_SECONDS'):
                    record('WATCHDOG_TRIP', controls.copy())
                record('RUN_KILLED', dict(**controls, **evidence, rollback_scope=rollback_scope), publish=False)
                error = None
            else:
                record('RUN_FAILED', dict(error=type(error).__name__, new_business_writes=0), publish=False)
            save_audit()
            db.commit()

        rows = [dict(row) for row in db.execute('SELECT * FROM audit WHERE run_id=? ORDER BY seq', (rid,))]
        emit(root, rows)
        panel.update(rows[-1]['event'], json.loads(rows[-1]['detail']), guard.steps)
        if error is not None:
            raise error
        return rows
