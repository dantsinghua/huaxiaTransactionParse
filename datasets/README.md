# 单条资金消息独立测试集

该目录是独立标注产物，不是从被测实现、guard 或提取模型的输出反推的答案。原始文本来自指定脱敏 Excel 的 XML 提取；固定标签由测试集整理方逐条判定，尚不代表业务人员终验。

## 本次覆盖

- 原始单消息 **963** 条：报价 **78**、非空聊天 **848**、对券 **19**、验券 **18**。一条消息对应一个源单元格，不拼接上下文。
- gold **491** 条：原始 **314**、扩展文字 **167**、合成图片 **10**。
- 独立场景表 **109/115** 行有 gold：报价 **72/78**、对券 **19/19**、验券 **18/18**。115 是表中场景行数，包含重复原文，不是115个互异内容。
- 聊天 **205/848** 条有 gold；其余 **643** 条尚未完成逐字段标注。与6条歧义报价合计 **649** 条未标注原始消息，每条都有原因记录。
- dev **355**、test **136**；两个 split 均覆盖六意图。

| 文件 | 用途 |
| --- | --- |
| `source-extract.json` | 完整原始 XML 提取 JSON 的本项目副本，不依赖 `/tmp` |
| `source-workbook-metadata.json` | 源 XLSX SHA256、提取 SHA256及963个消息单元格的类型和显示格式；不包含原始图像 |
| `original_messages.jsonl` | 全量963条原始消息、`source_sheet/source_cell`、底层值/显示值、收发元数据来源、图片占位标志 |
| `annotations.py` | 人工语义标注台账：固定原例标签、固定变体参数、具体暂缓原因；不解析被测输出 |
| `gold.jsonl` | 可批测 gold，正式 kind 枚举，预期标签及 parent/split |
| `images.jsonl` | 从gold逐条原样导出的10个合成图case，与主README的upload_images调用文件名一致 |
| `unannotated_originals.jsonl` | 649条原始消息未标注理由；不是失败答案，也不能被计作已有全量答案 |
| `原始语料-预期JSON-来源.csv` | 963条原始与177条扩展/合成记录的可审阅视图；未标注预期JSON留空，标注状态明确 |
| `coverage.json` | 数量、各意图/状态/split覆盖、来源校验和、限制及本地自检结果 |
| `manifest.json` | 源XLSX、提取文件、契约、构建器及逐项生成产物的SHA256 |
| `synthetic_images/` | 10张确定性文字渲染PNG；绝非原始微信图片 |
| `synthetic-images-manifest.json` | 合成图父例、像素尺寸、字体/渲染器版本、逐图SHA256、渲染原文 |
| `validation-report.json` | 构建器独立于产品的产物复核、反例校验及重复构建一致性记录 |

## 重建

在 workspace 根目录运行：

```bash
python3 scripts/build_dataset.py --synthetic-images
```

文字部分仅用 Python 标准库。合成图是用户额外授权的 Pillow 渲染，默认字体 `/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc`；可通过 `--font` 指定 CJK 字体。不同字体或Pillow版本可能改变图片校验和，manifest记录实际环境。不传 `--synthetic-images` 只重建481条文字 gold，不会删除已存在的图片文件；该运行产生的 `coverage.json` 明确只统计本次文字集合。

默认仅读取项目内的来源副本与显示元数据，不需要原始Excel或`/tmp`。可用 `--workbook <xlsx>` 重新从源 XLSX 核对单元格显示格式。8个数字型百分数单元格按Excel格式还原，例如`0.0145`→`1.45%`、`0.02`→`2.00%`；不能把底层浮点字符串当无单位数字闲聊。

主项目README的图片入口为`datasets/images.jsonl`，读取`input.image_paths`，从workspace根目录解析相对路径。下列命令仅为后续已授权真实批测的使用说明；本数据切片没有上传或调用模型：

```bash
python3 scripts/upload_images.py --base-url "$HUAXIA_DIFY_BASE_URL" --key-file "$HUAXIA_DIFY_KEY_FILE" --input datasets/images.jsonl --output artifacts/images-uploaded.jsonl
python3 scripts/batch_test.py --dataset artifacts/images-uploaded.jsonl --output artifacts/dify-images-001
```

## 标签与隔离约定

- `items[].kind` 使用正式五种业务意图枚举，不使用小写中间格式。CHAT 的 items 必须为空；unsupported可以为空intents/items。
- 每条 repo 显式记录 `direction_subject`。默认sender：sent借→正回购、sent出→逆回购；received借→逆回购、received出→正回购。只有明确写出华夏/对手主体才覆盖为huaxia/counterparty。
- 无方向保留repo字段，两个方向都为null且status为direction_unresolved；不能由工作表“正/逆回购”名称或前文推断。
- 独立报价/对券/验券表没有收发元数据，原始夹具明确假设received、sender_institution=对手机构；这是测试输入约定，不冒称源Excel记录了方向。聊天保留B列真实发送/接收角色。
- 省略预期字段就是 `schemas/contract.json` 默认值，参与评分，绝不表示忽略。`evidence_text/direction_evidence` 不要求gold逐字匹配，留给guard检查原文依据；本构建器不调用guard产生真值。
- `eligibility` 为“通过”/“不通过”/null。数字折扣不意味着通过；不通过仍保留明示折扣。同码重复行不去重。券码保持字符串和前导零；预期`bond_code`去掉`.IB`后缀，另记`market=IB`，原始输入仍保留`.IB`。
- 分笔金额只写`amount_parts_wan`，`amount_wan`默认null，不擅自合计；显式单一金额才写`amount_wan`。折后金额只提取明示值，不计算。
- `pricing_conditions`保留金额门槛和加bp/指定价格；不复制成重复资金总量，也不计算修改基准利率。`1M/3M`保留月单位。
- split按父子与去空白、忽略大小写的同全文形成连通分组，稳定哈希分配。重复文本跨表同组、同原例扩展同组、图片与父文本同组。没有声称整段聊天会话彼此隔离；数据只适用于单消息评测。
- 图片case的`input.raw_text`为空，`image_paths`相对于workspace。顶层`rendered_text`仅为审计转录，批测不得将它注入模型输入。图片expected完全复制已标注父文本。

## 尚未纳入gold的6条独立报价

| 来源 | 明确原因 |
| --- | --- |
| 报价行情-正回购!B11 | `1.878+0.861+1.538`无单位，不能擅补亿 |
| 报价行情-正回购!B35 | `0.12+0.4+整量`缺金额单位、整量未量化 |
| 报价行情-正回购!B39 | 第二行`0.3+0.2`无单位 |
| 报价行情-正回购!B51 | `1.16+1.11`无单位 |
| 报价行情-正回购!B56 | `aa+ppn`与`aappn`并列，AA/AA+准入范围含糊；不伪造完整押券要求 |
| 报价行情-正回购!B58 | `0.1+0.15`无单位，不能擅补金额 |

缺原图案例仍在原始清单和未标注记录中；附带图片占位的完整可读券表按文字标注，只有占位的合成文字负例为unsupported。此任务没有运行提取模型、产品功能测试或真实微信图视觉验收，不报告准确率。
