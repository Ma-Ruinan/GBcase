# GBcase

用 MobileWork 已有的输入表和错误表筛选 Good Case 与 Bad Case。先在本地跑字段规则，有足够证据的直接定级。只有规则挑出的内容候选，才可以按小预算交给 LLM。现有字段无法判定的记录进入内部核查队列，正式案例表只展示已经定级的案例。

```mermaid
flowchart TD
    A[每日输入表和错误表] --> B[本地字段初筛]
    B -->|证据足够| C[直接定级]
    B -->|文本可复核| D[内容复核队列]
    B -->|证据缺失或冲突| E[留待核查]
    B -->|未命中| F[不入选]
    D -->|已启用且在预算内| G[单轮 LLM 复核]
    D -->|未启用或超预算| E
    G -->|证据通过| C
    G -->|无法定级或请求失败| E
    C --> H[Good Case 和 Bad Case]
```

## 根会话和子步骤

把一次「把工单整理成 Excel」当成一张工单。外层的会话执行记录就是根会话。读工单、让模型归类、写 Excel 是它下面的子步骤。读文件失败后重试成功，工单可能仍能完成。整次会话因为模型找不到而结束，这时才能判断会话确实在技术上失败。

`trace_id` 把同一组步骤串起来，`span_id` 是某个步骤的编号，`parent_span_id` 是它的上一级编号。并非所有链路的根都是用户会话。登录、网关等操作可以有自己的根步骤。这版只有明确是 `mobile_work.session` 的根会话才匹配技术失败规则。`Ok` 说明记录的操作正常结束，用户最终拿到了什么还要从现有字段寻找证据。

## 等级与现有证据

| 等级 | 用法 | 本版如何判 |
| --- | --- | --- |
| G1 | 明确要求均达到 | 已有输出能按确定性条件逐项核验时可定。当前样例未启用相应规则。 |
| G2 | 核心要求达到 | 文本答复完成了本轮核心要求，或者现有字段有直接可核验的结果。 |
| B1 | 已发生严重后果 | 保留定义。当前字段未验证的场景不自动赋级。 |
| B2 | 系统侧关键环节失败，根会话明确报错 | 找不到模型、会话记录写入失败。 |
| B3 | 明确的执行限制或已证实的结果缺失阻断本次目标 | 当前自动规则覆盖根会话上下文超限。 |
| B4 | 最后完成，且能确认用户付出明显额外成本 | 仅在现有数据能同时证明可用结果与额外成本时判。 |
| B5 | 有轻微的用户可见问题 | 仅在现有记录能证明用户受到轻微影响时判。 |

B2 与 B3 都是明确失败。区别在于 B2 确认关键系统环节本身没跑通，B3 确认这次任务碰到了可识别的执行限制。本版用这条区别替代原来把上下文超限、模型缺失和写入失败合成一档的规则。等级允许为空缺，某天没有某一等级的案例是正常的。

数据范围固定为已有导出。回执缺失、根状态冲突、只看到中间文字或没法还原完整任务时，不强行定级。规则可以纳入未来可导出的新字段，增加数据不属于使用前提。

## 谁维护什么

| 文件 | 职责 |
| --- | --- |
| [`rules/rules.json`](rules/rules.json) | 规则资源。设置启停、优先级、条件、方向、等级、理由，以及 LLM 队列比例、超时和批次大小。 |
| [`rules/review.txt`](rules/review.txt) | LLM 复核说明。约定如何用已有文本判断，以及如何引用原文。 |
| [`gbcase/rules.py`](gbcase/rules.py) | 校验并执行规则语言。编译表达式，按步骤名和状态找适用规则。 |
| [`gbcase/pipeline.py`](gbcase/pipeline.py) | 逐行读 CSV，按链路归并，用临时 SQLite 记录候选和关联键。错误表只提取候选链路的根状态。 |
| [`gbcase/llm.py`](gbcase/llm.py) | 按双重上限抽取少量内容候选。每条最多参加一次批量请求，校验证据片段，没有通过的留在队列。 |
| [`gbcase/excel.py`](gbcase/excel.py) | 从已定级结果生成三个工作表。 |

### 增删规则

在 `rules` 增加或删除规则。临时停用可设 `enabled` 为 `false`。`priority` 数字越大越先匹配。每条输入使用第一条命中的规则。关联两表之后由 `after_join` 再检查冲突。`scope` 可以按步骤名和状态限制适用范围。

```json
{
  "id": "BAD-NEW-LIMIT",
  "enabled": false,
  "priority": 770,
  "action": "graded",
  "direction": "bad",
  "grade": "B3",
  "scope": {"span_name": ["mobile_work.session"], "status_code": ["Error"]},
  "when": {"all": [
    {"field": "trace_root_span_name", "op": "equals", "value": "mobile_work.session"},
    {"field": "parent_span_id", "op": "empty"},
    {"field": "status_message", "op": "regex", "value": "替换为已验证的错误签名"}
  ]},
  "reason": "替换为本规则可证明的失败原因"
}
```

支持 `all`、`any`、`not`，以及 `equals`、`in`、`contains`、`subset_of`、`empty`、`not_empty`、`regex`、`fullmatch`、`length_at_least`、`at_least`、`at_most`。动作可选 `drop`、`graded`、`model_review`、`local_review`。新增字段可直接写进条件，缺该列时启动报错并列出字段名。新增比较方式才需要改执行器。调整阈值、补错误签名或增加等级规则都在规则库完成，并更新版本号。

## 运行

Python 3.10 或更新版。从仓库根目录运行。规则筛选使用标准库；生成 Excel 时安装 `openpyxl`。

```powershell
python -m gbcase validate
python -m unittest discover -s tests
python -m gbcase run --data-root 路径到裁列后的总目录 --out output/v03 --dates 20261125 20261126
python -m pip install openpyxl
python -m gbcase export --out output/v03 --dates 20261125 20261126
```

输入根目录下每个日期包含 `input_values1.csv` 和 `error_spans.csv`。初筛可另用 `--rules` 指定规则库。新一轮使用新的输出目录，日期处理成功后才发布结果。

默认 **不调用 LLM**。确需复核时，使用新的输出目录，设置 `MW_REVIEW_BASE_URL`、`MW_REVIEW_MODEL`、`MW_REVIEW_API_KEY`，再加 `--llm-limit 20`。这个例子表示每天最多 20 条。同时默认最多取符合内容复核条件的队列的四分之一，实际发送量取两者较小的值。批量发送、限制并发和请求超时、不重试，调用失败就留待复核。短答复复核目前最多给 G2。需要核对外部市场数据的记录由字段规则先拦在证据队列。超长文本留在本地，发送前处理常见凭据和联系方式。接口支持 JSON Schema 结构化输出。密钥只从运行环境读取。

## 输出和检查

- `cases.jsonl` 只收有等级的记录。`llm_queue.jsonl` 是字段筛出的内容队列。如果开启 LLM，`llm_remaining.jsonl` 保存未抽到或没通过证据核验的记录。
- `evidence_queue.jsonl` 记录字段不足或冲突的情况。程序用它统计不可判原因，不要求新加交付文件等数据。它不进入三个案例工作表。
- `summary.json` 保存处理行数、规则版本、命中数和耗时。开启 LLM 后还记预算、实际发送量、请求数和完成数。JSONL 保留提示词原文。超过 Excel 单格容量的个别提示词，在 Excel 的第三列提供原文链接，并把全文单独写入同目录。

新增规则先过旧样例，再在独立日期的数据上核对已定级、未命中和进复核队列的样本。重点看命中是否准确、有没有漏掉明确案例，以及发送给 LLM 的量。项目仓库只保存代码、规则、文档和合成测试，业务数据与结果留在工作目录。
