"""固定人工标注台账（不是被测解析器，也不从消息自动推导答案）。

每个数值、字段、意图均在下方声明。辅助函数仅包装固定标签、映射指定
收发视角；不接收原文做语义解析。原始文本由构建器按单元格精确取回。
"""
from copy import deepcopy

LEND = '报价行情-正回购'
BORROW = '报价行情-逆回购'
RESULT = '对券'
REQUEST = '验券'
CP = '询价结果-正回购'
CR = '询价结果-逆回购'
ORIGINALS = []
EXPANDED = []
DEFERRED = {}


def repo(tenor=None, amount=None, rate=None, direction='出', transport='received', subject='sender', **fields):
    # Mapping is the user's explicit four-cell truth table, not text inference.
    hd = None
    if direction is not None:
        own = subject == 'huaxia' or (subject == 'sender' and transport == 'sent')
        hd = '正回购' if (direction == '借') == own else '逆回购'
    item = {'kind': 'REPO_QUOTE', 'funding_direction': direction, 'huaxia_repo_direction': hd}
    item['direction_subject'] = subject
    if tenor is not None:
        item['tenor'] = tenor
    # amount_parts_wan is a list of independent parts: never fabricate a total.
    if amount is not None and not fields.get('amount_parts_wan'):
        item['amount_wan'] = amount
    if rate is not None:
        item['rate_pct'] = rate
    item.update(fields)
    return item


def expected(items=(), intents=('REPO_QUOTE',), status=None):
    items = deepcopy(list(items))
    if tuple(intents) == ('REPO_ELEMENTS',):
        for item in items:
            if item['kind'] == 'REPO_QUOTE':
                item['kind'] = 'REPO_ELEMENTS'
    if status is None:
        status = 'direction_unresolved' if any(i['kind'] in ('REPO_QUOTE', 'REPO_ELEMENTS') and i.get('funding_direction') is None for i in items) else 'success'
    return {'processing_status': status, 'intents': list(intents), 'items': list(items)}


def original(sheet, cell, items=(), intents=('REPO_QUOTE',), note='逐项人工核对单条原文；不使用聊天历史。', status=None):
    ORIGINALS.append({'source_sheet': sheet, 'source_cell': cell, 'expected': expected(items, intents, status), 'annotation_note': note})


def quote(row, *items, sheet=LEND, note='人工核对期限、金额、利率及原文限制；未出现字段取contract默认值。'):
    original(sheet, f'B{row}', items, note=note)


# 报价原例。金额单位遵循用户裁决，k=0.1万元，不能按市场习惯改成千万。
quote(2, repo('1D', 20000, 1.54))
quote(3, repo('1D', 20000, rating_requirement_raw='AAA'),
      repo('1D', 7000, collateral_types=['存单']), repo('7D', 23000, collateral_types=['存单']))
quote(4, repo('1D', 21000, 1.48, collateral_types=['存单']))
quote(5, repo('1D', rate=1.51), repo('7D', rate=1.5))
quote(6, repo(amount=60000, tenor_min='1D', tenor_max='14D'))
quote(7, repo(amount=37000, tenor_min='1D', tenor_max='14D', rating_requirement_raw='AAA'))
quote(8, repo(amount=37000, tenor_min='1D', tenor_max='14D'))
quote(9, repo('1D', 40000), repo('7D', 2000))
quote(10, repo('1D', 8000, 1.48, tags=['整量']), repo('7D', 10000, 1.5),
      note='整量未给数值，不将未知整量加入8000万；保留整量标签。')
quote(12, repo('7D', 30000, 1.5), repo('7D', 5000, 1.51),
      note='两个单笔报价分别绑定金额与价格，不把3E与0.5E相加。')
quote(14, repo('7D', rate=1.51, direction=None, min_ticket_wan=0.5),
      repo('7D', rate=1.5, direction=None, min_ticket_wan=30000),
      repo('14D', rate=1.53, direction=None, min_ticket_wan=0.3),
      note='原文没有借/出主体；保留三组期限/价格/起点，不能由表名推断方向；5k=0.5万元。')
quote(15, repo('1D', rate=1.65, account_requirements_raw='限公募大自营'), repo('14D', rate=1.92))
quote(17, repo('7D', rate=1.5, min_ticket_wan=0.5, account_requirements_raw='可专户',
               issuer_requirements_raw='国企', rating_requirement_raw='aa+'))
quote(18, repo('1D', rate=1.6, min_ticket_wan=30000, rating_requirement_raw='aa+',
               account_requirements_raw='限公募基金公募户  中信中金自营', other_requirements_raw='更整量可谈'))
quote(19, repo('7D', rate=1.55, account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='aa+'))
quote(20, repo('1D', 33000, amount_parts_wan=[20000, 13000], tags=['单笔整量'],
               issuer_requirements_raw='国企', rating_requirement_raw='AA+'),
      repo('7D', 12300, issuer_requirements_raw='国企', rating_requirement_raw='AA+'))
quote(21, repo('1D', rate=1.52, tags=['整量', '早还'], other_requirements_raw='宽松对券'),
      note='宽松对券在本句为报价押券条件，不是独立请求。')
original(LEND, 'B23', intents=(), status='unsupported',
         note='用户明确不支持混合3000+1+3亿；不猜金额，不输出半真报价。')
quote(25, repo('1D', 19300, 1.5, collateral_types=['利率债']),
      repo('1D', rate=1.55, collateral_types=['信用债', 'PPN'], rating_requirement_raw='AA+'),
      repo('7D', 20000, 1.5, collateral_types=['利率债', '地方债']),
      repo('7D', rate=1.55, collateral_types=['信用债', 'PPN'], rating_requirement_raw='AA+'))
quote(26, repo(rate=1.5, tenor_min='2D', tenor_max='3D', collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      repo('7D', rate=1.5, collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      repo('14D', rate=1.5, collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      note='同一出方向覆盖三个期限报价；末尾共同可押券及账户条件适用于各组。')
quote(27, repo('7D', 4000, 1.55, tags=['整量'], account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='aa+'))
quote(29, repo('7D', rate=1.55, tags=['宽松'], account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='AA+'))
quote(30, repo('1D', 33000, amount_parts_wan=[20000, 13000], tags=['单笔整量'],
               issuer_requirements_raw='国企', rating_requirement_raw='AA+'),
      repo('7D', 12300, issuer_requirements_raw='国企', rating_requirement_raw='AA+'))
quote(31, repo('1D', rate=1.48, min_ticket_wan=10000, tags=['整'], collateral_types=['存单', '信用债'],
               account_requirements_raw='可专户', other_requirements_raw='押CD或一年内信用'))
quote(32, repo('7D', rate=1.5, tags=['整量']), repo('14D', rate=1.51, tags=['整量']),
      note='尾部再出出整量明确共同方向，不能将前置报价误判方向不明。')
quote(33, repo('1D', 21000, amount_parts_wan=[8000, 3000, 10000], custody_market='上清',
               account_requirements_raw='可专户', tags=['在库', '宽松']),
      note='同量级0.8+0.3+1e共享末尾e；不同于明确不支持的3000+1+3亿。')
quote(34, repo('1D', amount_min_wan=20000, amount_max_wan=21500, tags=['宽松', '一笔出'],
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='AA+', account_requirements_raw='可专户'))
quote(36, repo('1D', 20000, tags=['单笔整量'], issuer_requirements_raw='国企', rating_requirement_raw='AA+'))
quote(37, repo('1D', 30000, 1.52, min_ticket_wan=0.5, rating_requirement_raw='aa+', other_requirements_raw='非ppn'))
quote(38, repo('1D', 20000, 1.53, tags=['在账'], account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='aa+'))
quote(40, repo('1D', rate=1.5, rating_requirement_raw='AA+', tags=['宽松', '整量起']),
      repo('1D', 16500, amount_parts_wan=[13000, 3500], collateral_types=['利率债'], other_requirements_raw='只能押利率'),
      note='分号后独立报价未重复价格，不能擅自给第二条补1.50%。')
quote(41, repo('1D', 66100, 1.51, amount_parts_wan=[33200, 19200, 6900, 6800],
               rating_requirement_raw='aa+', collateral_types=['PPN']))
quote(42, repo('1D', 2700, 1.45, amount_parts_wan=[1600, 1100], collateral_types=['二级资本债', '永续债']))
quote(43, repo('7D', rate=1.53, account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='aa+'))
quote(44, repo('7D', rate=1.53, tags=['可早到账']), repo('14D', rate=1.55, tags=['可早到账']))
quote(45, repo('1D', rate=1.52, min_ticket_wan=10000),
      repo(rate=1.54, tenor_min='3D', tenor_max='7D', min_ticket_wan=3000),
      repo(rate=1.55, tenor_min='8D', tenor_max='14D'))
quote(48, repo('1D', 45500, 1.52, account_requirements_raw='可专户', rating_requirement_raw='aa+',
               collateral_types=['PPN'], other_requirements_raw='非永续', quote_party_raw='江苏信托户'))
quote(50, repo('1D', 220000, 1.56, other_requirements_raw='单笔2e', tags=['宽松'], account_requirements_raw='可专户',
               collateral_types=['信用债', '二级资本债', '永续债', 'PPN'], rating_requirement_raw='AA+'),
      note='22e是明示单一总量；单笔2e没有起字，保留原文限制，不冒充最小门槛。')
quote(53, repo('1D', 5000, 1.5, amount_parts_wan=[2100, 1900, 1000], collateral_types=['利率债', '地方债']),
      repo('14D', 30000, 1.8, amount_parts_wan=[20000, 5000, 5000], collateral_types=['利率债']),
      repo('14D', 2000, 1.95, amount_parts_wan=[1000, 1000], rating_requirement_raw='aa+'))
quote(54, repo('1D', rate=1.65, quote_party_raw='社保', collateral_types=['信用债'], tags=['整量'], account_requirements_raw='限公募'),
      repo('14D', rate=1.92, quote_party_raw='货币', collateral_types=['信用债']))
quote(57, repo('1D', rate=1.68, quote_party_raw='货币', collateral_types=['信用债'], min_ticket_wan=20000))
quote(60, repo('14D', 21300, 2.1, amount_parts_wan=[9800, 11500], tags=['宽松'], rating_requirement_raw='AA+'))
quote(62, repo('1D', 7500, 1.5, amount_parts_wan=[6000, 1500], collateral_types=['利率债', '地方债']),
      repo('1D', rate=1.6, rating_requirement_raw='aa+', collateral_types=['PPN']),
      repo('7D', 23800, 2.1, amount_parts_wan=[15000, 6900, 1900], collateral_types=['利率债']),
      repo('7D', 13600, 2.3, amount_parts_wan=[10000, 1900, 1700], rating_requirement_raw='aa+', collateral_types=['PPN']))
quote(63, repo('5D', 18000, 2.5, tags=['在账', '宽松'], issuer_requirements_raw='国企', rating_requirement_raw='AA+'))
quote(64, repo('1D', 10000, tags=['早还'], rating_requirement_raw='AA+/AA', collateral_types=['二级资本债', '永续债', 'PPN']))
quote(65, repo('1D', 100))
quote(66, repo('7D', rate=1.5), repo('14D', rate=1.52), repo('1M', rate=1.65))
quote(67, repo('7D', rate=1.5), repo('14D', rate=1.53), repo('1M', rate=1.65))
quote(68, repo('7D', rate=1.57), repo('14D', rate=1.86), repo('21D', rate=1.78), repo('3M', rate=1.65),
      note='保留原文明示3m为3M，不能拒绝或换算90D；首个出明确整条方向。')

for row, reason in {
    11: '1.878+0.861+1.538无单位且均为小数；与1.48利率的角色冲突，不能擅补亿。',
    13: '1y内为押券剩余期限还是其他条件尚未固定；多条件无方向报价暂不完整标注。',
    16: '多种可押券及非二永、1年内的组合约束尚未逐字段定稿。',
    22: '上清或中债二选一及非民生渤海恒丰上海的条件作用域尚待人工定稿。',
    24: '国股省略了存单/其他券种，不能凭常识补券种。',
    28: '条件价格单笔低于3000万+2bp缺少pricing_conditions对象契约，暂不以自由结构冒充gold。',
    35: '0.12+0.4无金额单位，不能擅自解释为亿；整量亦未量化。',
    39: '第二行0.3+0.2无单位，不能擅补金额单位。',
    46: '包含看bid和AA+不看等条件，多行约束作用域未完整定稿。',
    47: '1年内、非私募户可银行二永为条件化押券规则，尚无固定细分字段裁决。',
    49: '散量/整量多期限缺方向；共同条件适用范围仍需逐项定稿。',
    51: '1.16+1.11无单位，不能擅自转换为亿。',
    52: '非私募户可银行二永为条件化押券规则，不能平铺为无条件准入。',
    55: '社保/货币两个主体和账户范围、多期限共享条件需进一步逐字段定稿。',
    56: '分层金额/评级/银行二永决定多档利率；pricing_conditions对象契约缺失。',
    58: '0.1+0.15缺单位；不看二永条件尚未完整标注。',
    59: '无方向；利率地方存单商金及社保/货币多主体的条件范围尚未完整标注。',
    61: '无方向；利率地方铁道等复合券种范围尚待逐字段人工定稿。',
    69: '银行/非银两套重复定价未说明适用差异；无方向且不能删除互相竞争价格。',
}.items():
    DEFERRED[(LEND, f'B{row}')] = reason

quote(2, repo(amount=0.7, direction='借', tenor_min='7D', tenor_max='21D'), sheet=BORROW)
quote(3, repo('1D', 57000, 1.49, direction='借', collateral_types=['二级资本债', '永续债'], issuer_requirements_raw='大行'),
      repo('1D', 22200, 1.49, direction='借', collateral_types=['永续债'], issuer_requirements_raw='大行'), sheet=BORROW,
      note='有老板出出吗是求资问句，不另生成反方向出资报价。')
quote(4, repo('1D', direction='借', issuer_requirements_raw='国股', tags=['整量', '上午还款']), sheet=BORROW,
      note='收国股隔夜在报价场景明确收资金，方向借；国股未明示CD，不补存单类型。')
quote(5, repo('7D', direction='借', collateral_types=['信用债']), sheet=BORROW)
quote(6, repo('1D', 20000, direction='借', issuer_requirements_raw='国股'),
      repo('7D', 15500, direction='借', collateral_types=['信用债']),
      repo('1D', 18000, direction='借', issuer_requirements_raw='国股'),
      repo('1D', 6000, direction='借', collateral_types=['信用债']), sheet=BORROW)
quote(7, repo(amount=1000, direction='借', tenor_options=['1D', '7D'], issuer_requirements_raw='国股'), sheet=BORROW,
      note='隔夜或7D是一个可选期限报价，不复制成两份1000万需求。')
quote(8, repo('1D', direction='借', collateral_types=['信用债'], rating_requirement_raw='AAA\\AA+', tags=['整量']), sheet=BORROW)
quote(9, repo(amount=144000, direction='借', tenor_min='1D', tenor_max='14D', collateral_types=['二级资本债', '永续债'], issuer_requirements_raw='大行'),
      repo('1D', 22600, direction='借', collateral_types=['永续债'], issuer_requirements_raw='大行'), sheet=BORROW)
quote(10, repo('14D', 56600, 1.91, direction='借', collateral_types=['二级资本债', '永续债'], issuer_requirements_raw='大行'),
      repo('7D', 56600, 1.59, direction='借'), sheet=BORROW,
      note='两项为或者关系的不同报价，不能合计为11.32亿；不向第二句补押券要求。')
quote(11, repo('1D', direction='借', issuer_requirements_raw='国股', tags=['大整量', '上午还款']), sheet=BORROW)

# 验券原例区分请求、咨询、未来约定；不补具体券代码或结果。
for row, request_kind in [(2, 'request'), (3, 'request'), (4, 'request'), (5, 'request'),
                          (6, 'consultation'), (7, 'request'), (8, 'request'), (9, 'consultation'),
                          (10, 'request'), (11, 'request'), (12, 'future'), (13, 'future'),
                          (14, 'consultation'), (15, 'consultation'), (16, 'request'),
                          (17, 'request'), (18, 'consultation'), (19, 'consultation')]:
    original(REQUEST, f'B{row}', [{'kind': 'COLLATERAL_REQUEST', 'request_kind': request_kind}],
             intents=('COLLATERAL_REQUEST',), note='人工逐条检查18条原文：对券请求、询问或约定；没有具体债券结果或历史关联。')


def bond(code, name, discount=None, ratio=None, eligibility=None, market=None, **fields):
    # Canonical output separates the market suffix; the input text stays intact.
    if code.endswith('.IB'):
        assert market in (None, 'IB')
        code, market = code[:-3], 'IB'
    b = {'bond_code': code, 'bond_name_raw': name}
    if discount is not None:
        b.update(discount_raw=discount, discount_ratio=ratio)
    if eligibility is not None:
        b['eligibility'] = ('通过' if eligibility else '不通过') if type(eligibility) is bool else eligibility
    if market is not None:
        b['market'] = market
    b.update(fields)
    return b


def result(row, bonds, **fields):
    original(RESULT, f'B{row}', [{'kind': 'COLLATERAL_RESULT', 'bond_items': bonds, **fields}],
             intents=('COLLATERAL_RESULT',), note='人工逐行核对券表；债券重复行保留。仅有折扣时eligibility=null，不从折扣猜通过；图片占位不参与识别。')


# 下列债券记录为人工转录的固定答案，不能由运行时的输入行解析生成。
table_2 = [
    ('032380746.IB', '23武夷投资PPN001', '80', .8),
    ('032300500.IB', '23武夷投资PPN002', '80', .8),
    ('232380008.IB', '23广州农商行二级资本债01', '95', .95),
    ('032501099.IB', '25惠安交发PPN003', '80', .8),
    ('102583158.IB', '25方洋MTN003', '90', .9),
    ('102583651.IB', '25九江置地MTN002', '80', .8),
    ('232380008.IB', '23广州农商行二级资本债01', '95', .95),
    ('232280012.IB', '22广州银行二级资本债01', '95', .95),
    ('102281280.IB', '22新建元MTN001', '95', .95),
    ('032580487.IB', '25石狮产投PPN002', '79', .79),
    ('102382010.IB', '23湛江建投MTN001(项目收益)', '80', .8),
    ('032400718.IB', '24嵊州交通PPN001', '80', .8),
    ('032380070.IB', '23邵阳城投PPN001', '85', .85),
    ('032501117.IB', '25兴化城投PPN003', '80', .8),
    ('032280066.IB', '22奉化城投PPN001', '80', .8),
    ('032580295.IB', '25嵊州交通PPN001', '80', .8),
    ('102282323.IB', '22烟台财金MTN001(科创票据)', '90', .9),
    ('102580271.IB', '25阳江城投MTN001', '80', .8),
    ('102501339.IB', '25昌平科技MTN002', '80', .8),
    ('032100483.IB', '21奉化城投PPN001', '80', .8),
    ('102484796.IB', '24湘建工MTN003', '95', .95),
    ('032280798.IB', '22泉州台商PPN001', '80', .8),
    ('032381106.IB', '23江津华信PPN002', '85', .85),
    ('102581185.IB', '25水电五局MTN001(科创票据)', '90', .9),
    ('102501339.IB', '25昌平科技MTN002', '80', .8),
]
for row in (2, 14):
    result(row, [bond(*b, eligibility=True, market='IB') for b in table_2])
result(3, [bond('102380723', '23广州地铁MTN002', '95折', .95, True),
           bond('101674004', '16武汉地铁MTN001', '95折', .95, True),
           bond('012580965', '25厦门市政SCP001', '95折', .95, True)], lender_account_raw='理财通', tenor='1D')
result(4, [bond('102582253.IB', '25平安租赁MTN008', '80折', .8, True, 'IB'),
           bond('102383032.IB', '23宜春交通MTN001', '95折', .95, True, 'IB')])
result(5, [bond('1105001.IB', '11工行01', eligibility=False, market='IB'),
           bond('1680102.IB', '16鄂科投债', '95折', .95, True, 'IB')])
result(6, [bond('102400866', '24首旅MTN011B', '打折-10', .9),
           bond('102400884', '24湖州城投MTN002', '打折-10', .9),
           bond('102400970', '24湖州城投MTN003', '打折-10', .9),
           bond('102481215', '24保利发展MTN003', '打折-5', .95)])
result(7, [bond(code, name, eligibility=True) for code, name in [
    ('102480362', '24厦国贸控MTN001'), ('102481091', '24福建漳州MTN001'),
    ('112595790', '25中原银行CD095'), ('112596529', '25西安银行CD034'),
    ('102481494', '24川高速MTN005(乡村振兴)'), ('102480756', '24厦国贸控MTN003'), ('102383341', '23盐城资产MTN004')]])
result(8, [bond(code, name, '95.0', .95, True, 'IB') for code, name in [
    ('102100295.IB', '21南京交建MTN001'), ('102200198.IB', '22北辰实业MTN002'),
    ('102380179.IB', '23闽西兴杭MTN001'), ('102380913.IB', '23首农食品MTN001'),
    ('102381278.IB', '23福建漳州MTN006'), ('102382024.IB', '23苏交通MTN003'),
    ('102383464.IB', '23漳州交通MTN001'), ('102481188.IB', '24漳州交通MTN001'), ('102481740.IB', '24国新保理MTN002')]],
    borrower_account_raw='专户', lender_account_raw='账户1(实际账户：帐户2)')
result(9, [bond(code, name, '95.00', .95, ok, 'IB') for code, name, ok in [
    ('102382073.IB', '23格力MTN004', True), ('102481194.IB', '24温州交通MTN001', True),
    ('102002245.IB', '20嘉兴经技MTN003', False), ('032380543.IB', '23海奕控股PPN001', False),
    ('032191363.IB', '21镜湖建设PPN002', False), ('102180064.IB', '21蔡甸城建MTN002', False),
    ('032191517.IB', '21香城投资PPN003', False), ('102380574.IB', '23莫干山MTN001', False)]])
result(10, [bond(code, name, '92%', .92, True, 'IB') for code, name in [
    ('102481215.IB', '24保利发展MTN003'), ('102483292.IB', '24晋交投MTN007'),
    ('102282068.IB', '22太原国投MTN003'), ('102381527.IB', '23山东金融MTN001'),
    ('102483665.IB', '24华远陆港MTN001'), ('102281887.IB', '22岳阳建投MTN001'), ('102281909.IB', '22济南轨交MTN001')]])
result(11, [bond(*b, eligibility=True, market='IB') for b in [
    ('102400704.IB', '24大悦城MTN001', '90折', .9), ('112593526.IB', '25西安银行CD019', '93折', .93),
    ('112595790.IB', '25中原银行CD095', '93折', .93), ('112596174.IB', '25江西银行CD050', '78折', .78),
    ('112596529.IB', '25西安银行CD034', '93折', .93), ('102382060.IB', '23吉利汽车MTN001', '90折', .9),
    ('102383290.IB', '23华阳新材MTN015', '95折', .95), ('102480717.IB', '24济宁城投MTN003B', '90折', .9),
    ('102100444.IB', '21临安城投MTN001', '95折', .95), ('102101540.IB', '21湖南发展MTN002', '95折', .95),
    ('112591848.IB', '25中原银行CD027', '93折', .93), ('102581875.IB', '25复星医药MTN001(科创票据)', '95折', .95),
    ('102482047.IB', '24烟台财金MTN001(科创票据)', '95折', .95), ('102584027.IB', '25济宁城投MTN002A', '90折', .9),
    ('102400708.IB', '24大悦城MTN002', '90折', .9)]])
result(12, [bond(*b) for b in [
    ('102101540', '21湖南发展MTN002', '打折-5', .95), ('102281887', '22岳阳建投MTN001', '打折-5', .95),
    ('102281909', '22济南轨交MTN001', '打折-5', .95), ('102282321', '22漳州交通MTN002', '打折-5', .95),
    ('102381527', '23山东金融MTN001', '打折-5', .95), ('102382807', '23鄂联投MTN006', '打折-5', .95),
    ('102400866', '24首旅MTN011B', '打折-10', .9), ('102400884', '24湖州城投MTN002', '打折-10', .9),
    ('102481215', '24保利发展MTN003', '打折-5', .95), ('102481405', '24浙商资产MTN002', '打折-10', .9),
    ('102481432', '24浙江交工MTN001', '打折-10', .9), ('102481472', '24象屿股份MTN002', '打折-10', .9),
    ('102481481', '24海通恒信MTN002', '打折-5', .95), ('102481598', '24云能投MTN009', '打折-5', .95),
    ('102483665', '24华远陆港MTN001', '打折-5', .95), ('102483781', '24新华水力MTN001', '打折-10', .9),
    ('102483944', '24晋能煤业MTN012(科创票据)', '打折-10', .9), ('102484064', '24桂投资MTN008', '打折-10', .9),
    ('102580045', '25盐城交投MTN001', '打折-10', .9), ('102581812', '25乌江水电MTN002', '打折-10', .9),
    ('102581880', '25山东海运MTN001', '打折-5', .95), ('102581997', '25乌江水电MTN003', '打折-10', .9),
    ('102582099', '25乌江水电MTN004', '打折-10', .9), ('102582532', '25蓝星MTN002', '打折-10', .9)]])
result(13, [bond(code, name, '95折', .95, True) for code, name in [
    ('102481607', '24宁德国投MTN002'), ('102400813', '24中建五局MTN001(科创票据)'),
    ('102400865', '24首旅MTN011A'), ('102481599', '24徐州新盛MTN005'),
    ('012581926', '25深燃气SCP002(科创债)'), ('102383447', '23福建漳州MTN007B'),
    ('102584517', '25潞安MTN005'), ('102581354', '25中电投MTN009')]], lender_account_raw='债基', tenor='1D')
result(15, [bond(*b, eligibility=True, market='IB') for b in [
    ('102581130.IB', '25象屿股份MTN001', '95.00', .95), ('102481091.IB', '24福建漳州MTN001', '95.00', .95),
    ('112503137.IB', '25农业银行CD137', '93.31', .9331), ('112596091.IB', '25厦门银行CD036', '93.33', .9333),
    ('112596558.IB', '25广州农村商业银行CD058', '93.33', .9333), ('102581691.IB', '25中交城投MTN002', '95.00', .95),
    ('102483484.IB', '24中建三局MTN001', '95.00', .95), ('102485005.IB', '24中色MTN005', '95.00', .95),
    ('102501548.IB', '25中粮置业MTN001', '95.00', .95), ('102581224.IB', '25财信MTN001', '95.00', .95),
    ('102383115.IB', '23中建四局MTN001(科创票据)', '95.00', .95), ('102383281.IB', '23中建四局MTN002(科创票据)', '95.00', .95),
    ('102481664.IB', '24河南发电MTN001', '95.00', .95), ('102483114.IB', '24物产中大MTN002', '95.00', .95),
    ('102580266.IB', '25水电八局MTN001(科创票据)', '95.00', .95), ('102400884.IB', '24湖州城投MTN002', '95.00', .95),
    ('102480981.IB', '24金港MTN001', '95.00', .95), ('102501279.IB', '25大唐陕西MTN002', '95.00', .95),
    ('102400728.IB', '24中交城投MTN002', '95.00', .95), ('102483347.IB', '24中南勘测MTN001(科创票据)', '95.00', .95),
    ('102483663.IB', '24水电八局MTN001(科创票据)', '95.00', .95), ('102583633.IB', '25昆山国创MTN004(可持续挂钩)', '95.00', .95),
    ('102581876.IB', '25陕有色MTN002', '93.73', .9373)]])
result(16, [bond(*b, market='IB') for b in [
    ('032100750.IB', '21郴投集团PPN002', '90', .9), ('032300345.IB', '23莆田城投PPN001', '90', .9),
    ('032380215.IB', '23常德城投PPN003B', '90', .9), ('032380311.IB', '23常德城投PPN005', '90', .9),
    ('032580466.IB', '25上饶城投PPN003', '89', .89)]])
result(17, [bond(*b, market='IB') for b in [
    ('112503137.IB', '25农业银行CD137', '93.30', .933, True), ('102481816.IB', '24科学广州MTN002A', '95.00', .95, True),
    ('102480362.IB', '24厦国贸控MTN001', '95.00', .95, False), ('032400955.IB', '24汉江国资PPN002', '95.00', .95, False),
    ('112596529.IB', '25西安银行CD034', '93.33', .9333, False), ('032480654.IB', '24启东水务PPN001', '95.00', .95, False),
    ('082500965.IB', '25信玥1号ABN002BC优先A', '95.00', .95, False), ('102480949.IB', '24桂投资MTN003', '95.00', .95, False),
    ('082501075.IB', '25首开ABN001优先', '95.00', .95, False), ('102103186.IB', '21蓉江建设MTN001', '95.00', .95, False),
    ('102480756.IB', '24厦国贸控MTN003', '95.00', .95, False), ('032480220.IB', '24鸠江建投PPN001', '95.00', .95, False),
    ('032381058.IB', '23江宁经开PPN003', '95.00', .95, False), ('032480432.IB', '24望城经开PPN002', '95.00', .95, False),
    ('102480164.IB', '24硚口国资MTN001', '95.00', .95, False), ('032380941.IB', '23宜春城投PPN002', '95.00', .95, False),
    ('102100484.IB', '21铜陵建投MTN001', '95.00', .95, False), ('102281542.IB', '22桐庐国资MTN002', '95.00', .95, False),
    ('102382060.IB', '23吉利汽车MTN001', '95.00', .95, False), ('102480626.IB', '24金华融盛MTN001', '95.00', .95, False),
    ('102480717.IB', '24济宁城投MTN003B', '95.00', .95, False), ('102481198.IB', '24庐江城投MTN003', '95.00', .95, False)]])
result(18, [bond(*b, eligibility=True, market='IB') for b in [
    ('102100306.IB', '21赣州发展MTN002', '95折', .95), ('102100453.IB', '21余杭城建MTN001', '95折', .95),
    ('102381278.IB', '23福建漳州MTN006', '95折', .95), ('102381993.IB', '23沪信投MTN001', '95折', .95),
    ('102382024.IB', '23苏交通MTN003', '95折', .95), ('012581593.IB', '25环球天津SCP003', '89折', .89)]])
result(19, [bond(*b, eligibility=True, market='IB') for b in [
    ('112503183.IB', '25农业银行CD183', '93.37', .9337), ('112503150.IB', '25农业银行CD150', '93.36', .9336),
    ('102581130.IB', '25象屿股份MTN001', '95.00', .95)]])
result(20, [bond(code, name, disc, ratio, True, 'IB', rating=rating, perpetual_flag=perpetual)
            for code, name, disc, ratio, rating, perpetual in [
    ('102481348.IB', '24首创集MTN002', '95折', .95, 'AAA', True),
    ('102485352.IB', '24徐州经开MTN007', '9折', .9, 'AA+', True),
    ('032401010.IB', '24淄博财金PPN002', '9折', .9, 'AA+', False),
    ('032400790.IB', '24新郑投资PPN001', '9折', .9, 'AA+', False),
    ('032380636.IB', '23鹰潭国控PPN001', '9折', .9, 'AA+', False),
    ('032400916.IB', '24临沂城发PPN001', '9折', .9, 'AA+', False),
    ('032480508.IB', '24黄石城发PPN002', '9折', .9, 'AA+', False),
    ('102480657.IB', '24湖北港口MTN001', '95折', .95, 'AAA', True),
    ('032280556.IB', '22京城投PPN004', '95折', .95, 'AAA', False),
    ('102383049.IB', '23新业国资MTN002', '9折', .9, 'AA+', False),
    ('102501254.IB', '25山西建投MTN003', '95折', .95, 'AAA', True),
    ('032400823.IB', '24医药城PPN002', '9折', .9, 'AA+', False),
    ('032100178.IB', '21邵阳城投PPN001', '9折', .9, 'AA+', False),
    ('032400855.IB', '24中豫信增PPN002', '95折', .95, 'AAA', False),
    ('032380070.IB', '23邵阳城投PPN001', '9折', .9, 'AA+', False),
    ('032480227.IB', '24建发新兴PPN001(混合型科创票据)', '9折', .9, None, False),
    ('102481056.IB', '24西部矿业MTN001(可持续挂钩)', '9折', .9, 'AA+', False),
]], counterparty_grade_raw='一级')

# 聊天代表例：单元格逐个选取，不扫描关键词推导expected。
for cell, parent_cell in [
    ('K3', 'B2'), ('K6', 'B3'), ('K8', 'B4'), ('K9', 'B5'),
    ('K32', 'B6'), ('K33', 'B7'), ('K34', 'B8'), ('K35', 'B9'),
    ('K37', 'B10'), ('K58', 'B12'), ('K115', 'B14'), ('K236', 'B15'),
]:
    label = next(a for a in ORIGINALS if a['source_sheet'] == LEND and a['source_cell'] == parent_cell)
    original(CP, cell, deepcopy(label['expected']['items']), label['expected']['intents'],
             note='人工确认该消息与独立报价表对应原文相同；仍保留本聊天单元格和源收发方向。')

for row in (4, 5):
    original(CP, f'K{row}', [repo('1D', 20000, 1.53)])
original(CP, 'K7', [repo('1D', 20000, rating_requirement_raw='AAA'), repo('1D', 7000, collateral_types=['存单'])])
original(CP, 'K36', [repo('1D', 8000), repo('7D', 10000)])
original(CP, 'K38', [repo('1D', 105000), repo('7D', 10000)])
for row, rate in [(72, 1.54), (73, 1.53), (74, 1.52)]:
    original(CP, f'K{row}', [repo('7D', rate=rate, collateral_types=['存单'])])
original(CP, 'K86', [repo('7D', 36000, 1.52, direction=None, collateral_types=['存单'])],
         intents=('REPO_ELEMENTS',), note='done是本条要素文本，不能从历史出资报价继承方向；3.6E、7D、存单、1.52%仍保留。')
original(CP, 'K100', [repo('7D', rate=1.51, direction=None)])
original(CP, 'K101', [repo('7D', 23400, direction=None)])
original(CP, 'K177', [repo('1D', 40000, direction='借', transport='sent', tags=['整'])])
original(CP, 'K185', [repo('1D', 7000, direction=None)])
original(CP, 'K200', [repo(amount=7000, direction=None)], intents=('REPO_ELEMENTS',),
         note='单位明确，仅保留金额；不能从前文继承期限/方向/价格。')
original(CP, 'K210', [repo('7D', 50000, 1.54)])
original(CP, 'K211', [repo('7D', 60000, 1.54)])
original(CP, 'K212', [repo('7D', 20000, direction='借', transport='sent')])
original(CP, 'K235', [repo('2D', rate=1.62), repo('14D', rate=1.92)])

for cell in ('K10', 'K12', 'K16', 'K18', 'K19', 'K21', 'K23', 'K25', 'K28', 'K29',
             'K47', 'K53', 'K61', 'K62', 'K68', 'K79', 'K84', 'K87', 'K92', 'K102',
             'K104', 'K107', 'K110', 'K111', 'K117', 'K121', 'K123', 'K124', 'K125',
             'K127', 'K128', 'K129', 'K135', 'K138', 'K144', 'K147', 'K152', 'K154',
             'K158', 'K171', 'K176', 'K178', 'K179', 'K180', 'K184', 'K188', 'K189',
             'K195', 'K201', 'K203', 'K204', 'K217', 'K223', 'K227', 'K231', 'K241',
             'K246', 'K247', 'K249', 'K250', 'K254', 'K256', 'K264', 'K269', 'K271', 'K273'):
    original(CP, cell, intents=('CHAT',), note='人工核对为寒暄、应答或单独无单位数字；不继承任何上文交易要素。')
for cell in ('K14', 'K43', 'K151', 'K187', 'K219', 'K243', 'K245'):
    original(CP, cell, [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request'}], intents=('COLLATERAL_REQUEST',))
original(CP, 'K44', [{'kind': 'BOND_LIST', 'bond_items': [bond('2128016', '21民生银行永续债01', face_amount_wan=1000, perpetual_flag=True)]}],
         intents=('BOND_LIST',), note='券名/代码/无单位整数面额为可见券表；不从后续只有这个推断通过。')
original(CP, 'K42', [{'kind': 'BOND_LIST', 'bond_items': [
    bond('2120072', '21江西银行永续债01', face_amount_wan=3000, perpetual_flag=True),
    bond('2120089', '21北京银行永续债01', face_amount_wan=2000, perpetual_flag=True),
    bond('2120100', '21郑州银行永续债', face_amount_wan=5000, perpetual_flag=True),
    bond('2121031', '21青岛农商永续债02', face_amount_wan=10000, perpetual_flag=True),
    bond('2128016', '21民生银行永续债01', face_amount_wan=1000, perpetual_flag=True)]}], intents=('BOND_LIST',),
    note='五行券代码、券名与整数面额分别保留；名称明示永续债，可标永续；没有通过词不补验券结果，不猜评级。')
original(CP, 'K142', [{'kind': 'BOND_LIST', 'bond_items': [
    bond('102580870', '25瘦西湖旅MTN001', face_amount_wan=5000),
    bond('102582449', '25清新MTN001(科创债)', face_amount_wan=9000),
    bond('242480003', '24广州农商行永续债01', face_amount_wan=9200, perpetual_flag=True)]}], intents=('BOND_LIST',),
    note='原文无列名的券后整数按用户裁决默认万元，不擅自判为张数；没有通过结果。')
original(CP, 'K222', [{'kind': 'COLLATERAL_RESULT', 'lender_account_raw': '理财通', 'tenor': '1D', 'bond_items': [
    bond('102383230', '23晋能装备MTN008', '95折', .95, True), bond('102383372', '23晋能装备MTN009', '95折', .95, True)]}],
    intents=('COLLATERAL_RESULT',))
original(CP, 'K230', [{'kind': 'COLLATERAL_RESULT', 'lender_account_raw': '理财通', 'tenor': '1D', 'bond_items': [
    bond('112598887', '25青岛银行CD051', '93折', .93, True), bond('112519172', '25恒丰银行CD172', '93折', .93, True)]}],
    intents=('COLLATERAL_RESULT',))

original(CR, 'K2', [repo('1D', 17000, transport='sent')])
original(CR, 'K3', [repo('1D', 17000, 1.45, transport='sent', tags=['宽松'])])
original(CR, 'K4', [repo('1D', 30000, transport='sent', tags=['整'], rating_requirement_raw='AA+',
                        collateral_types=['二级资本债', '永续债', 'PPN'])])
original(CR, 'K5', [repo('1D', 60000, direction='借', collateral_types=['利率债'], custody_market='上清'),
                    repo('1D', 12000, direction='借', collateral_types=['存单'], issuer_requirements_raw='农行')])
original(CR, 'K6', [repo('1D', 78000, transport='sent', other_requirements_raw='压券松')])
for cell, rate in [('K8', 1.45), ('K14', 1.43), ('K130', 1.55), ('K194', 2.0), ('K299', 1.58),
                   ('K453', 1.58), ('K646', 1.48), ('K712', 1.52)]:
    original(CR, cell, [repo(rate=rate, direction=None)], intents=('REPO_ELEMENTS',),
             note='这是Excel百分数单元格显示值，不是底层0.01xx无单位数字；仅能提取报价率，不继承方向。')
original(CR, 'K27', [repo('7D', 30000, transport='sent', tags=['整', '宽松']),
                     repo('1D', 248000, transport='sent', tags=['宽松'])])
original(CR, 'K30', [repo(amount=10700, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K31', [repo('7D', direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K32', [repo('7D', rate=1.53, direction=None)])
original(CR, 'K36', [repo(amount=3700, direction=None)], intents=('REPO_ELEMENTS',),
         note='我要未明示借或出，按照方向不明裁决保留金额。')
original(CR, 'K46', [repo(amount=16300, amount_parts_wan=[8300, 8000], direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K47', [repo(amount=16300, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K64', [repo('1D', 15000, 1.47, direction=None, tags=['一笔'])], intents=('REPO_ELEMENTS',))
original(CR, 'K70', [repo('7D', 166000, transport='sent', amount_parts_wan=[76000, 90000]), repo('1D', 99400, transport='sent')])
original(CR, 'K73', [repo('7D', rate=1.54, direction=None)])
original(CR, 'K105', [repo('1D', 67500, transport='sent')])
original(CR, 'K129', [repo('7D', 10500, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K143', [repo('1D', 6050, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K172', [repo(amount=119500, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K414', [repo('7D', 80000, 1.58, transport='sent')])
original(CR, 'K432', [repo('1D', 30000, 1.6, transport='sent')])
original(CR, 'K433', [repo('1D', 18500, 1.6, transport='sent')])
original(CR, 'K434', [repo('1D', rate=1.58, transport='sent')])
original(CR, 'K445', [repo('4D', direction='借')])
original(CR, 'K483', [repo('5D', 3000, transport='sent', tags=['在账款'])])
original(CR, 'K533', [repo('7D', 38200, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K570', [repo('7D', 31100, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K577', [repo(amount=4300, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K589', [repo(amount=21000, direction='借')])
original(CR, 'K591', [repo(rate=1.48, transport='sent')])
original(CR, 'K608', [repo('1D', 12000, transport='sent', tags=['宽松']), repo('7D', 2400, transport='sent', tags=['宽松'])])
original(CR, 'K609', [repo('1D', 10000, 1.46, transport='sent')])
original(CR, 'K611', [repo('1D', rate=1.45, transport='sent')])
original(CR, 'K686', [repo('1D', 2000, direction='借')])
original(CR, 'K705', [repo('1D', .8, 1.52, rating_requirement_raw='aaa')])
original(CR, 'K706', [repo('1D', .8, 1.5, rating_requirement_raw='aaa')])
original(CR, 'K707', [repo('1D', 30000, 1.52, transport='sent', collateral_types=['二级资本债', '永续债'])])
original(CR, 'K708', [repo(amount=1000, direction=None)], intents=('REPO_ELEMENTS',))
original(CR, 'K711', intents=('CHAT',), note='11是单独无单位整数；不借用前文当作金额。')
original(CR, 'K673', intents=('CHAT',), note='虽然长得像券代码，242580028仍是纯数字单消息；按用户裁决为CHAT。')
for cell in ('K7', 'K9', 'K10', 'K16', 'K33', 'K37', 'K45', 'K49', 'K59', 'K63', 'K65',
             'K71', 'K74', 'K78', 'K79', 'K80', 'K81', 'K82', 'K85', 'K87', 'K89', 'K94',
             'K95', 'K96', 'K114', 'K115', 'K118', 'K123', 'K128', 'K141', 'K145', 'K146',
             'K148', 'K154', 'K161', 'K170', 'K179', 'K184', 'K188', 'K191', 'K195'):
    original(CR, cell, intents=('CHAT',), note='人工核对为单消息闲聊/应答，不读取上下文。')
for cell in ('K83', 'K108', 'K120', 'K524', 'K592'):
    original(CR, cell, [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request'}], intents=('COLLATERAL_REQUEST',))
original(CR, 'K421', [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'future'}], intents=('COLLATERAL_REQUEST',))
original(CR, 'K28', [{'kind': 'BOND_LIST', 'bond_items': [
    {'bond_code': '102484984'}, {'bond_code': '102484632'}, {'bond_code': '102584019'}]}], intents=('BOND_LIST',),
    note='多行代码清单不是单个纯数字；原文没有券名、通过词或折扣。')
original(CR, 'K34', [{'kind': 'COLLATERAL_RESULT', 'bond_items': [
    bond('102484984.IB', '24乌城轨MTN003', '90', .9, True, 'IB'),
    bond('102484632.IB', '24北部湾MTN012', '95', .95, True, 'IB'),
    bond('102584019.IB', '25青山湖MTN001', '90', .9, True, 'IB')]}], intents=('COLLATERAL_RESULT',))
for sheet, cell in [(CP, 'K88'), (CP, 'K220'), (CP, 'K239'), (CR, 'K99'), (CR, 'K599')]:
    DEFERRED[(sheet, cell)] = '仅有图片/表情占位路径，未提供原图像素；不能将占位文本当图片识别答案。'

# 已依据明确的prompt字段规范复核，复杂条件保留原文而非无条件放行。
quote(13, repo('7D', rate=1.5, direction=None),
      repo('7D', rate=1.48, direction=None, collateral_types=['利率债', '地方债'], issuer_requirements_raw='铁道'),
      repo('1D', rate=1.48, direction=None, other_requirements_raw='1y内'),
      note='1y内是原文附加条件而非回购期限；整条没有借出方向，保留三组报价且不猜方向。')
quote(16, repo('2D', 35600, 1.45, rating_requirement_raw='AAA',
               collateral_types=['存单', '商业银行金融债', '信用债', '地方债', '利率债'],
               other_requirements_raw='1年内AAA非二永'))
quote(22, repo('7D', rate=1.5, custody_market='上清或中债',
               collateral_types=['利率债', '存单', '商业银行金融债', '二级资本债'],
               other_requirements_raw='非永续', account_requirements_raw='可专户',
               counterparty_requirements_raw='非民生渤海恒丰上海'))
quote(24, repo('7D', rate=1.5, issuer_requirements_raw='国股', custody_market='上清'),
      note='国股只作为issuer_requirements_raw；没有明确CD/存单，collateral_types保持默认空。')
quote(28, repo(rate=1.55, tenor_min='1D', tenor_max='14D', pricing_conditions=[{'amount_lt_wan': 3000, 'add_bp': 2}]),
      note='单笔小于3000万加2bp；基础价格1.55，不额外造第二个资金总量。')
quote(46, repo('7D', rate=1.53, tags=['宽松']),
      repo('1D', 107000, tags=['早还'], collateral_types=['利率债', '存单'], other_requirements_raw='看bid'),
      repo('1D', 140000, 1.5, collateral_types=['利率债', '地方债', '存单', '商业银行金融债', '二级资本债']),
      repo('1D', rate=1.51, amount_parts_wan=[1000, 11800, 23200], tags=['宽松'], other_requirements_raw='AA+不看'))
quote(47, repo('1D', rate=1.48, rating_requirement_raw='AAA',
               collateral_types=['存单', '商业银行金融债', '信用债', '地方债', '利率债'], other_requirements_raw='1年内AAA非二永'),
      repo('1D', rate=1.51, issuer_requirements_raw='国企', rating_requirement_raw='aa+', other_requirements_raw='非私募户可银行二永'),
      repo('7D', rate=1.5, issuer_requirements_raw='国企', rating_requirement_raw='aa+', other_requirements_raw='非私募户可银行二永'),
      note='公共首行出覆盖三项；有条件银行二永仅保留raw，不列为无条件允许券种。')
quote(49, repo(amount=6000, rate=1.8, direction=None, tenor_min='18D', tenor_max='21D', tags=['散量'],
               account_requirements_raw='可专户', collateral_types=['二级资本债', '永续债']),
      repo('7D', 5000, 1.55, direction=None, tags=['散量'], collateral_types=['利率债', '地方债'], issuer_requirements_raw='国股'),
      repo('7D', rate=1.55, direction=None, tags=['整量']), repo('18D', rate=1.8, direction=None, tags=['整量']),
      repo('21D', rate=1.78, direction=None, tags=['整量']), repo('28D', rate=1.72, direction=None, tags=['整量']))
quote(52, repo('18D', rate=1.78, min_ticket_wan=.5, account_requirements_raw='限公募基金公募户'),
      repo('18D', rate=1.78, account_requirements_raw='可专户', issuer_requirements_raw='国企', rating_requirement_raw='aa+',
           other_requirements_raw='非私募户可银行二永', quote_party_raw='增值宝'),
      note='公共出方向覆盖两项，条件二永不平铺为无条件允许。')
quote(55, repo('1D', rate=1.65, quote_party_raw='社保', min_ticket_wan=20000, tags=['在账'],
               collateral_types=['永续债', '二级资本债'], account_requirements_raw='限公募/国债一级承销团'),
      repo('1D', rate=1.7, quote_party_raw='货币', min_ticket_wan=20000,
           collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      repo('2D', rate=1.62, quote_party_raw='货币', collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      repo('14D', rate=1.92, quote_party_raw='货币', collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      repo('21D', rate=1.78, quote_party_raw='货币', collateral_types=['永续债', '二级资本债'], account_requirements_raw='专户'),
      note='两个明确资金主体分别标注，括号单笔2e起只约束其紧邻的货币隔夜，不传播到其他期限。')
quote(59, repo('1D', 30000, 1.65, direction=None, quote_party_raw='社保'),
      repo('14D', rate=1.88, direction=None, quote_party_raw='货币', min_ticket_wan=.3,
           collateral_types=['利率债', '地方债', '存单', '商业银行金融债']),
      repo('1D', rate=1.6, direction=None, collateral_types=['利率债', '地方债'], issuer_requirements_raw='铁道', account_requirements_raw='限券商自营'),
      note='只有主体、报价和条件，没有借/出，不能从社保或货币推断方向。单笔3E不是3E起。')
quote(61, repo(rate=2.1, direction=None, tenor_min='8D', tenor_max='9D', min_ticket_wan=.5,
               collateral_types=['利率债', '地方债', '存单', '商业银行金融债']),
      repo('7D', rate=2.18, direction=None, quote_party_raw='社保'),
      repo('1D', rate=1.45, direction=None, collateral_types=['利率债', '地方债'], issuer_requirements_raw='铁道'))
quote(69, repo('1D', rate=1.27, direction=None, quote_party_raw='大行', counterparty_requirements_raw='银行'),
      repo('1D', rate=1.30, direction=None, quote_party_raw='大行', counterparty_requirements_raw='非银', collateral_types=['利率债']),
      repo('1D', rate=1.33, direction=None, quote_party_raw='大行', collateral_types=['存单']),
      repo('1D', rate=1.26, direction=None, quote_party_raw='大行', counterparty_requirements_raw='银行'),
      repo('1D', rate=1.30, direction=None, quote_party_raw='大行', counterparty_requirements_raw='非银', collateral_types=['利率债']),
      repo('1D', rate=1.34, direction=None, quote_party_raw='大行', collateral_types=['存单']),
      note='两套可见定价均按原文顺序保留，不选择所谓最新价；无方向。不得将大行报价主体当作押券发行人。')
for row in (13, 16, 22, 24, 28, 46, 47, 49, 52, 55, 59, 61, 69):
    DEFERRED.pop((LEND, f'B{row}'))
DEFERRED[(LEND, 'B56')] = '首段最低可押aa+ppn与aappn并列，AA/AA+准入语义不确定；虽分档价格已可表达，完整押券条件仍不能伪造。'


def expand(case_id, parent, text, items=(), intents=('REPO_QUOTE',), transport='received',
           note='独立人工设定的边界变体；expected为固定标签，不调用被测代码或模型。', status=None):
    sheet, cell = parent
    EXPANDED.append({'case_id': case_id, 'source_sheet': sheet, 'source_cell': cell,
                     'raw_text': text, 'message_direction': transport,
                     'expected': expected(items, intents, status), 'annotation_note': note})


# 48个单位/大小写/方向的交叉边界。数值由人工给定，不从raw_text计算。
unit_examples = [
    ('bare_integer', '2000', 2000, (LEND, 'B65')),
    ('wan_lower', '1500w', 1500, (LEND, 'B42')),
    ('wan_upper', '100W', 100, (LEND, 'B65')),
    ('thousand_lower', '7k', .7, (BORROW, 'B2')),
    ('thousand_upper', '8K', .8, (CR, 'K705')),
    ('tenmillion_lower', '4kw', 4000, (LEND, 'B4')),
    ('tenmillion_upper', '2KW', 2000, (LEND, 'B9')),
    ('hundredmillion_lower', '0.5e', 5000, (LEND, 'B12')),
    ('hundredmillion_upper', '1E', 10000, (LEND, 'B20')),
    ('wan_chinese', '200万元', 200, (LEND, 'B65')),
    ('yi_chinese', '0.3亿', 3000, (LEND, 'B2')),
    ('yuan_chinese', '100000元', 10, (LEND, 'B4')),
]
for name, literal, amount, parent in unit_examples:
    for direction, transport in [('借', 'sent'), ('出', 'sent'), ('借', 'received'), ('出', 'received')]:
        expand(f'expanded_unit_{name}_{direction}_{transport}', parent, f'{direction}7天 {literal} 1.5%',
               [repo('7D', amount, 1.5, direction=direction, transport=transport)], transport=transport,
               note=f'人工核定{literal}={amount}万元；明确subject=sender，按{transport}及{direction}映射华夏方向。')

# 显式主体应覆盖传输方向。没有出现其他账户或主体时不自动切换subject。
for subject, label, parent in [('huaxia', '华夏理财', (LEND, 'B2')),
                                ('counterparty', '对手机构', (BORROW, 'B2'))]:
    for direction in ('借', '出'):
        for transport in ('sent', 'received'):
            expand(f'expanded_subject_{subject}_{direction}_{transport}', parent,
                   f'{label}{direction}隔夜 2亿 1.50%',
                   [repo('1D', 20000, 1.5, direction=direction, transport=transport, subject=subject)], transport=transport)

# 月期限与非常规日数，明确方向和无方向成对；避免用九种期限白名单。
for name, literal, tenor, parent in [
    ('month1', '1M', '1M', (LEND, 'B66')), ('month3', '3m', '3M', (LEND, 'B68')),
    ('month2', '2个月', '2M', (LEND, 'B67')), ('month6', '6M', '6M', (LEND, 'B68')),
    ('day4', '4天', '4D', (CR, 'K445')), ('day37', '37D', '37D', (LEND, 'B45')),
    ('day90', '90天', '90D', (LEND, 'B68')), ('month12', '12M', '12M', (LEND, 'B66')),
]:
    expand(f'expanded_tenor_{name}_directed', parent, f'出{literal} 2500万 1.65%', [repo(tenor, 2500, 1.65)])
    expand(f'expanded_tenor_{name}_missing', parent, f'{literal} 2500万 1.65%', [repo(tenor, 2500, 1.65, direction=None)],
           note='去掉方向词后必须保留期限、金额和利率；两种方向都为null，status=direction_unresolved。')

expand('expanded_decimal_rate', (LEND, 'B2'), '出隔夜 1.5', [repo('1D', rate=1.5)],
       note='无单位小数是价格，不是1.5万元，也不是1.5亿。')
expand('expanded_explicit_decimal_amount', (LEND, 'B2'), '出隔夜 金额1.5万元 利率1.6%', [repo('1D', 1.5, 1.6)])
expand('expanded_explicit_amount_column', (LEND, 'B2'), '方向 出；期限 7D；金额(万元) 1.5；利率(%) 1.6',
       [repo('7D', 1.5, 1.6)], intents=('REPO_ELEMENTS',), note='显式列标题优先，1.5属于金额而不是价格。')
expand('expanded_missing_direction_integer', (CP, 'K100'), '7D 2000 1.5%', [repo('7D', 2000, 1.5, direction=None)])
expand('expanded_missing_direction_rate', (CR, 'K8'), '1.45%', [repo(rate=1.45, direction=None)], intents=('REPO_ELEMENTS',))
expand('expanded_missing_direction_amount', (CP, 'K200'), '7000w', [repo(amount=7000, direction=None)], intents=('REPO_ELEMENTS',))
expand('expanded_missing_direction_tenor', (CR, 'K31'), '1个月', [repo('1M', direction=None)], intents=('REPO_ELEMENTS',))

# 纯数字不可利用前文或外形解释为金额/利率/券代码。
for index, text in enumerate(['0', '1', '11', '1000', '20000', '242580028', '032380746',
                              '1.5', '0.0145', '95.00', '1.4800', '0.93', '000123', ' 1.52 ', '\n3000\n']):
    expand(f'expanded_numeric_chat_{index:02d}', (CP, 'K61') if '.' in text else (CR, 'K673'), text,
           intents=('CHAT',), note='单独纯数字（含前导零、小数和外围空白）按用户硬规则为CHAT；items=[]。')
for index, text in enumerate(['好', '发我', '收到', '稍等一下', '这会儿忙着呢', '哈哈，辛苦啦']):
    expand(f'expanded_chat_{index:02d}', (CP, 'K12'), text, intents=('CHAT',))
expand('expanded_greeting_quote', (LEND, 'B2'), '好，出隔夜2e 1.5%', [repo('1D', 20000, 1.5)],
       note='应答词不吞掉同句明确报价，也不附加CHAT意图。')

# 借款与求出问句方向、正反混合、可选期限和分笔金额。
expand('expanded_borrow_rhetorical_offer', (BORROW, 'B3'), '借隔夜5000万 1.5%，有老板出出吗？', [repo('1D', 5000, 1.5, direction='借')])
expand('expanded_mixed_directions_received', (LEND, 'B5'), '出隔夜1亿 1.5%；借7天2000万 1.6%',
       [repo('1D', 10000, 1.5), repo('7D', 2000, 1.6, direction='借')])
expand('expanded_mixed_directions_sent', (LEND, 'B5'), '借隔夜3000万 1.5%；出7天4000万 1.6%',
       [repo('1D', 3000, 1.5, direction='借', transport='sent'), repo('7D', 4000, 1.6, transport='sent')], transport='sent')
expand('expanded_common_direction_prefix', (LEND, 'B47'), '出\n隔夜 1亿 1.5%\n7D 2000万 1.6%\n1M 3000万 1.7%',
       [repo('1D', 10000, 1.5), repo('7D', 2000, 1.6), repo('1M', 3000, 1.7)])
expand('expanded_tenor_options', (BORROW, 'B7'), '借隔夜或7D 1000W 1.5%', [repo(amount=1000, rate=1.5, direction='借', tenor_options=['1D', '7D'])])
expand('expanded_tenor_range', (LEND, 'B6'), '出2-9天 1亿 1.5%', [repo(amount=10000, rate=1.5, tenor_min='2D', tenor_max='9D')])
expand('expanded_amount_range', (LEND, 'B34'), '出隔夜2e到2.15e 1.55%', [repo('1D', rate=1.55, amount_min_wan=20000, amount_max_wan=21500)])
expand('expanded_amount_parts', (LEND, 'B20'), '出隔夜2e+1.3e 1.5%', [repo('1D', rate=1.5, amount_parts_wan=[20000, 13000])],
       note='原文明示两笔，amount_wan保持null，不计算合计33000万。')
expand('expanded_no_price_inheritance', (LEND, 'B40'), '1.50%出隔夜2亿；出7天3000万',
       [repo('1D', 20000, 1.5), repo('7D', 3000)], note='后一个独立报价没有价格，不继承分号前价格。')
expand('expanded_mixed_amount_unsupported', (LEND, 'B23'), '借隔夜3000+1+3亿 1.5%', intents=(), status='unsupported',
       note='用户明确不支持此混合金额表达；expected空items及空intents。')

# 条件价保留档位；边界3000是严格小于，20000是大于等于。
expand('expanded_condition_lt', (LEND, 'B28'), '出7D 1.55%，单笔低于3000万+2bp',
       [repo('7D', rate=1.55, pricing_conditions=[{'amount_lt_wan': 3000, 'add_bp': 2}])])
expand('expanded_condition_gte', (LEND, 'B28'), '出隔夜1.68%，单笔2e以上1.67%',
       [repo('1D', rate=1.68, pricing_conditions=[{'amount_gte_wan': 20000, 'rate_pct': 1.67}])])
expand('expanded_condition_two_tiers', (LEND, 'B28'), '出隔夜1.68%，单笔2e以上1.67%，单笔3e以上1.66%',
       [repo('1D', rate=1.68, pricing_conditions=[{'amount_gte_wan': 20000, 'rate_pct': 1.67}, {'amount_gte_wan': 30000, 'rate_pct': 1.66}])])
expand('expanded_condition_exact_boundary', (LEND, 'B28'), '出7D 3000万 1.55%，单笔低于3000万+2bp',
       [repo('7D', 3000, 1.55, pricing_conditions=[{'amount_lt_wan': 3000, 'add_bp': 2}])],
       note='保留条件本身，不因3000等于边界而加2bp；基准rate_pct仍1.55。')
expand('expanded_condition_below_boundary', (LEND, 'B28'), '出7D 2999万 1.55%，单笔低于3000万+2bp',
       [repo('7D', 2999, 1.55, pricing_conditions=[{'amount_lt_wan': 3000, 'add_bp': 2}])],
       note='提取基准价和条件，不能把rate_pct擅自改写为计算后1.57。')

# 明确字段名的账户要素，不靠机构历史猜账户角色。
for direction, transport in [('借', 'sent'), ('出', 'sent'), ('借', 'received'), ('出', 'received')]:
    expand(f'expanded_elements_accounts_{direction}_{transport}', (CP, 'K86'),
           f'本方户：华夏一号；对手方户：对手二号；本方交易员：张三；对手交易员：李四；方向：{direction}；期限：7D；金额：2000万；利率：1.5%',
           [repo('7D', 2000, 1.5, direction=direction, transport=transport,
                 our_account_raw='华夏一号', counterparty_account_raw='对手二号', our_trader_raw='张三', counterparty_trader_raw='李四')],
           intents=('REPO_ELEMENTS',), transport=transport,
           note='方向字段描述本次sender；本方/对手账户有显式角色文本，不需要主数据历史。')
expand('expanded_elements_no_direction', (CP, 'K86'), '本方户：华夏一号；对手方户：对手二号；期限：1M；金额：2500万；利率：1.8%',
       [repo('1M', 2500, 1.8, direction=None, our_account_raw='华夏一号', counterparty_account_raw='对手二号')], intents=('REPO_ELEMENTS',))
expand('expanded_elements_decimal_explicit', (CP, 'K86'), '期限：7D；金额(万元)：0.8；利率(%)：1.5',
       [repo('7D', .8, 1.5, direction=None)], intents=('REPO_ELEMENTS',))

# raw评级/发行人必须保留大小写及连续原文，不将非PPN改为允许PPN。
for index, text, fields, parent in [
    (0, '出7D 1.5% 国企aa+ 非PPN', {'issuer_requirements_raw': '国企', 'rating_requirement_raw': 'aa+', 'other_requirements_raw': '非PPN'}, (LEND, 'B37')),
    (1, '出7D 1.5% AA+/AA 可PPN', {'rating_requirement_raw': 'AA+/AA', 'collateral_types': ['PPN']}, (LEND, 'B64')),
    (2, '出7D 1.5% 押二永', {'collateral_types': ['二级资本债', '永续债']}, (LEND, 'B19')),
    (3, '出7D 1.5% 押利率地方存单商金', {'collateral_types': ['利率债', '地方债', '存单', '商业银行金融债']}, (LEND, 'B16')),
    (4, '出7D 1.5% 只押存单 不押永续债', {'collateral_types': ['存单'], 'other_requirements_raw': '不押永续债'}, (LEND, 'B22')),
    (5, '出7D 1.5% 整量 不接受散量', {'tags': ['整量', '不接受散量']}, (LEND, 'B32')),
]:
    expand(f'expanded_collateral_constraints_{index}', parent, text, [repo('7D', rate=1.5, **fields)])

# 八种折扣表达，三个通过状态；无通过词不论折扣多少都保持null。
discount_examples = [('95折', .95), ('9折', .9), ('打折-5', .95), ('打折-10', .9),
                     ('95%', .95), ('93.31', .9331), ('折扣价80', .8), ('折扣价9折', .9)]
for index, (literal, ratio) in enumerate(discount_examples):
    for state, word, elig in [('pass', '通过', '通过'), ('fail', '不通过', '不通过'), ('unknown', '', None)]:
        discount_raw = literal.removeprefix('折扣价')
        b = bond('032380746.IB', '23武夷投资PPN001', discount_raw, ratio, elig, 'IB')
        b['eligibility'] = elig
        expand(f'expanded_discount_{index}_{state}', (RESULT, 'B16') if state == 'unknown' else (RESULT, 'B5'),
               f'032380746.IB 23武夷投资PPN001 {literal} {word}'.strip(),
               [{'kind': 'COLLATERAL_RESULT', 'bond_items': [b]}], intents=('COLLATERAL_RESULT',))

# 表头决定金额/数量，折后金额只提取明示值，不计算。
expand('expanded_bond_table_face_wan', (CP, 'K142'), '债券代码 债券简称 券面金额(万元)\n102580870 25瘦西湖旅MTN001 5000',
       [{'kind': 'BOND_LIST', 'bond_items': [bond('102580870', '25瘦西湖旅MTN001', face_amount_wan=5000)]}], intents=('BOND_LIST',))
expand('expanded_bond_table_face_yuan', (CP, 'K142'), '债券代码 债券简称 券面金额(元)\n102580870 25瘦西湖旅MTN001 50000000',
       [{'kind': 'BOND_LIST', 'bond_items': [bond('102580870', '25瘦西湖旅MTN001', face_amount_wan=5000)]}], intents=('BOND_LIST',))
expand('expanded_bond_table_quantity', (CP, 'K142'), '债券代码 债券简称 数量(张)\n102580870 25瘦西湖旅MTN001 5000',
       [{'kind': 'BOND_LIST', 'bond_items': [bond('102580870', '25瘦西湖旅MTN001', quantity=5000, quantity_unit='张')]}], intents=('BOND_LIST',))
expand('expanded_bond_table_discounted', (RESULT, 'B5'), '债券代码 债券简称 面额(万元) 折扣 折后金额(万元) 结果\n1680102.IB 16鄂科投债 1000 95% 950 通过',
       [{'kind': 'COLLATERAL_RESULT', 'bond_items': [bond('1680102.IB', '16鄂科投债', '95%', .95, '通过', 'IB', face_amount_wan=1000, discounted_amount_wan=950)]}],
       intents=('COLLATERAL_RESULT',))
expand('expanded_bond_no_derived_discounted', (RESULT, 'B5'), '债券代码 债券简称 面额(万元) 折扣 结果\n1680102.IB 16鄂科投债 1000 95% 通过',
       [{'kind': 'COLLATERAL_RESULT', 'bond_items': [bond('1680102.IB', '16鄂科投债', '95%', .95, '通过', 'IB', face_amount_wan=1000)]}],
       intents=('COLLATERAL_RESULT',), note='没有明示折后金额，discounted_amount_wan为null，不计算950。')
expand('expanded_duplicate_bond_rows', (RESULT, 'B2'), '032380746.IB 23武夷投资PPN001 80折 通过\n032380746.IB 23武夷投资PPN001 90折 不通过',
       [{'kind': 'COLLATERAL_RESULT', 'bond_items': [bond('032380746.IB', '23武夷投资PPN001', '80折', .8, '通过', 'IB'),
                                                 bond('032380746.IB', '23武夷投资PPN001', '90折', .9, '不通过', 'IB')]}],
       intents=('COLLATERAL_RESULT',), note='同码两行各自保留不同结果/折扣，不去重，不以最后一行覆盖。')
expand('expanded_bond_result_with_placeholder', (RESULT, 'B2'), '1680102.IB 16鄂科投债 95折 通过\n[/pic/missing-original.png]',
       [{'kind': 'COLLATERAL_RESULT', 'bond_items': [bond('1680102.IB', '16鄂科投债', '95折', .95, '通过', 'IB')]}],
       intents=('COLLATERAL_RESULT',), note='可读文字正常识别，附带图片占位不是原图且不能吞掉文字。')
expand('expanded_image_placeholder_only', (RESULT, 'B2'), '[/pic/missing-original.png]', intents=(), status='unsupported',
       note='只有图片占位而无像素，明确unsupported，不伪造图中文字。')

for index, text, request_kind, parent in [
    (0, '帮我对券', 'request', (REQUEST, 'B10')),
    (1, '对券用哪个账户？', 'consultation', (REQUEST, 'B6')),
    (2, '明天找你对券', 'future', (REQUEST, 'B13')),
    (3, '不用对券了', 'negation', (REQUEST, 'B3')),
    (4, '已经对过券了', 'completed', (REQUEST, 'B3')),
]:
    expand(f'expanded_request_kind_{index}', parent, text,
           [{'kind': 'COLLATERAL_REQUEST', 'request_kind': request_kind}], intents=('COLLATERAL_REQUEST',))
expand('expanded_request_with_accounts', (REQUEST, 'B10'), '请对券，借入账户：专户，借出账户：华夏一号，期限7D。\n032380746.IB 23武夷投资PPN001',
       [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request', 'borrower_account_raw': '专户', 'lender_account_raw': '华夏一号',
         'tenor': '7D', 'bond_items': [bond('032380746.IB', '23武夷投资PPN001', market='IB')]}], intents=('COLLATERAL_REQUEST',))
expand('expanded_quote_and_request', (BORROW, 'B5'), '借7D 2000万 1.5%。请帮我对券。',
       [repo('7D', 2000, 1.5, direction='借'), {'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request'}],
       intents=('REPO_QUOTE', 'COLLATERAL_REQUEST'))
