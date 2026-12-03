import re

from .trial import BAD_GRADES, SAMPLE_GRADES


COLUMNS = [
    '导出批次', '开始日期', '类别', '问题或正向证据', '影响程度', '任务场景',
    '组内条数', '输入摘录', '判定依据', '答复或报错摘录', 'trace_id', '输入表记录', '错误表记录',
]
WIDTHS = [14, 15, 13, 34, 19, 28, 14, 55, 46, 57, 36, 16, 16]
MASKS = (
    (re.compile(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', re.IGNORECASE), '[邮箱]'),
    (re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)'), '[手机号]'),
    (re.compile(r'(?<![\w.])\d{8,}(?![\w.])'), '[长编号]'),
)
DESCRIPTIONS = {
    '输入记录': '输入表记录数，每个批次内按唯一 trace_id 判定。',
    'G1': '已对照输入和答复正文复核。',
    'G2': '根会话 Ok，至少有两个执行步骤，服务汇总无报错，错误表无同链路报错。',
    'B1': '严重后果需要直接证据，当前演练不自动判定。',
    'B2': '模型上游服务或网关故障使根会话终止。',
    'B3': '根会话因未标预检的上下文超限终止。',
    'B4': '内部写入或工具结果关联故障使根会话终止。',
    'B5': '指定模型无法解析，根会话终止。',
    '限制事件': '上下文预检拦截，整轮受阻，质量归因待核查。',
    '待核查': '故障原因、影响、恢复过程或答复证据不足，含两表冲突。',
    '未入选': '空输入、片段式输入、其他步骤或未达到本轮判定条件。',
    '旧版 Bad': '基线中的 Bad Case 数量。',
    '演练 Bad': '本地 B1–B5 合计。',
}


def mask(text):
    for expression, replacement in MASKS:
        text = expression.sub(replacement, text)
    return text


def export_trial_xlsx(directory, results):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    overview = book.active
    overview.title = '演练汇总'
    body_alignment = Alignment(vertical='top', wrap_text=True)
    header_fill = PatternFill('solid', fgColor='19445B')
    header_font = Font(color='FFFFFF', bold=True)

    def append(sheet, values):
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            cell.alignment = body_alignment
            if isinstance(cell.value, str):
                cell.data_type = 's'

    def setup(sheet, widths):
        sheet.sheet_view.showGridLines = False
        for column, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
        sheet.freeze_panes = 'A2'

    scopes = []
    for result in results:
        batch = result['batch']
        date = f'{batch[:4]}-{batch[4:6]}-{batch[6:]}'
        old = result['old_bad_by_day']
        scopes.extend([
            (f'{batch} 整批', result['total'], sum(old.values()) if old is not None else None),
            (f'{batch} 仅当天', result['by_day'].get(date, {}), old.get(date, 0) if old is not None else None),
        ])
    append(overview, ['统计项', *(title for title, _, _ in scopes), '判定说明'])
    for label in ('输入记录', 'G1', 'G2', *BAD_GRADES, '限制事件', '待核查', '未入选', '演练 Bad'):
        values = [sum(counts.get(grade, 0) for grade in BAD_GRADES) if label == '演练 Bad' else counts.get(label, 0)
                  for _, counts, _ in scopes]
        append(overview, [label, *values, DESCRIPTIONS[label]])
    if any(old is not None for _, _, old in scopes):
        append(overview, ['旧版 Bad', *(old for _, _, old in scopes), DESCRIPTIONS['旧版 Bad']])
    append(overview, ['样例口径', *([None]*len(scopes)),
                      '按类别、时间、故障或证据及场景分组，每组保留一条代表及全量计数。'])
    append(overview, ['摘录与定位', *([None]*len(scopes)),
                      '摘录处理常见手机号、长编号和邮箱。原表记录号以表头为第 1 条。'])
    setup(overview, [17, *([19]*len(scopes)), 70])

    all_samples = [item for result in results for item in result['samples']]
    all_samples.sort(key=lambda item: (item['batch'], item['date'], SAMPLE_GRADES.index(item['grade']), -item['group_count']))
    for name, grades in (('Good Case样例', ('G1', 'G2')), ('Bad Case样例', BAD_GRADES), ('限制事件样例', ('限制事件',))):
        sheet = book.create_sheet(name)
        append(sheet, COLUMNS)
        for row in all_samples:
            if row['grade'] not in grades:
                continue
            scene = row['task_type']
            if row['grade'] == 'G2':
                scene = ' · '.join((scene, row['shape'], row['attachment']))
            append(sheet, [row['batch'], row['date'], row['grade'], row['issue'], row['impact'], scene,
                           row['group_count'], mask(row['prompt']), row['basis'], mask(row['evidence']),
                           row['trace'], row['record'], row['error_record']])
        setup(sheet, WIDTHS)
        sheet.auto_filter.ref = sheet.dimensions

    destination = directory/'MobileWork本地判定演练.xlsx'
    book.save(destination)
    return destination
