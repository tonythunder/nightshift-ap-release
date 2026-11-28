import errno
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from nightshift.ingest import ingest


class Ingest(unittest.TestCase):
    def test_snapshot(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            for name in ('b.pdf','a.eml'):
                (root/name).write_bytes(name.encode())
            docs=list(ingest(root,lambda: None))
            self.assertEqual([doc.name for doc in docs],['a.eml','b.pdf'])
            self.assertEqual(docs[0].size,5)
            self.assertEqual(docs[0].digest,hashlib.sha256(b'a.eml').hexdigest())

    def test_one_unreadable_file_does_not_abort_batch(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            for name in ('locked.txt','next.txt'):
                (root/name).write_bytes(b'OK')
            real=Path.open
            def opened(path,*args,**kw):
                if path.name=='locked.txt':
                    raise PermissionError(errno.EACCES,'temporarily locked')
                return real(path,*args,**kw)
            with patch.object(Path,'open',opened), patch('nightshift.ingest.time.sleep') as sleep:
                docs=list(ingest(root,lambda: None))
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[0.01,0.02])
            self.assertTrue(docs[0].issue)
            self.assertEqual((docs[0].attempts,docs[0].size),(3,2))
            self.assertEqual(docs[1].data,b'OK')
