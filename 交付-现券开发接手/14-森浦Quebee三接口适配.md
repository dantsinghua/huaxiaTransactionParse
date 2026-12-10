# 森浦 Quebee 三接口适配

行方用我们替换森浦，消费端不改解析。队列上的字段名、嵌套和码值与下面三张原图一致。`quoteID`、`msgID` 填我们自己的编号。

图 1 是询价。原表从 `quoteID` 起平铺，我方改成与另外两套相同：`msgID` 之下用 `data` 包住 `quoteID` 及以下字段。图 1 仍然没有 `eventType`。图 2 是批量行情，`eventType=quote_new`，结构不动。图 3 是成交，`eventType=deal_details`，结构不动。

图 2、图 3 的说明列把 `fromName` 写成了 QQ 号、把 `fromQQ` 写成了名称，与图 1 相反。字段名以三张图为准。名称、QQ 号的含义以图 1 为准，并把「`quote_ref`、`quote_ref_confirmed`、`deal_details` 不提供名称」记在名称字段上。

资金回购不进这三套报文。

## 方向

`side` 只表示我方方向，取 Dify 已经归一到我方的结果。对方发来的消息不把 `side` 改成对方方向。

| 码值 | 森浦含义 | 我方填法 |
| --- | --- | --- |
| `1` | bid，买 | Dify `our_direction=bid`，我方在买 |
| `2` | ofr，卖 | Dify `our_direction=ofr`，我方在卖 |
| `3` | tkn，买入 | 我方方向仍是买，并且本句是点价、taken、我要 |
| `4` | gvn，卖出 | 我方方向仍是卖，并且本句是给价、给你 |

对方说「给你」，Dify 记我方 bid，`side=1`。对方说「给我」，Dify 记我方 ofr，`side=2`。我方说「给你」是 `2`，我方说「给我」或「我要」是 `1`。说话人是谁不参与这张表。

询价和成交的 `side` 都是这一条上的我方方向。批量行情若同时有买盘价和卖盘价，分成两条消息，两条的 `side` 仍是同一个我方方向，`price` 和 `size` 各写一边。不用买盘价把 `side` 改成 `1`、卖盘价改成 `2`。我方还没有方向时，行情不发，只在内部保留盘口。

## 价格类型

码值全部保留，不因为现在主要识别收益率就删掉净价和全价。

| 码值 | 含义 | 我方 |
| --- | --- | --- |
| `1` | 净价 | Dify 认出净价时填 `price` 为净价 |
| `2` | 全价 | 原文出现全价时填，作为可增加的识别 |
| `3` | 收益率 | 当前主路径。`price` 填收益率数字 |
| `4` | 利差 | 原文出现利差时填，作为可增加的识别 |

`priceType=3` 时 `yieldType` 必有。默认 `MATURITY`（到期）。只有这条消息正文里出现「行权」两个字，才把对应债券的这一条报价改成 `EXERCISE`。没有这两个字，即使行情模板里有行权估值，也仍填到期。

## 公共约定

一条聊天里的多只券、多笔成交，拆成多条队列消息。每条 `data` 只有一只券或一笔成交。量不跨笔相加。

`msgId` 按原图：`msgID` 后面加十位数，`10` 表示这条消息拆出来的第 0 条，`11` 表示第 1 条。

下表「森浦必填」是原图标注。「我方必填」与森浦不一致时，在备注写原因。字段本身都保留。

---

# 一、询价

字段来自图 1。原表没有 `eventType`，也没有把业务字段包进 `data`。我方与另外两套对齐：`fromQQ` 到 `msgID` 留在外层，`quoteID` 起到 `eventSource` 全部放进 `data`。

`quoteID` 用询价单 `si-`。同一只券的改价、点价、撤销沿用这个号。买盘价和卖盘价若要分开发，`side` 仍是我方方向。我方还没有自己的价格时不发这条，不用行情价充我方价。

## 字段

| 字段 | 类型 | 森浦必填 | 我方必填 | 对方码值 | 我方填法与差异 |
| --- | --- | --- | --- | --- | --- |
| fromQQ | string | 否 | 否 | 无 | 采集没有 QQ 号则空字符串 |
| fromName | string | 是 | 是 | 无 | 发送人名称。我方消息填我方交易员，对方消息填对手名称 |
| fromOpenID | string | 是 | 是 | 无 | 没有 QQ openid。填我们的 `sender_id` |
| toQQ | string | 否 | 否 | 无 | 没有则空字符串。群里被 @ 的 QQ 同样没有 |
| toName | string | 是 | 是 | 无 | 接收方名称 |
| toOpenID | string | 是 | 是 | 无 | 没有 openid。填会话对端的内部编号 |
| msgID | string | 是 | 是 | 无 | 我们的 `message_id` |
| quoteID | string | 是 | 是 | 无 | 询价单 `si-`。这个字段在 `data` 内 |
| status | string | 是 | 是 | 原图只写「报单状态」，没有给出枚举 | 沿用行方现网码值，不自造。有效、撤销各用现网已有的码 |
| tradedSize | Double | 是 | 否 | 无，单位万元 | 改为非必填。行情原文没有总成交量。没有成交不对这个 `quoteID` 时不填，不填 0 |
| lastTradedPrice | string | 否 | 否 | 无，单位 % | 仅该报价随后成交时填成交收益率 |
| lastTradedSize | string | 否 | 否 | 无 | 仅该报价随后成交时填这一笔的量 |
| origSize | string | 是 | 否 | 无 | 改为非必填。有盘口量就填；`--`、空边没有量，填 0 会被当成真实数量 |
| fqUpdateTime | long | 是 | 是 | Linux 毫秒时间戳 | 消息时间 |
| onBehalfOfCompID | string | 是 | 否 | `1` TPSC 国利，`2` CNEX 国际，`3` CCTB 中诚，`4` PTCN 平安，`5` CTTJ 信唐，`6` UEDA 上田 | 改为非必填。原文出现这六家才填。没有经纪商名称时不猜 |
| securityID | string | 是 | 是 | 无 | 券码加市场后缀，如 `254939.SH` |
| symbol | string | 否 | 否 | 无 | 有简称就填 |
| securityType | string | 是 | 否 | `1` 信用债，`2` 利率债，`3` NCD | 改为非必填。Dify 品种能落到这三类才填。典型行情经常不写券种，不能猜 |
| side | string | 是 | 是 | `1` bid 买，`2` ofr 卖，`3` tkn 买入，`4` gvn 卖出 | 只填我方方向。买盘价、卖盘价不改变 `side` |
| price | string | 否 | 否 | 无 | 这一条盘口的价格，配合 `priceType` |
| priceType | string | 否 | 否 | `1` 净价，`2` 全价，`3` 收益率，`4` 利差 | 四个码值都保留。现路径多数是 `3`。净价、全价、利差识别到就填对应码 |
| yieldType | string | 否 | 是 | `EXERCISE` 行权，`MATURITY` 到期 | `priceType=3` 时必有。默认 `MATURITY`。正文出现「行权」二字才填 `EXERCISE` |
| size | string | 是 | 否 | 无，单位万元 | 改为非必填。这一条盘口有量才填 |
| tradeDate | string | 否 | 否 | `yyyyMMdd` | 消息日期 |
| settlDate | string | 否 | 否 | `yyyyMMdd` | 能从 `+0`、`+1`、`MM.DD` 算出才填 |
| settlType | string | 否 | 否 | `1` T+0，`2` T+1，`3` 明天+0，`4` 不限（T+1/明天+0），`MM.DD+数字` 远期 | 原文有清算速度才填，码值按左列 |
| privateQuote | string | 否 | 否 | `Y` 暗盘，`N` 明盘，默认 `N` | 原文有「暗盘」填 `Y`，否则 `N` |
| quoteDividedFlag | string | 否 | 否 | `N` 无，`Y` 有 P | 原文有 P 标记填 `Y`，否则 `N` |
| bargainFlag | string | 否 | 否 | `0` 无星，`1` 一个 `*`，`2` 两个 `*` | 按该边星号填写，没有星号填 `0` |
| ocoFlag | string | 否 | 否 | `0` 无 OCO，`1` OCO，`2` 打包 | 改为保持字段。典型行情没有 OCO 或打包字样时填 `0`，不删除字段 |
| exchange | string | 否 | 否 | `1` 换券，`-1` 取消换券 | 原文没有换券字样则空。不填 `-1`，避免被当成「取消换券」 |
| whole | string | 否 | 否 | `1` 整量，`-1` 取消整量 | 原文没有整量字样则空 |
| continuation | string | 否 | 否 | `1` 续量，`-1` 取消续量 | 原文没有续量字样则空 |
| refund | string | 否 | 否 | `1` 返费，`-1` 取消返费 | 原文没有返费字样则空 |
| refundNum | string | 否 | 否 | 无 | 没有返点数值则空 |
| market | string | 否 | 否 | `1` 做市商，`-1` 取消做市商 | 原文没有做市商字样则空 |
| referenceInfo1 | string | 否 | 否 | 无 | 备注。可放内部补充，不替代正式字段 |
| eventSource | string | 是 | 是 | `std_dealer_market` | 固定这个值 |

`exchange`、`whole`、`continuation`、`refund`、`market` 的 `-1` 表示取消，不是「没有」。原文没提到时留空，不用 `-1` 占位。

## JSON

```json
{
  "fromQQ": "",
  "fromName": "我方交易员",
  "fromOpenID": "sender-huaxia",
  "toQQ": "",
  "toName": "国利信用债",
  "toOpenID": "sender-guoli",
  "msgID": "m-20251202-0007",
  "data": {
    "quoteID": "si-conv-1",
    "status": "",
    "origSize": "3000",
    "fqUpdateTime": 1764642721000,
    "onBehalfOfCompID": "1",
    "securityID": "253638.SH",
    "symbol": "24蚌高01",
    "securityType": "1",
    "side": "1",
    "price": "1.99",
    "priceType": "3",
    "yieldType": "MATURITY",
    "size": "3000",
    "tradeDate": "20251202",
    "settlDate": "",
    "settlType": "",
    "privateQuote": "N",
    "quoteDividedFlag": "N",
    "bargainFlag": "0",
    "ocoFlag": "0",
    "exchange": "",
    "whole": "",
    "continuation": "",
    "refund": "",
    "refundNum": "",
    "market": "",
    "referenceInfo1": "",
    "eventSource": "std_dealer_market"
  }
}
```

正文是「24蚌高01  1.99bid」，没有「行权」，所以 `yieldType` 为 `MATURITY`。`side` 是我方 bid。`status` 待现网码值。没有总成交量时，`data` 里不出现 `tradedSize`、`lastTradedPrice`、`lastTradedSize`。

---

# 二、批量行情

结构用图 2，不改外层和 `data` 的包法。`eventType` 为 `quote_new`。`quoteID` 用行情 `sq-`。同一只券的买盘价、卖盘价分成两条时，`side` 仍是我方方向。

`quote_ref`、`quote_ref_confirmed` 这两类事件原图写明不提供名称。我们若发出这两类，`fromName`、`toName` 按原规则留空，名称从其他字段取。

## 外层

| 字段 | 类型 | 森浦必填 | 我方必填 | 对方码值 | 我方填法与差异 |
| --- | --- | --- | --- | --- | --- |
| eventType | string | 是 | 是 | 示例为 `quote_new`。另有 `quote_ref`、`quote_ref_confirmed`，名称字段在这几类以及成交上不提供 | 批量行情填 `quote_new`。不改现网已有的事件名 |
| fromName | string | 是 | 否 | 无 | 森浦在部分事件不提供名称，所以我方改为非必填。普通 `quote_new` 仍填发送人名称 |
| fromQQ | string | 否 | 否 | 无 | 没有 QQ 号则空 |
| toName | string | 是 | 否 | 无 | 同 `fromName`。普通行情填接收方名称 |
| toQQ | string | 否 | 否 | 无 | 没有则空 |
| toGroupName | string | 否 | 否 | 无 | 非群聊或取不到时 `""` |
| toGroupOpenID | string | 否 | 否 | 无 | 没有群 openid。群会话填我们的群编号，单聊空 |
| msgID | string | 是 | 是 | 无 | 我们的 `message_id` |
| msgId | string | 是 | 是 | `msgID` 加 `10` 起的序号，`10` 是第 0 条 | 同一条聊天拆出的第 n 条，后缀为 `10+n` |
| quoteID | string | 是 | 是 | 无 | 行情 `sq-`。同一边后续更新沿用此号 |
| sendTime | long | 是 | 是 | 毫秒时间戳 | 消息时间 |
| status | string | 是 | 是 | 随 `eventType` 变化，原图未列枚举 | 沿用现网码值 |
| origMsg | string | 否 | 否 | 无 | 原始正文 |
| data | object | 是 | 是 | 见下表 | 原图写作 string，示例是 JSON 对象。我们按示例发对象 |

## data

| 字段 | 类型 | 森浦必填 | 我方必填 | 对方码值 | 我方填法与差异 |
| --- | --- | --- | --- | --- | --- |
| quoteID | string | 是 | 是 | 无 | 与外层相同，`sq-` |
| quoteSource | string | 是 | 是 | `nlp`，`nlp_manual` | 机器解析 `nlp`。人工改过再发 `nlp_manual` |
| securityID | string | 是 | 是 | 无 | 券码加市场后缀 |
| symbol | string | 是 | 否 | 无 | 改为非必填。有的行情只有代码，简称没有时不造 |
| side | string | 是 | 是 | `1` bid，`2` ofr，`3` tkn，`4` gvn | 只填我方方向 |
| price | string | 否 | 否 | 无 | 这一边的盘口价格。`side` 仍是我方方向，不随这一边是买盘价还是卖盘价改变 |
| priceType | string | 否 | 否 | `1` 净价，`2` 全价，`3` 收益率，`4` 利差 | 四个码值都保留。有收益率填 `3` |
| yieldType | string | 否 | 是 | `EXERCISE` 行权，`MATURITY` 到期 | `priceType=3` 时必有。默认 `MATURITY`。该券所在正文出现「行权」二字才填 `EXERCISE` |
| size | string | 是 | 否 | 无，万元 | 改为非必填。这一边没有量时不填，不填 0 |
| bargainFlag | string | 否 | 否 | `0` 无星，`1` `*`，`2` `**` | 没有星号填 `0` |
| quoteDividedFlag | string | 否 | 否 | `N` 无，`Y` P | 没有 P 填 `N` |
| ocoFlag | string | 否 | 否 | `0` 无，`1` OCO，`2` 打包 | 典型行情没有该信息时填 `0` |
| privateQuote | string | 否 | 否 | `Y` 暗盘，`N` 明盘 | 暗盘 `Y`，否则 `N` |
| refund | string | 否 | 否 | 原图未给全枚举 | 没有返费信息则空，字段保留 |
| refundNum | string | 否 | 否 | 无 | 没有则空 |
| clearSpeed | string | 否 | 否 | 原图写「参考清算速度」 | 原文有 `+0`、`+1`、明天时填原文或对应速度，没有则空 |
| settlType | string | 否 | 否 | `1` T+0，`2` T+1，`3` 明天+0，`4` 不限 | 能对应才填 |
| settlDate | string | 否 | 否 | `yyyyMMdd` | 能算出才填 |

有盘口价格就发。`side` 用我方方向。正文没有「行权」时 `yieldType` 为 `MATURITY`。

## JSON

```json
{
  "eventType": "quote_new",
  "fromName": "我方交易员",
  "fromQQ": "",
  "toName": "国利信用债",
  "toQQ": "",
  "toGroupName": "",
  "toGroupOpenID": "",
  "msgID": "m-20251202-0007",
  "msgId": "m-20251202-000710",
  "quoteID": "sq-conv-1",
  "sendTime": 1764642721000,
  "status": "",
  "origMsg": "24蚌高01  1.99bid",
  "data": {
    "quoteID": "sq-conv-1",
    "quoteSource": "nlp",
    "securityID": "253638.SH",
    "symbol": "24蚌高01",
    "side": "1",
    "price": "1.99",
    "priceType": "3",
    "yieldType": "MATURITY",
    "size": "",
    "bargainFlag": "0",
    "quoteDividedFlag": "N",
    "ocoFlag": "0",
    "privateQuote": "N",
    "refund": "",
    "refundNum": "",
    "clearSpeed": "",
    "settlType": "",
    "settlDate": ""
  }
}
```

同一条消息里的第二只券另发一条，`msgId` 后缀为 `11`，另一张 `sq-`，`side` 仍是我方方向。买盘价和卖盘价分成两条时同样处理。

---

# 三、成交

`eventType` 固定 `deal_details`。一笔「出给」一条。`secondaryTradeID` 与外层需要的成交标识用 `sd-`。

## 外层

外层与批量行情相同，结构不改。`deal_details` 按原图不提供 `fromName`、`toName`，这两项我方改为非必填，成交消息里留空。

| 字段 | 类型 | 森浦必填 | 我方必填 | 我方填法与差异 |
| --- | --- | --- | --- | --- |
| eventType | string | 是 | 是 | 固定 `deal_details` |
| fromName | string | 是 | 否 | 原规则：成交不提供名称。留空 |
| fromQQ | string | 否 | 否 | 空 |
| toName | string | 是 | 否 | 同 `fromName` |
| toQQ | string | 否 | 否 | 空 |
| toGroupName | string | 否 | 否 | 非群聊 `""` |
| toGroupOpenID | string | 否 | 否 | 空或我们的群编号 |
| msgID | string | 是 | 是 | 我们的 `message_id` |
| msgId | string | 是 | 是 | 多笔时 `10`、`11`、`12` 递增 |
| quoteID | string | 是 | 否 | 改为非必填。能挂上询价就填 `si-`，否则填触发它的 `sq-`。都没有时不填。原图必填是因为森浦先有报价号；聊天里的成交单经常单独出现 |
| sendTime | long | 是 | 是 | 消息时间毫秒 |
| status | string | 是 | 是 | 现网成交状态码，不自造 |
| origMsg | string | 否 | 否 | 原始正文 |
| data | object | 是 | 是 | 见下表 |

## data

| 字段 | 类型 | 森浦必填 | 我方必填 | 对方码值 | 我方填法与差异 |
| --- | --- | --- | --- | --- | --- |
| secondaryTradeID | string | 是 | 是 | 无 | `sd-` 编号 |
| quoteID | string | 否 | 否 | 无 | 对应询价 `si-` 或行情 `sq-` |
| execID | string | 否 | 否 | 无 | 与 `secondaryTradeID` 填同一个 `sd-`。没有交易所执行号 |
| transactTime | string | 是 | 是 | `yyyy-MM-dd HH:mm:ss.SSS` | 改为仍必填，但值是消息时间，不是交易所成交时间。聊天里没有交易所时间 |
| securityID | string | 是 | 是 | 无 | 成交券，带市场后缀 |
| symbol | string | 是 | 否 | 无 | 改为非必填。成交原文有时只有代码 |
| side | string | 是 | 是 | `1` bid，`2` ofr，`3` tkn，`4` gvn | 只填这笔成交上 Dify 认定的我方方向。不按「出给」左右两边谁在说话来翻转 |
| price | string | 是 | 是 | 无 | 成交价。不写对峙价 |
| priceType | string | 否 | 否 | `1` 净价，`2` 全价，`3` 收益率，`4` 利差 | 码值全留。成交价是收益率时填 `3` |
| yieldType | string | 否 | 是 | `EXERCISE` 行权，`MATURITY` 到期 | `priceType=3` 时必有。默认 `MATURITY`。该笔成交正文出现「行权」二字才填 `EXERCISE` |
| yield | string | 否 | 否 | 无 | 与 `price` 同为收益率时填同一数字。净价、全价成交时这里才单独放收益率 |
| size | string | 是 | 是 | 无，万元 | 这一笔的量。四笔就四条消息，不把 11000 写进一条 |
| settlType | string | 否 | 否 | `1` T+0，`2` T+1，`3` 明天+0，`4` 不限，`MM.DD+数字` 远期 | 原文有才填 |
| settlDate | string | 否 | 否 | `yyyyMMdd` | 能算出才填 |
| tradeDate | string | 是 | 是 | `yyyyMMdd` | 消息日期。聊天没有独立的交易日字段 |
| partyID | string | 否 | 否 | 无 | 没有森浦机构编码。有我们的对手编号就填我们的编号 |
| partyName | string | 否 | 否 | 无 | 我方机构名，原文是「中国理财」就填「中国理财」 |
| traderID | string | 否 | 否 | 无 | 没有主数据编码则空，或填内部交易员编号 |
| traderName | string | 否 | 否 | 无 | 有姓名才填 |
| counterPartyID | string | 否 | 否 | 无 | 同 `partyID`，填内部编号或空 |
| counterPartyName | string | 否 | 否 | 无 | 「出给」另一侧的机构原文 |
| counterTraderID | string | 否 | 否 | 无 | 没有则空 |
| counterTraderName | string | 否 | 否 | 无 | 没有则空 |
| trdSubType | string | 否 | 否 | 原图未列枚举 | 典型成交通知没有子类型，空 |
| trdType | string | 否 | 否 | 原图未列枚举 | 空 |
| trdMatchID | string | 否 | 否 | 无 | 没有撮合号，空 |
| allocText | string | 否 | 否 | 无 | 没有分仓说明，空 |
| bridgePaymentFixedRate | string | 否 | 否 | 无 | 没有过桥费，空 |
| text | string | 否 | 否 | 无 | 可放原始成交行，不替代上面的正式字段 |

## JSON

两笔成交是两条消息。下面是第一笔。`side` 用我方 ofr，因为 Dify 认定我方在卖，不因为接收人是对手就改成买。

```json
{
  "eventType": "deal_details",
  "fromName": "",
  "fromQQ": "",
  "toName": "",
  "toQQ": "",
  "toGroupName": "",
  "toGroupOpenID": "",
  "msgID": "m-20251209-0227",
  "msgId": "m-20251209-022710",
  "quoteID": "si-nonghang-02",
  "sendTime": 1765286400000,
  "status": "",
  "origMsg": "【国利】 4.96Y+NY 242580045.IB 25农行永续债02BC  2.2175行权  1000  11.13+0 中国理财 出给 民生证券",
  "data": {
    "secondaryTradeID": "sd-conv-1",
    "quoteID": "si-nonghang-02",
    "execID": "sd-conv-1",
    "transactTime": "2025-12-09 16:00:00.000",
    "securityID": "242580045.IB",
    "symbol": "25农行永续债02BC",
    "side": "2",
    "price": "2.2175",
    "priceType": "3",
    "yieldType": "EXERCISE",
    "yield": "2.2175",
    "size": "1000",
    "settlType": "",
    "settlDate": "20251113",
    "tradeDate": "20251209",
    "partyID": "",
    "partyName": "中国理财",
    "traderID": "",
    "traderName": "",
    "counterPartyID": "",
    "counterPartyName": "民生证券",
    "counterTraderID": "",
    "counterTraderName": "",
    "trdSubType": "",
    "trdType": "",
    "trdMatchID": "",
    "allocText": "",
    "bridgePaymentFixedRate": "",
    "text": ""
  }
}
```

第二笔只改 `msgId` 后缀为 `11`、新的 `sd-`，以及 `counterPartyName` 为「华泰证券」。`size` 仍是 `1000`，不写成 `2000`。

---

# 必填改成非必填的汇总

| 接口 | 字段 | 原因 |
| --- | --- | --- |
| 询价 | tradedSize | 询价原文没有总成交量，填 0 会变成假成交 |
| 询价 | origSize | 没有报量时不能填 0 |
| 询价 | onBehalfOfCompID | 不少对话不写六家经纪商，不能猜码 |
| 询价 | securityType | 券种经常没写，三类码不能猜 |
| 询价 | size | 只问价、不报量时填 0 会变成真实数量 |
| 批量行情 | fromName、toName | 原规则在 `quote_ref`、`quote_ref_confirmed` 不提供名称 |
| 批量行情 | symbol | 行情可能只有代码 |
| 批量行情 | size | 空边没有量，不能填 0 |
| 成交 | fromName、toName | 原规则写明 `deal_details` 不提供名称 |
| 成交 | quoteID | 成交通知经常单独出现，当时还没有 `si-` 或 `sq-` |
| 成交 | symbol | 成交行可能只有代码 |

净价、全价、利差、tkn、gvn、六家经纪商、清算速度、暗盘、星号、P 标记、OCO 都保留原码值。识别到就填，没识别到不删字段。
