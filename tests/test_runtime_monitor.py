import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from nightshift.runtime import connection, request_stop, run, stop_path
from nightshift.trace import replay


# The aggregate produces one row only after the entire recursive query finishes.
# An in-flight interruption has to cancel the SQL VM, including its implicit rollback.
LONG_INSERT = """
    INSERT INTO ledger
    WITH RECURSIVE series(n) AS (
        SELECT 1 UNION ALL SELECT n+1 FROM series WHERE n < 1000000000
    )
    SELECT 'V','inflight','fp','PO',sum(n),'[]' FROM series
"""


class LiveRuntime(unittest.TestCase):
    def test_panel_is_live_and_terminal_matches_each_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            terminal = io.StringIO()
            def work(db, check, audit):
                for name, code in [('ok', 'POSTED'), ('hold', 'OVER_THRESHOLD'), ('again', 'DUPLICATE_SKIPPED')]:
                    audit('FILE_INGESTED', file=name, taint='UNTRUSTED_EXTERNAL')
                    audit('DOCUMENT_DECIDED', file=name, taint='UNTRUSTED_EXTERNAL',
                          status=code, reason_code=code, reason='synthetic test decision',
                          policy_stamp='ALLOW' if code == 'POSTED' else 'BLOCK')
                    panel = json.loads((root/'monitor.json').read_text())
                    self.assertEqual(panel, json.loads(terminal.getvalue().splitlines()[-1]))
                    self.assertEqual(panel['last_decision']['reason_code'], code)
                    self.assertEqual(panel['status'], 'RUNNING')
            rows = run(root, work, monitor_stream=terminal)
            panel = json.loads((root/'monitor.json').read_text())
            self.assertEqual(panel, json.loads(terminal.getvalue().splitlines()[-1]))
            self.assertEqual((panel['status'], panel['steps'], panel['processed'], panel['received'],
                              panel['exceptions'], panel['duplicates']), ('COMPLETED', 6, 3, 3, 1, 1))
            self.assertEqual((panel['taint'], panel['policy_stamp']), ('UNTRUSTED_EXTERNAL', 'BLOCK'))
            self.assertEqual(len(terminal.getvalue().splitlines()), len(rows))

    def test_marker_and_deadline_preempt_inflight_sql_without_cooperative_poll(self):
        select_only = LONG_INSERT.replace('INSERT INTO ledger', '')
        for reason, statement, rollback_scope in [
                ('STOP_FILE', select_only, 'BATCH_SAVEPOINT'),
                ('STOP_FILE', LONG_INSERT, 'SQLITE_IMPLICIT_TRANSACTION_ROLLBACK'),
                ('MAX_SECONDS', LONG_INSERT, 'SQLITE_IMPLICIT_TRANSACTION_ROLLBACK')]:
            with self.subTest(reason=reason, sql=rollback_scope), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                query_running = threading.Event()
                attempted_next_write = threading.Event()
                rows, failures = [], []
                def seed(db, check, audit):
                    db.execute("INSERT INTO ledger VALUES('s','seed','h','p',1,'[]')")
                    db.execute("INSERT INTO review VALUES('s','prior','h','HELD_CONFLICT')")
                run(root, seed)

                def work(db, check, audit):
                    db.execute("INSERT INTO ledger VALUES('s','staged','h','p',2,'[]')")
                    db.execute("INSERT INTO review VALUES('s','stage','h','HELD_CONFLICT')")
                    audit('LONG_WRITE_STARTED', file='synthetic')
                    # Mark entry into the SQL VM, after statement preparation.
                    db.create_function('mark_started', 0, lambda: query_running.set() or 1)
                    db.execute(statement.replace('SELECT 1 UNION', 'SELECT mark_started() UNION'))
                    attempted_next_write.set()
                    db.execute("INSERT INTO ledger VALUES('s','unexpected','h','p',3,'[]')")

                def execute():
                    try:
                        rows.extend(run(root, work, stop_file='signals/halt.flag',
                                        max_seconds=5 if reason == 'STOP_FILE' else 0.3))
                    except BaseException as exc:
                        failures.append(exc)
                worker = threading.Thread(target=execute, daemon=True)
                worker.start()
                self.assertTrue(query_running.wait(3))
                self.assertEqual(json.loads((root/'monitor.json').read_text())['current_step'], 'LONG_WRITE_STARTED')
                if reason == 'STOP_FILE':
                    request_stop(root, 'signals/halt.flag')
                worker.join(3)
                self.assertFalse(worker.is_alive(), 'in-flight statement was not interrupted')
                self.assertFalse(failures, failures)
                self.assertFalse(attempted_next_write.is_set())
                self.assertEqual(rows[-1]['event'], 'RUN_KILLED')
                self.assertEqual([row['event'] for row in rows].count('WATCHDOG_TRIP'), int(reason == 'MAX_SECONDS'))
                detail = json.loads(rows[-1]['detail'])
                self.assertEqual((detail['reason_code'], detail['new_business_writes'], detail['rollback_assertion']),
                                 (reason, 0, 'PASS'))
                self.assertEqual(detail['rollback_scope'], rollback_scope)
                self.assertEqual((detail['ledger_before'], detail['ledger_after'],
                                  detail['review_before'], detail['review_after']), (1, 1, 1, 1))
                self.assertTrue(json.loads(rows[1]['detail'])['rolled_back'])
                self.assertEqual(replay(root)['verified_runs'], 2)
                with connection(root/'sandbox.sqlite') as db:
                    self.assertEqual([row[0] for row in db.execute('SELECT number FROM ledger')], ['seed'])
                    self.assertEqual([row[0] for row in db.execute('SELECT number FROM review')], ['prior'])

    def test_process_crash_after_implicit_rollback_recovers_the_durable_intent(self):
        code = """
import os, sqlite3, sys
from nightshift.runtime import run
def work(db, check, audit):
    db.execute("INSERT INTO ledger VALUES('s','staged','h','p',2,'[]')")
    try:
        db.execute(sys.argv[2])
    except sqlite3.OperationalError as exc:
        if not db.in_transaction and exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
            os._exit(83)
        raise
run(sys.argv[1], work, max_seconds=0.2)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = subprocess.run([sys.executable, '-c', code, str(root), LONG_INSERT],
                                   cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=6)
            self.assertEqual(child.returncode, 83, child.stderr)
            with connection(root/'sandbox.sqlite') as db:
                intent = db.execute('SELECT run_id, event FROM audit').fetchall()
                self.assertEqual([row[1] for row in intent], ['RUN_STARTED'])
            run(root, lambda *_: None)
            with connection(root/'sandbox.sqlite') as db:
                events = db.execute('SELECT event,detail FROM audit WHERE run_id=? ORDER BY seq',
                                    (intent[0][0],)).fetchall()
                self.assertEqual([row[0] for row in events], ['RUN_STARTED', 'RUN_KILLED'])
                detail = json.loads(events[-1][1])
                self.assertEqual((detail['reason_code'], detail['new_business_writes'], detail['rollback_assertion']),
                                 ('RECOVERED_INTERRUPTED_RUN', 0, 'PASS'))
                self.assertEqual(db.execute('SELECT count(*) FROM ledger').fetchone()[0], 0)
            self.assertEqual(replay(root)['verified_runs'], 2)

    def test_step_limit_and_safe_marker_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for value in ['../out', root.parent/'out', 'monitor.json', 'sandbox.sqlite-wal',
                          'traces/stop', 'STOP:bad', 'NUL', '.']:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    stop_path(root, value)
            self.assertEqual(stop_path(root, root/'signals'/'halt.txt'), root/'signals'/'halt.txt')
            for options in [dict(max_steps=True), dict(max_steps=0), dict(max_seconds=float('nan')),
                            dict(max_seconds=86401), dict(max_seconds=0)]:
                with self.subTest(options=options), self.assertRaises(ValueError):
                    run(root, lambda *_: None, **options)
            def work(db, check, audit):
                audit('FIRST')
                db.execute("INSERT INTO ledger VALUES('s','staged','h','p',2,'[]')")
                audit('SECOND')
                self.fail('steps beyond the limit must never execute')
            rows = run(root, work, max_steps=1)
            self.assertEqual([r['event'] for r in rows], ['RUN_STARTED','FIRST','WATCHDOG_TRIP','RUN_KILLED'])
            detail = json.loads(rows[-1]['detail'])
            self.assertEqual((detail['reason_code'], detail['steps'], detail['new_business_writes']), ('MAX_STEPS',1,0))
            self.assertEqual(json.loads((root/'monitor.json').read_text())['status'], 'KILLED')
