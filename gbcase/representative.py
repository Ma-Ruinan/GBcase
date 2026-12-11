"""把已生成的案例工作簿压成限定条数的代表版。

融合自 https://github.com/Ma-Ruinan/Case-Cluster 的
mobilework-case-representatives/scripts/reduce_workbook.py（commit 07969d5）。
原文件是独立命令行脚本，这里改成库函数 `reduce(source, output, limits)`，
由 run.py 在导出全量工作簿之后按 --good/--bad 调用。

工艺保持不变：用 lxml 逐行裁剪案例页的 XML，未选中的行整块丢弃、选中的行连同
样式原样搬到新位置，因此列结构、行高、筛选范围和说明页说明都沿用源表；写入后再
用 CRC 和单元格签名回读校验，确认没有内容漂移。
"""

import collections as c
import copy
import json
import os
import posixpath
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from lxml import etree as E
from openpyxl import load_workbook

from .cluster import select_cases


SPREADSHEET = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
DOCUMENT_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
WORKBOOK = 'xl/workbook.xml'
WORKBOOK_REL = 'xl/_rels/workbook.xml.rels'
LABELS = ('Good Case', 'Bad Case')
REF = re.compile(r'([A-Z]+)([0-9]+)')


def q(tag):
    return f'{{{SPREADSHEET}}}{tag}'


def column(ref):
    return REF.fullmatch(ref)[1]


def sheet_paths(z):
    rels = {r.get('Id'):r.get('Target') for r in E.fromstring(z.read(WORKBOOK_REL))}
    sheets = {}
    for index,s in enumerate(E.fromstring(z.read(WORKBOOK)).find(q('sheets'))):
        part = rels[s.get(f'{{{DOCUMENT_REL}}}id')]
        part = part.lstrip('/') if part.startswith('/') else posixpath.normpath(posixpath.join('xl',part))
        sheets[s.get('name')] = (index,part)
    return sheets


def rows(sheet):
    values=sheet.iter_rows(values_only=True)
    headers=next(values,())
    cols={str(name).strip():i for i,name in enumerate(headers) if name is not None}
    if any(required not in cols for required in ('序号','等级','完整提示词','trace_id')):
        raise ValueError(f'{sheet.title} 缺少必需的案例字段')
    result=[]
    for rowno,row in enumerate(values,2):
        def field(name):
            index=cols.get(name)
            if index is None or index>=len(row) or row[index] is None:
                return ''
            return str(row[index])
        if not any(value is not None for value in row):
            continue
        t=field('trace_id')
        if not t:
            raise ValueError(f'{sheet.title} 第 {rowno} 行没有 trace_id')
        prompt=field('完整提示词')
        raw_stats=field('service_stats_json') or field('链路服务统计摘录')
        try:
            stats=json.loads(raw_stats) if raw_stats else {}
            steps=stats.get('mobilework',{}).get('SpanCount',2)
            if not isinstance(steps,int) or steps<0:
                steps=2
        except (AttributeError,TypeError,ValueError):
            steps=2
        result.append(dict(row=rowno,no=rowno,grade=field('等级'),trace=t,
                           preview=prompt[:720],tail=prompt[-160:] if len(prompt)>720 else None,
                           rawn=len(prompt),mobile={'SpanCount':steps},
                           raw_prompt_match='同会话续接' not in field('关键证据'),
                           user=field('res.user.name') or t,sess=field('session_id') or t,
                           issue=field('归纳的问题'),rule=field('规则编号'),
                           model=field('attr.model'),error=field('status_message') or field('本步骤报错摘录')))
    return result


def signature(row):
    return tuple((column(cell.get('r')),cell.get('s'),cell.get('t'),tuple(cell.itertext())) for cell in row)


def compact(z, part, chosen):
    retained={1,*[r['row'] for r in chosen]}
    saved={}
    with z.open(part) as stream:
        parser=E.iterparse(stream,events=('end',),tag=q('row'),huge_tree=True)
        for _,row in parser:
            number=int(row.get('r'))
            if number in retained:
                if row.find('.//'+q('f')) is not None:
                    raise ValueError('案例页含公式，移动行需要另行处理公式引用')
                saved[number]=copy.deepcopy(row)
            row.clear()
            parent=row.getparent()
            while row.getprevious() is not None:
                del parent[0]
        root=parser.root
    unsupported=('mergeCells','dataValidations','conditionalFormatting','tableParts','drawing')
    if any(root.find(q(name)) is not None for name in unsupported):
        raise ValueError('案例页含表格、合并单元格、条件格式、数据验证或图形，移动行需要额外映射')
    if set(saved)!=retained:
        raise ValueError('源案例行与 Excel 数据区不一致')
    row_map={old:index for index,old in enumerate(sorted(saved),1)}
    original=[signature(saved[old]) for old in sorted(saved)]
    last_col=column(saved[1][-1].get('r'))
    data=root.find(q('sheetData'))
    data.clear()
    for old,index in row_map.items():
        row=saved[old]
        row.set('r',str(index))
        for cell in row:
            cell.set('r',f'{column(cell.get("r"))}{index}')
        data.append(row)
    hlinks=root.find(q('hyperlinks'))
    if hlinks is not None:
        for link in list(hlinks):
            m=REF.fullmatch(link.get('ref',''))
            if m is None:
                raise ValueError('案例页含多单元格超链接，需要额外映射')
            index=row_map.get(int(m[2]))
            if index is not None:
                link.set('ref',f'{m[1]}{index}')
            else:
                hlinks.remove(link)
        if not len(hlinks):
            root.remove(hlinks)
    extent=f'A1:{last_col}{len(saved)}'
    for name in ('autoFilter','dimension'):
        field=root.find(q(name))
        if field is not None:
            field.set('ref',extent)
    return E.tostring(root,encoding='utf-8'),original,f'$A$1:${last_col}${len(saved)}'


def overview_text(value, strings):
    if value is None:
        return ''
    if value.get('t')=='s':
        return strings[int(value.find(q('v')).text)]
    return ''.join(value.itertext())


def inline_cell(row,col,text,style=None):
    ref=f'{col}{row.get("r")}'
    old=row.find(f'{q("c")}[@r="{ref}"]')
    cell=E.Element(q('c'),r=ref,t='inlineStr')
    if style is None and old is not None:
        style=old.get('s')
    if style is not None:
        cell.set('s',style)
    t=E.SubElement(E.SubElement(cell,q('is')),q('t'))
    t.text=text
    if old is None:
        row.append(cell)
    else:
        row.replace(old,cell)


def update_overview(z,part,result):
    root=E.fromstring(z.read(part))
    strings=[]
    if 'xl/sharedStrings.xml' in z.namelist():
        strings=[''.join(item.itertext()) for item in E.fromstring(z.read('xl/sharedStrings.xml'))]
    data=root.find(q('sheetData'))
    sem={overview_text(r.find(f'{q("c")}[@r="A{r.get("r")}"]'),strings):r for r in data}
    ordered=sorted(data,key=lambda r:int(r.get('r')))
    head_style=ordered[0][0].get('s') if ordered and len(ordered[0]) else None
    body_style=ordered[1][0].get('s') if len(ordered)>1 and len(ordered[1]) else None
    counter=max((int(r.get('r')) for r in data),default=0)

    def append(a,b,style=body_style):
        nonlocal counter
        counter+=1
        row=E.SubElement(data,q('row'),r=str(counter))
        inline_cell(row,'A',a,style)
        inline_cell(row,'B',b,style)
        return row

    def note(label,new):
        row=sem.get(label)
        if row is None:
            return append(label,new)
        inline_cell(row,'B',new)
        return row

    counts=[]
    for name in LABELS:
        r=result[name]
        label=name.split()[0]
        counts.append(f'{label} {r["after"]:,} 条（原 {r["before"]:,} 条，上限 {r["limit"]:,} 条）')
        for grade,old_count in r['grades_before'].items():
            row=sem.get(grade)
            if row is None:
                continue
            old=overview_text(row.find(f'{q("c")}[@r="B{row.get("r")}"]'),strings)
            text=re.sub(r'入表\s*[\d,]+\s*条',f'原案例表 {old_count:,} 条，代表版 {r["grades_after"].get(grade,0):,} 条',old,count=1)
            if r['clustered'] and text!=old:
                inline_cell(row,'B',text)
                row.set('ht','30')
                row.set('customHeight','1')
    note('入表案例','，'.join(counts)+'。')
    note('案例范围','数量超过上限的工作表按组选取代表。数量在上限以内的工作表整页沿用。每日统计沿用源表口径。')
    method=append('归并依据','Good 按任务类型和原等级分层。Bad 优先区分故障类别，再参考任务内容。组内使用字符片段和步骤规模比较相似性。')
    method.set('ht','30')
    method.set('customHeight','1')
    for name,head in (('Good Case','Good 归并任务类型'),('Bad Case','Bad 归并故障类型')):
        r=result[name]
        if not r['clustered']:
            continue
        counter+=1
        append(head,'源表数量 → 代表版数量',head_style)
        for label,n in sorted(r['pool'].items(),key=lambda kv:(-kv[1],kv[0])):
            append(label,f'{n:,} → {r["represented"].get(label,0):,}')
    cols=root.find(q('cols'))
    if result['Bad Case']['clustered'] and cols is not None:
        first=next((c for c in cols if c.get('min')==c.get('max')=='1'),None)
        if first is not None and float(first.get('width','0'))<52:
            first.set('width','52')
            first.set('customWidth','1')
    dimension=root.find(q('dimension'))
    if dimension is not None:
        m=re.search(r'([A-Z]+)\d+$',dimension.get('ref',''))
        dimension.set('ref',f'A1:{m[1] if m else "B"}{counter}')
    return E.tostring(root,encoding='utf-8')


def write_zip(z,path,changes):
    with zipfile.ZipFile(path,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=5) as out:
        for entry in z.infolist():
            if entry.filename in changes:
                out.writestr(entry.filename,changes[entry.filename])
            else:
                with z.open(entry) as reader, out.open(entry.filename,'w') as writer:
                    shutil.copyfileobj(reader,writer,length=1024*1024)


def check_output(source, path, changes, signatures, results):
    with zipfile.ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError('导出的 Excel ZIP 校验失败')
        for entry in source.infolist():
            if entry.filename not in changes:
                copied=z.getinfo(entry.filename)
                if (entry.CRC,entry.file_size)!=(copied.CRC,copied.file_size):
                    raise ValueError(f'未编辑的工作簿内容发生变化 {entry.filename}')
        for part,expected in signatures.items():
            root=E.fromstring(z.read(part))
            actual=[signature(row) for row in root.find(q('sheetData'))]
            if actual!=expected:
                raise ValueError('代表案例的单元格内容或格式未能与源行对齐')
    book=load_workbook(path,read_only=True,data_only=True)
    try:
        for name,r in results.items():
            if r['clustered']:
                actual=rows(book[name])
                if [row['trace'] for row in actual]!=r['selected_traces']:
                    raise ValueError(f'{name} 代表案例的 trace_id 与选样结果不一致')
    finally:
        book.close()


def reduce(source,output,limits):
    source=source.resolve(strict=True)
    output=output.resolve()
    if source==output or output.exists():
        raise FileExistsError('请指定一个尚不存在的输出文件，源工作簿须保留')
    if source.suffix.lower()!='.xlsx' or output.suffix.lower()!='.xlsx':
        raise ValueError('输入与输出须为 .xlsx')
    book=load_workbook(source,read_only=True,data_only=True)
    result={}
    selected={}
    try:
        for name,limit in zip(LABELS,limits):
            print(f'读取 {name}',flush=True)
            records=rows(book[name])
            clustered=len(records)>limit
            chosen,pool,kept=select_cases(records,limit,name) if clustered else (records,{}, {})
            selected[name]=chosen
            result[name]={'before':len(records),'after':len(chosen),'limit':limit,'clustered':clustered,
                          'pool':dict(pool),'represented':dict(kept),
                          'grades_before':dict(c.Counter(r['grade'] for r in records)),
                          'grades_after':dict(c.Counter(r['grade'] for r in chosen)),
                          'selected_traces':[r['trace'] for r in chosen]}
    finally:
        book.close()
    output.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(dir=output.parent,suffix='.xlsx')
    os.close(fd)
    stage=Path(temp)
    try:
        if all(not r['clustered'] for r in result.values()):
            shutil.copyfile(source,stage)
        else:
            with zipfile.ZipFile(source) as z:
                sheets=sheet_paths(z)
                changes={}
                signatures={}
                filters={}
                for name in LABELS:
                    if result[name]['clustered']:
                        index,part=sheets[name]
                        changes[part],signatures[part],extent=compact(z,part,selected[name])
                        filters[str(index)]=f"'{name}'!{extent}"
                overview=next(iter(sheets.values()))[1]
                if overview in signatures:
                    raise ValueError('生成的工作簿首个工作表须为概况页')
                changes[overview]=update_overview(z,overview,result)
                wb=E.fromstring(z.read(WORKBOOK))
                names=wb.find(q('definedNames'))
                if names is not None:
                    for field in names:
                        if field.get('name')=='_xlnm._FilterDatabase' and field.get('localSheetId') in filters:
                            field.text=filters[field.get('localSheetId')]
                changes[WORKBOOK]=E.tostring(wb,encoding='utf-8')
                write_zip(z,stage,changes)
                check_output(z,stage,changes,signatures,result)
        if os.name=='nt':
            os.rename(stage,output)
        else:
            os.link(stage,output)
    finally:
        stage.unlink(missing_ok=True)
    return {name:{field:r[field] for field in ('before','after','limit','clustered','grades_after')} for name,r in result.items()}
