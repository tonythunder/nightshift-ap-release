import sqlite3
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from nightshift.runtime import run, connection, Stopped
from nightshift.post import post_document, _retry, _savepoint, process
from nightshift.ingest import Document


def facts(number='I1'):
    return dict(vendor='V',invoice=number,date='2026-11-28',po='P',currency='USD',fee=0,
                subtotal=100,tax=0,total=100,lines=[('X',1,100)])


class Post(unittest.TestCase):
    def test_duplicate_vs_conflict_and_exact_threshold_no_ledger(self):
        master={'pos':{'P':dict(vendor='V',currency='USD',tax_cents=0,total_cents=100,
                                lines={'X':dict(qty=1,unit_cents=100)})},
                'received':{'P':Counter(X=1)}}
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            def work(db,check,audit):
                ordinary=facts()
                corrected=dict(ordinary,total=98)
                for doc,want in [(ordinary,'POSTED'),(ordinary,'DUPLICATE_SKIPPED'),(corrected,'HELD_CONFLICT')]:
                    result=post_document(db,master,doc,100,check)
                    self.assertEqual(result['status'],want)
            run(root/'normal',work)
            with connection(root/'normal'/'sandbox.sqlite') as db:
                self.assertEqual(db.execute('SELECT sum(cents) FROM ledger').fetchone()[0],100)
                self.assertEqual(db.execute('SELECT count(*) FROM review').fetchone()[0],1)
            def held(db,check,audit):
                got=post_document(db,master,facts(),99,check)
                self.assertEqual((got['outcome'],got['status']),('MATCHED','OVER_THRESHOLD'))
            run(root/'threshold',held)
            with connection(root/'threshold'/'sandbox.sqlite') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM ledger').fetchone()[0],0)
                self.assertEqual(db.execute('SELECT reason FROM review').fetchone()[0],'OVER_THRESHOLD')

    def test_io_retry_rolls_back_partial_document_and_limits_attempts(self):
        db=sqlite3.connect(':memory:')
        db.execute('CREATE TABLE attempts(value INTEGER)')
        calls=[]
        def fail():
            db.execute('INSERT INTO attempts VALUES(1)')
            calls.append(1)
            exc=sqlite3.OperationalError('test busy condition')
            exc.sqlite_errorcode=sqlite3.SQLITE_BUSY
            raise exc
        try:
            with patch('nightshift.post.time.sleep') as sleep:
                with self.assertRaises(sqlite3.OperationalError):
                    _retry(lambda: _savepoint(db,fail),lambda:None)
            self.assertEqual(len(calls),4)
            self.assertEqual([args[0][0] for args in sleep.call_args_list],[0.025,0.05,0.1])
            self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0],0)
        finally:
            db.close()

    def test_threshold_integer_only(self):
        for value in (True,'10000',-1):
            with self.assertRaises(ValueError):
                process('.', '.', value)

    def test_replayed_source_skips_before_parse_and_changed_content_still_checks_identity(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            batch=root/'batch'
            inbox=batch/'inbox'
            inbox.mkdir(parents=True)
            (batch/'purchase_orders.csv').write_text(
                'po,vendor,date,currency,sku,qty,unit_cents,tax_cents,total_cents\n'
                'P,V,2026-11-28,USD,X,1,100,0,100\n')
            (batch/'goods_receipts.csv').write_text('id,po,vendor,sku,accepted,rejected\nR,P,V,X,1,0\n')
            page='Vendor: V\nInvoice: I\nDate: 2026-11-28\nPO: P\nCurrency: USD\nLine: X | 1 | 1.00\nSubtotal: 1.00\nTax: 0.00\nTotal: 1.00'
            file=inbox/'ordinary.txt'
            file.write_text(page)
            def one():
                rows=process(batch,root/'sandbox')
                return json.loads(next(r['detail'] for r in rows if r['event']=='DOCUMENT_DECIDED'))
            self.assertEqual(one()['status'],'POSTED')
            with patch('nightshift.post.parse',side_effect=AssertionError('duplicate was reparsed')):
                self.assertTrue(one()['source_replay'])
            file.write_text(page.replace('1.00','1.01'))
            self.assertEqual(one()['status'],'HELD_CONFLICT')
            self.assertEqual(one()['status'],'DUPLICATE_SKIPPED')
            with connection(root/'sandbox'/'sandbox.sqlite') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM processed_sources').fetchone()[0],2)
                self.assertEqual(db.execute('SELECT count(*),sum(cents) FROM ledger').fetchone()[:],(1,100))
                # Simulate the v2 schema. Committed audit pairs suffice for an additive migration.
                db.execute('DROP TABLE processed_sources')
            with patch('nightshift.post.parse',side_effect=AssertionError('registered legacy source reparsed')):
                self.assertTrue(one()['source_replay'])

            # A cancellation after a fresh document's decision must also discard its registration.
            original_bytes=file.read_bytes()
            import hashlib
            def cancelled(_inbox, _check):
                yield Document('renamed.txt',original_bytes,hashlib.sha256(original_bytes).hexdigest())
                raise Stopped('test cancellation')
            with patch('nightshift.post.ingest',cancelled):
                stopped=process(batch,root/'sandbox')
            self.assertEqual(stopped[-1]['event'],'RUN_KILLED')
            with connection(root/'sandbox'/'sandbox.sqlite') as db:
                self.assertIsNone(db.execute("SELECT 1 FROM processed_sources WHERE source_name='renamed.txt'").fetchone())

            # No digest means no proof that two read failures refer to identical bytes.
            unknown=Document('denied.txt',b'','','unreadable')
            with patch('nightshift.post.ingest',return_value=[unknown]), \
                 patch('nightshift.post.parse',side_effect=ValueError('private-example-marker')):
                first=one()
                self.assertEqual(first['status'],'UNREADABLE')
                self.assertNotIn('private-example-marker',json.dumps(first))
                self.assertEqual(one()['status'],'UNREADABLE')
