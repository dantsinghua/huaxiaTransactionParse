"""Conservative single-message collateral lexer, embeddable in a Dify Code node.

No I/O or application imports. A non-None result covers the complete message;
unrecognized rows, conflicting columns and mixed financing messages defer to LLM.
Omitted fields use the defaults in schemas/contract.json at the caller boundary.
"""
import csv
import re
import unicodedata
from decimal import Decimal, InvalidOperation


_CODE = re.compile(r'(\d{6,12})(?:\.([A-Za-z]{2,4}))?')
_NUMBER = r'\d+(?:\.\d+)?'
_AMOUNT = re.compile(r'(' + _NUMBER + r')\s*(kw|k|w|e|亿元|万元|亿|万|元)?', re.I)
_RATING = re.compile(r'(?:AAA|AA|A|BBB|BB|B|CCC|CC|C|D)[+-]?')
_TENOR = re.compile(r'(?:隔夜|[1-9]\d*\s*(?:[dDmM]|天|日|个月|月))')
_REQUEST = re.compile(r'(?:核?对|验|兑|看)(?:一下|一批|一波|[对验兑看下个波过完])?券|券(?:能|可以|可否|能否|麻烦|请|帮).{0,6}(?:看|验|兑|核对)(?:一下)?')
_STATUS = {'通过': '通过', '合格': '通过', '可质押': '通过', '是': '通过',
           '不通过': '不通过', '不合格': '不通过', '不可质押': '不通过', '否': '不通过'}
_ACCOUNT = re.compile(
    r'(借入|借出)(?:账户|帐户|户)\s*[:：]\s*([^\n，,；;。]+?)'
    r'(?=\s*(?:(?:借入|借出)(?:账户|帐户|户)\s*[:：]|期限\s*[:：]?)|[\n，,；;。]|$)')


def _norm(text):
    return unicodedata.normalize('NFKC', text).strip()


def _cells(line):
    """Split delimiters outside parentheses; leave original cell spelling intact."""
    if '|' in line:
        return [s.strip() for s in re.split(r'\|+', line.strip().strip('|').rstrip(','))]
    if ',' in line and not re.search(r'\d,\d{3}(?:\D|$)', line):
        return [s.strip() for s in next(csv.reader([line.rstrip(',')], strict=True))]
    cells, start, depth = [], None, 0
    for i, char in enumerate(line):
        if char.isspace() and depth == 0:
            if start is not None:
                cells.append(line[start:i])
                start = None
            continue
        if start is None:
            start = i
        if char in '(（':
            depth += 1
        elif char in ')）':
            depth -= 1
            if depth < 0:
                raise ValueError('unbalanced parentheses')
    if depth:
        raise ValueError('unbalanced parentheses')
    if start is not None:
        cells.append(line[start:])
    return cells


def _tenor(raw):
    value = _norm(raw).replace(' ', '').upper()
    if value == '隔夜':
        return '1D'
    match = re.fullmatch(r'([1-9]\d*)(D|M|天|日|个月|月)', value)
    if not match:
        raise ValueError('unknown tenor')
    return match[1] + ('M' if match[2] in ('M', '个月', '月') else 'D')


def _amount(raw, unit=None):
    match = _AMOUNT.fullmatch(_norm(raw))
    if not match:
        raise ValueError('unknown amount')
    units = {'k': '.1', 'kw': '1000', 'w': '1', '万': '1', '万元': '1',
             'e': '10000', '亿': '10000', '亿元': '10000', '元': '.0001'}
    value = Decimal(match[1]) * Decimal(units.get((match[2] or unit or '').lower(), '1'))
    result = float(value)
    if result == float('inf'):
        raise ValueError('amount overflow')
    return result


def _discount(raw):
    # Labels are not discount_raw; preserve the exact numeric/discount substring.
    match = re.search(r'(?:打折|折扣)\s*-\s*' + _NUMBER + r'\s*$', raw)
    if match:
        evidence = match[0].strip()
        value = Decimal(1) - Decimal(re.search(_NUMBER, _norm(evidence))[0]) / 100
    else:
        match = re.search(r'(' + _NUMBER + r'\s*[%％折]?)\s*$', raw)
        if not match:
            raise ValueError('unknown discount')
        prefix = raw[:match.start()].strip()
        if prefix and not re.fullmatch(r'(?:折扣价?|交易对手折扣|[^\s:：]+交易对手)\s*[:：]?', prefix):
            raise ValueError('unknown discount label')
        evidence = match[1].strip()
        token = _norm(evidence).replace(' ', '')
        n = Decimal(re.match(_NUMBER, token)[0])
        value = n / (10 if n <= 10 else 100) if token.endswith('折') else (
            n / 100 if token.endswith('%') or n > 1 else n)
    if not 0 <= value <= 1:
        raise ValueError('discount out of range')
    return {'discount_raw': evidence, 'discount_ratio': float(value)}


def _set(target, key, value):
    if key in target and target[key] != value:
        raise ValueError('conflicting fields')
    target[key] = value


def _code(raw, bond):
    match = _CODE.fullmatch(_norm(raw))
    if not match:
        raise ValueError('unknown code')
    bond['bond_code'] = match[1]
    if match[2]:
        _set(bond, 'market', match[2].upper())


def _perpetual(raw):
    if '非永续' in raw or '不永续' in raw:
        return False
    if '永续' in raw:
        return True
    raise ValueError('unknown perpetual value')


def _name(bond, raw):
    bond['bond_name_raw'] = raw
    if '永续' in raw:
        _set(bond, 'perpetual_flag', _perpetual(raw))


def _column(raw):
    name = _norm(raw)
    exact = {'序号': 'index', '债券代码': 'code', '证券代码': 'code', '券码': 'code',
             '债券名称': 'name', '债券简称': 'name', '证券名称': 'name', '简称': 'name',
             '交易市场': 'market', '市场': 'market', '是否可质押': 'status',
             '结果': 'status', '校验结果': 'status', '验券结果': 'status',
             '折扣': 'discount', '折扣价': 'discount', '折扣率': 'discount',
             '主体评级': 'rating', '债项评级': 'rating', '评级': 'rating',
             '是否永续': 'perpetual', '交易对手等级': 'grade',
             '原因': 'reason', '不通过原因': 'reason', '借入账户': 'borrower', '借出账户': 'lender',
             '期限': 'tenor'}
    if name in exact:
        return (exact[name], None)
    match = re.fullmatch(r'(券面金额|券面|面额|面值|折后金额|数量)(?:\((万元|亿元|万|亿|元|张|手)\))?', name)
    if match:
        field = 'quantity' if match[1] == '数量' else ('discounted' if match[1] == '折后金额' else 'face')
        return (field, match[2])
    raise ValueError('unknown column')


def _table_row(cells, columns):
    # Whitespace tables can omit rating entirely. Only this typed, unambiguous
    # hole is recoverable; do not slide arbitrary columns to make a row fit.
    if len(cells) == len(columns) - 1:
        for i, (kind, _) in enumerate(columns):
            if kind == 'rating' and i < len(cells) and '永续' in cells[i]:
                cells = cells[:i] + [''] + cells[i:]
                break
    if len(cells) != len(columns):
        raise ValueError('column count mismatch')
    bond, group = {}, {}
    for raw, (kind, unit) in zip(cells, columns):
        value = _norm(raw)
        if kind == 'index':
            if not value.isdecimal():
                raise ValueError('unknown index')
        elif kind == 'code':
            _code(raw, bond)
        elif kind == 'name':
            if not raw:
                raise ValueError('empty name')
            _name(bond, raw)
        elif kind == 'status':
            _set(bond, 'eligibility', _STATUS[value])
        elif kind == 'discount':
            if value not in ('', '-', '--'):
                bond.update(_discount(raw))
        elif kind == 'market':
            markets = {'银行间市场': 'IB', '银行间': 'IB', '上海证券交易所': 'SH', '深圳证券交易所': 'SZ'}
            market = markets.get(value, value.upper())
            if not re.fullmatch(r'[A-Z]{2,4}', market):
                raise ValueError('unknown market')
            _set(bond, 'market', market)
        elif kind == 'rating':
            if value not in ('', '-', '--'):
                if not _RATING.fullmatch(value):
                    raise ValueError('unknown rating')
                bond['rating'] = value
        elif kind == 'perpetual':
            flag = {'是': True, '否': False}.get(value)
            _set(bond, 'perpetual_flag', _perpetual(value) if flag is None else flag)
        elif kind in ('face', 'discounted'):
            bond['face_amount_wan' if kind == 'face' else 'discounted_amount_wan'] = _amount(raw, unit)
        elif kind == 'quantity':
            if not re.fullmatch(_NUMBER, value):
                raise ValueError('unknown quantity')
            bond['quantity'] = _amount(raw)
            if unit:
                bond['quantity_unit'] = unit
        elif kind == 'reason':
            if raw:
                bond['reason_raw'] = raw
        elif kind == 'grade':
            group['counterparty_grade_raw'] = raw
        elif kind in ('borrower', 'lender'):
            group[kind + '_account_raw'] = raw
        elif kind == 'tenor':
            group['tenor'] = _tenor(raw)
    if 'bond_code' not in bond:
        raise ValueError('missing code')
    return bond, group


def _looks_name(token):
    return bool(re.match(r'\d{2,4}[^\W\d_]', _norm(token)))


def _plain_row(cells, line):
    bond, group = {}, {}
    # Parenthesized code(name), including balanced parentheses inside the name.
    for i, cell in enumerate(cells):
        match = re.fullmatch(r'(\d{6,12}(?:\.[A-Za-z]{2,4})?)[(（](.+)[)）]', cell)
        if match:
            cells = cells[:i] + [match[1], match[2]] + cells[i+1:]
            break
    positions = [i for i, token in enumerate(cells) if _CODE.fullmatch(_norm(token))]
    if not positions:
        raise ValueError('missing code')
    pos = positions[0]
    _code(cells[pos], bond)
    before, after = cells[:pos], cells[pos+1:]
    # An account prefix is a structural column preceding a name, never an
    # account-name whitelist. Status-first formats use the same layout.
    if before and _looks_name(before[-1]):
        _name(bond, before.pop())
        while before and _norm(before[0]) in _STATUS:
            _set(bond, 'eligibility', _STATUS[_norm(before.pop(0))])
        if before:
            if any(_norm(t) in _STATUS for t in before):
                raise ValueError('ambiguous account prefix')
            # Preserve spacing in a multiword account value as original evidence.
            account = line[line.index(before[0]):line.index(bond['bond_name_raw'])].strip()
            if re.search(r'发单|融资|利率|报价|(?:^|\s)\d+(?:\.\d+)?(?:\s|$)', account):
                raise ValueError('mixed financing prefix')
            group['lender_account_raw'] = account
            before = []
    elif after and _looks_name(after[0]):
        _name(bond, after.pop(0))
    for raw in before + after:
        token = _norm(raw)
        if token in _STATUS:
            _set(bond, 'eligibility', _STATUS[token])
        elif _TENOR.fullmatch(token):
            _set(group, 'tenor', _tenor(token))
        elif _RATING.fullmatch(token):
            _set(bond, 'rating', token)
        elif re.fullmatch(r'(?:非|不)?永续(?:债)?', token):
            _set(bond, 'perpetual_flag', _perpetual(token))
        elif re.fullmatch(r'(?:面额|面值|券面(?:金额)?)[:：]?' + _NUMBER + r'(?:kw|k|w|e|亿元|万元|亿|万|元)?', token, re.I):
            amount = re.sub(r'^(?:面额|面值|券面(?:金额)?)[:：]?', '', token)
            _set(bond, 'face_amount_wan', _amount(amount))
        elif _AMOUNT.fullmatch(token) and (
                _AMOUNT.fullmatch(token)[2] or Decimal(token) > 100):
            if not _AMOUNT.fullmatch(token)[2] and '.' in token:
                raise ValueError('ambiguous decimal amount')
            _set(bond, 'face_amount_wan', _amount(token))
        else:
            discount = _discount(raw)
            for key, value in discount.items():
                _set(bond, key, value)
    return bond, group


def _request_kind(text):
    if re.search(r'(?:不用|不必|无需|不要|别|不需要).{0,5}(?:对|验|兑|看).*券|(?:对|验|兑|看).*券.{0,3}(?:取消|不用了)', text):
        return 'negation'
    if re.search(r'(?:对|验|兑|看)(?:过|完)(?:券)?|(?:对|验|兑|看)券.{0,3}(?:完成|好了)', text):
        return 'completed'
    if re.search(r'明天|后天|一会|稍后|回头|待会|等会|晚点|(?:我|我们)发.{0,3}(?:对|验|兑|看)券', text):
        return 'future'
    if re.search(r'哪个|哪种|怎么|如何|是否|(?:对|验|兑|看)券(?:不|吗)|贴你|非现金.{0,2}吧', text):
        return 'consultation'
    return 'request'


def parse_collateral(text: str) -> dict | None:
    """Return contract-shaped extraction, or None for an incomplete/uncertain parse."""
    if not isinstance(text, str) or not text.strip():
        return None
    source = text.strip()
    if re.fullmatch(r'[\d.\s]+', source) and '\n' not in source:
        return None
    # Financing needs another parser. Never claim a partial collateral-only hit.
    if re.search(r'(?:借|出|融入|融出)\s*(?:资金|隔夜|\d)', source):
        return None
    request = bool(_REQUEST.search(source))
    # A result heading is not itself an imperative request.
    request_text = re.sub(r'(?:验券|对券|兑券|看券)结果', '', source)
    request = request and bool(_REQUEST.search(request_text))
    if re.search(r'(?:通过|合格|质押)(?:吗|么|不|[?？])', source):
        return None
    groups, context, columns = [], {}, None
    request_kind = _request_kind(request_text) if request else None
    try:
        for original in source.splitlines():
            line = original.strip()
            if not line or re.fullmatch(r'\[/pic/[^\]]+\]', line):
                continue
            # Remove metadata only from this working copy. Evidence uses source.
            accounts = list(_ACCOUNT.finditer(line))
            for match in accounts:
                key = 'borrower_account_raw' if match[1] == '借入' else 'lender_account_raw'
                account = match[2].strip()
                if re.search(r'\d+(?:\.\d+)?\s*(?:[%％]|亿元?|万元?|kw\b|e\b)|发单|融资|利率|报价', account, re.I):
                    return None
                context[key] = account
            if accounts:
                line = _ACCOUNT.sub('', line).strip(' ，,；;。')
            term = re.search(r'期限\s*[:：]?\s*(' + _TENOR.pattern + ')', line)
            if term:
                context['tenor'] = _tenor(term[1])
                line = (line[:term.start()] + line[term.end():]).strip(' ，,；;。')
            account_type = re.search(r'(?:账户|帐户)类型\s*[:：]\s*([^，,；;。]+)', line)
            if account_type:
                if not request:
                    return None
                context['account_type_raw'] = account_type[1].strip()
                line = (line[:account_type.start()] + line[account_type.end():]).strip(' ，,；;。')
            if not line:
                continue
            # Headings define column meanings and units instead of value guesses.
            if re.search(r'债券代码|证券代码|(?:^|\s)券码(?:\s|$)', line):
                cells = _cells(line)
                columns = [_column(c) for c in cells]
                if len({kind for kind, _ in columns}) != len(columns):
                    return None
                continue
            if _REQUEST.search(line) and not re.search(r'(?<!\d)\d{6,12}(?!\d)', line):
                # Requests may retain collateral conditions in evidence, but a
                # financing clause must not disappear into request evidence.
                if re.search(r'\d|隔夜|发单|融资|利率|报价|发.{0,20}户', line):
                    return None
                continue
            cells = _cells(line)
            bond, row_group = _table_row(cells, columns) if columns else _plain_row(cells, line)
            bond['evidence_text'] = original.strip()
            metadata = dict(context)
            metadata.update(row_group)
            if request and 'counterparty_grade_raw' in metadata:
                return None
            if not groups or groups[-1][0] != metadata:
                groups.append((metadata, []))
            groups[-1][1].append(bond)
        if not groups:
            if not request:
                return None
            groups = [(context, [])]
        items = []
        for metadata, bonds in groups:
            result = any('eligibility' in b or 'discount_raw' in b for b in bonds)
            kind = 'COLLATERAL_REQUEST' if request else ('COLLATERAL_RESULT' if result else 'BOND_LIST')
            item = {'kind': kind, 'evidence_text': source, **metadata, 'bond_items': bonds}
            if request:
                if result:
                    return None
                item['request_kind'] = request_kind
            items.append(item)
        return {'intents': list(dict.fromkeys(i['kind'] for i in items)), 'items': items}
    except (ValueError, KeyError, InvalidOperation, csv.Error, OverflowError):
        return None
