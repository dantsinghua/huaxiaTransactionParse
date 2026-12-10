"""Build public financial institutions & products fuzzy-matching benchmark dataset and run quantitative evaluation."""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BENCH_DIR = ROOT / 'datasets' / 'public_financial_fuzzy_benchmark'
SCRATCH_EASTMONEY_DIR = Path('/home/anlin/.gemini/antigravity-cli/brain/1a4bca45-fd2e-441c-af01-568630d1d23e/scratch')

# 1. 公开金融机构主数据（涵盖 A股上市券商、历史合并主体、券商资管子公司、公募基金、商业/政策性银行、银行理财子公司、信托、期货与保险资管）
CORE_PUBLIC_ORGS: list[tuple[str, str, str]] = [
    # --- 核心消歧券商组（国泰海通 / 国泰君安 / 海通证券 及全部近形“国X/X泰/X通”上市券商） ---
    ('国泰海通证券股份有限公司', '国泰海通证券', '601211.SH'),
    ('国泰君安证券股份有限公司', '国泰君安证券', 'ORG_GTJA'),
    ('海通证券股份有限公司', '海通证券', '600837.SH'),
    ('国海证券股份有限公司', '国海证券', '000750.SZ'),
    ('中泰证券股份有限公司', '中泰证券', '600918.SH'),
    ('华泰证券股份有限公司', '华泰证券', '601688.SH'),
    ('国信证券股份有限公司', '国信证券', '002736.SZ'),
    ('国金证券股份有限公司', '国金证券', '600109.SH'),
    ('国元证券股份有限公司', '国元证券', '000728.SZ'),
    ('国联民生证券股份有限公司', '国联民生', '601456.SH'),
    ('国盛证券有限责任公司', '国盛证券', 'ORG_GSZQ'),
    ('国开证券股份有限公司', '国开证券', 'ORG_GKZQ'),
    ('财通证券股份有限公司', '财通证券', '601108.SH'),
    ('中信证券股份有限公司', '中信证券', '600030.SH'),
    ('中信建投证券股份有限公司', '中信建投', '601066.SH'),
    ('中国国际金融股份有限公司', '中金公司', '601995.SH'),
    ('中国中金财富证券有限公司', '中金财富', 'ORG_ZJCF'),
    ('申万宏源证券有限公司', '申万宏源证券', '000166.SZ'),
    ('中银国际证券股份有限公司', '中银证券', '601696.SH'),
    ('光大证券股份有限公司', '光大证券', '601788.SH'),
    ('兴业证券股份有限公司', '兴业证券', '601377.SH'),
    ('招商证券股份有限公司', '招商证券', '600999.SH'),
    ('广发证券股份有限公司', '广发证券', '000776.SZ'),
    ('平安证券股份有限公司', '平安证券', 'ORG_PAZQ'),
    ('东方证券股份有限公司', '东方证券', '600958.SH'),
    ('东方财富证券股份有限公司', '东方财富证券', '300059.SZ'),
    ('浙商证券股份有限公司', '浙商证券', '601878.SH'),
    ('长江证券股份有限公司', '长江证券', '000783.SZ'),
    ('方正证券股份有限公司', '方正证券', '601901.SH'),
    ('东兴证券股份有限公司', '东兴证券', '601198.SH'),
    # --- 券商资管子公司（测试与母公司券商牌照边界） ---
    ('中信证券资产管理有限公司', '中信证券资管', '80971976'),
    ('上海国泰海通证券资产管理有限公司', '国泰海通资管', '80156175'),
    ('上海国泰君安证券资产管理有限公司', '国泰君安资管', 'ORG_GTJAZG'),
    ('上海海通证券资产管理有限公司', '海通资管', '80184574'),
    ('华泰证券(上海)资产管理有限公司', '华泰证券资管', '80391977'),
    ('招商证券资产管理有限公司', '招商证券资管', '80431710'),
    ('广发证券资产管理(广东)有限公司', '广发证券资管', '80357951'),
    ('兴证证券资产管理有限公司', '兴证资管', '80374411'),
    ('财通证券资产管理有限公司', '财通资管', '80404701'),
    ('中泰证券(上海)资产管理有限公司', '中泰资管', '80381452'),
    ('申万宏源证券资产管理有限公司', '申万宏源资管', '81466193'),
    ('国信证券资产管理有限公司', '国信资管', '81735243'),
    ('国联证券资产管理有限公司', '国联资管', '81645984'),
    # --- 公募基金管理公司（含国泰基金、海富通基金、华泰柏瑞基金等近名干扰项） ---
    ('国泰基金管理有限公司', '国泰基金', '80000224'),
    ('海富通基金管理有限公司', '海富通基金', '80000246'),
    ('华泰柏瑞基金管理有限公司', '华泰柏瑞基金', '80055334'),
    ('华泰保兴基金管理有限公司', '华泰保兴基金', '80523667'),
    ('华夏基金管理有限公司', '华夏基金', '80000222'),
    ('易方达基金管理有限公司', '易方达基金', '80000229'),
    ('广发基金管理有限公司', '广发基金', '80000248'),
    ('南方基金管理股份有限公司', '南方基金', '80000220'),
    ('嘉实基金管理有限公司', '嘉实基金', '80000223'),
    ('富国基金管理有限公司', '富国基金', '80000221'),
    ('博时基金管理有限公司', '博时基金', '80000226'),
    ('汇添富基金管理股份有限公司', '汇添富基金', '80053708'),
    ('招商基金管理有限公司', '招商基金', '80036782'),
    ('中信保诚基金管理有限公司', '中信保诚基金', '80066470'),
    ('中信建投基金管理有限公司', '中信建投基金', '80355113'),
    ('中金基金管理有限公司', '中金基金', '80365986'),
    ('财通基金管理有限公司', '财通基金', '80161341'),
    ('国金基金管理有限公司', '国金基金', '80102419'),
    ('国联基金管理有限公司', '国联基金', '80341238'),
    ('国联安基金管理有限公司', '国联安基金', '80043374'),
    ('国海富兰克林基金管理有限公司', '国海富兰克林基金', '80044515'),
    ('申万菱信基金管理有限公司', '申万菱信基金', '80045188'),
    ('兴证全球基金管理有限公司', '兴证全球基金', '80036742'),
    # --- 政策性银行与全国性商业银行 ---
    ('国家开发银行', '国开行', 'ORG_CDB'),
    ('中国进出口银行', '进出口行', 'ORG_EXIM'),
    ('中国农业发展银行', '农发行', 'ORG_ADBC'),
    ('中国工商银行股份有限公司', '工商银行', '601398.SH'),
    ('中国农业银行股份有限公司', '农业银行', '601288.SH'),
    ('中国银行股份有限公司', '中国银行', '601988.SH'),
    ('中国建设银行股份有限公司', '建设银行', '601939.SH'),
    ('交通银行股份有限公司', '交通银行', '601328.SH'),
    ('中国邮政储蓄银行股份有限公司', '邮储银行', '601658.SH'),
    ('招商银行股份有限公司', '招商银行', '600036.SH'),
    ('上海浦东发展银行股份有限公司', '浦发银行', '600000.SH'),
    ('兴业银行股份有限公司', '兴业银行', '601166.SH'),
    ('中信银行股份有限公司', '中信银行', '601998.SH'),
    ('中国光大银行股份有限公司', '光大银行', '601818.SH'),
    ('中国民生银行股份有限公司', '民生银行', '600016.SH'),
    ('平安银行股份有限公司', '平安银行', '000001.SZ'),
    ('华夏银行股份有限公司', '华夏银行', '600015.SH'),
    ('广发银行股份有限公司', '广发银行', 'ORG_CGB'),
    ('南京银行股份有限公司', '南京银行', '601009.SH'),
    # --- 银行理财子公司 ---
    ('华夏理财有限责任公司', '华夏理财', 'ORG_HXWM'),
    ('招银理财有限责任公司', '招银理财', 'ORG_CMBWM'),
    ('信银理财有限责任公司', '信银理财', 'ORG_CITICWM'),
    ('兴银理财有限责任公司', '兴银理财', 'ORG_CIBWM'),
    ('中银理财有限责任公司', '中银理财', 'ORG_BOCWM'),
    ('工银理财有限责任公司', '工银理财', 'ORG_ICBCWM'),
    ('建信理财有限责任公司', '建信理财', 'ORG_CCBWM'),
    ('农银理财有限责任公司', '农银理财', 'ORG_ABCWM'),
    ('交银理财有限责任公司', '交银理财', 'ORG_BOCOMWM'),
    ('光大理财有限责任公司', '光大理财', 'ORG_CEBWM'),
    ('平安理财有限责任公司', '平安理财', 'ORG_PAWM'),
    ('南银理财有限责任公司', '南银理财', 'ORG_NJWM'),
    # --- 信托、期货、保险资管与货币经纪 ---
    ('中信信托有限责任公司', '中信信托', 'ORG_ZXTR'),
    ('中粮信托有限责任公司', '中粮信托', 'ORG_ZLTR'),
    ('中国对外经济贸易信托有限公司', '外贸信托', 'ORG_FOTIC'),
    ('五矿国际信托有限公司', '五矿信托', 'ORG_MINTR'),
    ('上海国际信托有限公司', '上海信托', 'ORG_SITICO'),
    ('平安信托有限责任公司', '平安信托', 'ORG_PATR'),
    ('建信信托有限责任公司', '建信信托', 'ORG_CCBTR'),
    ('兴业国际信托有限公司', '兴业信托', 'ORG_CIIT'),
    ('海通期货股份有限公司', '海通期货', 'ORG_HTQH'),
    ('国泰君安期货有限公司', '国泰君安期货', 'ORG_GTJAQH'),
    ('中信期货有限公司', '中信期货', 'ORG_ZXQH'),
    ('国泰财产保险有限责任公司', '国泰产险', 'ORG_GTCX'),
    ('长城财富保险资产管理股份有限公司', '长城财富', 'ORG_CCCF'),
    ('上海国利货币经纪有限公司', '国利货币', 'ORG_GLHB'),
]

# 2. 公开券商资管计划与集合资金信托计划（包含同系列多期号、双级编号、特殊括号/破折号/圆点及持有期限+份额类别）
CORE_PUBLIC_PLANS: list[tuple[str, str, str]] = [
    # --- 中信证券-福临广盈系列及同机构同号干扰项（严格验证用户指定案例） ---
    ('中信证券-福临广盈1号集合资产管理计划', '中信证券-福临广盈1号集合资产管理计划', 'ZXFL01'),
    ('中信证券-福临广盈2号集合资产管理计划', '中信证券-福临广盈2号集合资产管理计划', 'ZXFL02'),
    ('中信证券-福临广盈3号集合资产管理计划', '中信证券-福临广盈3号集合资产管理计划', 'ZXFL03'),
    ('中信证券-福临广盈5号集合资产管理计划', '中信证券-福临广盈5号集合资产管理计划', 'ZXFL05'),
    ('中信证券-福临广盈6号集合资产管理计划', '中信证券-福临广盈6号集合资产管理计划', 'ZXFL06'),
    ('中信证券-福临广盈7号集合资产管理计划', '中信证券-福临广盈7号集合资产管理计划', 'ZXFL07'),
    ('中信证券-福临广悦6号集合资产管理计划', '中信证券-福临广悦6号集合资产管理计划', 'ZXFY06'),
    ('中信证券-智睿7号固定收益类集合资产管理计划', '中信证券-智睿7号固定收益类集合资产管理计划', 'ZXZR07'),
    # --- 中信证券及中信证券资管公开公示集合资管计划 ---
    ('中信证券资管星云117号集合资产管理计划', '中信证券资管星云117号集合资产管理计划', 'ZXXY117'),
    ('中信证券资管星云123号集合资产管理计划', '中信证券资管星云123号集合资产管理计划', 'ZXXY123'),
    ('中信证券财富全天候7号FOF集合资产管理计划', '中信证券财富全天候7号FOF集合资产管理计划', 'ZXQTH07'),
    ('中信证券债券增强六个月持有期债券型集合资产管理计划A', '中信债券增强6个月持有A', '900015'),
    ('中信证券债券增强六个月持有期债券型集合资产管理计划C', '中信债券增强6个月持有C', '900155'),
    ('中信证券财富优选一年持有期混合型基金中基金(FOF)集合资产管理计划A', '中信财富优选一年持有FOFA', '900012'),
    ('中信证券财富优选一年持有期混合型基金中基金(FOF)集合资产管理计划C', '中信财富优选一年持有FOFC', '900112'),
    ('中信证券信盈一年持有期债券型集合资产管理计划', '中信证券信盈一年持有债券', '900026'),
    ('中信证券资管贵宾丰元158号QDII集合资产管理计划【T1】', '中信证券资管贵宾丰元158号QDII集合资产管理计划【T1】', '900328'),
    ('中信证券资管贵宾丰元159号QDII集合资产管理计划【T1】', '中信证券资管贵宾丰元159号QDII集合资产管理计划【T1】', '900329'),
    # --- 国泰海通 / 国泰君安 / 华泰紫金 / 兴证资管 / 招商资管 / 光大阳光 真实参公大集合与私募资管计划 ---
    ('国泰海通君得利短债债券型集合资产管理计划A', '国泰海通君得利短债A', '952001'),
    ('国泰海通中债1-3年政策性金融债指数集合资产管理计划A', '国泰海通中债1-3年政金债A', '952003'),
    ('国泰海通中债1-3年政策性金融债指数集合资产管理计划C', '国泰海通中债1-3年政金债C', '952303'),
    ('国泰海通君得鑫两年持有期混合型集合资产管理计划A', '国泰海通君得鑫两年持有混合A', '952009'),
    ('国泰海通君得鑫两年持有期混合型集合资产管理计划C', '国泰海通君得鑫两年持有混合C', '952099'),
    ('国泰海通君得益三个月持有期混合型基金中基金(FOF)集合资产管理计划A', '国泰海通君得益三个月持有混合(FOF)A', '952013'),
    ('国泰海通君得益三个月持有期混合型基金中基金(FOF)集合资产管理计划C', '国泰海通君得益三个月持有混合(FOF)C', '952313'),
    ('国泰海通30天滚动持有中短债债券型集合资产管理计划A', '国泰海通30天滚动持有中短债A', '013281'),
    ('国泰海通30天滚动持有中短债债券型集合资产管理计划C', '国泰海通30天滚动持有中短债C', '013282'),
    ('国泰海通60天滚动持有中短债债券型集合资产管理计划B', '国泰海通60天滚动持有中短债B', '952050'),
    ('国泰君安君享精选价值8号集合资产管理计划', '国泰君安君享精选价值8号', 'GTJAJX08'),
    ('国泰君安君享精选价值9号集合资产管理计划', '国泰君安君享精选价值9号', 'GTJAJX09'),
    ('华泰紫金中融宝1号集合资产管理计划', '华泰紫金中融宝1号', 'HTZJZR01'),
    ('华泰紫金季季享定期开放债券型发起式集合资产管理计划A', '华泰紫金季季享定开债券发起A', '006654'),
    ('华泰紫金季季享定期开放债券型发起式集合资产管理计划C', '华泰紫金季季享定开债券发起C', '006655'),
    ('兴证资管金麒麟悦享添利30天滚动持有债券型集合资产管理计划A', '兴证资管金麒麟悦享添利30天滚动持有债券A', '970168'),
    ('兴证资管金麒麟悦享添利30天滚动持有债券型集合资产管理计划C', '兴证资管金麒麟悦享添利30天滚动持有债券C', '970170'),
    ('兴证资管金麒麟兴享增利六个月持有期债券型集合资产管理计划A', '兴证资管金麒麟兴享增利六个月持有期债券A', '970204'),
    ('兴证资管金麒麟兴享增利六个月持有期债券型集合资产管理计划C', '兴证资管金麒麟兴享增利六个月持有期债券C', '970205'),
    ('招商资管增益添彩一个月持有期中短债债券型集合资产管理计划A', '招商资管增益添彩一个月持有期中短债债券A', '970165'),
    ('招商资管增益添彩一个月持有期中短债债券型集合资产管理计划C', '招商资管增益添彩一个月持有期中短债债券C', '970166'),
    ('光大阳光三个月持有期混合型基金中基金(FOF)集合资产管理计划A', '光大阳光三个月持有期混合(FOF)A', '024040'),
    ('光大阳光优选一年持有期混合型集合资产管理计划A', '光大阳光优选一年持有混合A', '025533'),
    ('光大阳光优选一年持有期混合型集合资产管理计划D', '光大阳光优选一年持有混合D', '025535'),
    # --- 真实公开集合资金信托计划（含中圆点 · 、方头括号【11】号、中文破折号 — 、多级编号“117号（第2期）”） ---
    ('中粮信托·安惠1号集合资金信托计划', '中粮信托·安惠1号集合资金信托计划', 'ZLAH01'),
    ('中粮信托·锦丰1号集合资金信托计划', '中粮信托·锦丰1号集合资金信托计划', 'ZLJF01'),
    ('中粮信托·惠信117号集合资金信托计划（第1期）', '中粮信托·惠信117号集合资金信托计划（第1期）', 'ZLHX117_1'),
    ('中粮信托·惠信117号集合资金信托计划（第2期）', '中粮信托·惠信117号集合资金信托计划（第2期）', 'ZLHX117_2'),
    ('外贸信托-平方和量化优选1号集合资金信托计划', '外贸信托-平方和量化优选1号集合资金信托计划', 'FOTIC_PFH01'),
    ('外贸信托-邮盈【11】号集合资金信托计划', '外贸信托-邮盈【11】号集合资金信托计划', 'FOTIC_YY11'),
    ('外贸信托-邮盈【12】号集合资金信托计划', '外贸信托-邮盈【12】号集合资金信托计划', 'FOTIC_YY12'),
    ('五矿信托磐石系列-融汇11号集合资金信托计划', '五矿信托磐石系列-融汇11号集合资金信托计划', 'WKPS_RH11'),
    ('五矿信托-嘉实鼎安39号集合资金信托计划', '五矿信托-嘉实鼎安39号集合资金信托计划', 'WK_JSDA39'),
    ('五矿信托-申万鼎安150号集合资金信托计划', '五矿信托-申万鼎安150号集合资金信托计划', 'WK_SWDA150'),
    ('上海信托—红宝石安心稳健19号集合资金信托计划【仅直销】', '上海信托—红宝石安心稳健19号集合资金信托计划【仅直销】', 'SHTR_HBS19'),
    ('长城财富——玄武安鑫红利三号资产管理产品', '长城财富——玄武安鑫红利三号资产管理产品', 'CCCF_XW03'),
]

# 3. 公开银行理财产品与公募固收/持有期产品（覆盖 Z700 登记编码、同编号不同期限、同期限不同编号、中文/英文期限与多份额类别）
CORE_PUBLIC_PRODS: list[tuple[str, str, str]] = [
    # --- 南银理财真实 Z700 登记编码同号不同期限产品（全部都是“1号”，靠最低持有 28天 / 120天 / 540天 严格区分！） ---
    ('南银理财增瑞财富牛（最低持有120天）1号公募人民币理财产品', '南银理财增瑞财富牛（最低持有120天）1号', 'Z7003224000203'),
    ('南银理财增瑞财富牛（最低持有28天）1号公募人民币理财产品（A份额）', '南银理财增瑞财富牛（最低持有28天）1号A', 'Z7003225000398'),
    ('南银理财增瑞财富牛（最低持有540天）1号公募人民币理财产品', '南银理财增瑞财富牛（最低持有540天）1号', 'Z7003225000058'),
    # --- 兴银理财、招银理财、信银理财、华夏理财 公开固收/持有期/定开理财产品 ---
    ('兴银理财稳添利季盈53号3个月最短持有期日开固收类理财产品', '兴银理财稳添利季盈53号3个月', 'Z7002025000053'),
    ('兴银理财稳添利季盈54号3个月最短持有期日开固收类理财产品', '兴银理财稳添利季盈54号3个月', 'Z7002025000054'),
    ('兴银理财稳添利半年盈12号6个月最短持有期固收类理财产品', '兴银理财稳添利半年盈12号6个月', 'Z7002025000112'),
    ('招银理财招睿金葵十八月定开1号固定收益类理财计划', '招银理财招睿金葵十八月定开1号', 'Z7001620000128'),
    ('招银理财招睿金葵十八月定开2号固定收益类理财计划', '招银理财招睿金葵十八月定开2号', 'Z7001620000129'),
    ('招银理财招睿卓远一年定开12号增强型固定收益类理财计划', '招银理财招睿卓远一年定开12号', 'Z7001621000212'),
    ('信银理财安盈象固收稳利十四天持有期1号理财产品A款', '信银理财安盈象固收稳利14天持有1号A', 'Z7002626002297'),
    ('信银理财安盈象固收稳利十四天持有期1号理财产品B款', '信银理财安盈象固收稳利14天持有1号B', 'Z7002626002298'),
    ('信银理财安盈象固收稳利三十天持有期1号理财产品A款', '信银理财安盈象固收稳利30天持有1号A', 'Z7002626002301'),
    ('华夏理财固定收益债权型封闭式理财产品658号', '华夏理财固收债权封闭式658号448天', '221011340530'),
    ('华夏理财固定收益债权型封闭式理财产品659号', '华夏理财固收债权封闭式659号448天', '221011340531'),
    ('华夏理财合盈固定收益类理财产品45号', '华夏理财合盈固收封闭式45号392天(幸福金', '231011340668'),
    ('华夏理财合盈固定收益类理财产品46号', '华夏理财合盈固收封闭式46号392天(幸福金', '231011340669'),
    ('华夏理财悦慧最短持有90天理财产品A款', '华夏理财悦慧最短持有90天理财产品A款', '251011340000'),
    ('华夏理财悦慧最短持有90天理财产品M款', '华夏理财悦慧最短持有90天理财产品M款', '251011340001'),
    ('华夏理财悦慧最短持有30天理财产品M款', '华夏理财悦慧最短持有30天理财产品M款', '251011340002'),
    # --- 真实公募持有期/定开债券基金产品 ---
    ('南方稳利1年持有期债券型证券投资基金A类', '南方稳利1年持有期债券A', '000086'),
    ('南方稳利1年持有期债券型证券投资基金C类', '南方稳利1年持有期债券C', '000720'),
    ('博时岁岁增利一年持有期债券型证券投资基金A类', '博时岁岁增利一年持有期债券A', '000200'),
    ('中银惠利半年定期开放债券型证券投资基金A类', '中银惠利半年定期开放债券A', '000372'),
    ('富国祥利一年期定期开放债券型证券投资基金A类', '富国祥利一年期定期开放债券型A', '000516'),
    ('富国祥利一年期定期开放债券型证券投资基金C类', '富国祥利一年期定期开放债券型C', '000517'),
    ('银华安颐中短债双月持有期债券型证券投资基金C类', '银华安颐中短债双月持有期债券C', '000791'),
]

CORE_PUBLIC_BONDS: list[tuple[str, str, str, str]] = [
    ('1999年度上海市城市建设债券', '99上海城建债', '110066', 'IB'),
    ('2000年国家开发银行(一期)金融债券', '00国开01', '000201', 'IB'),
    ('2000年国家开发银行(二期)金融债券', '00国开02', '000202', 'IB'),
    ('2024年中国农业银行股份有限公司二级资本债券(第一期)(品种一)(债券通)', '24农行二级资本债01A(BC)', '232480016', 'IB'),
    ('2025年中国农业银行股份有限公司二级资本债券(第一期)(品种一)(债券通)', '25农行二级资本债01A(BC)', '232580016', 'IB'),
    ('2025年中国农业银行股份有限公司二级资本债券(第一期)(品种二)(债券通)', '25农行二级资本债01B(BC)', '232580017', 'IB'),
    ('2025年中国工商银行股份有限公司无固定期限资本债券(第一期)(债券通)', '25工行永续债01BC', '242580011', 'IB'),
    ('国泰君安证券股份有限公司2024年面向专业投资者公开发行公司债券(第一期)(品种一)', '24国君G1', '240611', 'SH'),
    ('海通证券股份有限公司2024年面向专业投资者公开发行公司债券(第二期)', '24海通02', '240752', 'SH'),
]


BENCHMARK_CASES: list[dict] = [
    # =========================================================================
    # A. 机构简称、关键字与多关键字关联唯一消歧（含用户明确点名的 4 个核心案例）
    # =========================================================================
    {'cat': 'inst_disambig', 'query': '国泰海通', 'entity_types': ['institution'], 'expected_codes': ['601211.SH']},
    {'cat': 'inst_disambig', 'query': '国泰-海通', 'entity_types': ['institution'], 'expected_codes': ['601211.SH']},
    {'cat': 'inst_disambig', 'query': '国泰——海通', 'entity_types': ['institution'], 'expected_codes': ['601211.SH']},
    {'cat': 'inst_disambig', 'query': '国泰--海通证券', 'entity_types': ['institution'], 'expected_codes': ['601211.SH']},
    {'cat': 'inst_disambig', 'query': '海通证券', 'entity_types': ['institution'], 'expected_codes': ['600837.SH']},
    {'cat': 'inst_disambig', 'query': '国泰证券', 'entity_types': ['institution'], 'expected_codes': ['ORG_GTJA']},
    {'cat': 'inst_disambig', 'query': '国君', 'entity_types': ['institution'], 'expected_codes': ['ORG_GTJA']},
    {'cat': 'inst_disambig', 'query': '国君证券', 'entity_types': ['institution'], 'expected_codes': ['ORG_GTJA']},
    {'cat': 'inst_disambig', 'query': '国泰君安', 'entity_types': ['institution'], 'expected_codes': ['ORG_GTJA']},
    {'cat': 'inst_disambig', 'query': '国君资管', 'entity_types': ['institution'], 'expected_codes': ['ORG_GTJAZG']},
    {'cat': 'inst_disambig', 'query': '国泰海通资管', 'entity_types': ['institution'], 'expected_codes': ['80156175']},
    {'cat': 'inst_disambig', 'query': '海通资管', 'entity_types': ['institution'], 'expected_codes': ['80184574']},
    {'cat': 'inst_disambig', 'query': '海通期货', 'entity_types': ['institution'], 'expected_codes': ['ORG_HTQH']},
    {'cat': 'inst_disambig', 'query': '国泰基金', 'entity_types': ['institution'], 'expected_codes': ['80000224']},
    {'cat': 'inst_disambig', 'query': '中信证券', 'entity_types': ['institution'], 'expected_codes': ['600030.SH']},
    {'cat': 'inst_disambig', 'query': '中信资管', 'entity_types': ['institution'], 'expected_codes': ['80971976']},
    {'cat': 'inst_disambig', 'query': '中信建投', 'entity_types': ['institution'], 'expected_codes': ['601066.SH']},
    {'cat': 'inst_disambig', 'query': '建投证券', 'entity_types': ['institution'], 'expected_codes': ['601066.SH']},
    {'cat': 'inst_disambig', 'query': '中信银行', 'entity_types': ['institution'], 'expected_codes': ['601998.SH']},
    {'cat': 'inst_disambig', 'query': '中信信托', 'entity_types': ['institution'], 'expected_codes': ['ORG_ZXTR']},
    {'cat': 'inst_disambig', 'query': '中金', 'entity_types': ['institution'], 'expected_codes': ['601995.SH']},
    {'cat': 'inst_disambig', 'query': '中金公司', 'entity_types': ['institution'], 'expected_codes': ['601995.SH']},
    {'cat': 'inst_disambig', 'query': '申万证券', 'entity_types': ['institution'], 'expected_codes': ['000166.SZ']},
    {'cat': 'inst_disambig', 'query': '申银万国', 'entity_types': ['institution'], 'expected_codes': ['000166.SZ']},
    {'cat': 'inst_disambig', 'query': '东财证券', 'entity_types': ['institution'], 'expected_codes': ['300059.SZ']},
    {'cat': 'inst_disambig', 'query': '华泰资管', 'entity_types': ['institution'], 'expected_codes': ['80391977']},
    {'cat': 'inst_disambig', 'query': '招商资管', 'entity_types': ['institution'], 'expected_codes': ['80431710']},
    {'cat': 'inst_disambig', 'query': '广发资管', 'entity_types': ['institution'], 'expected_codes': ['80357951']},
    {'cat': 'inst_disambig', 'query': '工行', 'entity_types': ['institution'], 'expected_codes': ['601398.SH']},
    {'cat': 'inst_disambig', 'query': '农行', 'entity_types': ['institution'], 'expected_codes': ['601288.SH']},
    {'cat': 'inst_disambig', 'query': '建行', 'entity_types': ['institution'], 'expected_codes': ['601939.SH']},
    {'cat': 'inst_disambig', 'query': '交行', 'entity_types': ['institution'], 'expected_codes': ['601328.SH']},
    {'cat': 'inst_disambig', 'query': '招行', 'entity_types': ['institution'], 'expected_codes': ['600036.SH']},
    {'cat': 'inst_disambig', 'query': '口行', 'entity_types': ['institution'], 'expected_codes': ['ORG_EXIM']},
    {'cat': 'inst_disambig', 'query': '农发行', 'entity_types': ['institution'], 'expected_codes': ['ORG_ADBC']},

    # =========================================================================
    # B. 产品缺失前缀机构名称 + 局部品牌核 + 编号唯一匹配（含用户明确点名的全部福临广盈7形态）
    # =========================================================================
    {'cat': 'prod_prefix_missing', 'query': '中信-福临广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '中信--福临广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '中信——福临广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '中信―福临广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '中信 - 福临广盈 - 7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临广盈07', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临-7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临--7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '福临——7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈-7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈--7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈——7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈–7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈_7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈#7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '广盈7', 'entity_types': None, 'expected_codes': ['ZXFL07']},
    {'cat': 'prod_prefix_missing', 'query': '星云117', 'entity_types': None, 'expected_codes': ['ZXXY117']},
    {'cat': 'prod_prefix_missing', 'query': '全天候-7', 'entity_types': None, 'expected_codes': ['ZXQTH07']},
    {'cat': 'prod_prefix_missing', 'query': '君享精选8', 'entity_types': None, 'expected_codes': ['GTJAJX08']},
    {'cat': 'prod_prefix_missing', 'query': '中融宝-1', 'entity_types': None, 'expected_codes': ['HTZJZR01']},
    {'cat': 'prod_prefix_missing', 'query': '嘉实鼎安39', 'entity_types': None, 'expected_codes': ['WK_JSDA39']},
    {'cat': 'prod_prefix_missing', 'query': '申万鼎安--150', 'entity_types': None, 'expected_codes': ['WK_SWDA150']},

    # =========================================================================
    # C. 破折号、中圆点、方头括号【11】号、多级期号等特殊字符处理
    # =========================================================================
    {'cat': 'special_chars', 'query': '外贸信托--邮盈11号', 'entity_types': None, 'expected_codes': ['FOTIC_YY11']},
    {'cat': 'special_chars', 'query': '邮盈【11】号', 'entity_types': None, 'expected_codes': ['FOTIC_YY11']},
    {'cat': 'special_chars', 'query': '邮盈-11', 'entity_types': None, 'expected_codes': ['FOTIC_YY11']},
    {'cat': 'special_chars', 'query': '邮盈11', 'entity_types': None, 'expected_codes': ['FOTIC_YY11']},
    {'cat': 'special_chars', 'query': '中粮--安惠1号', 'entity_types': None, 'expected_codes': ['ZLAH01']},
    {'cat': 'special_chars', 'query': '安惠-1', 'entity_types': None, 'expected_codes': ['ZLAH01']},
    {'cat': 'special_chars', 'query': '中粮惠信117号2期', 'entity_types': None, 'expected_codes': ['ZLHX117_2']},
    {'cat': 'special_chars', 'query': '惠信117号-2期', 'entity_types': None, 'expected_codes': ['ZLHX117_2']},
    {'cat': 'special_chars', 'query': '惠信117-2', 'entity_types': None, 'expected_codes': ['ZLHX117_2']},
    {'cat': 'special_chars', 'query': '上海信托-红宝石19', 'entity_types': None, 'expected_codes': ['SHTR_HBS19']},
    {'cat': 'special_chars', 'query': '红宝石安心--19', 'entity_types': None, 'expected_codes': ['SHTR_HBS19']},
    {'cat': 'special_chars', 'query': '长城-玄武红利3', 'entity_types': None, 'expected_codes': ['CCCF_XW03']},
    {'cat': 'special_chars', 'query': '★中信——福临广盈7号★', 'entity_types': None, 'expected_codes': ['ZXFL07']},

    # =========================================================================
    # D. 产品编号 + 期限（天/日/周/月/个月/年/双月/半年/D/M/Y/区间1-3年）+ 份额类别严格对齐
    # =========================================================================
    {'cat': 'serial_and_tenor', 'query': '南银财富牛120天1号', 'entity_types': None, 'expected_codes': ['Z7003224000203']},
    {'cat': 'serial_and_tenor', 'query': '财富牛-120D-1号', 'entity_types': None, 'expected_codes': ['Z7003224000203']},
    {'cat': 'serial_and_tenor', 'query': '财富牛28天1号A', 'entity_types': None, 'expected_codes': ['Z7003225000398']},
    {'cat': 'serial_and_tenor', 'query': '财富牛540天1', 'entity_types': None, 'expected_codes': ['Z7003225000058']},
    {'cat': 'serial_and_tenor', 'query': '兴银稳添利季盈53号3个月', 'entity_types': None, 'expected_codes': ['Z7002025000053']},
    {'cat': 'serial_and_tenor', 'query': '稳添利季盈53号3M', 'entity_types': None, 'expected_codes': ['Z7002025000053']},
    {'cat': 'serial_and_tenor', 'query': '稳添利半年盈12号', 'entity_types': None, 'expected_codes': ['Z7002025000112']},
    {'cat': 'serial_and_tenor', 'query': '招睿金葵18个月1号', 'entity_types': None, 'expected_codes': ['Z7001620000128']},
    {'cat': 'serial_and_tenor', 'query': '招睿金葵18M-2号', 'entity_types': None, 'expected_codes': ['Z7001620000129']},
    {'cat': 'serial_and_tenor', 'query': '招睿卓远1年定开12', 'entity_types': None, 'expected_codes': ['Z7001621000212']},
    {'cat': 'serial_and_tenor', 'query': '安盈象稳利14天1号A', 'entity_types': None, 'expected_codes': ['Z7002626002297']},
    {'cat': 'serial_and_tenor', 'query': '安盈象稳利14D-1号B', 'entity_types': None, 'expected_codes': ['Z7002626002298']},
    {'cat': 'serial_and_tenor', 'query': '安盈象稳利30天1号A', 'entity_types': None, 'expected_codes': ['Z7002626002301']},
    {'cat': 'serial_and_tenor', 'query': '华夏悦慧90D A款', 'entity_types': None, 'expected_codes': ['251011340000']},
    {'cat': 'serial_and_tenor', 'query': '悦慧90天M', 'entity_types': None, 'expected_codes': ['251011340001']},
    {'cat': 'serial_and_tenor', 'query': '悦慧30D-M', 'entity_types': None, 'expected_codes': ['251011340002']},
    {'cat': 'serial_and_tenor', 'query': '中信债券增强6个月A', 'entity_types': None, 'expected_codes': ['900015']},
    {'cat': 'serial_and_tenor', 'query': '中信债券增强6M-C', 'entity_types': None, 'expected_codes': ['900155']},
    {'cat': 'serial_and_tenor', 'query': '国泰海通中债1-3年政金债A', 'entity_types': None, 'expected_codes': ['952003']},
    {'cat': 'serial_and_tenor', 'query': '国泰海通1-3年政金债C', 'entity_types': None, 'expected_codes': ['952303']},
    {'cat': 'serial_and_tenor', 'query': '国泰海通君得鑫2年A', 'entity_types': None, 'expected_codes': ['952009']},
    {'cat': 'serial_and_tenor', 'query': '君得鑫两年持有C', 'entity_types': None, 'expected_codes': ['952099']},
    {'cat': 'serial_and_tenor', 'query': '国泰海通30天滚动中短债A', 'entity_types': None, 'expected_codes': ['013281']},
    {'cat': 'serial_and_tenor', 'query': '国泰海通60天滚动中短债B', 'entity_types': None, 'expected_codes': ['952050']},
    {'cat': 'serial_and_tenor', 'query': '南方稳利一年持有A', 'entity_types': None, 'expected_codes': ['000086']},
    {'cat': 'serial_and_tenor', 'query': '南方稳利1Y-C', 'entity_types': None, 'expected_codes': ['000720']},
    {'cat': 'serial_and_tenor', 'query': '博时岁岁增利1年A', 'entity_types': None, 'expected_codes': ['000200']},
    {'cat': 'serial_and_tenor', 'query': '中银惠利6个月定开债A', 'entity_types': None, 'expected_codes': ['000372']},
    {'cat': 'serial_and_tenor', 'query': '银华安颐2个月持有C', 'entity_types': None, 'expected_codes': ['000791']},
    {'cat': 'serial_and_tenor', 'query': '光大阳光优选1年D', 'entity_types': None, 'expected_codes': ['025535']},

    # =========================================================================
    # E. 负例防误配门禁（编号冲突、期限冲突、份额冲突时严禁错配到相邻编号/期限产品！）
    # =========================================================================
    {'cat': 'negative_conflict_gate', 'query': '福临广盈8号', 'entity_types': ['plan', 'product'], 'expected_codes': []},
    {'cat': 'negative_conflict_gate', 'query': '广盈-9', 'entity_types': ['plan', 'product'], 'expected_codes': []},
    {'cat': 'negative_conflict_gate', 'query': '南银财富牛90天1号', 'entity_types': ['plan', 'product'], 'expected_codes': []},
    {'cat': 'negative_conflict_gate', 'query': '国泰海通90天滚动持有中短债A', 'entity_types': ['plan', 'product'], 'expected_codes': []},
    {'cat': 'negative_conflict_gate', 'query': '惠信117号第5期', 'entity_types': ['plan', 'product'], 'expected_codes': []},
]


def build_dataset_files(*, force_rebuild: bool = False) -> dict[str, Path]:
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    org_path = BENCH_DIR / 'hx_yingmi_org_es_sync_20261210.txt'
    plan_path = BENCH_DIR / 'hx_yingmi_plan_es_sync_20261210.txt'
    prod_path = BENCH_DIR / 'hx_yingmi_prod_es_sync_20261210.txt'
    bond_path = BENCH_DIR / 'hx_yingmi_bond_es_sync_20261210.txt'
    cases_path = BENCH_DIR / 'benchmark_cases.json'

    cases_path.write_text(json.dumps(BENCHMARK_CASES, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    # 若已生成含公网扩展背景数据的 4 类同步文件且未强制重建，则直接复用离线数据集文件（无需依赖 scratch/ 或重复解析大 JSON）
    if (
        not force_rebuild
        and all(p.is_file() and p.with_suffix('.ok').is_file() for p in (org_path, plan_path, prod_path, bond_path))
        and len(org_path.read_text(encoding='utf-8').splitlines()) >= len(CORE_PUBLIC_ORGS) + 1
        and len(prod_path.read_text(encoding='utf-8').splitlines()) >= len(CORE_PUBLIC_PRODS) + 1
    ):
        plan_path.write_text('资管计划全称\t资管计划简称\t资管计划代码\n' + '\n'.join(f'{a}\t{b}\t{c}' for a, b, c in CORE_PUBLIC_PLANS) + '\n', encoding='utf-8')
        bond_path.write_text('债券全称\t债券简称\t代码\t市场\n' + '\n'.join(f'{a}\t{b}\t{c}\t{d}' for a, b, c, d in CORE_PUBLIC_BONDS) + '\n', encoding='utf-8')
        return {
            'org': org_path,
            'plan': plan_path,
            'prod': prod_path,
            'bond': bond_path,
            'cases': cases_path,
        }

    org_rows = list(CORE_PUBLIC_ORGS)
    prod_rows = list(CORE_PUBLIC_PRODS)

    # 若本地 scratch 缓存了从公网拉取的天天基金公开机构/产品库，补充真实背景干扰数据使规模更贴近生产高密度冲突环境
    seen_org_codes = {c for _, _, c in org_rows}
    seen_org_names = {n for n, _, _ in org_rows} | {s for _, s, _ in org_rows}
    em_comp_file = SCRATCH_EASTMONEY_DIR / 'eastmoney_companies.json'
    if em_comp_file.is_file():
        for cid, cname in json.loads(em_comp_file.read_text(encoding='utf-8')):
            cname = str(cname or '').strip()
            cid = str(cid or '').strip()
            if not cname or not cid or cid in seen_org_codes or cname in seen_org_names:
                continue
            full = cname + ('管理有限公司' if cname.endswith('基金') else ('有限公司' if not cname.endswith('公司') else ''))
            org_rows.append((full, cname, cid))
            seen_org_codes.add(cid)
            seen_org_names.add(cname)
            if len(org_rows) >= 180:
                break

    seen_prod_codes = {c for _, _, c in prod_rows} | {c for _, _, c in CORE_PUBLIC_PLANS}
    em_prod_file = SCRATCH_EASTMONEY_DIR / 'eastmoney_products_raw.json'
    if em_prod_file.is_file():
        for row in json.loads(em_prod_file.read_text(encoding='utf-8')):
            if len(row) < 4:
                continue
            pcode, _, pname, ptype = str(row[0]).strip(), row[1], str(row[2]).strip(), str(row[3]).strip()
            if not pcode or not pname or pcode in seen_prod_codes or '(后端)' in pname:
                continue
            if ('债券' in ptype or '货币' in ptype or 'FOF' in ptype) and any(k in pname for k in ('天', '月', '年', '号', '期')):
                prod_rows.append((pname, pname, pcode))
                seen_prod_codes.add(pcode)
                if len(prod_rows) >= 180:
                    break

    org_path.write_text('机构全称\t机构简称\t机构代码\n' + '\n'.join(f'{a}\t{b}\t{c}' for a, b, c in org_rows) + '\n', encoding='utf-8')
    plan_path.write_text('资管计划全称\t资管计划简称\t资管计划代码\n' + '\n'.join(f'{a}\t{b}\t{c}' for a, b, c in CORE_PUBLIC_PLANS) + '\n', encoding='utf-8')
    prod_path.write_text('产品全称\t产品简称\t产品代码\n' + '\n'.join(f'{a}\t{b}\t{c}' for a, b, c in prod_rows) + '\n', encoding='utf-8')
    bond_path.write_text('债券全称\t债券简称\t代码\t市场\n' + '\n'.join(f'{a}\t{b}\t{c}\t{d}' for a, b, c, d in CORE_PUBLIC_BONDS) + '\n', encoding='utf-8')
    for p in (org_path, plan_path, prod_path, bond_path):
        p.with_suffix('.ok').write_text('', encoding='utf-8')

    return {
        'org': org_path,
        'plan': plan_path,
        'prod': prod_path,
        'bond': bond_path,
        'cases': cases_path,
    }


def evaluate_benchmark(*, test_remote_sim: bool = True, test_catalog_sim: bool = False) -> dict:
    import urllib.request
    intranet_dir = ROOT / 'deploy' / 'intranet'
    if str(intranet_dir) not in sys.path:
        sys.path.insert(0, str(intranet_dir))
    from huaxia.es_sync_fuzzy import EsFuzzyService
    from runtime.es_search import EsCatalog
    from tests.test_review_batch3_es_sync_fuzzy import _StrictEs717SimState, _start_es717_sim_server

    paths = build_dataset_files()
    cases = json.loads(paths['cases'].read_text(encoding='utf-8'))

    local_srv = EsFuzzyService(sync_dir=BENCH_DIR, require_ok_file=True)
    local_srv.sync_from_directory(BENCH_DIR, push_remote=False, require_ok_file=True)

    remote_srv = None
    catalog_srv = None
    es_http = None
    if test_remote_sim or test_catalog_sim:
        sim = _StrictEs717SimState()
        es_http, es_url = _start_es717_sim_server(sim)
        remote_srv = EsFuzzyService(es_base_url=es_url, es_index='hx_pub_bench', sync_dir=BENCH_DIR, require_ok_file=True)
        remote_srv.sync_from_directory(BENCH_DIR, push_remote=True, require_ok_file=True)
        if test_catalog_sim:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            catalog_srv = EsCatalog(
                opener,
                es_url,
                'hx_pub_bench',
                None,
                5,
                10,
                {
                    'institution': ('name', 'alias', 'code'),
                    'bond': ('name', 'alias', 'code'),
                    'plan': ('name', 'alias', 'code'),
                    'product': ('name', 'alias', 'code'),
                },
            )

    failures: list[dict] = []
    by_cat: dict[str, dict[str, int]] = {}
    try:
        for case in cases:
            cat = case['cat']
            q = case['query']
            etypes = case['entity_types']
            exp = case['expected_codes']
            stat = by_cat.setdefault(cat, {'total': 0, 'local_ok': 0, 'remote_ok': 0, 'catalog_ok': 0})
            stat['total'] += 1

            payload = {'text': q}
            if etypes is not None:
                payload['entity_types'] = etypes

            loc_res = local_srv.fuzzy_match(payload)
            loc_codes = [m['code'] for m in loc_res['matches']]
            loc_pass = loc_codes == exp
            if loc_pass:
                stat['local_ok'] += 1

            rem_codes = None
            rem_pass = True
            if test_remote_sim and remote_srv is not None:
                rem_res = remote_srv.fuzzy_match(payload)
                rem_codes = [m['code'] for m in rem_res['matches']]
                rem_pass = rem_codes == exp
                if rem_pass:
                    stat['remote_ok'] += 1

            cat_codes = None
            cat_pass = True
            if test_catalog_sim and catalog_srv is not None:
                cat_res = catalog_srv.match(payload)
                cat_codes = [m['code'] for m in cat_res['matches']]
                cat_pass = cat_codes == exp
                if cat_pass:
                    stat['catalog_ok'] += 1

            if not (loc_pass and rem_pass and cat_pass):
                failures.append({
                    'cat': cat,
                    'query': q,
                    'expected': exp,
                    'local_got': loc_codes,
                    'remote_got': rem_codes,
                    'catalog_got': cat_codes,
                })
    finally:
        if es_http is not None:
            es_http.shutdown()
            es_http.server_close()

    return {
        'counts_by_type': local_srv.counts_by_type(),
        'total_cases': len(cases),
        'by_category': by_cat,
        'failure_count': len(failures),
        'failures': failures,
    }


if __name__ == '__main__':
    check_cat = '--with-catalog' in sys.argv
    report = evaluate_benchmark(test_remote_sim=True, test_catalog_sim=check_cat)
    print('DATASET_COUNTS:', report['counts_by_type'])
    print('TOTAL_CASES:', report['total_cases'], 'FAILURES:', report['failure_count'])
    for cat, st in report['by_category'].items():
        extra = f" catalog_ok={st['catalog_ok']}" if check_cat else ''
        print(f"  [{cat}] total={st['total']} local_ok={st['local_ok']} remote_ok={st['remote_ok']}{extra}")
    for f in report['failures']:
        print('  FAIL:', json.dumps(f, ensure_ascii=False))
