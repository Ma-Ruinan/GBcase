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
