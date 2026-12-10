# 资金业务 Kafka 与数据同步改造说明及计划

本次改造只做两件事：把已经解析出的资金询价与成交、行情、对券、验券，以及采集端上来的原始消息和消息引用，写入行方 Kafka，并把债券、产品、机构名称对齐到业务库主键。

## 1. 计划

| 阶段 | 时间 | 工作 |
| --- | --- | --- |
| 适配开发 | 第 1 周 | 解析结果写入 Kafka。询价与成交共用一个 Topic。资金行情、对券、验券分别写入对应 Topic。采集端原始消息和消息引用按原通讯字段另写一个 Topic。名称按业务主键做模糊匹配。主数据按行方选定方式接入：直查业务库，或每个交易日定时同步。业务库适配 MySQL、Oracle |
| 联调 | 第 2 周 | 按行方提供的森浦 Quebee 资金 MQ 样例核对字段、码值和补数顺序。用行方给出的业务主键做模糊匹配对账。按 DMZ 投资综合的配置打通解析服务、业务库和 Kafka |

行方在第 1 周提供第 4 节材料，两周收口。

成交是否成立，按行方提供的成交条件判定规则决定，满足后才写入 `dealId`。行方消费 `huaxia.repo.deal` 时，只取 `dealId` 非空的消息，即为成交。

## 2. 配合开发的内容

### 2.1 Kafka 写出

业务结果在解析完成后写入行方 Kafka。原始消息在采集端收下后即写入。都不按会话或消息先后排队发送。页面若要按对话顺序展示，按消息上的 `sendTime` 排列即可。

| Topic | 写出内容 |
| --- | --- |
| `huaxia.repo.deal` | 资金询价与资金成交，共用这一条 |
| `huaxia.repo.quote` | 资金行情 |
| `huaxia.repo.collateral.match` | 对券 |
| `huaxia.repo.collateral.verify` | 验券 |
| `huaxia.repo.message` | 采集端原始消息和消息引用 |

询价和成交不分成两个 Topic，都写到 `huaxia.repo.deal`。同一笔数据随对话逐步补齐是现有解析结果，本期不另做。本期只把这条已有结果写到 Kafka：每次补齐或修改，按当前内容再发一条。

现有补齐行为如下。

- 未满足成交条件时，只有询价编号 `inquiryId`。改期限、金额、利率、方向、产品名，都落在这个编号上。
- 满足成交条件时，才在同一条上出现成交编号 `dealId`。`inquiryId` 保持不变。成交关联并展示询价聊天过程。
- `dealId` 出现后不再更换。之后改产品户名等，仍是这一对编号。
- 方向取我方方向。

成交条件的判定规则由行方提供。解析侧按该规则决定何时写入 `dealId`。行方消费只取 `dealId` 非空的消息，即为成交，不必再用其他字段重做判定。

对券使用 `huaxia.repo.collateral.match`，验券使用 `huaxia.repo.collateral.verify`。对券核对质押券名单，验券给出是否可押和折扣。名单或结论补充时，各自编号不变，再写一条消息。

业务消息带 `replyToMessageId` 和 `sendTime`。引用若是修改已有一笔，沿用原编号；若是新开一笔，分配新的询价编号。

原始消息和消息引用另外写入 `huaxia.repo.message`。字段沿用采集端 `POST /v1/messages`：当前消息用 `message_id`、`message_seq`、`time`、`message`；引用用消息段 `reply`，`data.id` 是被引消息编号，`data.text`、`data.time`、`data.user_id` 是被引快照。同一会话内同一 `message_id` 只下发一次。心跳、通知、请求不下发。附件只保留 `file_id`，不传文件字节。没有解析出业务对象的消息同样下发。

下面第 2.2 节是本期拟定的消息格式。森浦 Quebee 资金 MQ 样例到达后，业务消息的字段名和码值按样例对齐，Topic、编号和补数规则不变。原始消息和消息引用的字段保持采集端通讯，不随样例改。

### 2.2 拟定的消息格式
逐步补齐过程如下

1. 新开询价。只有 `inquiryId`，先有方向和期限，金额、利率可以为空。
2. 后续对话补上金额、利率。仍只有 `inquiryId`。
3. 按行方提供的规则判定成交条件满足。同一条数据增加 `dealId`，并带上成交日和已确认的产品名。行方消费取到 `dealId` 非空，即视为成交。

```json
{
  "inquiryId": "INQ-20261210-0001",
  "status": "open",
  "direction": "借",
  "tenor": "7D",
  "amountWan": 5000,
  "ratePct": 1.55,
  "ourProduct": "",
  "counterpartyProduct": ""
}
```

```json
{
  "inquiryId": "INQ-20261210-0001",
  "dealId": "DL-20261210-0001",
  "status": "confirmed",
  "direction": "借",
  "tenor": "7D",
  "amountWan": 5000,
  "ratePct": 1.55,
  "ourProduct": "华夏理财合盈46号",
  "counterpartyProduct": "",
  "tradeDate": "20261210"
}
```

资金行情单独使用 `huaxia.repo.quote`，编号为 `quoteId`。我方据此发起询价时，再向 `huaxia.repo.deal` 写一条新的询价，并带上 `sourceQuoteId`。
每条 Kafka 消息使用同一外层。业务结果在解析完成后立即发送，原始消息在收下后立即发送。都不按会话或消息先后排队。页面按 `sendTime` 排列。

```json
{
  "eventId": "mq-20261210-0001",
  "eventType": "inquiry.updated",
  "eventTime": "2026-12-10T09:31:02+08:00",
  "sendTime": "2026-12-10T09:30:11+08:00",
  "sessionId": "华夏资金交易员-对手方资金台",
  "messageId": "m-20261210-0008",
  "replyToMessageId": "m-20261210-0001",
  "data": {}
}
```

| 字段 | 说明 |
| --- | --- |
| eventId | 本条 Kafka 消息的唯一编号。同一笔业务后续更新时换新的 `eventId`，业务编号不变 |
| eventType | 见各 Topic。用来区分新建、更新、撤销 |
| eventTime | 写入 Kafka 的时间 |
| sendTime | 对话里这条消息的发送时间。页面展示按它排列 |
| sessionId | 会话编号。页面用它把同一对话归在一起，不作为发送顺序 |
| messageId | 产生本条业务数据的对话消息编号 |
| replyToMessageId | 被引用的对话消息编号。没有引用时为空字符串 |
| data | 业务字段 |

同一笔业务多次更新时，业务编号不变，每次更新另发一条消息，换新的 `eventId`。后一条消息里没有出现的字段，保持此前已经确定的值。尚不知道的金额、利率写 `null`，不用 0。尚不知道的名称写空字符串。

#### 资金询价与成交

Topic：`huaxia.repo.deal`。询价和成交是同一条 `data`。字段随对话补齐沿用现有解析，本期只写出。

成交条件的判定规则由行方提供。满足前，`eventType` 为 `inquiry.created`、`inquiry.updated`、`inquiry.cancelled`，`data` 里只有 `inquiryId`，`dealId` 不出现。

```json
{
  "inquiryId": "INQ-20261210-0001",
  "status": "open",
  "direction": "借",
  "tenor": "7D",
  "amountWan": null,
  "ratePct": null,
  "ourProduct": "",
  "counterpartyProduct": "",
  "counterpartyInstitution": "对手方资金台",
  "ourTrader": "华夏资金交易员",
  "counterpartyTrader": "",
  "sourceQuoteId": ""
}
```

按行方规则判定成交条件满足后，同一条增加 `dealId`。`eventType` 改为 `deal.created`。之后只改产品名时为 `deal.updated`，撤销为 `deal.cancelled`。`inquiryId` 和 `dealId` 都保持不变。行方消费只取 `dealId` 非空的消息。

```json
{
  "inquiryId": "INQ-20261210-0001",
  "dealId": "DL-20261210-0001",
  "status": "confirmed",
  "direction": "借",
  "tenor": "7D",
  "amountWan": 5000,
  "ratePct": 1.55,
  "ourProduct": "华夏理财合盈46号",
  "counterpartyProduct": "",
  "counterpartyInstitution": "对手方资金台",
  "ourTrader": "华夏资金交易员",
  "counterpartyTrader": "",
  "sourceQuoteId": "",
  "tradeDate": "20261210"
}
```

| 字段 | 说明 |
| --- | --- |
| inquiryId | 前缀 `INQ-`。新开一笔时分配，之后始终不变 |
| dealId | 前缀 `DL-`。只在满足行方提供的成交条件时出现。出现后不更换，撤销仍用原号。行方消费取本字段非空即可 |
| status | `open` 询价中，`cancelled` 已撤销，`confirmed` 已成交 |
| direction | `借` 或 `出`，取我方方向 |
| tenor | 期限，如 `7D`、`14D`、`1M`。尚未确定时为空字符串 |
| amountWan | 金额，单位万元。尚未确定时为 `null` |
| ratePct | 利率，百分数。尚未确定时为 `null` |
| ourProduct | 我方产品名。后补或修改时仍用原编号，再写一条消息 |
| counterpartyProduct | 对方产品名 |
| counterpartyInstitution | 对方机构 |
| ourTrader | 我方交易员 |
| counterpartyTrader | 对方交易员 |
| sourceQuoteId | 若这笔询价来自一条资金行情，填写对应 `quoteId`；否则为空字符串 |
| tradeDate | 成交日，`yyyyMMdd`。出现 `dealId` 时填写 |

#### 资金行情

Topic：`huaxia.repo.quote`。行情单独成条，不直接写成我方询价。

`eventType`：`quote.created`、`quote.updated`、`quote.cancelled`。

```json
{
  "quoteId": "QT-20261210-0001",
  "status": "active",
  "direction": "出",
  "tenor": "7D",
  "amountWan": 5000,
  "ratePct": 1.52,
  "institution": "对手方资金台",
  "quotedAt": "2026-12-10T09:20:00+08:00"
}
```

| 字段 | 说明 |
| --- | --- |
| quoteId | 前缀 `QT-`。新建时分配。同一条行情改价、改量时不变，再写一条消息 |
| status | `active` 有效，`cancelled` 已撤销 |
| direction | `借` 或 `出`，取我方看到的方向 |
| tenor | 期限 |
| amountWan | 金额，万元 |
| ratePct | 利率，百分数 |
| institution | 报出该行情的机构 |
| quotedAt | 行情时间 |

我方据此发起询价时，再向 `huaxia.repo.deal` 写一条新询价，分配新的 `inquiryId`，`sourceQuoteId` 指向这条 `quoteId`。

#### 对券

Topic：`huaxia.repo.collateral.match`。一次核对一张券单。

`eventType`：`collateral.match.created`、`collateral.match.updated`。

```json
{
  "matchId": "CM-20261210-0001",
  "inquiryId": "INQ-20261210-0001",
  "bonds": [
    {
      "bondCode": "232580016.IB",
      "bondName": "25农行二级资本债01A",
      "faceAmountWan": 5000
    }
  ]
}
```

| 字段 | 说明 |
| --- | --- |
| matchId | 前缀 `CM-`。新开一轮核对时分配。券单增删时不变，再写一条消息 |
| inquiryId | 对应的询价编号。能对应上时填写，否则为空字符串 |
| bonds | 本轮质押券。一只消息里的多只券放在同一个数组 |
| bondCode | 债券代码。能确定标准代码时填写，否则为空字符串 |
| bondName | 债券名称 |
| faceAmountWan | 面额，万元。消息里没有时为 `null` |

#### 验券

Topic：`huaxia.repo.collateral.verify`。对一张券单给出是否可押和折扣。

`eventType`：`collateral.verify.created`、`collateral.verify.updated`。

```json
{
  "verifyId": "CV-20261210-0001",
  "matchId": "CM-20261210-0001",
  "inquiryId": "INQ-20261210-0001",
  "bonds": [
    {
      "bondCode": "232580016.IB",
      "bondName": "25农行二级资本债01A",
      "eligible": true,
      "discount": "95"
    }
  ]
}
```

| 字段 | 说明 |
| --- | --- |
| verifyId | 前缀 `CV-`。新开一轮验券时分配。补折扣或改可押结论时不变，再写一条消息 |
| matchId | 对应的对券编号 |
| inquiryId | 对应的询价编号。能对应上时填写，否则为空字符串 |
| bonds | 每只券一条结论 |
| eligible | 是否可押。消息里没有时为 `null`，不补写 |
| discount | 折扣原文。消息里没有时为空字符串 |

#### 原始消息与消息引用

Topic：`huaxia.repo.message`。采集端消息收下后即写入，不等解析完成。`eventType` 为 `message.created`。`data` 使用采集端字段名。

```json
{
  "post_type": "message",
  "message_type": "private",
  "self_id": "10001",
  "message_id": "m-20261210-0008",
  "message_seq": 8,
  "time": "2026-12-10T09:30:11+08:00",
  "user_id": "20002",
  "sender": {"user_id": "20002", "nickname": "对手方资金台"},
  "message": [
    {
      "type": "reply",
      "data": {
        "id": "m-20261210-0001",
        "text": "借 7D 5000 1.55",
        "time": "2026-12-10T09:28:00+08:00",
        "user_id": "10001"
      }
    },
    {"type": "text", "data": {"text": "好的，成交"}}
  ]
}
```

| 字段 | 说明 |
| --- | --- |
| post_type | `message` 对方发来，`message_sent` 我方发出。与采集端相同 |
| message_type | `private` 或 `group` |
| self_id | 被采集的本账号 |
| message_id | 采集端消息编号。外层 `messageId` 用同一个值 |
| message_seq | 同一会话内随发送时间递增的序号 |
| time | 发送时间。外层 `sendTime` 用同一个时间 |
| user_id | 发送者 |
| sender | 发送者显示名，含 `nickname` 或 `card` |
| message | 消息段数组。正文是 `text`，引用是 `reply`，附件是 `image`、`record`、`video`、`file` |
| message[].data.id | 仅 `reply`。被引消息的 `message_id`。外层 `replyToMessageId` 用同一个值。没有引用时不出现 `reply` 段 |
| message[].data.text | 仅 `reply`。被引原文。采集端没附时为空字符串 |
| message[].data.time | 仅 `reply`。被引消息的发送时间 |
| message[].data.user_id | 仅 `reply`。被引消息的发送者 |

业务 Topic 上的 `messageId`、`replyToMessageId` 指向这里的 `message_id` 和 `reply.data.id`。页面展示原文和引用以本 Topic 为准。

### 2.3 数据同步与模糊匹配

债券、产品、机构的名称归一使用模糊匹配，对齐行方业务库中的标准名称、代码和业务主键。

主数据接入两种方式，由行方确定一种：

- 直查：解析时按业务主键查询行方业务库。
- 每日定时同步：每个交易日从行方业务库抽取债券、机构、资管计划、产品，抽取完成后当日解析使用这份数据。

两种方式都适配 MySQL 和 Oracle。同步或直查使用的库表、业务主键、名称字段、代码字段，以及是否包含停用数据，按行方提供的清单配置。

## 3. 编号

| 业务 | 编号 | 新建时机 | 之后 |
| --- | --- | --- | --- |
| 询价与成交 | inquiryId | 新开一笔 | 始终不变 |
| 询价与成交 | dealId | 满足行方提供的成交条件 | 改产品名、撤销都沿用。行方消费取本字段非空 |
| 行情 | quoteId | 新的一条行情 | 改价、改量沿用 |
| 对券 | matchId | 新的一轮核对 | 券单变化沿用 |
| 验券 | verifyId | 新的一轮验券 | 补折扣、改可押结论沿用 |

成交条件满足前，Kafka 消息里只有 `inquiryId`。满足后同一条增加 `dealId`。判定规则由行方提供。行方消费只取 `dealId` 非空。

## 4. 需行方配合

| 事项 | 行方提供 | 用于 |
| --- | --- | --- |
| 成交条件判定规则 | 何种对话内容、字段组合视为成交成立，以及改要素、撤销后如何认定 | 解析侧据此决定何时写入 `dealId`。行方消费只取 `dealId` 非空 |
| 森浦 Quebee 资金 MQ 格式 | 资金询价、资金行情、资金成交、对券、验券的现网样例，含 Topic、字段、码值和一条完整 JSON | 适配写出格式，使下游按原消费逻辑接收 |
| 模糊匹配数据与业务主键 | 债券、机构、资管计划、产品的库表、业务主键、名称字段、代码字段，以及是否含停用数据 | 直查或每日同步时按主键对齐 |
