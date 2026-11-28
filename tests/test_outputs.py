"""Open every report format and compare values with the persisted event and ledger."""
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from nightshift.outputs import write_outputs
from nightshift.runtime import run, request_stop


class Outputs(unittest.TestCase):
    def test_current_run_review_export_excludes_unchanged_replays(self):
        def work(replay):
            def batch(db,check,audit):
                for name,number,digest,cents,reason in (
                    ('one.csv','A','posted',1200,'POSTED'),
                    ('two.csv','=2+3','held',1200001,'OVER_THRESHOLD'),
                ):
                    audit('FILE_INGESTED',file=name)
                    if not replay:
                        if reason=='POSTED':
                            db.execute("INSERT INTO ledger VALUES('Demo',?,?, 'P1',?,'[]')",(number,digest,cents))
                        else:
                            db.execute("INSERT INTO review VALUES('Demo',?,?,?)",(number,digest,reason))
                    audit('DOCUMENT_DECIDED',file=name,invoice=number,vendor='Demo',cents=cents,
                          source_sha256='source',content_sha256=digest,po='P1',
                          status='DUPLICATE_SKIPPED' if replay else reason, reason=reason,
                          prior_disposition=reason if replay else None,
                          three_way_matched=not replay,po_pair_matched=not replay,
                          cleaning_counts={'controls_removed':2},internal_diff_cents=0,po_diff_cents=0,
                          evidence={'snippet':'DO-NOT-ECHO-REVIEW-SNIPPET'})
                audit('PO_WITHOUT_INVOICE',po='P2')
            return batch
        with TemporaryDirectory() as d:
            root=Path(d)
            first=run(root,work(False))
            dest=write_outputs(root,first)
            self.assertEqual(dest.parent,root/'outputs')
            with (dest/'exceptions.csv').open(encoding='utf-8-sig',newline='') as f:
                records=list(csv.DictReader(f))
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]['Invoice number'],"'=2+3")
            self.assertEqual(records[0]['Amount (cents)'],'1200001')
            self.assertEqual(records[0]['Reason code'],'OVER_THRESHOLD')
            self.assertIn('approver',records[0]['Suggested action'])
            with ZipFile(dest/'exceptions.xlsx') as z:
                self.assertIsNone(z.testzip())
                for member in z.namelist():
                    ET.fromstring(z.read(member))
                workbook=ET.fromstring(z.read('xl/workbook.xml'))
                self.assertEqual(workbook.find('.//{*}sheet').get('name'),'Exceptions')
                sheet=ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
                self.assertIsNone(sheet.find('.//{*}f'))
                invoice=sheet.find('.//{*}c[@r="A2"]')
                amount=sheet.find('.//{*}c[@r="C2"]')
                self.assertEqual(invoice.get('t'),'inlineStr')
                self.assertEqual(invoice.find('.//{*}t').text,'=2+3')
                self.assertEqual(amount.find('{*}v').text,'1200001')
            report=(dest/'run-report.md').read_text(encoding='utf-8')
            self.assertIn('New ledger amount in cents | 1200',report)
            self.assertIn('PO_WITHOUT_INVOICE | 1',report)
            self.assertIn('Three-way matches including approval holds | 2',report)
            self.assertIn('Vendor identity uses exact names',report)
            page=(dest/'review-dashboard.html').read_text(encoding='utf-8')
            self.assertIn('Approval required',page)
            self.assertIn('Input 02',page)
            self.assertIn('1,200,001',page)
            self.assertIn('Control characters removed</dt><dd>4</dd>',page)
            self.assertNotIn('DO-NOT-ECHO-REVIEW-SNIPPET',page)
            self.assertNotIn('=2+3',page)
            seal=json.loads((root/'traces'/(first[0]['run_id']+'.jsonl')).read_bytes().splitlines()[-1])
            self.assertIn(seal['event_sha256'],page)

            second=write_outputs(root,run(root,work(True)))
            self.assertNotEqual(dest,second)
            with (second/'exceptions.csv').open(encoding='utf-8-sig',newline='') as f:
                self.assertEqual(list(csv.DictReader(f)),[])
            self.assertIn('No documents newly held',(second/'review-dashboard.html').read_text(encoding='utf-8'))
            replay_report=(second/'run-report.md').read_text(encoding='utf-8')
            self.assertIn('New ledger writes | 0',replay_report)
            self.assertIn('New review queue writes | 0',replay_report)
            self.assertIn('Review rows after this run | 1',replay_report)
            baseline=(dest/'exceptions.xlsx').read_bytes()
            (dest/'review-dashboard.html').unlink()
            self.assertEqual(dest,write_outputs(root,first))
            self.assertEqual(page,(dest/'review-dashboard.html').read_text(encoding='utf-8'))
            self.assertEqual(baseline,(dest/'exceptions.xlsx').read_bytes())
            (dest/'run-report.md').write_text('human note',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'existing export'):
                write_outputs(root,first)
            self.assertEqual((dest/'run-report.md').read_text(encoding='utf-8'),'human note')

    def test_only_committed_and_completed_audit_exports(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            rows=run(root,lambda *args:None)
            tampered=rows.copy()
            tampered[0]={**rows[0],'detail':'{}'}
            with self.assertRaisesRegex(ValueError,'committed'):
                write_outputs(root,tampered)
            self.assertFalse((root/'outputs').exists())
            request_stop(root)
            killed=run(root,lambda *args:None)
            with self.assertRaisesRegex(ValueError,'completed'):
                write_outputs(root,killed)
            self.assertFalse((root/'outputs').exists())

    def test_dashboard_requires_verified_run_trace(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            rows=run(root,lambda *args:None)
            trace=root/'traces'/(rows[0]['run_id']+'.jsonl')
            trace.write_bytes(trace.read_bytes().replace(b'RUN_COMPLETED',b'RUN_CHANGED'))
            with self.assertRaisesRegex(ValueError,'trace differs'):
                write_outputs(root,rows)
            self.assertFalse((root/'outputs').exists())
