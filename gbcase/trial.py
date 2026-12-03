"""Offline rehearsal for the proposed classification and evidence rules."""

import csv
import json
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass

from .pipeline import csv_rows, read_jsonl


SESSION = 'mobile_work.session'
BAD_GRADES = ('B1', 'B2', 'B3', 'B4', 'B5')
SAMPLE_GRADES = ('G1', 'G2', *BAD_GRADES, '限制事件')
FAILURE_TYPES = {
    'BAD-MODEL-UPSTREAM': ('B2', '模型上游服务或网关故障'),
    'BAD-TOOL-SETTLEMENT': ('B4', '工具结果无法关联助手消息'),
    'BAD-STORAGE': ('B4', '会话或消息写入失败'),
    'BAD-MODEL': ('B5', '指定模型无法解析'),
}
TRIAL_INPUT_FIELDS = {
    'parent_span_id', 'trace_root_span_name', 'status_message', 'service_stats_json',
    'attr.llm.finish_reason', 'attr.output.value',
}
TRIAL_ERROR_FIELDS = {'trace_id', 'root_status', 'span_id', 'span_name'}
PREFLIGHT = re.compile(r'\bpreflight\b', re.IGNORECASE)
SHORT_SIGNAL = re.compile(
    r'(?:继续[做跑写改处理执行]?|接着[做跑写改]?|可以|好|确认|请继续|重试|需要|开始|同意|你好|hello|谢谢|人工接管|结束接管)[\s。？！!?，,]*',
    re.IGNORECASE,
)
MISSING_CONTEXT = re.compile(r'^(?:按上面|按之前|按刚才|照上面|照之前|照刚才|刚才那个|不行|还不行|如上)(?:[\s，,。！？!?]|$)')
SKILL_ONLY = re.compile(
    r'(?:please[ \t]+)?load[ \t]+\[skill[ \t]+[^\]]+\][ \t]*(?:and follow its instructions\.?)?[\s。！？!?]*',
    re.IGNORECASE,
)
ATTACHMENT_POLICY = re.compile(r'<mobilework-attachment-policy>.*?</mobilework-attachment-policy>', re.IGNORECASE | re.DOTALL)
CONTROL_CHARACTERS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
TASK_TYPES = tuple((label, re.compile(pattern, re.IGNORECASE)) for label, pattern in (
    ('表格和数据', r'xlsx?|excel|csv|工作表|表格|台账|报表|数据分析|统计|数据整理'),
    ('文档和课件', r'docx?|pptx?|pdf|课件|文档|公文|报告|幻灯片'),
    ('开发和自动化', r'代码|脚本|自动化|程序|开发|调试|python|yaml|json'),
    ('查询和网页', r'搜索|查询|浏览|网页|网站|检索|网址|https?://'),
    ('写作和语言', r'改写|润色|起草|翻译|邮件|文案|写一'),
    ('咨询和说明', r'如何|怎么|为什么|是什么|介绍|解读|解释|方案|建议'),
    ('文件处理', r'文件|附件|整理'),
))


@dataclass(frozen=True)
class Decision:
    grade: str
    issue: str
    impact: str
    basis: str
    evidence: str = ''
    engine_steps: int | None = None


def load_reviews(path):
    reviews = defaultdict(dict)
    if not path:
        return reviews
    fields = ('batch', 'trace_id', 'issue', 'evidence', 'basis')
    for record in read_jsonl(path):
        if not isinstance(record, dict) or any(not isinstance(record.get(key), str) or not record[key].strip() for key in fields):
            raise ValueError('复核记录需要 batch、trace_id、issue、evidence、basis 五个非空字符串')
        trace = record['trace_id'].strip()
        batch = record['batch']
        if trace in reviews[batch]:
            raise ValueError(f'批次 {batch} 的复核记录中有重复链路')
        reviews[batch][trace] = record
    return reviews


def engine_counts(value):
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('mobilework'), dict):
        return None
    if any(not isinstance(stats, dict) or type(stats.get('ErrorCount')) is not int
           or stats['ErrorCount'] < 0 for stats in data.values()):
        return None
    steps = data['mobilework'].get('SpanCount')
    if type(steps) is int and steps >= 2:
        return steps, sum(stats['ErrorCount'] for stats in data.values())
    return None


def is_request(text):
    return (len(text) >= 10 and not SHORT_SIGNAL.fullmatch(text) and not MISSING_CONTEXT.match(text)
            and not SKILL_ONLY.fullmatch(text) and not text.startswith('【已有记忆】'))


def classify(row, rule, review):
    status = row['status_code']
    span = row['span_name']
    root = span == SESSION and not row['parent_span_id'] and row['trace_root_span_name'] == SESSION
    message = row['status_message']
    if review:
        evidence = review['evidence']
        if (not rule or rule.action != 'model_review' or span != 'mobile_work.llm' or status != 'Ok'
                or row['attr.llm.finish_reason'] != 'stop' or evidence not in row['attr.output.value']):
            raise ValueError('G1 复核须对应可复核的 stop 答复，且原文包含所引用证据')
        return Decision('G1', review['issue'], '文本已复核', review['basis'], evidence)
    if rule and rule.action == 'drop':
        return None
    if root and status == 'Error':
        rule_id = rule.id if rule else ''
        if rule_id in FAILURE_TYPES:
            grade, issue = FAILURE_TYPES[rule_id]
            return Decision(grade, issue, '整轮阻断', '根会话 Error，报错指向具体失败环节。', message)
        if rule_id == 'BAD-CONTEXT':
            if PREFLIGHT.search(message):
                return Decision('限制事件', '模型调用预检拦截', '整轮阻断',
                                '上下文限制明确。现有记录不足以判断本次拦截是否异常。', message)
            return Decision('B3', '未标预检的上下文超限', '整轮阻断',
                            '根会话因明确的上下文上限而终止，日志未标出预检。', message)
        return Decision('待核查', '根会话失败，原因待确认', '整轮阻断',
                        '尚无足够证据定位可自动定级的失败原因。', message)
    if root and status == 'Ok' and is_request(row['input_body']):
        metrics = engine_counts(row['service_stats_json'])
        if metrics:
            steps, errors = metrics
            if not errors:
                return Decision('G2', '链路执行正常', '技术执行正常',
                                f'根会话 Ok，MobileWork 记录 {steps} 个步骤，各服务的汇总报错数为 0。',
                                engine_steps=steps)
            return Decision('待核查', '根会话 Ok 且有局部报错', '局部异常，影响未明',
                            f'服务汇总报错数 {errors}，缺少同一操作随后成功的证据。')
    if rule and rule.action in ('local_review', 'model_review'):
        return Decision('待核查', '答复或上下文待确认', '证据不足',
                        '需复核正文、所引用的前文或外部事实。', row['attr.output.value'])
    return None


def excerpt(value, limit):
    clean = ' '.join(CONTROL_CHARACTERS.sub('', value).split())
    return clean if len(clean) <= limit else clean[:limit] + '…'


def candidate(row, record, date, choice, rule):
    body = row['input_body']
    steps = choice.engine_steps
    family = next((label for label, pattern in TASK_TYPES if pattern.search(body)), '其他任务')
    shape = ''
    if steps is not None:
        shape = '2–4 步' if steps < 5 else '5–9 步' if steps < 10 else '至少 10 步'
    return {
        'date': date, 'grade': choice.grade, 'issue': choice.issue, 'impact': choice.impact,
        'basis': choice.basis, 'evidence': excerpt(choice.evidence, 420), 'task_type': family,
        'shape': shape, 'attachment': '有附件' if '[附件文件:' in row['input_value'] else '无附件',
        'trace': row['trace_id'], 'span_id': row['span_id'], 'status': row['status_code'],
        'record': record, 'rule': rule.id if rule else '',
        'prompt': excerpt(ATTACHMENT_POLICY.sub('', row['input_value']), 330),
    }


def link_errors(error_file, routed):
    selected = {trace for trace, item in routed.items() if item['grade'] in SAMPLE_GRADES}
    statuses = defaultdict(set)
    references = {}
    for record, row in csv_rows(error_file, TRIAL_ERROR_FIELDS):
        trace = row['trace_id'].strip()
        if trace not in selected:
            continue
        statuses[trace].add(row['root_status'].strip())
        if trace not in references or row['span_id'] == routed[trace]['span_id']:
            references[trace] = record, row['span_id']
    return statuses, references


def apply_guard(item, statuses):
    grade = item['grade']
    if (grade == 'G2' and statuses) or (grade == 'G1' and 'Error' in statuses):
        item.update(grade='待核查', issue='两表的正常与报错证据并存', impact='证据冲突',
                    basis='错误表存在同链路异常，保留核查。')
    elif (grade in BAD_GRADES or grade == '限制事件') and statuses and statuses != {'Error'}:
        item.update(grade='待核查', issue='两表的根状态不一致', impact='证据冲突',
                    basis='错误表的根状态与输入表不一致。')


def run_trial(source, output, day, book, reviews, baseline=None):
    started = time.perf_counter()
    old_bad = set()
    if baseline is not None:
        old_bad = {row['trace_id'] for row in read_jsonl(baseline/day/'cases.jsonl') if row['direction'] == 'bad'}

    seen = set()
    routed = {}
    old_by_day = Counter()
    by_day = defaultdict(Counter)
    for record, row in csv_rows(source/'input_values1.csv', book.required_input | TRIAL_INPUT_FIELDS):
        trace = row['trace_id'].strip()
        if not trace or trace in seen:
            raise ValueError(f'演练要求一个批次内每条输入对应唯一 trace_id，记录 {record} 缺失或重复')
        seen.add(trace)
        row['trace_id'] = trace
        date = row['start_time'][:10] or '时间缺失'
        by_day[date]['输入记录'] += 1
        row['input_body'] = book.clean_input(row['input_value'])
        rule = book.match(row, book.candidates(row['span_name'], row['status_code']))
        try:
            choice = classify(row, rule, reviews.get(trace))
        except ValueError as error:
            raise ValueError(f'{day} 输入表记录 {record}：{error}') from error
        if choice:
            routed[trace] = candidate(row, record, date, choice, rule)
        if trace in old_bad:
            old_by_day[date] += 1
    if reviews.keys() - seen:
        raise ValueError(f'{day} 存在复核记录无法关联当前输入表')
    if old_bad - routed.keys():
        raise ValueError(f'{day} 存在旧版 Bad 无法关联演练结果，请核对基线批次')

    statuses, references = link_errors(source/'error_spans.csv', routed)
    groups = Counter()
    samples = {}
    changes = defaultdict(Counter)
    output.mkdir()
    with (output/'分类索引.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['导出批次','起始日','类别','影响程度','故障或证据','trace_id','输入表记录号','错误表记录号'])
        for trace, item in routed.items():
            apply_guard(item, statuses.get(trace, set()))
            date, grade = item['date'], item['grade']
            error_record, error_span = references.get(trace, (None, ''))
            by_day[date][grade] += 1
            if trace in old_bad:
                changes[date][grade] += 1
            if grade in SAMPLE_GRADES:
                group = (date, grade, item['issue'], item['task_type'], item['shape'],
                         item['attachment'] if grade == 'G2' else '')
                groups[group] += 1
                prompt = item['prompt']
                score = (bool(prompt) and not SHORT_SIGNAL.fullmatch(prompt),
                         error_span == item['span_id'], min(len(prompt), 180), -item['record'])
                if group not in samples or score > samples[group][0]:
                    samples[group] = score, item | {'batch': day, 'error_record': error_record}
            writer.writerow([day,date,grade,item['impact'],item['issue'],trace,item['record'],error_record])

    totals = Counter()
    for counts in by_day.values():
        counts['未入选'] = counts['输入记录'] - sum(value for key, value in counts.items() if key != '输入记录')
        totals.update(counts)
    summary = {'batch': day, 'rule_version': book.version, 'by_day': by_day, 'total': totals,
               'old_bad_by_day': old_by_day if baseline is not None else None,
               'old_bad_migration': changes if baseline is not None else None,
               'samples': [item | {'group_count': groups[group]} for group, (_, item) in samples.items()],
               'seconds': round(time.perf_counter() - started, 2)}
    (output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return summary
