"""Offline rehearsal for the proposed classification and evidence rules."""

import csv
import json
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .pipeline import OUTPUT_FIELDS, collect_error_evidence, csv_rows, read_jsonl, write_line
from .statistics import DailyStatistics, ERROR_FIELDS, INPUT_FIELDS, MODEL, SESSION, TOOL_PREFIX

REQUIRED_INPUT = {'parent_span_id', 'trace_root_span_name', 'status_message', 'service_stats_json',
                  'attr.llm.finish_reason', 'attr.output.value'}


TASK_TYPES = tuple((label, re.compile(pattern, re.IGNORECASE)) for label, pattern in (
    ('表格和数据', r'xlsx?|excel|csv|工作表|表格|台账|报表|数据分析|统计|数据整理'),
    ('文档和课件', r'docx?|pptx?|pdf|课件|文档|公文|报告|幻灯片'),
    ('开发和自动化', r'代码|脚本|自动化|程序|开发|调试|python|yaml|json'),
    ('查询和网页', r'搜索|查询|浏览|网页|网站|检索|网址|https?://'),
    ('写作和语言', r'改写|润色|起草|翻译|邮件|文案|写一'),
    ('咨询和说明', r'如何|怎么|为什么|是什么|介绍|解读|解释|方案|建议'),
    ('文件处理', r'文件|附件|整理'),
))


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
        return None, None
    if not isinstance(data, dict):
        return None, None
    engine = data.get('mobilework')
    steps = engine.get('SpanCount') if isinstance(engine, dict) else None
    errors = [stats.get('ErrorCount') if isinstance(stats, dict) else None for stats in data.values()]
    total = sum(errors) if errors and all(type(n) is int and n >= 0 for n in errors) else None
    return steps if type(steps) is int and steps >= 0 else None, total


@dataclass
class Trace:
    first_time: str
    first_record: int
    anchor: dict | None = None
    record: int = 0
    rank: tuple = ()
    rule: object = None
    message_id: str = ''
    root_input: str = ''
    input_conflict: bool = False
    roots: set = field(default_factory=set)
    error_roots: set = field(default_factory=set)
    models: dict = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    answer: dict | None = None
    answer_record: int = 0
    engine_steps: int | None = None
    summary_errors: int | None = None
    error_rows: int = 0
    unkeyed_error: int | None = None

    def observe_input(self, row, number, book):
        name, status = row['span_name'], row['status_code']
        is_root = (name == SESSION and not row['parent_span_id']
                   and row['trace_root_span_name'] in ('', SESSION))
        if is_root and status in ('Ok', 'Error'):
            self.roots.add(status)
        key = row['span_id'].strip()
        reason = row['attr.llm.finish_reason']
        if name == MODEL and key:
            self.models.setdefault(key, set()).add((status, reason))
        if name.startswith(TOOL_PREFIX) and key:
            self.tools.setdefault(key, set()).add(status)
        if name == MODEL and status == 'Ok' and reason == 'stop' and row['attr.output.value'].strip():
            if self.answer is None or (row['start_time'], number) > (self.answer['start_time'], self.answer_record):
                self.answer, self.answer_record = row, number
        if not is_root and name not in book.anchor_spans:
            return
        if row['service_stats_json']:
            steps, errors = engine_counts(row['service_stats_json'])
            if steps is not None:
                self.engine_steps = max(steps, self.engine_steps or 0)
            if errors is not None:
                self.summary_errors = max(errors, self.summary_errors or 0)
        row['input_body'] = book.clean_input(row['input_value'])
        if row['input_body']:
            if is_root:
                self.input_conflict |= bool(self.root_input and self.root_input != row['input_body'])
                self.root_input = row['input_body']
            if self.anchor and self.anchor['session_id'] != row['session_id']:
                self.input_conflict = True
            message = row['attr.input.x_msg_id'].strip()
            if message:
                self.input_conflict |= bool(self.message_id and self.message_id != message)
                self.message_id = message
        rule = book.match(row, book.candidates(name, status))
        rank = bool(row['input_body'] and not (rule and rule.action == 'drop')), is_root, bool(row['input_body']), -number
        if rank > self.rank:
            self.anchor, self.record, self.rank, self.rule = row, number, rank, rule

    def values(self, reviewed=False):
        roots = self.roots | self.error_roots
        return {
            'base_action': self.rule.action if self.rule else '',
            'base_rule': self.rule.id if self.rule else '',
            'input_body': self.anchor['input_body'],
            'input_conflict': self.input_conflict,
            'root_status': next(iter(roots)) if len(roots) == 1 else '',
            'root_conflict': len(roots) > 1,
            'status_message': self.anchor['status_message'],
            'error_rows': self.error_rows,
            'engine_steps': self.engine_steps,
            'summary_errors': self.summary_errors,
            'model_steps': len(self.models),
            'model_not_ok': sum(not states <= {('Ok', 'stop'), ('Ok', 'tool-calls')} for states in self.models.values()),
            'model_stops': sum(('Ok', 'stop') in states for states in self.models.values()),
            'tool_steps': len(self.tools),
            'tool_not_ok': sum(states != {'Ok'} for states in self.tools.values()),
            'reply_length': len(self.answer['attr.output.value'].strip()) if self.answer else 0,
            'reviewed': reviewed,
        }


def observe_errors(source, traces, statistics):
    seen = defaultdict(set)
    samples = defaultdict(list)
    for number, row in csv_rows(source, {'trace_id', 'root_status'}, ERROR_FIELDS | {'service_name', 'duration_ms'}):
        statistics.observe_error(row)
        trace = row['trace_id'].strip()
        item = traces.get(trace)
        if item is None or item.anchor is None:
            continue
        item.error_rows += 1
        root, status = row.get('root_span_name', ''), row['root_status'].strip()
        if root in ('', SESSION) and status in ('Ok', 'Error'):
            item.error_roots.add(status)
        if not row.get('span_id', '').strip() and item.unkeyed_error is None:
            item.unkeyed_error = number
        collect_error_evidence(row, number, trace, seen, samples)
    return seen, samples


def evidence(facts, error_count, unknown_error):
    summary = facts['summary_errors']
    return (f"根会话 {facts['root_status'] or '未明确'}；MobileWork 汇总步骤数 "
            f"{facts['engine_steps'] if facts['engine_steps'] is not None else '未记录'}；"
            f"服务汇总报错数 {summary if summary is not None else '未记录'}；错误表关联步骤 {error_count} 个"
            f"{'，另有缺步骤编号的记录' if unknown_error else ''}；"
            f"可见模型步骤 {facts['model_steps']} 个，其中正常收尾 {facts['model_stops']} 个；"
            f"可见工具步骤 {facts['tool_steps']} 个；可见答复 {facts['reply_length']} 字符。")


def make_case(item, decision, facts, errors, error_count, direction, review, day):
    row = item.anchor
    case = {key: row[key] for key in (*OUTPUT_FIELDS, 'trace_id', 'session_id', 'span_id', 'start_time', 'input_value')
            if key in row}
    proof = evidence(facts, error_count, item.unkeyed_error)
    if item.answer and item.answer is not row:
        case['attr.output.value'] = item.answer['attr.output.value']
        proof += f" 答复见 input_values1.csv 记录 {item.answer_record} 的模型步骤。"
    if item.unkeyed_error:
        proof += f" 无步骤编号的最早错误见 error_spans.csv 记录 {item.unkeyed_error}。"
    if review:
        proof += ' 本地复核引用：' + review['evidence']
    return case | {
        'batch_date': day, 'source_record': item.record, 'direction': direction, 'grade': decision['grade'],
        'issue': review['issue'] if review else decision['issue'],
        'reason': review['basis'] if review else decision['reason'],
        'review_question': decision.get('review_question') or (item.rule.review_question if item.rule and direction == 'bad' else ''),
        'evidence': proof, 'decision_source': '本地复核' if review else '字段规则',
        'rule_id': decision['id'], 'root_statuses': sorted(item.error_roots),
        'related_error_count': error_count, 'related_errors': errors,
    }


def group_key(day, decision, row, steps):
    body = row['input_body']
    family = next((label for label, pattern in TASK_TYPES if pattern.search(body)), '其他任务')
    shape = '' if steps is None else '0–4' if steps < 5 else '5–9' if steps < 10 else '至少 10'
    return day, decision['grade'], decision['id'], family, shape, '[附件文件:' in row['input_value']


def add_observation_stats(report, summary, directions):
    def add(group, label, count, note, unit='个'):
        report['rows'].append({'group': group, 'item': label, 'count': count, 'unit': unit, 'note': note})

    note = '按输入表 trace_id 去重，依据输入表中的案例来源记录开始日分组。'
    for group, counts in [('整批判定', summary['total']), *summary['by_day'].items()]:
        for label in ('输入记录', '有编号链路', *directions, '限制事件', '待核查', '未入选'):
            add(group, label, counts.get(label, 0), '按输入表实际记录计数。' if label == '输入记录' else note)
    for rule, count in sorted(summary['rule_hits'].items()):
        add('规则命中', rule, count, '每条链路只计第一条命中的规则。')
    for grade in directions:
        add('入表样例', grade, summary['sample_counts'].get(grade, 0),
            '按开始日、等级、判定规则、主题关键词、步骤数区间和附件标记分组，每组保留一条。')
    if summary['old_bad_by_day'] is not None:
        for date, counts in sorted(summary['old_bad_migration'].items()):
            for label, count in sorted(counts.items()):
                add('旧版 Bad 去向', f'{date} · {label}', count, '按同一 trace_id 比较旧版已定级的 Bad。')


def run_trial(source, output, day, book, reviews, baseline=None):
    started = time.perf_counter()
    profile = book.observation
    if profile is None:
        raise ValueError('规则库缺少 observation 段')
    old_bad = set()
    if baseline is not None:
        old_bad = {row['trace_id'] for row in read_jsonl(baseline/day/'cases.jsonl') if row['direction'] == 'bad'}
    statistics = DailyStatistics()
    traces = {}
    by_day = defaultdict(Counter)
    for number, row in csv_rows(source/'input_values1.csv', book.required_input | REQUIRED_INPUT,
                                {*OUTPUT_FIELDS, *INPUT_FIELDS}):
        statistics.observe_input(row)
        row['trace_id'] = trace = row['trace_id'].strip()
        by_day[row['start_time'][:10] or '时间缺失']['输入记录'] += 1
        if trace:
            if trace not in traces:
                traces[trace] = Trace(row['start_time'], number)
            traces[trace].observe_input(row, number, book)
    if (reviews.keys() | old_bad) - traces.keys():
        raise ValueError(f'{day} 有复核或基线记录无法关联当前输入表')

    seen, error_samples = observe_errors(source/'error_spans.csv', traces, statistics)
    samples, hits, old_by_day, changes = {}, Counter(), Counter(), defaultdict(Counter)
    output.mkdir()
    with (output/'分类索引.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['导出批次', '起始日', '类别', '规则编号', 'trace_id', '输入表记录号', '错误表记录号'])
        for trace, item in traces.items():
            review = reviews.get(trace)
            if review and (not item.answer or review['evidence'] not in item.answer['attr.output.value']):
                raise ValueError(f'{day} 输入表记录 {item.first_record} 的本地复核引用须来自可见的 stop 答复')
            if item.anchor is None:
                decision = profile.fallback
                start_time = item.first_time
            else:
                row = item.anchor
                start_time = row['start_time']
                facts = item.values(bool(review))
                decision = profile.match(facts)
            if not decision.get('use_review'):
                review = None
            date = start_time[:10] or '时间缺失'
            counts = by_day[date]
            counts['有编号链路'] += 1
            grade = decision['grade']
            counts[grade] += 1
            if decision['id']:
                hits[decision['id']] += 1
            if trace in old_bad:
                old_by_day[date] += 1
                changes[date][grade] += 1
            errors = error_samples.get(trace, [])
            error_record = errors[0]['source_record'] if errors else item.unkeyed_error
            record = item.record or item.first_record
            writer.writerow([day, date, grade, decision['id'], trace, record, error_record])
            direction = profile.directions.get(grade)
            if not direction:
                continue
            group = group_key(date, decision, row, item.engine_steps)
            score = bool(error_record), min(len(row['input_body']), 180), -record
            if group not in samples or score > samples[group][0]:
                case = make_case(item, decision, facts, errors, len(seen.get(trace, ())), direction, review, day)
                samples[group] = score, case

    totals = Counter()
    for counts in by_day.values():
        totals.update(counts)
    selected = sorted((case for _, case in samples.values()), key=lambda case: (case['grade'], case['source_record']))
    with (output/'cases.jsonl').open('w', encoding='utf-8', newline='\n') as stream:
        for case in selected:
            write_line(stream, case)
    summary = {'date': day, 'batch': day, 'observation': True, 'rule_version': profile.version, 'grades': profile.grades,
               'by_day': by_day, 'total': totals, 'rule_hits': hits, 'sample_counts': Counter(case['grade'] for case in selected),
               'old_bad_by_day': old_by_day if baseline is not None else None,
               'old_bad_migration': changes if baseline is not None else None, 'llm': {'sent': 0, 'graded': 0}}
    report = statistics.report(day)
    add_observation_stats(report, summary, profile.directions)
    (output/'daily_stats.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    summary['seconds'] = round(time.perf_counter() - started, 2)
    (output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return summary
