import json
import math
from collections import Counter

from .failure import failure_bucket
from .pipeline import read_jsonl
from .statistics import STATS_SCHEMA_VERSION, hidden_group


CASE_COLUMNS = [
    '序号', '等级', '完整提示词', '归纳的问题', '判定理由', '关键证据', '复核要点',
    '答复摘录', '本步骤报错摘录', '同链路报错步骤数', '关联报错及错误表定位', '判定来源', '规则编号',
    'trace_id', 'session_id', '消息 ID', 'span_id', 'parent_span_id', '本步骤名', '本步骤状态',
    '根步骤名', '错误表根状态', '模型结束原因', '记录开始时间', '步骤耗时（ms）', '链路耗时（ms）',
    '客户端版本', '系统', '链路服务统计摘录', '输入表定位',
    'attr.model', 'res.app.version', 'status_code', 'service_name', 'span_name',
    'error_spans.span_name', 'error_spans.root_status', 'status_message', 'service_stats_json',
    'attr.error', 'res.host.arch', 'res.os.type', 'res.service.version', 'res.user.name',
]
CASE_WIDTHS = [8, 10, 74, 36, 48, 61, 52, 67, 60, 19, 67, 24, 25, 37, 36, 36, 23,
               23, 31, 16, 29, 17, 19, 28, 18, 18, 17, 13, 58, 40,
               28, 17, 12, 22, 34, 54, 20, 60, 58, 60, 12, 13, 26, 14]
BAD_FAILURE_COLUMN = 'Bad case细分故障'
BAD_FAILURE_INDEX = 2


def milliseconds(value):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def export_xlsx(directory,dates,book):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook=Workbook(write_only=True)
    intro=workbook.create_sheet('说明及概况')
    statistics = workbook.create_sheet('每日统计')
    sheets={d:workbook.create_sheet(d.capitalize()+' Case') for d in ('good','bad')}
    alignment = Alignment(horizontal='left',vertical='top',wrap_text=True)
    header_fill = PatternFill('solid',fgColor='1C3952')
    header_font = Font(color='FFFFFF',bold=True)

    def cell(sheet,value,headline=False):
        target=WriteOnlyCell(sheet,value=value)
        if isinstance(value,str):
            target.data_type='s'
        target.alignment=alignment
        if headline:
            target.fill=header_fill
            target.font=header_font
        return target

    def headers(sheet,values,widths,freeze='A2'):
        sheet.freeze_panes=freeze
        for i,width in enumerate(widths,1):
            sheet.column_dimensions[get_column_letter(i)].width=width
        sheet.append([cell(sheet,value,True) for value in values])

    def excerpt(value, limit):
        clean = ILLEGAL_CHARACTERS_RE.sub('', value or '')
        return clean if len(clean) <= limit else clean[:limit] + '…（已截取）'

    def raw(value):
        # Source-field columns keep the cell value as exported; only Excel's hard cell cap is enforced.
        clean = ILLEGAL_CHARACTERS_RE.sub('', '' if value is None else str(value))
        return clean if len(clean) <= 32700 else clean[:32700] + '…（超出 Excel 单格容量，已截取）'

    tally=Counter()
    order=Counter()
    grades=Counter()
    bad_columns = CASE_COLUMNS.copy()
    bad_columns.insert(BAD_FAILURE_INDEX, BAD_FAILURE_COLUMN)
    bad_widths = CASE_WIDTHS.copy()
    bad_widths.insert(BAD_FAILURE_INDEX, 48)
    case_columns = {'good': CASE_COLUMNS, 'bad': bad_columns}
    headers(sheets['good'], CASE_COLUMNS, CASE_WIDTHS, freeze='C2')
    headers(sheets['bad'], bad_columns, bad_widths, freeze='C2')
    summaries=[]
    headers(statistics, ['导出批次', '分类', '统计项', '数量', '单位', '统计方式'], [15, 23, 38, 12, 9, 68])
    stats_rows = 1
    for day in dates:
        summaries.append(json.loads((directory/day/'summary.json').read_text(encoding='utf-8')))
        if summaries[-1].get('observation'):
            grades.update(summaries[-1]['total'])
        stats_file = directory / day / 'daily_stats.json'
        if stats_file.exists():
            daily_stats = json.loads(stats_file.read_text(encoding='utf-8'))
            if daily_stats['date'] != day or daily_stats['schema_version'] not in (1, STATS_SCHEMA_VERSION):
                raise ValueError(f'{stats_file} 的日期或统计版本不匹配')
            if daily_stats['schema_version'] == STATS_SCHEMA_VERSION:
                for entry in daily_stats['rows']:
                    # 旧的 daily_stats.json 仍可能带着按 Skill 和模型拆分的行，写入前再挡一次。
                    if hidden_group(entry['group']):
                        continue
                    values = [day, entry['group'], entry['item'], entry['count'], entry['unit'], entry['note']]
                    statistics.append([cell(statistics, value) for value in values])
                    stats_rows += 1
        for row in read_jsonl(directory/day/'cases.jsonl'):
            direction=row['direction']
            sheet=sheets[direction]
            order[direction]+=1
            tally[row['grade']]+=1
            prompt=row['input_value']
            source=f"{day}/input_values1.csv 记录 {row['source_record']}"
            original=cell(sheet,prompt) if len(prompt.encode('utf-16-le'))//2 <= 32767 and not ILLEGAL_CHARACTERS_RE.search(prompt) else None
            if original is None:
                refs=directory/'长提示词'
                refs.mkdir(exist_ok=True)
                participant=f"{day}-{row['source_record']}.txt"
                (refs/participant).write_bytes(prompt.encode('utf-8'))
                original=cell(sheet,'查看完整提示词（超出 Excel 单格容量或含不可显示字符）')
                original.hyperlink=f'长提示词/{participant}'
            proof=row.get('evidence') or row.get('status_message') or row.get('attr.output.value','')
            if row.get('evidence_redacted'):
                proof = '（脱敏引用）' + proof
            linked = '\n'.join(
                f"error_spans.csv 第 {error['source_record']} 条 · {error['span_name']} · "
                f"{error['attr.error.type']} · {excerpt(error['status_message'], 210)}"
                for error in row.get('related_errors', [])
            )
            issue = excerpt(row.get('issue'), 400)
            model = raw(row.get('attr.model'))
            status_message = raw(row.get('status_message'))
            payload = [order[direction], row['grade'], original, issue,
                       excerpt(row['reason'], 1000), excerpt(proof, 1000), excerpt(row.get('review_question'), 600),
                       excerpt(row.get('attr.output.value'), 4500), excerpt(row.get('status_message'), 2400),
                       row.get('related_error_count'), linked, row['decision_source'], row['rule_id'],
                       row['trace_id'], row.get('session_id', ''), row.get('attr.input.x_msg_id', ''),
                       row.get('span_id', ''), row.get('parent_span_id',''), row.get('span_name', ''),
                       row.get('status_code', ''), row.get('trace_root_span_name', ''),
                       ' / '.join(value for value in row.get('root_statuses', []) if value),
                       row.get('attr.llm.finish_reason', ''), row.get('start_time', ''),
                       milliseconds(row.get('duration_ms')), milliseconds(row.get('trace_duration_ms')),
                       row.get('res.app.version', ''), row.get('res.os.type', ''),
                       excerpt(row.get('service_stats_json'), 2200), source,
                       model, raw(row.get('res.app.version')),
                       raw(row.get('status_code')), raw(row.get('service_name')), raw(row.get('span_name')),
                       raw(row.get('error_spans.span_name')), raw(row.get('error_spans.root_status')),
                       status_message, raw(row.get('service_stats_json')),
                       raw(row.get('attr.error')), raw(row.get('res.host.arch')),
                       raw(row.get('res.os.type')), raw(row.get('res.service.version')),
                       raw(row.get('res.user.name'))]
            cells = [item if i==2 else cell(sheet,item) for i,item in enumerate(payload)]
            if direction == 'bad':
                fault = failure_bucket({
                    'grade': row['grade'],
                    'issue': issue,
                    'rule': row['rule_id'],
                    'model': model,
                    'error': status_message,
                }, include_grade=False)
                cells.insert(BAD_FAILURE_INDEX, cell(sheet, fault))
            sheet.append(cells)

    for direction, sheet in sheets.items():
        last_column = get_column_letter(len(case_columns[direction]))
        sheet.auto_filter.ref = f'A1:{last_column}{order[direction] + 1}'
    statistics.auto_filter.ref = f'A1:F{stats_rows}'
    headers(intro,['项目','说明'],[25,108])
    observations = [summary for summary in summaries if summary.get('observation')]
    if observations and (len(observations) != len(summaries)
                         or any(summary['grades'] != observations[0]['grades'] for summary in observations)):
        raise ValueError('请分开导出采用不同等级说明的批次')
    blocks=[('入表案例' if observations else '最终案例',f"Good {order['good']} 条，Bad {order['bad']} 条。"),
            ('模型实际复核',f"发送 {sum(d['llm'].get('sent',0) for d in summaries)} 条，定级 {sum(d['llm'].get('graded',0) for d in summaries)} 条。"),
            ('复核数据','案例按 trace_id 汇总。错误表定位最多列出三个报错步骤，输入表定位指向提示词和答复原文。')]
    for summary in summaries:
        if summary.get('observation'):
            counts = summary['total']
            dates_seen = '、'.join(sorted(summary['by_day']))
            blocks.append((summary['date'], f"输入表 {counts['输入记录']:,} 条记录，按链路判定。"
                           f"案例来源记录开始日为 {dates_seen}。每日统计列出各去向的数量。"))
            continue
        counts=summary['counts']
        blocks.append((summary['date'],f"检查 {counts.get('input_rows',0)} 条输入，字段规则定级 {counts.get('graded',0)} 条，字段待核查 {counts.get('local_review',0)} 条，进入 LLM 候选队列 {counts.get('model_review',0)} 条。"))
    if observations:
        if any(summary.get('case_mode') == 'all' for summary in observations):
            blocks.append(('案例范围', '输出全部定级案例，未按可见特征分组取样。Good 等级反映日志中可见的运行情况。'))
        else:
            blocks.append(('样例选择', '按日期、等级、规则和可见特征分组，每组取一条。Good 等级反映日志中可见的运行情况。'))
        blocks.extend((grade, f'整批判为 {grades[grade]:,} 条，入表 {tally[grade]:,} 条。{description}')
                      for levels in observations[0]['grades'].values() for grade, description in levels.items())
    else:
        blocks.extend((grade,f'{tally[grade]} 条。{description.rstrip("。")}。')
                      for levels in book.grades.values() for grade,description in levels.items())
    for label,text in blocks:
        intro.append([cell(intro,label),cell(intro,text)])
    file=directory/'MobileWork案例.xlsx'
    workbook.save(file)
    return file
