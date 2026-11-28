import tempfile
import threading
import unittest
from pathlib import Path
from nightshift.runtime import run, request_stop, connection


class Runtime(unittest.TestCase):
    def test_empty_and_inflight_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(run(root, lambda *args: None)[-1]['event'], 'RUN_COMPLETED')
            staged = threading.Event()
            def work(db, check, audit):
                db.execute("INSERT INTO ledger VALUES('v','1','h','p',100,'[]')")
                staged.set()
                for _ in range(500):
                    check()
                    threading.Event().wait(0.01)
                self.fail('stop did not cancel in-flight work')
            result = []
            worker = threading.Thread(target=lambda: result.extend(run(root, work)))
            worker.start()
            self.assertTrue(staged.wait(5))
            request_stop(root)
            worker.join(5)
            self.assertEqual(result[-1]['event'], 'RUN_KILLED')
            self.assertEqual(run(root, work)[-1]['event'], 'RUN_KILLED')
            with connection(root/'sandbox.sqlite') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM ledger').fetchone()[0], 0)
