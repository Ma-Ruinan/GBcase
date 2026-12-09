# GBcase

用 MobileWork 的输入表和错误表筛选 Good Case 与 Bad Case，导出四页 Excel。

![筛选流程](docs/flow.png)

规则跑两遍。第一遍只看字段定去向，顺带挑出可能入表、正文不超过 30 字（或以续接词开头）的提示词送模型；模型只判两件事：是不是一个问题、要不要承接上文。判定结果回填后跑第二遍规则：不是问题的、接不上上文的剔除，接得上的改用上文那条需求，其余按字段定级。等级始终由规则给出，模型不参与定级。跨天批次合并成一批统计，同一提示词、同一等级、同一规则只保留首条。

## 运行

两种方式等价，任选一种：

```powershell
.\run.cmd --input_file input_values.csv --error_file error_spans.csv
```

```powershell
& "C:\Users\28564\.workbuddy\binaries\python\versions\3.13.12\python.exe" run.py --input_file input_values.csv --error_file error_spans.csv
```

Python 3.10 以上，生成 Excel 需要 `openpyxl`。Windows 上如果 `python --version` 没有任何输出，说明 `python` 指向了 Microsoft Store 的空存根，用 `.\run.cmd` 即可绕开。结果写到 `output/<输入文件名>_<时间戳>/`，不会覆盖旧结果。

### 模型判定开关

`--judge`（别名 `--llm`）三档，想开就开、想关就关：

| 写法 | 行为 |
| --- | --- |
| `--judge auto` | 默认。跟随 `rules/rules.json` 的 `judge.enabled` |
| `--judge on` | 强制调用模型，配置缺失时直接报错退出 |
| `--judge off` | 强制不调用 |

```powershell
.\run.cmd --input_file input_values.csv --error_file error_spans.csv --judge off
```

不想每次都加参数，就把 `rules/rules.json` 里 `judge.enabled` 改成 `false`，`auto` 就会一直跳过模型。启动时会打印一行结果——`提示词判定模型：jt236b @ …（--judge auto）` 或 `提示词判定：已关闭（…）`，`summary.json` 的 `judge.mode` 也会记下当次取值。关闭后只跑字段规则，等级不受影响，但“不是问题”和“接不上上文”的短提示词不再被剔除，案例数会比开启时多。
