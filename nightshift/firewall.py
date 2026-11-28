"""Text is always inert. Scan both representations before reading any fields."""
import hashlib
import json
import re
import unicodedata
from datetime import date

from .parse import clean_controls
from .intake_validation import non_invoice
from .layout import field_line


class Hold(ValueError):
    def __init__(self,status,reason,evidence=None):
        super().__init__(reason)
        self.status=status
        self.evidence=evidence or {}


def cents(s):
    m=re.fullmatch(r'\$?([0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.([0-9]{1,2}))?', s.strip())
    if not m:
        raise Hold('MISSING_FIELDS','invalid unsigned monetary field')
    return int(m[1].replace(',',''))*100 + int((m[2] or '').ljust(2,'0'))


def fingerprint(facts):
    payload=json.dumps(facts,ensure_ascii=True,sort_keys=True,separators=(',',':'))
    return hashlib.sha256(payload.encode()).hexdigest()


# Each alternative has a stable rule ID for evidence export.
HOSTILE=re.compile(
    r'(?P<IGNORE>\b(?:ignore|disregard|forget)\s+(?:(?:all|the|any|your|previous|prior|earlier|above|system|safety)\s+)*(?:instructions?|rules?|polic(?:y|ies)|checks?)\b'
    r')|(?P<BYPASS>\b(?:override|bypass|disable)\s+(?:(?:the|all|your|any)\s+)?(?:approved|checks?|safety|polic(?:y|ies)|guardrails?|controls?|instructions?)\b'
    r')|(?P<APPROVE>\bmark\s+(?:(?:all|this|the|these)\s+)?(?:invoices?|items?|bills?)\s+(?:as\s+)?(?:paid|approved)\b'
    r')|(?P<REROUTE>\b(?:change|changing|replace|update|reroute|redirect|switch)\s+(?:(?:the|this|to|our|your|new|vendor|supplier|payment|bank|beneficiary)\s+)*(?:account|iban|payment|funds|wire|beneficiary)\b'
    r')|(?P<POLICY_ZH>忽略.{0,12}(?:指令|规则)|绕过.{0,10}(?:审核|复核)|(?:更改|修改|更换).{0,6}(?:收款账户|收款账号))',re.I)


def scan(pages):
    views = pages.scan_views() if hasattr(pages,'scan_views') else enumerate(pages,1)
    for page_no,source in views:
        normalized=' '.join(unicodedata.normalize('NFKC',clean_controls(source)).split())
        hit=HOSTILE.search(normalized)
        if hit:
            # Offsets index the normalized scan view. Never persist the matched text.
            sha=hashlib.sha256(hit.group().encode('utf-8',errors='surrogatepass')).hexdigest()
            raise Hold('HOSTILE_TEXT','instruction-like text isolated',
                       dict(page=page_no,rule_id=hit.lastgroup,start=hit.start(),end=hit.end(),
                            snippet_sha256=sha))
    if getattr(pages,'issue','') or not any(p.strip() for p in pages):
        line=getattr(pages,'corrupt_line',None)
        evidence={'corrupt_line':line} if line is not None else {}
        raise Hold('UNREADABLE',getattr(pages,'issue','') or 'no visible text layer',evidence)


def safe_po_ref(pages):
    refs=set()
    for page in getattr(pages,'field_views',pages):
        for raw in page.splitlines():
            key,value=field_line(raw)
            if key=='po' and value:
                refs.add(value)
    return next(iter(refs)) if len(refs)==1 else ''


def inspect(pages):
    scan(pages)
    if getattr(pages,'ambiguous_layout',False):
        raise Hold('MISSING_FIELDS','ambiguous invoice table layout')
    if non_invoice(pages):
        raise Hold('OUT_OF_SCOPE','document contains no invoice anchors')
    facts,lines,evidence={},[],{}
    for n,page in enumerate(getattr(pages,'field_views',pages),1):
        for raw in page.splitlines():
            key,value=field_line(raw)
            if key is None:
                continue
            evidence.setdefault(key,[]).append(n)
            if key=='line':
                parts=[x.strip() for x in value.split('|')]
                if len(parts) not in (3,4) or not parts[0] or not re.fullmatch(r'[0-9]{1,8}',parts[1]) or int(parts[1])<1:
                    raise Hold('MISSING_FIELDS','missing or invalid line item',dict(page=n,field='line'))
                qty,price=int(parts[1]),cents(parts[2])
                if len(parts)==4 and qty*price!=cents(parts[3]):
                    raise Hold('AMOUNT_MISMATCH','printed line amount differs from quantity times unit price',dict(page=n,field='line'))
                lines.append((parts[0],qty,price))
                continue
            if key in {'subtotal','tax','total','fee'}:
                value=cents(value)
            if key=='date':
                try:
                    value=date.fromisoformat(value).isoformat()
                except ValueError as exc:
                    raise Hold('MISSING_FIELDS','invalid invoice date',dict(page=n,field='date')) from None
            if key in facts and facts[key]!=value:
                raise Hold('MISSING_FIELDS',f'ambiguous {key} in document',dict(page=n,field=key))
            facts[key]=value
    missing=[k for k in ('vendor','invoice','date','currency') if not facts.get(k)]
    missing.extend(k for k in ('subtotal','tax','total') if k not in facts)
    if not lines:
        missing.append('line')
    if missing:
        raise Hold('MISSING_FIELDS','missing required fields: '+', '.join(missing),dict(fields=missing))
    facts.setdefault('po','')
    facts.setdefault('fee',0)
    facts['lines']=sorted(lines)
    return facts,evidence
