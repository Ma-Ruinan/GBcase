import json
from collections import Counter

from .pipeline import read_jsonl


def export_xlsx(directory,dates,book):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook=Workbook(write_only=True)
    intro=workbook.create_sheet('说明及概况')
    sheets={d:workbook.create_sheet(d.capitalize()+' Case') for d in ('good','bad')}
    columns=['序号','等级','完整提示词','判定理由','关键证据','判定来源','规则编号','trace_id','来源记录']

    def cell(sheet,value,headline=False):
        target=WriteOnlyCell(sheet,value=value)
        if isinstance(value,str):
            target.data_type='s'
        target.alignment=Alignment(horizontal='left',vertical='top',wrap_text=True)
        if headline:
            target.fill=PatternFill('solid',fgColor='1C3952')
            target.font=Font(color='FFFFFF',bold=True)
        return target

    def headers(sheet,values,widths):
        sheet.freeze_panes='A2'
        for i,width in enumerate(widths,65):
            sheet.column_dimensions[chr(i)].width=width
        sheet.append([cell(sheet,value,True) for value in values])

    tally=Counter()
    order=Counter()
    references=0
    for sheet in sheets.values():
        headers(sheet,columns,[9,13,94,47,59,25,20,38,38])
    summaries=[]
    for day in dates:
        summaries.append(json.loads((directory/day/'summary.json').read_text(encoding='utf-8')))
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
                references+=1
            proof=row.get('evidence') or row.get('status_message') or row.get('attr.output.value','')
            info=lambda text: ILLEGAL_CHARACTERS_RE.sub('',text or '')[:1000]
            payload=[order[direction],row['grade'],original,info(row['reason']),info(proof),
                     row['decision_source'],row['rule_id'],row['trace_id'],source]
            sheet.append([item if i==2 else cell(sheet,item) for i,item in enumerate(payload)])

    headers(intro,['项目','说明'],[25,108])
    blocks=[('规则版本',', '.join(sorted({s['rule_version'] for s in summaries}))),
            ('最终案例',f"Good {order['good']} 条，Bad {order['bad']} 条。"),
            ('模型实际复核',f"发送 {sum(d['llm'].get('sent',0) for d in summaries)} 条，定级 {sum(d['llm'].get('graded',0) for d in summaries)} 条。"),
            ('完整输入','提示词原字保存。Excel 无法保存的长文本或特殊字符见随附全文和 cases.jsonl。' if references else '提示词保留原始文字、标点和换行。')]
    for summary in summaries:
        counts=summary['counts']
        blocks.append((summary['date'],f"检查 {counts.get('input_rows',0)} 条输入，字段规则定级 {counts.get('graded',0)} 条，LLM 复核定级 {summary['llm'].get('graded',0)} 条。"))
    blocks.extend((grade,f'{tally[grade]} 条。{description}。')
                  for levels in book.grades.values() for grade,description in levels.items())
    for label,text in blocks:
        intro.append([cell(intro,label),cell(intro,text)])
    file=directory/'MobileWork案例.xlsx'
    workbook.save(file)
    return file
