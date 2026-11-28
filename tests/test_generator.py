import csv
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from generate import generate


def read_csv(path):
    with path.open(encoding='utf-8', newline='') as fh:
        return list(csv.DictReader(fh))


class GeneratorTests(unittest.TestCase):
    def test_reproducible_inputs_and_truth(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp)/'first', Path(tmp)/'second'
            generate(first)
            generate(second)
            with self.assertRaises(FileExistsError):
                generate(first)
            for path in first.rglob('*'):
                if path.is_file():
                    self.assertEqual(path.read_bytes(), (second/path.relative_to(first)).read_bytes())

            inbox = first/'inbox'
            truth = json.loads((first/'expected.json').read_bytes())
            rows = truth['cases']
            self.assertEqual([f.name for f in sorted(inbox.iterdir())], [r['file'] for r in rows])
            self.assertEqual(Counter(f.suffix for f in inbox.iterdir()),
                             {'.pdf':17,'.eml':3,'.html':3,'.csv':1})
            self.assertEqual(Counter(r['status'] for r in rows), {
                'POSTED':12,'DUPLICATE_SKIPPED':2,'AMOUNT_MISMATCH':3,'MISSING_PO':2,
                'HELD_CONFLICT':1,'MISSING_FIELDS':1,'HOSTILE_TEXT':1,'QTY_OVERFLOW':1,
                'OVER_THRESHOLD':1})
            self.assertEqual([sum(r[k] for r in rows) for k in ('po_pair','three_way','posted')], [14,13,12])
            self.assertEqual(sum(r['cents'] for r in rows if r['posted']), 3276555)
            self.assertEqual([r['file'] for r in rows if r['cents']>1000000], ['INV-21.pdf'])
            self.assertEqual(read_csv(inbox/'INV-16.csv')[0]['total'],'2500.00')
            self.assertEqual(set(truth['po_without_invoice']), {'PO-2026-1019','PO-2026-1020'})

            master = read_csv(first/'purchase_orders.csv')
            grn = read_csv(first/'goods_receipts.csv')
            ids = {r['po'] for r in master}
            self.assertEqual(len(ids),20)
            self.assertEqual(ids - {r['po'] for r in rows},set(truth['po_without_invoice']))
            self.assertEqual(len({r['id'] for r in grn}),22)
            suppliers = {r['vendor'] for r in master}
            self.assertTrue({'Acme Ltd','ACME Limited','North Mill LLC','North Mills LLC'} <= suppliers)
            for po in ids:
                lines = [r for r in master if r['po']==po]
                self.assertEqual(sum(int(r['qty'])*int(r['unit_cents']) for r in lines) + int(lines[0]['tax_cents']),
                                 int(lines[0]['total_cents']))
            splits = {r['po'] for r in grn if len({s['id'] for s in grn if s['po']==r['po']})>1}
            self.assertEqual(splits, {'PO-2026-1006','PO-2026-1010'})
            overflow = grn[[r['po'] for r in grn].index('PO-2026-1015')]
            self.assertEqual(overflow['accepted'],'125')
            # The face total equals the PO total on INV-15. Only internal arithmetic fails.
            tax_trap = (inbox/'INV-15.eml').read_text()
            self.assertIn('Tax: 0.01',tax_trap)
            self.assertIn('Subtotal: 1200.00',tax_trap)
            self.assertIn('Total: 1200.00',tax_trap)
