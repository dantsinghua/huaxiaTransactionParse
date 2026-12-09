"""Small typed lexer and source-grounding gate. No model, network or inference service."""
import re
import unicodedata
from decimal import Decimal

SOURCE_RULE_VERSION='source-evidence-1.0'
EV_NUMBER=r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+'
EV_UNIT=r'kw|亿元|万元|亿|万|元|k|w|e'
EV_FACTORS={'kw':Decimal(1000),'k':Decimal('.1'),'w':Decimal(1),'e':Decimal(10000),'亿元':Decimal(10000),'亿':Decimal(10000),'万元':Decimal(1),'万':Decimal(1),'元':Decimal('.0001')}
EV_WORDS=sorted({'不是','不要','不能','不加','不减','不出','不借','修改','更正','合计','总共','增加','减少','多发','少发','报价','利率','借期','金额','本金','券面','面额','票面利率','票息','折扣','折算','借','出','押','存单','信用','利率债','国股','地方债','二永','永续','次级','对券','兑券','验券','提醒','取消','隔夜','专户'},key=len,reverse=True)
EV_PATTERNS=[
 ('url',re.compile(r'https?://[^\s<>"\u201c\u201d，；。]+',re.I)),
 ('phone',re.compile(r'(?:(?:电话|手机|联系方式|TEL)[ \t]*[:：=]?[ \t]*(?:\+?\d{1,4}[ -])?(?:\(?0\d{2,3}\)?[ -])?\d{7,11}|0\d{2,3}-\d{7,8})(?:[ -](?:转|ext)[ \t]*\d{1,6})?',re.I)),
 ('date',re.compile(r'\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?')),
 ('time',re.compile(r'\d{1,2}:\d{2}(?::\d{2})?')),
 ('tenor_range',re.compile(r'\d+[ \t]*[-至到][ \t]*\d+[ \t]*(?:[dDmM天日]|个月)')),
 ('amount',re.compile(r'('+EV_NUMBER+r')[ \t]*('+EV_UNIT+r')(?![A-Za-z])',re.I)),
 ('basis_points',re.compile(r'('+EV_NUMBER+r')[ \t]*bp(?![A-Za-z0-9_])',re.I)),
 ('percentage',re.compile(r'('+EV_NUMBER+r')[ \t]*%')),
 ('tenor',re.compile(r'\d+[ \t]*(?:个月|[dDmMyY天日月年])(?![A-Za-z])')),
 ('product_number',re.compile(r'\d+[ \t]*(?:号|期(?!限)|类)')),
 ('bond_code',re.compile(r'\d{6,12}\.[A-Za-z]{2,4}(?![A-Za-z0-9])')),
 ('number',re.compile(EV_NUMBER)),
]


def tokenize_financial(text,names=()):
    text=unicodedata.normalize('NFKC',str(text or ''));tokens=[];pos=0
    labels=sorted({unicodedata.normalize('NFKC',s) for s in names if isinstance(s,str) and s},key=len,reverse=True)
    while pos<len(text):
        if text[pos].isspace():pos+=1;continue
        named=next((s for s in labels if text.startswith(s,pos)),None)
        if named:tokens.append({'type':'entity_name','text':named,'start':pos,'end':pos+len(named)});pos+=len(named);continue
        found=False
        for kind,pattern in EV_PATTERNS:
            match=pattern.match(text,pos)
            if not match:continue
            token={'type':kind,'text':match[0],'start':pos,'end':match.end()};before=text[max(0,pos-25):pos]
            if kind in ('amount','percentage','number','basis_points'):
                number=match[1] if kind!='number' else match[0]
                token['number']=str(Decimal(number.replace(',','')))
            if kind=='amount':
                token['unit']=match[2].lower();token['value_wan']=float(Decimal(token['number'])*EV_FACTORS[token['unit']])
                if re.search(r'(?:券面|面额|面值|券数量)\s*(?:[:：=]|为|是|等于)?\s*$',before):token['type']='bond_face_amount'
            if kind in ('percentage','number'):
                if re.search(r'(?:折扣|折算|打折)\s*(?:[:：=]|为|是|等于)?\s*$',before):token['type']='discount'
                elif re.search(r'(?:票息|票面利率|票面)\s*(?:[:：=]|为|是|等于)?\s*$',before):token['type']='coupon'
                elif re.search(r'(?:电话|手机|账号|账户编号|券码|代码|尾号|QT|QQ)\s*[:：]?\s*$',before,re.I):token['type']='identifier'
                elif kind=='number' and re.fullmatch(r'\d{9,12}',match[0]) and not re.search(r'(?:借|出|金额|量|本金|合计|总共)\s*[:：]?\s*$',before):token['type']='identifier'
                if kind=='number':
                    column=re.search(r'(?:金额|本金|规模)\s*(?:\(\s*('+EV_UNIT+r')\s*\))?\s*[:：]?\s*$',before,re.I)
                    if column:
                        unit=(column[1] or 'w').lower();token.update(type='amount',unit=unit,value_wan=float(Decimal(token['number'])*EV_FACTORS[unit]),labelled=True)
            tokens.append(token);pos=match.end();found=True;break
        if found:continue
        word=next((s for s in EV_WORDS if text.startswith(s,pos)),None)
        if word:tokens.append({'type':'keyword','text':word,'start':pos,'end':pos+len(word)});pos+=len(word);continue
        # Preserve unsupported language instead of guessing segmentation/meaning.
        tokens.append({'type':'text','text':text[pos],'start':pos,'end':pos+1});pos+=1
    return tokens


def mask_nonfinancial_numbers(text,field):
    text=unicodedata.normalize('NFKC',str(text or ''));chars=list(text)
    excluded={'url','date','time','phone','tenor','tenor_range','product_number','bond_code','identifier','discount','coupon','bond_face_amount'}
    if field=='amount_wan':excluded|={'percentage','basis_points'}
    else:excluded|={'amount','basis_points'}
    for token in tokenize_financial(text):
        if token['type'] in excluded:chars[token['start']:token['end']]=' '* (token['end']-token['start'])
    return ''.join(chars)


def numeric_source_values(text,field):
    raw=unicodedata.normalize('NFKC',str(text or ''));tokens=tokenize_financial(raw);values=[]
    monetary=bool(re.search(r'借|出|金额|量|本金|合计|总共|单笔|规模|万|亿',raw)) or any(t['type'] in ('tenor','tenor_range') for t in tokens)
    for token in tokens:
        kind=token['type']
        if field=='amount_wan':
            if kind=='amount':values.append(token['value_wan'])
            elif kind=='number' and monetary and '.' not in token['text']:values.append(float(token['number']))
        elif kind=='percentage' or (kind=='number' and '.' in token['text']):values.append(float(token['number']))
    # A shared, explicit trailing unit on an amount expression is a deterministic conversion.
    if field=='amount_wan':
        for match in re.finditer(r'(?<![\d.])('+EV_NUMBER+r')(?:\s*[+到至-]\s*('+EV_NUMBER+r'))+\s*('+EV_UNIT+r')(?![A-Za-z0-9])',mask_nonfinancial_numbers(raw,'amount_wan'),re.I):
            unit=match[3].lower();nums=re.findall(EV_NUMBER,match[0][:-len(match[3])]);parts=[float(Decimal(n.replace(',',''))*EV_FACTORS[unit]) for n in nums];values+=parts
            if '+' in match[0]:values.append(sum(parts))
    return values


EV_COLLATERAL_KEYWORDS={
 '二级资本债':r'二永|次永|二级|次级','次级债':r'次级','永续债':r'二永|次永|永续',
 '信用债':r'信用','存单':r'存单|CD','利率债':r'利率债|利率(?!\s*[:：(%（\d])','地方债':r'地方',
 '商业银行金融债':r'商金|商业银行金融债','PPN':r'PPN','国债':r'国债','政策性金融债':r'政策性|政金|国开|农发|口行'}


def verify_repo_source(fields,text):
    text=unicodedata.normalize('NFKC',text);issues=[]
    amounts=numeric_source_values(text,'amount_wan');rates=numeric_source_values(text,'rate_pct')
    for key in ('amount_wan','amount_min_wan','amount_max_wan','min_ticket_wan','rate_pct'):
        value=fields.get(key)
        if value is None:continue
        pool=rates if key=='rate_pct' else amounts
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not any(abs(value-v)<1e-8 for v in pool):issues.append('NUMBER_NOT_IN_SOURCE:'+key)
    for value in fields.get('amount_parts_wan',[]) or []:
        if not any(abs(value-v)<1e-8 for v in amounts):issues.append('NUMBER_NOT_IN_SOURCE:amount_parts_wan')
    for keyword in fields.get('collateral_types',[]) or []:
        pattern=EV_COLLATERAL_KEYWORDS.get(keyword,re.escape(keyword))
        if not re.search(pattern,mask_nonfinancial_numbers(text,'rate_pct'),re.I):issues.append('KEYWORD_NOT_IN_SOURCE:collateral_types')
    for condition in fields.get('pricing_conditions',[]) or []:
        if not isinstance(condition,dict):issues.append('PRICING_CONDITION_INVALID');continue
        raw=unicodedata.normalize('NFKC',condition.get('condition_raw') or text)
        if raw not in text:issues.append('CONDITION_TEXT_NOT_IN_SOURCE');continue
        condition_amounts=numeric_source_values(raw,'amount_wan');condition_rates=numeric_source_values(raw,'rate_pct')
        for key in ('amount_lt_wan','amount_lte_wan','amount_gt_wan','amount_gte_wan'):
            value=condition.get(key)
            if value is None:continue
            if not any(abs(value-v)<1e-8 for v in condition_amounts):issues.append('NUMBER_NOT_IN_SOURCE:'+key)
            pattern=r'小于|低于|不到|不足|以下|[<＜]' if key in ('amount_lt_wan','amount_lte_wan') else r'大于|超过|以上|起|至少|不低于|[>＞]'
            if not re.search(pattern,raw):issues.append('CONDITION_RELATION_NOT_IN_SOURCE')
        bp=condition.get('add_bp');bp_supported=False
        if bp is not None:
            values=[]
            for token in tokenize_financial(raw):
                if token['type']=='basis_points':
                    prefix=raw[max(0,token['start']-3):token['start']]
                    values.append(float(token['number'])*(-1 if re.search(r'[-减降下]$',prefix.strip()) else 1))
            bp_supported=any(abs(bp-v)<1e-8 for v in values)
            if not bp_supported:issues.append('NUMBER_NOT_IN_SOURCE:add_bp')
        rate=condition.get('rate_pct')
        if rate is not None and not any(abs(rate-v)<1e-8 for v in condition_rates):
            base=fields.get('rate_pct')
            derived=base is not None and bp_supported and Decimal(str(rate))==Decimal(str(base))+Decimal(str(bp))/100
            if not derived:issues.append('NUMBER_NOT_IN_SOURCE:condition_rate_pct')
        for keyword in condition.get('collateral_types',[]) or []:
            if not re.search(EV_COLLATERAL_KEYWORDS.get(keyword,re.escape(keyword)),raw,re.I):issues.append('KEYWORD_NOT_IN_SOURCE:condition_collateral_types')
    return {'rule_version':SOURCE_RULE_VERSION,'status':'rejected' if issues else 'grounded','issues':list(dict.fromkeys(issues)),
            'basis':'typed_source_tokens_and_deterministic_unit_conversion'}
