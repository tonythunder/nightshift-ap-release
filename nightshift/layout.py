"""Conservative invoice labels and table layouts. Values are never fuzzy-matched."""
import re


def _key(label):
    return ' '.join(label.strip().casefold().replace('_',' ').split()).rstrip(':').strip()


LABELS = {
    'vendor': ('vendor','supplier','bill from','supplier name','vendor name'),
    'invoice': ('invoice','invoice no','invoice no.','invoice number','invoice #','invoice id'),
    'date': ('date','invoice date','date issued','issue date'),
    'po': ('po','po no','po no.','po number','po #','purchase order','purchase order number'),
    'currency': ('currency','currency code'),
    'subtotal': ('subtotal','sub total','net subtotal'),
    'tax': ('tax','tax amount','sales tax'),
    'total': ('total','grand total','amount due','invoice total','total due'),
    'line': ('line',),
    'fee': ('fee',),
}
FIELD = {label:field for field,labels in LABELS.items() for label in labels}
LONG_LABEL = re.compile(r'^\s*('+ '|'.join(re.escape(k) for k in sorted(FIELD,key=len,reverse=True) if ' ' in k)+r')\s+(.+?)\s*$',re.I)
COLUMNS = {
    'sku': ('sku','item code','product code','item id','item no','item no.'),
    'qty': ('qty','qty.','quantity','billed qty'),
    'price': ('unit price','unit cost','price per unit','unit rate'),
    'description': ('description','item description'),
    'amount': ('amount','line total','extended amount','line amount'),
}
COLUMN = {label:column for column,labels in COLUMNS.items() for label in labels}
ITEM_COLUMNS = {'sku','qty','price'}


def field_line(line):
    label,sep,value=line.partition(':')
    if sep:
        return FIELD.get(_key(label)),value.strip()
    # A literal number sign explicitly separates the identifier when ':' is absent.
    marked = re.fullmatch(r'\s*(invoice|po)\s*#\s*([^\s#:][^:]*)',line,re.I)
    if marked:
        return marked[1].lower(),marked[2].strip()
    explicit=LONG_LABEL.fullmatch(line)
    if explicit:
        return FIELD[_key(explicit[1])],explicit[2].strip()
    return None,''


class AmbiguousLayout(ValueError):
    pass


def render_rows(rows, ambiguous):
    """Return normalized lines or None for an unrelated layout table."""
    has_item_header=any(ITEM_COLUMNS.intersection(COLUMN.get(_key(c)) for c in row) for row in rows)
    emitted=[]
    header=None
    observed_items=False
    for cells in rows:
        if not any(cells):
            continue
        names=[COLUMN.get(_key(c)) for c in cells]
        if ITEM_COLUMNS.intersection(names) and header is None:
            if not ITEM_COLUMNS.issubset(names) or None in names or len(set(names))!=len(names):
                raise AmbiguousLayout()
            header=names
            continue
        scalar=FIELD.get(_key(cells[0]))
        if len(cells)==2 and scalar and scalar!='line':
            emitted.append(f'{scalar}: {cells[1]}')
        elif header is not None:
            if len(cells)!=len(header):
                raise AmbiguousLayout()
            row=dict(zip(header,cells))
            values=[row[k] for k in ('sku','qty','price')]
            if 'amount' in row:
                values.append(row['amount'])
            if any(not v or '|' in v for v in values):
                raise AmbiguousLayout()
            emitted.append('Line: '+' | '.join(values))
            observed_items=True
        elif emitted:
            # Do not drop an unknown row from a table we would otherwise consume.
            raise AmbiguousLayout()
        else:
            # Keep unrelated tables intact. A later recognized header or field
            # may follow a title row but we must not drop a data-bearing row.
            if len(cells)>1:
                if has_item_header:
                    raise AmbiguousLayout()
                return None
    if header and not observed_items:
        raise AmbiguousLayout()
    if (header or emitted) and ambiguous:
        raise AmbiguousLayout()
    return '\n'.join(emitted) if emitted else None


class TableCapture:
    """Track visible table cells and their offsets in the flattened page."""
    def __init__(self):
        self.depth=0
        self.replacements=[]
        self.issue=False

    def start(self,tag,attrs,offset):
        if tag=='table':
            if self.depth==0:
                self.start_offset=offset
                self.rows=[]
                self.row=None
                self.cell=None
                self.ambiguous=False
            else:
                self.ambiguous=True
            self.depth+=1
        elif self.depth==1:
            if tag=='tr':
                self.flush_row()
                self.row=[]
            elif tag in ('td','th'):
                self.flush_cell()
                if self.row is None:
                    self.row=[]
                self.cell=[]
                if any(attrs.get(k,'1')!='1' for k in ('colspan','rowspan')):
                    self.ambiguous=True
            elif tag in ('br','p','div') and self.cell is not None:
                self.cell.append(' ')

    def text(self,value):
        if self.depth==1 and self.cell is not None:
            self.cell.append(value)

    def flush_cell(self):
        if self.cell is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell=None

    def flush_row(self):
        self.flush_cell()
        if self.row is not None:
            self.rows.append(self.row)
            self.row=None

    def end(self,tag,offset):
        if self.depth==1:
            if tag in ('td','th'):
                self.flush_cell()
            if tag in ('tr','table'):
                self.flush_row()
        if tag=='table' and self.depth:
            self.depth-=1
            if self.depth==0:
                try:
                    rendered=render_rows(self.rows,self.ambiguous)
                except AmbiguousLayout:
                    self.issue=True
                    return
                if rendered is not None:
                    self.replacements.append((self.start_offset,offset,'\n'+rendered+'\n'))

    def for_fields(self,pieces):
        result=[]
        start=0
        for left,right,replacement in self.replacements:
            result.extend(pieces[start:left])
            result.append(replacement)
            start=right
        result.extend(pieces[start:])
        return ''.join(result)


class FieldText(str):
    """Visible page with a separate deterministic layout view used for fields."""
    def __new__(cls,text,fields,ambiguous):
        obj=super().__new__(cls,text)
        obj.fields=fields
        obj.ambiguous=ambiguous
        return obj
