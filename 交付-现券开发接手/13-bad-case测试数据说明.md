# bad case 跑批数据说明

文件：`13-bad-case测试数据集.json`，仓库里的同一份在 `datasets/spot_bond/bad_cases_batch.json`。

来源是工作簿2.xlsx 的 136 条纠错。每条都有原消息 `raw_text`、说话人、前两句 `context`，以及 `expected`。

## 数据格式

`inquiries` 和 `deals` 永远是数组。只有一条时长度也是 1，不要改成单个对象。

一只询价一个对象，字段是 `bond_code`、`market`、`bond_name`、`our_direction`、`yield_pct`、`counter_yield_pct`、`volume_wan`、`counter_volume_wan`。禁止把「24蚌高01, 25庐投01」写进同一个 `bond_name`。

一笔成交一个对象，字段是 `broker`、`bond_code`、`market`、`bond_name`、`yield_pct`、`volume_wan`、`settlement_raw`、`giver`、`receiver`、`our_direction`。对方出给我方是 `bid`，我方出给对方是 `ofr`。禁止把 2000+2000+5000+2000 加成一个 `filled_volume_wan=11000`。

`field_constraints` 只出现在单条、且批注没有要求拆笔的用例里：

- `op=set`：断言等于 `value`
- `op=keep`：这个字段保持本条消息之前的值
- `op=note`：批注，不是报价，不能写进收益率或数量
- `op=unspecified`：纠错人没有填这个字段

## 必须拆开的用例

| 编号 | 类型 | 条数 |
| --- | --- | --- |
| R7 | 询价 | 2：24蚌高01 bid 1.99；25庐投01 bid 2.26 |
| R13 | 询价 | 2：25富春湾PPN001、25民生银行二级资本债01，都是 ofr |
| R218 | 询价 | 3：24科城Y3、24北碚01、24科城05，都是 bid |
| R27 | 成交 | 2：2000 万和 3000 万，都是 2.23，我方 bid |
| R83 | 成交 | 4：2000、2000、5000、2000，都是 2.46，我方 bid |
| R227 | 成交 | 2：各 1000 万，2.2175，我方 ofr |

另外 6 条只有一笔「出给」，`deals` 长度是 1，`inquiries` 为空。
