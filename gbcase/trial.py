"""Offline rehearsal for the proposed classification and evidence rules."""

import csv
import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .pipeline import CASE_FIELDS, collect_error_evidence, csv_rows, read_jsonl, write_line
from .statistics import DailyStatistics, ERROR_FIELDS, INPUT_FIELDS, MODEL, SESSION, TOOL_PREFIX, hidden_group

REQUIRED_INPUT = {'parent_span_id', 'trace_root_span_name', 'status_message', 'service_stats_json',
                  'attr.llm.finish_reason', 'attr.output.value'}

# Fixed prose the client appends after the user's own text; it must not count as task content.
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
GREETING = re.compile(
    r'\A\s*(?:你好|您好|哈喽|哈啰|哈罗|嗨|喂|在吗|在么|在不在|测试|测试一下|试一下|'
    r'hi|hello|hey|test|testing)(?:\s*[啊呀呢哦哈吧嘛啦]+)?\s*[!！。.,，~～、?？]*\s*\Z',
    re.IGNORECASE)
NORMALIZE = re.compile(r'[\W_]+')
RESUME = re.compile(
    r'\A\s*(?:上一次|上一段|上一轮|上轮)[^。！？\n]{0,14}?'
    r'(?:未能完成|未正常结束|没有完成|未能结束|还没完成|未完成)')
FOLLOWUP_STRONG = re.compile(
    r'\A\s*(?:以(?:最后|上|这|该)一?个?(?:表|版本?|份|张|次|条)为准|已登录|已经登录|已关闭|'
    r'终止|停止|结束|取消|退出|继续|接着|重试|重来|重做|再来|重新执行|重新生成|重新做|'
    r'按上面|按之前|按刚才|按上一|照上面|照之前|照刚才|同上|同前|一样|'
    r'好的?|可以|行|确定|没问题|收到|明白|知道了|嗯|哦|对|是的|不是|ok|okay|yes|no)'
    r'\s*[!！。.,，~～、?？]*\s*\Z',
    re.IGNORECASE)
FOLLOWUP_HINT = re.compile(
    r'(?:继续|接着|重新执行|重新生成|重新做|重来|重做|重试|再来|已登录|已关闭|先清理|'
    r'刚才|上次|上一版|按上面|照上面|照刚才)')
FOLLOWUP_EDIT = re.compile(r'(?:再加|再改|删掉|去掉|换成|改成|按上|照上|上一个|最后一个)')
# A request starting with these has no subject of its own; it always points back to earlier turns.
FOLLOWUP_LEAD = re.compile(
    r'\A\s*(?:取不到|找不到|没找到|没有的话|不行的话|那就|那这|上面的|刚才的|之前的|'
    r'这个表|这份|这批|这些数据|那个表|那份)')
FOLLOWUP_MAX_BODY = 25
FOLLOWUP_SHORT_BODY = 15
FOLLOWUP_GAP = 1800
MAX_CELL = 32700


def body_key(body):
    """Same prompt judged once, whatever record or session it came from."""
    return hashlib.blake2b(body.encode('utf-8'), digest_size=16).hexdigest()


def origin_map(ordered, traces):
    """For every record, the nearest earlier request that stated a task of its own."""
    origins = {}
    for items in ordered.values():
        previous = None
        for *_, trace in items:
            item = traces[trace]
            origins[trace] = previous
            if item.anchor is None:
                continue
            body = item.anchor['input_body']
            # Length alone cannot tell a task from a continuation, so every earlier request
            # stays a candidate here and the model confirms it before it is used as the origin.
            if body and not GREETING.match(body) and not RESUME.match(body):
                previous = (trace, body, item.record)
    return origins


def prompt_bad(value):
    """True when the prompt cannot be shown as a cell value in the case workbook."""
    return len(value) > MAX_CELL or bool(CONTROL.search(value))


def prompt_fingerprint(body):
    """Same template in different exports differs only by spacing, punctuation or case."""
    return hashlib.blake2b(NORMALIZE.sub('', body).lower().encode('utf-8'), digest_size=12).hexdigest()


def parse_time(value):
    for pattern in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y/%m/%d %H:%M:%S'):
        try:
            return datetime.strptime(value[:19], pattern)
        except (TypeError, ValueError):
            continue
    return None


def followup(body, first, gap, attachment=False):
    """True when the text only makes sense as a follow-up to an earlier turn."""
    size = len(body)
    if FOLLOWUP_STRONG.match(body) or FOLLOWUP_LEAD.match(body):
        return True
    # Long text states a task of its own; an incidental "继续" inside it is not a continuation.
    if size > FOLLOWUP_MAX_BODY:
        return False
    if FOLLOWUP_HINT.search(body):
        return True
    if size > FOLLOWUP_SHORT_BODY or attachment:
        return False
    if FOLLOWUP_EDIT.search(body):
        return True
    # A later, very short request in the same session is treated as a continuation only when it
    # closely follows the previous one; a fresh request hours later stays independent.
    return not first and gap is not None and gap <= FOLLOWUP_GAP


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
    session: str = ''
    root_row: dict | None = None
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
        if not self.session and row['session_id'].strip():
            self.session = row['session_id'].strip()
        if is_root and status in ('Ok', 'Error'):
            self.roots.add(status)
            self.root_row = row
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
        # A model step mid-conversation carries no user request of its own; it may only serve as
        # evidence. Only a finished model answer can stand in for a missing session root.
        usable = bool(row['input_body'])
        if name == MODEL and not is_root:
            usable = usable and status == 'Ok' and reason == 'stop' and bool(row['attr.output.value'].strip())
        if usable:
            rank = (bool(rule and rule.action == 'drop'), is_root, -number)
            if rank > self.rank:
                self.anchor, self.record, self.rank, self.rule = row, number, rank, rule

    def values(self, reviewed=False, first=True, gap=None, judged='', origin_found=False):
        roots = self.roots | self.error_roots
        body = self.anchor['input_body']
        return {
            'base_action': self.rule.action if self.rule else '',
            'base_rule': self.rule.id if self.rule else '',
            'input_body': body,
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
            'prompt_bad': prompt_bad(self.anchor['input_value']),
            'resume': bool(RESUME.match(body)),
            'greeting': bool(GREETING.match(body)),
            'followup': followup(body, first, gap, '[附件文件:' in self.anchor['input_value']),
            'judged': judged,
            'origin_found': origin_found,
        }


def observe_errors(source, traces, statistics, progress=None):
    seen = defaultdict(set)
    samples = defaultdict(list)
    for number, row in csv_rows(source, {'trace_id', 'root_status'}, ERROR_FIELDS | {'service_name', 'duration_ms'}):
        if progress is not None:
            progress('错误表', number)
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


def make_case(item, decision, facts, errors, error_count, direction, review, day, origin=None):
    row = item.anchor
    case = {key: row[key] for key in (*CASE_FIELDS, 'trace_id', 'session_id', 'span_id', 'start_time', 'input_value')
            if key in row}
    proof = evidence(facts, error_count, item.unkeyed_error)
    if origin:
        case['input_value'] = origin[1]
        said = ' '.join((row['input_body'] or '').split())[:20]
        proof += f" 本记录是同会话续接（原输入「{said}」），所属任务的首次需求见 input_values1.csv 记录 {origin[2]}。"
    if item.answer and item.answer is not row:
        case['attr.output.value'] = item.answer['attr.output.value']
        proof += f" 答复见 input_values1.csv 记录 {item.answer_record} 的模型步骤。"
    if item.unkeyed_error:
        proof += f" 无步骤编号的最早错误见 error_spans.csv 记录 {item.unkeyed_error}。"
    if review:
        proof += ' 本地复核引用：' + review['evidence']
    first = errors[0] if errors else {}
    fingerprint = prompt_fingerprint(origin[1] if origin else (row.get('input_body') or ''))
    return case | {
        'batch_date': day, 'source_record': item.record, 'direction': direction, 'grade': decision['grade'],
        'issue': review['issue'] if review else decision['issue'],
        'reason': review['basis'] if review else decision['reason'],
        'review_question': decision.get('review_question') or (item.rule.review_question if item.rule and direction == 'bad' else ''),
        'evidence': proof, 'decision_source': '本地复核' if review else '字段规则',
        'rule_id': decision['id'], 'root_statuses': sorted(item.error_roots),
        'related_error_count': error_count, 'related_errors': errors,
        'error_spans.span_name': first.get('span_name', ''),
        'error_spans.root_status': first.get('root_status', ''),
        'prompt_key': f'{fingerprint}:{decision["grade"]}:{decision["id"]}',
    }


def group_key(day, decision, row, steps):
    body = row['input_body']
    family = next((label for label, pattern in TASK_TYPES if pattern.search(body)), '其他任务')
    shape = '' if steps is None else '0–4' if steps < 5 else '5–9' if steps < 10 else '至少 10'
    return day, decision['grade'], decision['id'], family, shape, '[附件文件:' in row['input_value']


def add_observation_stats(report, summary, directions):
    def add(group, label, count, note, unit='个'):
        if hidden_group(group):
            return
        report['rows'].append({'group': group, 'item': label, 'count': count, 'unit': unit, 'note': note})

    # 跨天批次合并成一组，分类取批次标记，与输出目录、案例表保持一致。
    note = '按输入表 trace_id 去重，批次内所有日期合并统计。'
    for label in ('输入记录', '有编号链路', *directions, '限制事件', '待核查', '未入选'):
        add(summary['batch'], label, summary['total'].get(label, 0),
            '按输入表实际记录计数。' if label == '输入记录' else note)
    for rule, count in sorted(summary['rule_hits'].items()):
        add('规则命中', rule, count, '每条链路只计第一条命中的规则。')
    judge = summary.get('judge') or {}
    if judge.get('enabled'):
        add('模型判定', '候选提示词', judge.get('candidates', 0),
            '只对会进入 Good/Bad 且正文不超过阈值的提示词发起判定，同一正文只判一次。')
        for label, key in (('判定为完整', 'complete'), ('判定为续接', 'incomplete'),
                           ('判定为非问题', 'not_question'), ('沿用缓存', 'cached'), ('判定失败', 'failed')):
            add('模型判定', label, judge.get(key, 0), '判定失败时保留原判定，不据此剔除。')
        add('模型判定', '续接补回原始需求', judge.get('relocated', 0),
            '同会话内定位到首次需求时，案例页显示原始需求并在证据中注明来源记录。')
    for grade in directions:
        add('入表样例', grade, summary['sample_counts'].get(grade, 0),
            '按开始日、等级、判定规则、主题关键词、步骤数区间和附件标记分组，每组保留一条。')
    for grade, count in sorted((summary.get('case_dedup') or {}).items()):
        add('跨模板去重', grade, count, '同一提示词、同一等级和同一规则只保留首条，重复判定不变但不入案例表。')
    if summary['old_bad_by_day'] is not None:
        merged = Counter()
        for counts in summary['old_bad_migration'].values():
            merged.update(counts)
        for label, count in sorted(merged.items()):
            add('旧版 Bad 去向', f'{summary["batch"]} · {label}', count, '按同一 trace_id 比较旧版已定级的 Bad。')


def run_trial(source, output, day, book, reviews, baseline=None, all_cases=False, judge=None, judge_limit=0,
              input_file=None, error_file=None, progress=None, judge_mode='auto'):
    started = time.perf_counter()
    profile = book.observation
    if profile is None:
        raise ValueError('规则库缺少 observation 段')
    root = Path(source) if source is not None else None
    input_path = Path(input_file) if input_file is not None else (root/'input_values1.csv' if root else None)
    error_path = Path(error_file) if error_file is not None else (root/'error_spans.csv' if root else None)
    for path in (input_path, error_path):
        if path is None or not Path(path).is_file():
            raise ValueError(f'找不到输入表：{path}')
    old_bad = set()
    if baseline is not None:
        old_bad = {row['trace_id'] for row in read_jsonl(baseline/day/'cases.jsonl') if row['direction'] == 'bad'}
    statistics = DailyStatistics()
    traces = {}
    by_day = defaultdict(Counter)
    for number, row in csv_rows(input_path, book.required_input | REQUIRED_INPUT,
                                {*CASE_FIELDS, *INPUT_FIELDS}):
        if progress is not None:
            progress('输入表', number)
        statistics.observe_input(row)
        row['trace_id'] = trace = row['trace_id'].strip()
        by_day[row['start_time'][:10] or '时间缺失']['输入记录'] += 1
        if trace:
            if trace not in traces:
                traces[trace] = Trace(row['start_time'], number)
            traces[trace].observe_input(row, number, book)
    timings = {'parse': round(time.perf_counter() - started, 2)}
    if (reviews.keys() | old_bad) - traces.keys():
        raise ValueError(f'{day} 有复核或基线记录无法关联当前输入表')

    seen, error_samples = observe_errors(error_path, traces, statistics, progress)
    if progress is not None:
        progress('规则判定', 0)
    ordered = defaultdict(list)
    for trace, item in traces.items():
        if item.session:
            ordered[item.session].append((item.first_time, item.first_record, trace))
    first_traces, gaps = set(), {}
    for items in ordered.values():
        items.sort()
        first_traces.add(items[0][2])
        for index in range(1, len(items)):
            previous, current = parse_time(items[index-1][0]), parse_time(items[index][0])
            if previous and current:
                gaps[items[index][2]] = (current - previous).total_seconds()
    samples, hits, old_by_day, changes = {}, Counter(), Counter(), defaultdict(Counter)
    written, deduped = Counter(), Counter()
    relocated = 0
    written_keys = set()

    # Rules run first over every trace. Only a prompt that would still become a case, yet is too
    # short to carry a task on its own, is referred to the model — asking it about every row is
    # both unnecessary and far slower than the rule pass.
    origins = origin_map(ordered, traces)
    verdicts, judge_info = {}, {'enabled': judge is not None, 'mode': judge_mode, 'candidates': 0}
    referable = set()
    if judge is not None:
        asked, pending = set(), []

        def ask(body):
            key = body_key(body)
            if body and key not in asked:
                asked.add(key)
                pending.append((key, body))

        limit = int(book.judge.get('max_body_chars', 30))
        for trace, item in traces.items():
            if item.anchor is None:
                continue
            body = item.anchor['input_body']
            first = trace in first_traces if item.session else True
            gap = gaps.get(trace)
            if len(body) > limit and not followup(body, first, gap, '[附件文件:' in item.anchor['input_value']):
                continue
            if not profile.directions.get(profile.match(item.values(False, first, gap))['grade']):
                continue
            ask(body)
            referable.add(trace)
            origin = origins.get(trace)
            if origin:
                # The recovered first request has to clear the same bar as the record itself.
                ask(origin[1])
        judge_info['candidates'] = len(pending)
        timings['rules'] = round(time.perf_counter() - started, 2)
        if judge_limit:
            pending = pending[:judge_limit]
        judge_start = time.perf_counter()
        verdicts = judge.verdicts(pending)
        judge.save_cache()
        judge_info |= dict(judge.stats)
        kinds = Counter(value[0] for value in verdicts.values())
        judge_info |= {kind: kinds.get(kind, 0) for kind in ('complete', 'incomplete', 'not_question')}
        judge_info['seconds'] = round(time.perf_counter() - judge_start, 2)
        judge_info['verdicts'] = len(verdicts)

    def emit(case):
        """Drop cases that repeat the same prompt, grade and rule from a different session."""
        if case['prompt_key'] in written_keys:
            deduped[case['grade']] += 1
            return False
        written_keys.add(case['prompt_key'])
        write_line(cases, case)
        written[case['grade']] += 1
        return True

    output.mkdir()
    with (output/'cases.jsonl').open('w', encoding='utf-8', newline='\n') as cases, \
         (output/'分类索引.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['导出批次', '起始日', '类别', '规则编号', 'trace_id', '输入表记录号', '错误表记录号'])
        for trace, item in traces.items():
            review = reviews.get(trace)
            if review and (not item.answer or review['evidence'] not in item.answer['attr.output.value']):
                raise ValueError(f'{day} 输入表记录 {item.first_record} 的本地复核引用须来自可见的 stop 答复')
            if item.anchor is None:
                decision = profile.fallback
                start_time = item.first_time
                origin = None
            else:
                row = item.anchor
                start_time = row['start_time']
                first = trace in first_traces if item.session else True
                origin = origins.get(trace)
                # Verdicts are keyed by text, so a record that was never referred could pick up
                # the answer given for an identical prompt elsewhere. Only a referred record may
                # use one, and then its own origin has been judged in the same pass.
                verdict = verdicts.get(body_key(row['input_body'])) if trace in referable else None
                kind = verdict[0] if verdict else ''
                if kind == 'incomplete' and origin:
                    root = verdicts.get(body_key(origin[1]))
                    if root and root[0] != 'complete':
                        # The recovered first request is itself a continuation, so there is no
                        # original problem to attribute this record to.
                        origin = None
                elif kind != 'incomplete':
                    origin = None
                facts = item.values(bool(review), first, gaps.get(trace), kind, bool(origin))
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
            if origin:
                relocated += 1
            if all_cases:
                case = make_case(item, decision, facts, errors, len(seen.get(trace, ())), direction, review, day, origin)
                emit(case)
                continue
            group = group_key(date, decision, row, item.engine_steps)
            score = bool(error_record), min(len(row['input_body']), 180), -record
            if group not in samples or score > samples[group][0]:
                case = make_case(item, decision, facts, errors, len(seen.get(trace, ())), direction, review, day, origin)
                samples[group] = score, case
        if not all_cases:
            chosen = sorted((case for _, case in samples.values()), key=lambda case: (case['grade'], case['source_record']))
            for case in chosen:
                emit(case)

    totals = Counter()
    for counts in by_day.values():
        totals.update(counts)
    summary = {'date': day, 'batch': day, 'observation': True, 'rule_version': profile.version, 'grades': profile.grades,
               'by_day': by_day, 'total': totals, 'rule_hits': hits, 'sample_counts': written,
               'case_mode': 'all' if all_cases else 'sample', 'case_dedup': deduped,
               'old_bad_by_day': old_by_day if baseline is not None else None,
               'old_bad_migration': changes if baseline is not None else None, 'llm': {'sent': 0, 'graded': 0},
               'judge': judge_info | {'relocated': relocated}, 'timings': timings}
    report = statistics.report(day)
    add_observation_stats(report, summary, profile.directions)
    (output/'daily_stats.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    summary['seconds'] = round(time.perf_counter() - started, 2)
    (output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return summary
