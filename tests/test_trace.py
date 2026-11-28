import tempfile
import unittest
from pathlib import Path
from nightshift.runtime import run, connection
from nightshift.trace import replay, recover_exports


class Trace(unittest.TestCase):
    def test_republish_interrupted_export_from_committed_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            run(root,lambda *args:None)
            trace=next((root/'traces').glob('*.jsonl'))
            original=trace.read_bytes()
            trace.rename(trace.with_suffix('.partial'))
            with connection(root/'sandbox.sqlite') as db:
                recover_exports(root,db)
            self.assertEqual(trace.read_bytes(),original)
            self.assertEqual(replay(root)['verified_runs'],1)

    def test_full_and_truncated(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            run(root,lambda *args:None)
            self.assertEqual(replay(root)['verified_runs'],1)
            trace=next((root/'traces').glob('*.jsonl'))
            trace.write_bytes(trace.read_bytes().splitlines(keepends=True)[0])
            with self.assertRaises(ValueError):
                replay(root)
