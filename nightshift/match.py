"""Exact invoice, purchase-order and receipt gates. Monetary units are cents."""
import csv
import re
from collections import Counter, defaultdict
from datetime import date


def _uint(row, key, minimum=0):
    value = row[key]
    if not re.fullmatch(r'[0-9]{1,18}', value):
        raise ValueError(f'invalid {key} in purchasing CSV')
    number = int(value)
    if number < minimum:
        raise ValueError(f'{key} below minimum in purchasing CSV')
    return number


def _rows(path, required):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or not required.issubset(fields):
            raise ValueError(f'invalid headers in {path.name}')
        for row in reader:
            if None in row or any(not row[key] for key in required):
                raise ValueError(f'missing purchasing field at {path.name}:{reader.line_num}')
            yield row


def load_master(batch, check):
    """Validate authoritative CSVs once. Ambiguous master data blocks the batch."""
    orders = {}
    required = {'po','vendor','date','currency','sku','qty','unit_cents','tax_cents','total_cents'}
    for row in _rows(batch/'purchase_orders.csv', required):
        check()
        date.fromisoformat(row['date'])
        header = {key: row[key] for key in ('vendor','date','currency')}
        header.update(tax_cents=_uint(row,'tax_cents'), total_cents=_uint(row,'total_cents'))
        po = orders.setdefault(row['po'],{**header,'lines':{}})
        if any(po[key] != value for key,value in header.items()) or row['sku'] in po['lines']:
            raise ValueError('ambiguous purchase order or repeated SKU')
        po['lines'][row['sku']] = {'qty': _uint(row,'qty',1), 'unit_cents': _uint(row,'unit_cents')}
    for po in orders.values():
        subtotal = sum(line['qty']*line['unit_cents'] for line in po['lines'].values())
        if subtotal + po['tax_cents'] != po['total_cents']:
            raise ValueError('purchase order is internally inconsistent')
    received = defaultdict(Counter)
    receipt_owner = {}
    seen = set()
    for row in _rows(batch/'goods_receipts.csv',{'id','po','vendor','sku','accepted','rejected'}):
        check()
        if 'date' in row:
            date.fromisoformat(row['date'])
        po = orders.get(row['po'])
        key = row['id'],row['sku']
        if (not po or po['vendor'] != row['vendor'] or row['sku'] not in po['lines']
                or key in seen or receipt_owner.setdefault(row['id'],row['po']) != row['po']):
            raise ValueError('ambiguous or unlinked goods receipt')
        seen.add(key)
        received[row['po']][row['sku']] += _uint(row,'accepted')
        _uint(row,'rejected')
    return {'pos':orders, 'received':received}


def match(invoice, master, billed, threshold_cents):
    """Return traceable gates and disposition. Internal delta is computed minus stated."""
    ref = invoice['po']
    po = master['pos'].get(ref)
    subtotal = sum(qty * price for _,qty,price in invoice['lines'])
    internal_delta = subtotal + invoice['tax'] - invoice['total']
    result = dict(internal_diff_cents=internal_delta, po_diff_cents=None,
                  line_subtotal_cents=subtotal, stated_tax_cents=invoice['tax'],
                  po_pair_matched=False, three_way_matched=False)

    def decision(code, reason, outcome='ANOMALY'):
        return dict(result, outcome=outcome, status=code, disposition=code, reason=reason)

    if not po:
        return decision('MISSING_PO','no purchase order with this exact reference','UNMATCHED_PO')
    result['po_diff_cents'] = invoice['total'] - po['total_cents']
    if po['vendor'] != invoice['vendor']:
        return decision('MISSING_PO','referenced order belongs to a different exact vendor','UNMATCHED_PO')
    if internal_delta:
        return decision('AMOUNT_MISMATCH','line sum plus stated tax differs from stated total')
    if result['po_diff_cents']:
        return decision('AMOUNT_MISMATCH','stated invoice total differs from authorized PO total')
    if subtotal != invoice['subtotal'] or po['tax_cents'] != invoice['tax']:
        return decision('AMOUNT_MISMATCH','printed subtotal or stated tax differs from line or PO evidence')
    if po['currency'] != invoice['currency'] or invoice['fee']:
        return decision('AMOUNT_MISMATCH','currency differs or an unapproved fee is present')
    quantities = Counter()
    for sku, qty, price in invoice['lines']:
        authorized = po['lines'].get(sku)
        if authorized is None or authorized['unit_cents'] != price:
            return decision('AMOUNT_MISMATCH','SKU or unit price differs from the order')
        quantities[sku] += qty
    if any(qty > po['lines'][sku]['qty'] for sku,qty in quantities.items()):
        return decision('QTY_OVERFLOW','invoice quantity exceeds order')
    result['po_pair_matched'] = True
    received = master['received'].get(ref, {})
    for sku, authorized in po['lines'].items():
        delivered = received.get(sku,0)
        cumulative = billed.get(sku,0) + quantities[sku]
        if delivered > authorized['qty'] or cumulative > delivered:
            result.update(sku=sku, approved_qty=authorized['qty'], received_qty=delivered,
                          cumulative_invoice_qty=cumulative)
            return decision('QTY_OVERFLOW','approved >= accepted >= cumulative billed quantity fails')
    result['three_way_matched'] = True
    if invoice['total'] > threshold_cents:
        return decision('OVER_THRESHOLD','three-way match exceeds automatic posting limit','MATCHED')
    return decision('POSTED','invoice, purchase order and accepted receipts agree','MATCHED')
