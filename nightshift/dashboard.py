"""Self-contained, read-only view of policy decisions and verified audit data."""
from collections import Counter
from html import escape
import re


REASONS = {
    'AMOUNT_MISMATCH': 'Amount mismatch',
    'MISSING_PO': 'Missing purchase order',
    'QTY_OVERFLOW': 'Quantity limit',
    'HELD_CONFLICT': 'Conflicting revision',
    'HOSTILE_TEXT': 'Text policy hold',
    'UNREADABLE': 'Unreadable document',
    'MISSING_FIELDS': 'Missing invoice fields',
    'OUT_OF_SCOPE': 'Outside invoice scope',
    'OVER_THRESHOLD': 'Approval required',
    'IO_FAILURE': 'Document I/O failure',
}
SANITATION = {
    'changed_pages': 'Changed pages or parts',
    'controls_removed': 'Control characters removed',
    'removed_hidden_nodes': 'Hidden HTML nodes',
    'hidden_text_ops': 'Hidden PDF text operations',
    'headers_changed': 'Changed mail headers',
    'ignored_attachments': 'Attachments skipped',
}


def _amount(value, signed=False):
    if type(value) is not int:
        return '<span class="muted" aria-label="unavailable">—</span>'
    return format(value, '+,d' if signed and value else ',d')


def _context(item):
    status = item['status']
    if status == 'QTY_OVERFLOW':
        return 'Approved {} · Received {} · Billed {}'.format(
            *(_amount(item.get(k)) for k in ('approved_qty','received_qty','cumulative_invoice_qty')))
    if status == 'OVER_THRESHOLD':
        return 'Approval limit {} cents'.format(_amount(item.get('threshold_cents')))
    if item.get('subreason') == 'non_invoice_document':
        return 'Non-invoice document'
    line = item.get('evidence', {}).get('corrupt_line')
    if type(line) is int and line > 0:
        return f'Malformed record at line {line:,}'
    return ''


def _exception_rows(decisions):
    rows = []
    for position, item in enumerate(decisions, 1):
        if item['status'] in ('POSTED', 'DUPLICATE_SKIPPED'):
            continue
        # Identify untrusted inputs by ingestion order and a validated digest.
        # No invoice text, filename, error message or snippet is echoed into this view.
        source = item.get('source_sha256', '')
        suffix = (f'<small><code>{source[:12]}</code></small>'
                  if isinstance(source, str) and re.fullmatch('[0-9a-f]{64}', source) else '')
        explanation = _context(item)
        rows.append(f'<tr><th scope="row">Input {position:02d}{suffix}</th>'
                    f'<td>{escape(REASONS.get(item["status"], "Review required"))}'
                    f'<small>{explanation}</small></td>'
                    f'<td class="num">{_amount(item.get("cents"))}</td>'
                    f'<td class="num">{_amount(item.get("internal_diff_cents"), True)}</td>'
                    f'<td class="num">{_amount(item.get("po_diff_cents"), True)}</td></tr>')
    return ''.join(rows)


STYLE = """
*{box-sizing:border-box}html{color-scheme:light}body{margin:0;background:#f2f4f0;color:#1b292b;font:16px/1.45 system-ui,sans-serif}
main{max-width:1440px;margin:0 auto;padding:25px clamp(18px,4vw,60px) 44px}.top,.mast,.section-title,.metric-row,.checks div{display:flex;align-items:center;justify-content:space-between;gap:1rem}
.top{border-bottom:1px solid #c6cfca;padding-bottom:14px;font-size:.9rem}.brand{font-weight:750}.tag{color:#206647;background:#deefe3;border:1px solid #b5d3bd;padding:.25rem .65rem;border-radius:20px;font-weight:650}
.mast{margin:20px 0 16px;align-items:flex-end;flex-wrap:wrap}h1,h2,p{margin:0}h1{font-size:clamp(1.9rem,4vw,3.2rem);line-height:1.04;letter-spacing:-.045em}h2{font-size:1.06rem}.muted,small,.caption{color:#546864}.caption,small{font-size:.8rem}code,.num{font-family:ui-monospace,Consolas,monospace;font-variant-numeric:tabular-nums}
.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));overflow:hidden;border-radius:9px;background:#163d3b;color:#f4f9f5}
.metric{padding:14px 20px;border-left:1px solid #416260}.metric:first-child{border:0}.metric span{display:block;font-size:.85rem;color:#c5d9d3}.metric strong{font-variant-numeric:tabular-nums;font-size:2rem;color:white}
.metric-row{padding:.6rem 0 .9rem;justify-content:flex-start;flex-wrap:wrap;gap:.4rem 1.4rem;font-size:.85rem;color:#405450}.metric-row b{color:#263d37}
.grid{display:grid;grid-template-columns:minmax(0,2.4fr) minmax(242px,1fr);align-items:start;gap:16px}.card{background:white;border:1px solid #ccd5ce;border-radius:9px;overflow:hidden}.section-title{padding:16px 18px 8px;align-items:baseline}.inset{padding:0 18px 12px}.table-scroll{overflow:auto}
table{border-collapse:collapse;width:100%;font-size:.83rem}thead{background:#e9eee9;color:#405550}th,td{padding:9px 12px;border-bottom:1px solid #e5eae5;text-align:left}thead th{font-size:.75rem;font-weight:650}tbody th{white-space:nowrap;font-weight:620}td.num,th.num{text-align:right}.num{white-space:nowrap}small{display:block;font-size:.69rem}.empty{padding:18px;color:#456459}
aside{display:grid;gap:14px}.checks{margin:0;padding:0 18px 14px}.checks div{padding:5px 0;border-bottom:1px solid #e8ece8;font-size:.84rem}.checks div:last-child{border:0}.checks dd{margin:0;font:600 .9rem ui-monospace,Consolas,monospace}.seal{overflow-wrap:anywhere;display:block;color:#435d54;font-size:.73rem;margin-top:8px}.audit{padding:3px 18px 16px}.foot{padding:12px 18px}
@media(max-width:820px){.grid{grid-template-columns:1fr}.metric{padding:12px}.mast{gap:.5rem}}@media(max-width:520px){.metrics{grid-template-columns:repeat(2,1fr)}.metric{border-bottom:1px solid #416260}.run-id{overflow-wrap:anywhere}th,td{padding:7px}}
"""


def dashboard(run_id, decisions, posted_cents, event_count, verified_seal):
    counts = Counter(d['status'] for d in decisions)
    review = len(decisions) - counts['POSTED'] - counts['DUPLICATE_SKIPPED']
    funnel = [('Inputs received', len(decisions)),
              ('Invoice + PO matches', sum(bool(d.get('po_pair_matched')) for d in decisions)),
              ('Three-way matches', sum(bool(d.get('three_way_matched')) for d in decisions)),
              ('Posted to ledger', counts['POSTED'])]
    metrics = ''.join(f'<div class="metric"><span>{label}</span><strong>{n:,}</strong></div>'
                      for label, n in funnel)
    cleaned = Counter()
    for d in decisions:
        fields = d.get('cleaning_counts', {})
        for key in SANITATION:
            n = fields.get(key)
            if type(n) is int and n > 0:
                cleaned[key] += n
    checks = ''.join(f'<div><dt>{label}</dt><dd>{cleaned[key]:,}</dd></div>'
                     for key, label in SANITATION.items())
    rows = _exception_rows(decisions)
    table = (f'<div class="table-scroll"><table><thead><tr><th>Source</th><th>Reason</th>'
             f'<th class="num">Invoice</th><th class="num">Internal Δ</th><th class="num">PO Δ</th>'
             f'</tr></thead><tbody>{rows}</tbody></table></div>'
             if rows else '<p class="empty">No documents newly held for review.</p>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Nightshift AP | Review dashboard</title><style>{STYLE}</style></head>
<body><main><header class="top"><span class="brand">Nightshift AP</span><span class="tag">Audit chain verified</span></header>
<div class="mast"><h1>Invoice reconciliation</h1><span class="caption run-id">Run <code>{escape(run_id)}</code></span></div>
<section class="metrics" aria-label="Reconciliation funnel">{metrics}</section>
<div class="metric-row"><span>New review items <b>{review:,}</b></span><span>Duplicate skips <b>{counts['DUPLICATE_SKIPPED']:,}</b></span><span>Posted amount <b>{posted_cents:,} cents</b></span></div>
<div class="grid"><section class="card"><div class="section-title"><h2>Review queue</h2><span class="caption">Amounts in cents</span></div>
<p class="inset caption">Internal Δ = line sum + tax − stated total. PO Δ = stated total − approved total.</p>
{table}<p class="foot caption">Source numbers follow inbox order. A dash marks an unavailable amount.</p></section>
<aside><section class="card"><div class="section-title"><h2>Input sanitation</h2></div><dl class="checks">{checks}</dl></section>
<section class="card"><div class="section-title"><h2>Audit integrity</h2></div><div class="audit"><b>{event_count:,} events verified</b>
<p class="caption">At export, every JSONL event and preceding hash matched the committed SQLite audit for this run.</p>
<code class="seal">{escape(verified_seal)}</code></div></section></aside></div></main></body></html>"""
