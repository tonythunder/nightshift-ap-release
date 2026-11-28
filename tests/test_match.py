import csv
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from nightshift.match import load_master, match


def sample():
    master={'pos':{'P':dict(vendor='Acme Ltd',date='2026-11-28',currency='USD',
                             tax_cents=1,total_cents=298,lines={'X':dict(qty=3,unit_cents=99)})},
            'received':{'P':Counter(X=3)}}
    invoice=dict(vendor='Acme Ltd',po='P',currency='USD',invoice='I',date='2026-11-28',
                 fee=0,subtotal=297,tax=1,total=298,lines=[('X',3,99)])
    return master,invoice


class Match(unittest.TestCase):
    def test_tax_uses_stated_cents_and_internal_error_wins_even_if_po_agrees(self):
        master,invoice=sample()
        ok=match(invoice,master,{},1_000_000)
        self.assertEqual(ok['status'],'POSTED')
        self.assertTrue(ok['three_way_matched'])
        broken=match(dict(invoice,tax=2),master,{},1_000_000)
        self.assertEqual((broken['status'],broken['internal_diff_cents'],broken['po_diff_cents']),
                         ('AMOUNT_MISMATCH',1,0))
        self.assertFalse(broken['po_pair_matched'])

    def test_half_cent_is_never_rounded_and_po_delta_separate(self):
        master,invoice=sample()
        # Price and amount add up internally, but exceed the authorized PO by 1 cent.
        discrepancy=match(dict(invoice,tax=2,total=299),master,{},1_000_000)
        self.assertEqual((discrepancy['status'],discrepancy['internal_diff_cents'],discrepancy['po_diff_cents']),
                         ('AMOUNT_MISMATCH',0,1))

    def test_threshold_boundary_and_quantity(self):
        master,invoice=sample()
        for threshold,wanted in [(297,'OVER_THRESHOLD'),(298,'POSTED')]:
            result=match(invoice,master,{},threshold)
            self.assertEqual(result['status'],wanted)
            self.assertEqual(result['outcome'],'MATCHED')
            self.assertTrue(result['three_way_matched'])
        for accepted,prior in [(4,0),(2,0),(3,1)]:
            master['received']['P']['X']=accepted
            result=match(invoice,master,{'X':prior},298)
            self.assertEqual(result['status'],'QTY_OVERFLOW')
            self.assertTrue(result['po_pair_matched'])
            self.assertFalse(result['three_way_matched'])

    def test_near_names_do_not_merge(self):
        master,invoice=sample()
        result=match(dict(invoice,vendor='ACME LIMITED'),master,{},1000)
        self.assertEqual(result['status'],'MISSING_PO')
        self.assertFalse(result['po_pair_matched'])

    def test_invalid_master_cannot_drive_payment(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'purchase_orders.csv').write_text(
                'po,vendor,date,currency,sku,qty,unit_cents,tax_cents,total_cents\n'
                'P,V,2026-11-28,USD,X,2,100,7,206\n',encoding='utf8')
            with self.assertRaisesRegex(ValueError,'internally inconsistent'):
                load_master(root,lambda:None)
