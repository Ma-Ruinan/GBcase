# GBcase

用 MobileWork 已有的输入表和错误表筛选 Good Case 与 Bad Case。用 `trial` 跑最新观察规则并导出四页 Excel。用 `run` 跑日批规则，需要时可以按预算让 LLM 复核少量内容候选。案例页只展示已有等级的记录。

日批 `run` 的处理流程如下。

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

## 日批 run 的等级与证据

| 等级 | 用法 | 本版如何判 |
| --- | --- | --- |
| G1 | 所有明确要求均可核实达成 | 需要逐项证据，当前保留定义。 |
| G2 | 核心要求可核实达成，且无已经证实的缺陷 | 对照用户要求和答复，复核可以给 G2。 |
| B1 | 有证据表明确实发生严重后果 | 例如不可逆的数据损失。当前保留定义。 |
| B2 | 系统或依赖服务故障使任务终止 | 根会话报错，且命中模型缺失、存储写入、模型上游 502/503 或工具结果关联失败。 |
| B3 | 明确限制阻断核心目标，或有证据表明关键结果缺失 | 当前自动规则覆盖上下文超限。文件类型识别仍留待核查。 |
| B4 | 核心目标最终完成，用户承担明显额外成本 | 需要交付和额外成本两方面证据。 |
| B5 | 核心结果可用，且已经证实有轻微缺陷 | 需要有结果和缺陷证据。 |

B2、B3 要确认任务失败。B4、B5 要确认结果可用及影响程度。根会话 `Ok` 与某个子步骤报错并存，只说明执行过程中发生了问题。G1、G2 表示可核实的达成程度。等级允许为空缺。

数据范围固定为已有导出。回执缺失、根状态冲突、只看到中间文字或没法还原完整任务时，不强行定级。规则可以纳入未来可导出的新字段，增加数据不属于使用前提。

## 谁维护什么

| 文件 | 职责 |
| --- | --- |
| [`run.py`](run.py) | 直接按两张表运行的入口。推断批次日期、转工作簿、建输出目录，再调用演练与导出。 |
| [`run.cmd`](run.cmd) | Windows 启动包装。挑一个 3.10+ 的真实解释器再调 `run.py`，绕开 Microsoft Store 的 `python` 存根。 |
| [`rules/rules.json`](rules/rules.json) | 规则资源。设置启停、优先级、条件、方向、等级、理由、归纳的问题和复核要点，以及 LLM 队列比例、超时和批次大小。 |
| [`rules/review.txt`](rules/review.txt) | LLM 复核说明。约定如何用已有文本判断，以及如何引用原文。 |
| [`gbcase/rules.py`](gbcase/rules.py) | 校验并执行规则语言。编译表达式，按步骤名和状态找适用规则。 |
| [`gbcase/pipeline.py`](gbcase/pipeline.py) | 逐行读 CSV，按链路归并。候选保留原始输入及来源记录号，关联错误表根状态、去重报错数量和最多三条带来源记录号的报错。 |
| [`gbcase/trial.py`](gbcase/trial.py) | 合并两表的观察证据，套用演练规则，统计全部去向并为案例页选代表样例。 |
| [`gbcase/llm.py`](gbcase/llm.py) | 按双重上限抽取少量内容候选。每条最多参加一次批量请求，校验证据片段，没有通过的留在队列。 |
| [`gbcase/statistics.py`](gbcase/statistics.py) | 随筛选读取两表，用现有日志字段做每日汇总。 |
| [`gbcase/excel.py`](gbcase/excel.py) | 汇总每日统计和已定级案例，生成四个工作表。 |

### 增删规则

演练规则在 `observation.rules` 中维护，按书写顺序取第一条命中。日批规则在 `rules` 中维护，`priority` 数字越大越先匹配。关联两表之后，日批用 `after_join` 检查冲突。`scope` 可以按步骤名和状态限制日批规则的适用范围。两套规则都可以用 `enabled: false` 临时停用单条规则。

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

支持 `all`、`any`、`not`，以及 `equals`、`in`、`contains`、`subset_of`、`empty`、`not_empty`、`regex`、`fullmatch`、`length_at_least`、`at_least`、`at_most`。日批动作可选 `drop`、`graded`、`model_review`、`local_review`。日批可直接引用已有 CSV 列，演练可引用程序从两表整理出的观测字段。调整阈值、补错误签名或增删规则，在 JSON 中修改并更新对应版本号。

## 运行

Python **3.10 或更新版**（在 3.13.14 上验证）。3.8 会在运行时抛 `unsupported operand type(s) for |: 'type' and 'NoneType'`，因为代码用了 `X | None` 注解。从仓库根目录运行，规则筛选只用标准库，生成 Excel 需要 `openpyxl`。

### 先确认 `python` 是真的

Windows 上 `python` 可能指向 Microsoft Store 的重定向器：

```
%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe  ->  AppInstallerPythonRedirector.exe
```

系统没装 Store 版 Python 时，这个存根**执行后静默退出**：不报错、不打印、不做事。命令看着像“没有运行”，其实根本没交给 Python。先验一下：

```powershell
python --version
```

有版本号就正常；一行都没有就是踩到了这个坑，改用下面任一方式。

| 方式 | 命令 | 说明 |
| --- | --- | --- |
| 批处理（推荐） | `.\run.cmd --input_file ... --error_file ...` | 按候选列表挑第一个 3.10+ 解释器，都找不到时明确报错，不会静默 |
| 绝对路径 | `& "C:\...\python.exe" run.py --input_file ... --error_file ...` | 最直接，换机器要改路径 |
| 修好 `python` | 设置 → 应用 → 高级应用设置 → 应用执行别名，关掉 `python.exe` 和 `python3.exe` | 一次性解决，之后 `python` 全局可用 |

`run.cmd` 的候选路径写在文件开头（WorkBuddy 自带的 3.13、`%LOCALAPPDATA%\Programs\Python\Python3xx`、`%ProgramFiles%\Python3xx`）。换机器时把新解释器路径加进那段列表即可，脚本会用 `-c "import sys;sys.exit(...)"` 逐个别验版本，低于 3.10 自动跳过。

### 直接按两张表运行

把两份表直接交给 `run.py`，不用按日期建目录：

```powershell
.\run.cmd --input_file input_values.csv --error_file error_spans.csv
```

等价写法：

```powershell
& "C:\Users\28564\.workbuddy\binaries\python\versions\3.13.12\python.exe" run.py --input_file input_values.csv --error_file error_spans.csv
```

默认输出全部定级案例并生成四页 Excel。解析上百万行时会每 10 秒打印一次进度（`[输入表] 已读 8,633 行`），不会长时间无输出。批次标记取输入表 `start_time` 的最新一天，跨天时打印覆盖区间，需要换标记时加 `--day 20261207`。输出目录不指定时按 `output/<输入文件名>_<时间戳>` 新建，已有结果不会被覆盖。

`CSV` 和 `XLSX` 都能直接传，工作簿会先流式转成临时 CSV。其他开关：

| 参数 | 用途 |
| --- | --- |
| `--no-judge` | 只跑字段规则，不调用模型判断提示词完整性 |
| `--no-xlsx` | 只写 `cases.jsonl` 和 `summary.json`，跳过 Excel |
| `--judge-cache 文件` | 复用历史判定结果，跨批次跑同一批数据时几乎不耗模型 |
| `--judge-limit N` | 本次最多判定多少条候选，0 表示全部 |
| `--sample` | 改回按可见特征分组取样 |
| `--out 目录` | 指定输出目录 |
| `--rules 文件` | 指定规则库，默认 `rules/rules.json` |
| `--day YYYYMMDD` | 手动指定批次标记 |

按日期批量跑时用下面的子命令。这些命令走 `python -m gbcase`，同样受上面 `python` 存根的影响，执行前先按上表确认解释器可用。

```powershell
python -m gbcase validate
python -m unittest discover -s tests
python -m gbcase run --data-root 路径到裁列后的总目录 --out output/v04 --dates 20261124
python -m pip install openpyxl
python -m gbcase export --out output/v04 --dates 20261124
```

输入根目录下每个日期包含 `input_values1.csv` 和 `error_spans.csv`。支持原始全字段和裁列版，也兼容导出包重复嵌套一层同名日期目录。初筛可另用 `--rules` 指定规则库。新一轮使用新的输出目录，日期处理成功后才发布结果。

### 本地演练

```powershell
python -m gbcase trial --data-root 路径到裁列后的总目录 --out output/trial --dates 20261123 20261124 --xlsx
```

程序按 `trace_id` 合并两份 CSV 的记录。输入表提供提示词、根会话和可见的模型或工具步骤。错误表补充同一链路的根状态和报错记录。同一报错步骤按 `trace_id` 加 `span_id` 去重。比如输入表显示会话为 `Ok` 且有多步执行记录，错误表记录该链路读文件超时，演练可判为 G2，并注明有中间报错。两表出现根状态冲突时留待核查。

演练的判定规则集中在 `rules/rules.json` 的 `observation.rules`，从上往下取第一条命中。从输入表确认的报错类型沿用前面的规则编号，再映射至 B2–B5。调用模型前的上下文预检单独计为限制事件。G1 需要较完整的正常运行记录，G2 需要根会话正常结束，而且能看到多步骤或模型正常收尾。G2 可以有中间报错。等级依据是表中可见的日志信号。调整门槛、优先顺序或等级时修改 JSON，新增需要计算的观测字段时才补充程序。

判定之前先剔除不构成独立任务的输入，这些规则排在等级规则前面，去向统一记为「未入选」。`input_cleanup` 先去掉客户端固定追加的「执行附注」和附件清单，再比较正文。`OBS-DROP-PROMPT` 去掉提示词含不可显示字符或超出单格容量的记录，`OBS-DROP-RESUME` 去掉带「上一次模型调用未能完成」这类固定开头的续跑指令，`OBS-DROP-GREETING` 去掉正文只有问候、确认或测试用语的记录，`OBS-DROP-FOLLOWUP` 去掉依赖前文的补充输入：整句是「终止」「已登录」「以最后一个表为准」这类，或短句里带「继续」「重新执行」「改成」，或与同会话上一条请求间隔在 30 分钟内且正文不超过 15 字并含编辑动词。较长的正文按独立任务处理，带附件的短正文同样保留，避免把「帮我改成 word 模式」这类有明确任务的请求误判为补充。

会话类案例以 `mobile_work.session` 根记录作为锚点。`mobile_work.llm` 且 `finish_reason` 为 `tool-calls` 的记录属于会话中的模型步骤，只作为过程证据，不能单独成案；缺少根记录时，只有 `finish_reason` 为 `stop` 且有可见答复的模型记录才可以作为问答类案例的依据。案例表还会按归一化正文（忽略空白、标点和大小写）、等级和规则编号去重，同一模板在不同会话下的批量重复只保留首条，重复条数记在 `summary.json` 的 `case_dedup` 和每日统计的「跨模板去重」。

每批结果有 `summary.json`、`daily_stats.json`、`分类索引.csv` 和 `cases.jsonl`。启用 `--xlsx` 后直接生成统一的四页工作簿。每日统计里的各项计数按导出批次合并，跨天批次不再按日期拆行，分类直接使用批次标记；案例页默认按可见特征分组选出代表样例，加 `--all-cases` 则输出全部定级案例。可以用 `--baseline` 指向旧版日批输出目录，按同一链路比较旧版 Bad 的去向。

演练在本地运行。如已复核某条正文，可用 `--reviews` 加载 JSONL，每行提供 `batch`、`trace_id`、`issue`、`evidence`、`basis`。证据须是 `stop` 答复中的连续原文。复核文件和业务数据保存在项目外或 `output/` 下。

### 日批 run 的可选 LLM 复核

日批默认关闭 LLM。确需复核时，使用新的输出目录，设置 `MW_REVIEW_BASE_URL`、`MW_REVIEW_MODEL`、`MW_REVIEW_API_KEY`，再给 `run` 加 `--llm-limit 20`。这个例子表示每天最多 20 条。同时默认最多取符合内容复核条件的队列的四分之一，实际发送量取两者较小的值。批量发送、限制并发和请求超时、不重试，调用失败就留待复核。短答复复核目前最多给 G2。需要核对外部市场数据的记录由字段规则先拦在证据队列。超长文本留在本地，发送前处理常见凭据和联系方式。接口支持 JSON Schema 结构化输出。密钥只从运行环境读取。

文本候选优先考虑 `stop` 且有实质答复的记录，其中可独立阅读的短问题先复核。`tool-calls` 仍可提供文本线索，但需要较明确的结论结构。会话就绪、进度提示、明显缺少前文的短句会被排除。答复依赖之前实测或系统检查、而现有记录无法核实时，先留本地核查。模型对照用户要求与现有回复，给出 G2 或保留待核查，并引用答复作为证据。证据经过脱敏时会注明。每日统计完全由本地脚本计算。

## 输出和检查

- `cases.jsonl` 只收有等级的记录，保留输入原文、答复、判级依据、归纳的问题、复核要点、链路与消息标识、步骤状态、时长、环境和关联错误。Excel 中较长的答复、报错与服务统计使用摘录，可按原表记录号追溯。记录号从表头所在的第 1 条起计，单元格中的换行不增加记录号。案例页末尾并列输出 `attr.model`、`service_name`、`attr.error`、`res.host.arch`、`res.service.version`、`res.user.name` 等输入表原始字段，以及 `error_spans.span_name`、`error_spans.root_status` 两个错误表字段。这两项取该链路第一条关联错误，与「关联报错及错误表定位」的首条一致；G1 类不要求错误表有记录，因此恒为空。原始字段列按导出值原样输出，只有超出 Excel 单格容量时才截取。
- `llm_queue.jsonl` 是字段筛出的内容队列。如果开启 LLM，`llm_remaining.jsonl` 保存未抽到或没通过证据核验的记录。
- `evidence_queue.jsonl` 记录字段不足或冲突的情况。程序用它统计不可判原因。对应记录留在统计中。
- `summary.json` 保存处理行数、规则版本、命中数和耗时。开启 LLM 后还记预算、实际发送量、请求数和完成数。JSONL 保留提示词原文。超过 Excel 单格容量的个别提示词，在 Excel 的第三列提供原文链接，并把全文单独写入同目录。
- `daily_stats.json` 按导出批次保存统计，供脚本长期汇总。Excel 的顺序是「说明及概况」「每日统计」「Good Case」「Bad Case」。没有新版统计文件的历史批次仍可导出案例。获得新版统计时需用原始 CSV 重跑。

### 每日统计口径

| 主题 | 口径 |
| --- | --- |
| 批次汇总 | 输入记录、有编号链路、G1/G2/B1–B5、限制事件、待核查、未入选按导出批次合计，分类取批次标记，跨天批次不按日期拆分。 |
| 错误量和错误类型 | 以错误表为范围，按 `trace_id` 加 `span_id` 去重。单独记录重复行和缺关联编号的行。类型优先匹配已知报错签名，再读 `attr.error.type`。区分会话根步骤、会话下其他步骤以及非会话链路。 |
| 会话根状态 | 合并两表的根状态，按 `trace_id` 去重。遇到 `Ok`、`Error` 同时出现就计为冲突。样例是部分导出，根状态计数用于描述所见记录。 |
| 报错时段 | 使用错误步骤 `start_time` 中记录的日期和小时，沿用原时间与时区标记。导出批次内如果包含前一天的事件，仍放到原日期。数量表示错误量，样例没有每小时总体流量用来算错误率。 |
| 工具调用 | 合并两表实际观察到的调用。同一链路内使用 `attr.tool.id`（或 `attr.tool.call_id`）去重。缺少调用编号时使用步骤编号。每次调用有错误记录或明确标记失败，只计一次失败。 |
| 附件 | 只看输入表的会话根行，按链路数统计可见附件标记，再按文件扩展名统计标记数量。后缀大小写统一，`jpeg` 归入 `jpg`。 |

按 Skill 和模型拆开的分类整类不再统计，也不写进「每日统计」页：`提示词指定的 Skill`、`各 Skill 被指定的链路数`、`各 Skill 调用观测数`、`各 Skill 调用次数`、`模型调用`、`引擎记录模型名`、`路由记录模型名`、`模型判定`。判断依据是分类名含 `skill` 或 `模型`（不区分大小写），在生成统计和写入工作簿两处都会挡掉，因此 `daily_stats.json` 里同样没有这些行。Skill 作为工具名时，仍会出现在「各工具调用观测数」「各工具失败观测数」的明细里；`找不到模型` 这类错误签名也仍按错误类型统计，因为它们的分类分别是工具调用和错误类型。

全字段版的调用编号能合并同一次调用产生的不同步骤。只要统计包含用步骤代替调用编号的记录，表中就用「观测数」，并标明按步骤计数的数量。样本里的计数用于演练，不能推算全天量。

规则迭代时抽查新增命中、原有命中和待核查的记录。用不同导出批次比较结果时，先检查实际开始日期和链路重合情况。重点看新增命中的证据是否充分、原有规则是否退化，以及发送给 LLM 的量。项目仓库只保存代码、规则、文档和合成测试，业务数据与结果留在工作目录。
