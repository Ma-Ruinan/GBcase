"""Aggregate observed daily telemetry independently of case grades."""

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache


SESSION = 'mobile_work.session'
MODEL = 'mobile_work.llm'
TOOL_PREFIX = 'mobile_work.tool.'
MODEL_FIELDS = ('attr.llm.model_name', 'attr.llm.moma.model', 'attr.agent.name')
CALL_FIELDS = {'attr.tool.id', 'attr.tool.call_id', 'attr.tool.success', 'attr.input.x_model_call_id'}
INPUT_FIELDS = {*MODEL_FIELDS, *CALL_FIELDS, 'parent_span_id', 'trace_root_span_name', 'attr.tool.parameters'}
ERROR_FIELDS = {
    *MODEL_FIELDS, *CALL_FIELDS, 'span_id', 'span_name', 'parent_span_id', 'root_span_name',
    'trace_root_span_name', 'status_message', 'attr.error.type', 'start_time',
    'attr.tool.parameters', 'attr.input.value', 'input_value',
}
STATS_SCHEMA_VERSION = 2
# 每日统计只保留任务视角的总量。按 Skill 和模型拆开的分类整类不再统计，
# 也不写进 Excel 的「每日统计」页。
HIDDEN_GROUP = re.compile(r'skill|模型', re.IGNORECASE)


def hidden_group(group):
    return bool(HIDDEN_GROUP.search(group or ''))
CONFLICT = '记录冲突'
ATTACHMENT = re.compile(r'\[附件文件[:：]([^\]\r\n]*)\]')
LOAD_SKILL = re.compile(
    r'\A\s*(?:please[ \t]+)?load[ \t]+\[skill[ \t]+([a-z0-9][a-z0-9_.-]{0,127})\](?=$|[\s.,!?;:。，！？])',
    re.IGNORECASE | re.ASCII,
)
EXTENSION = re.compile(r'\.([A-Za-z0-9]{1,12})\Z')
LABEL = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_./:@+-]{0,119}\Z')
TYPE_PREFIX = re.compile(r'^([\w.]+(?:Error|Exception))\b(?=\s*[:：])', re.IGNORECASE)
START_TIME = re.compile(r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}')
ERROR_SIGNATURES = (
    (re.compile(r'\bContextOverflowError\b', re.IGNORECASE), '上下文超限'),
    (re.compile(r'\bModel not found:', re.IGNORECASE), '找不到模型'),
    (re.compile(r'Failed query:.*?insert\s+into\s+"(?:part|session_message)"', re.IGNORECASE | re.DOTALL), '写入会话或消息失败'),
    (re.compile(r'\bMessageAbortedError\b|^\s*(?:aborted|cancelled|canceled)\b', re.IGNORECASE), '中止或取消（发起方未知）'),
)


def identifier(value):
    value = (value or '').strip()
    return value if LABEL.fullmatch(value) else ''


def combine(old, new):
    """Prefer known over missing, but do not choose between conflicting exports."""
    if old is None or old == '':
        return new
    if new is None or new == '' or old == new:
        return old
    return CONFLICT


@dataclass(slots=True)
class Call:
    call_id: str
    labels: tuple
    failed: bool

    @property
    def counted_by_span(self):
        return self.call_id in ('', CONFLICT)


def merge_call(records, key, event):
    old = records.get(key)
    if old is None:
        records[key] = event
        return
    records[key] = Call(combine(old.call_id, event.call_id),
                        tuple(map(combine, old.labels, event.labels)), old.failed or event.failed)


def observed_calls(records):
    calls = {}
    for (trace, identity_kind, identity), event in records.items():
        # Merge identical spans first so a call ID present in only one table also links the other row.
        if event.call_id and event.call_id != CONFLICT:
            key = trace, 'call', event.call_id
        else:
            key = trace, identity_kind, identity
        merge_call(calls, key, event)
    return calls.values()


@lru_cache(maxsize=8192)
def written_hour(value):
    if START_TIME.match(value):
        try:
            time = datetime.fromisoformat(value)
        except ValueError:
            return ''
        return time.replace(minute=0, second=0, microsecond=0).isoformat(sep=' ', timespec='minutes')
    return ''


def error_signature(row):
    message = row.get('status_message', '').strip()
    explicit = identifier(row.get('attr.error.type'))
    simple = explicit.rsplit('.', 1)[-1].casefold()
    for matcher, name in ERROR_SIGNATURES:
        if matcher.search(message):
            return 3, name
    if simple in {'abortederror', 'aborterror', 'messageabortederror', 'cancellederror'}:
        return 3, '中止或取消（发起方未知）'
    if simple == 'contextoverflowerror':
        return 3, '上下文超限'
    if explicit and simple not in {'error', 'unknownerror', 'exception'}:
        return 2, explicit
    if match := TYPE_PREFIX.match(message):
        name = identifier(match[1])
        if name and name.rsplit('.', 1)[-1].casefold() not in {'error', 'unknownerror', 'exception'}:
            return 2, name
    return (1, '其他或未归类') if message or explicit else (0, '缺少错误详情')


def combine_signature(old, new):
    if old[0] != new[0]:
        return max(old, new)
    return old[0], combine(old[1], new[1])


def skill_name(row):
    names = ''
    for field in ('attr.tool.parameters', 'input_value', 'attr.input.value'):
        text = row.get(field, '')
        if not text or len(text) > 4096:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get('name'), str):
            names = combine(names, identifier(data['name']))
    return names


def attachment_types(text):
    kinds = []
    for attachment in ATTACHMENT.finditer(text):
        match = EXTENSION.search(attachment[1].strip())
        kind = match[1].lower() if match else '扩展名未知'
        kinds.append('jpg' if kind == 'jpeg' else kind)
    return tuple(sorted(kinds))


class DailyStatistics:
    def __init__(self):
        self.input_rows = self.error_rows = 0
        self.input_traces = set()
        self.root_status = {}
        self.errors = {}
        self.models = {}
        self.tools = {}
        self.requested_skills = set()
        self.attachments = {}
        self.unkeyed = Counter()

    def observe_root(self, trace, status):
        status = status.strip().casefold()
        bit = {'ok': 1, 'error': 2}.get(status, 0)
        self.root_status[trace] = self.root_status.get(trace, 0) | bit

    def observe_execution(self, row, trace, span, *, from_errors=False):
        name = row.get('span_name', '')
        if name != MODEL and not name.startswith(TOOL_PREFIX):
            return
        failed = from_errors or row.get('status_code', '').strip().casefold() == 'error'
        if name == MODEL:
            call_id = row.get('attr.input.x_model_call_id', '').strip()
            identifiers = (identifier(row.get(field)) for field in MODEL_FIELDS)
            labels = tuple('' if value.casefold() == 'unknown' else value for value in identifiers)
            calls = self.models
        else:
            call_id = row.get('attr.tool.id', '').strip() or row.get('attr.tool.call_id', '').strip()
            tool = identifier(name.removeprefix(TOOL_PREFIX)) or '未记录（工具名称缺失）'
            labels = tool, skill_name(row) if tool == 'skill' else ''
            failed = failed or row.get('attr.tool.success', '').strip().casefold() == 'false'
            calls = self.tools
        if not trace or not (span or call_id):
            self.unkeyed['模型调用记录' if name == MODEL else '工具调用记录'] += 1
            return
        key = (trace, 'span', span) if span else (trace, 'call', call_id)
        merge_call(calls, key, Call(call_id, labels, failed))

    def observe_input(self, row):
        self.input_rows += 1
        trace = row['trace_id'].strip()
        span = row['span_id'].strip()
        if trace:
            self.input_traces.add(trace)
        self.observe_execution(row, trace, span)
        is_root = (row['span_name'] == SESSION and row.get('parent_span_id') == ''
                   and row.get('trace_root_span_name', '') in ('', SESSION))
        if trace and (is_root or row['span_name'] == MODEL):
            if match := LOAD_SKILL.match(row['input_value']):
                self.requested_skills.add((trace, match[1].lower()))
        if trace and is_root:
            self.observe_root(trace, row['status_code'])
            text = row['input_value']
            if text.strip():
                self.attachments[trace] = combine(self.attachments.get(trace), attachment_types(text))

    def observe_error(self, row):
        self.error_rows += 1
        trace = row['trace_id'].strip()
        span = row.get('span_id', '').strip()
        self.observe_execution(row, trace, span, from_errors=True)
        root = combine(row.get('root_span_name', '').strip(), row.get('trace_root_span_name', '').strip())
        if trace and root == SESSION:
            self.observe_root(trace, row['root_status'])
        if not trace or not span:
            self.unkeyed['错误行'] += 1
            return
        scope = ''
        if root == SESSION:
            if row.get('span_name') == SESSION and row.get('parent_span_id') == '':
                scope = '会话根步骤'
            else:
                scope = '会话下其他步骤'
        elif root:
            scope = '根步骤信息冲突' if root == CONFLICT else '非会话链路'
        signature = error_signature(row)
        hour = written_hour(row.get('start_time', '').strip())
        key = trace, span
        if key in self.errors:
            old_type, old_scope, old_hour = self.errors[key]
            signature = combine_signature(old_type, signature)
            scope = combine(old_scope, scope)
            hour = combine(old_hour, hour)
        self.errors[key] = signature, scope, hour

    def report(self, day):
        rows = []

        def add(group, item, count, unit, note=''):
            if hidden_group(group):
                return
            rows.append({'group': group, 'item': item, 'count': count, 'unit': unit, 'note': note})

        def breakdown(group, counts, unit, note=''):
            for label, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
                add(group, label, count, unit, note)

        add('数据范围', '输入表原始记录', self.input_rows, '个')
        add('数据范围', '输入表可识别链路', len(self.input_traces), '个', '按 trace_id 去重，含会话和工具等记录。')
        add('数据范围', '错误表原始记录', self.error_rows, '个')
        add('数据范围', '错误表可识别步骤', len(self.errors), '个', '按 trace_id + span_id 去重，作为错误类型和时段的统计范围。')
        add('数据范围', '错误表重复记录', self.error_rows - len(self.errors) - self.unkeyed['错误行'], '个')
        add('数据范围', '错误表缺少关联编号的记录', self.unkeyed['错误行'], '个', '无法可靠去重，另记原始记录数。')

        roots = Counter(self.root_status.values())
        add('会话根状态', '可观察的会话链路', len(self.root_status), '个', '合并两表中可识别的会话根状态，按 trace_id 去重。')
        for bit, text in [(2, 'Error'), (1, 'Ok'), (3, 'Ok 和 Error 冲突'), (0, '未明确状态')]:
            add('会话根状态', text, roots[bit], '个')

        error_types = Counter()
        error_scopes = Counter()
        hours = Counter()
        session_hours = Counter()
        calendar_day = datetime.strptime(day, '%Y%m%d').date().isoformat()
        out_of_day = 0
        for (_, category), scope, hour in self.errors.values():
            error_types[category] += 1
            error_scopes[scope or '根步骤未知'] += 1
            bucket = hour or '时间缺失或格式无效'
            hours[bucket] += 1
            if scope in ('会话根步骤', '会话下其他步骤'):
                session_hours[bucket] += 1
            if hour and hour != CONFLICT and not hour.startswith(calendar_day):
                out_of_day += 1
        breakdown('错误类型', error_types, '个', '统计报错步骤。已知签名优先，其余使用错误类型字段或报错类别。')
        breakdown('报错范围', error_scopes, '个', '按错误表所在的根链路和步骤区分。')
        add('时段口径', '开始于批次日期之外的报错步骤', out_of_day, '个', '以下按实际记录日期和小时展示。')
        for hour, count in sorted(hours.items()):
            add('报错时段', hour, count, '个', '取报错步骤的开始时间，沿用 CSV 日期和时区标记。')
        for hour, count in sorted(session_hours.items()):
            add('会话报错时段', hour, count, '个', '只含会话根步骤及其链路内的报错。')

        tool_calls = observed_calls(self.tools)
        tools = Counter(call.labels[0] for call in tool_calls)
        tool_failures = Counter(call.labels[0] for call in tool_calls if call.failed)
        skills = Counter(call.labels[1] or '未记录（Skill 名称缺失）'
                         for call in tool_calls if call.labels[0] == 'skill')
        tool_by_span = sum(call.counted_by_span for call in tool_calls)
        tool_failures_by_span = sum(call.counted_by_span and call.failed for call in tool_calls)
        skills_by_span = sum(call.counted_by_span and call.labels[0] == 'skill' for call in tool_calls)
        tool_note = '合并两表。同一链路内按工具调用编号去重。'
        if tool_by_span:
            tool_note += f'其中 {tool_by_span} 个按步骤计数，同一调用的多个步骤可能分别计数。'
        failure_note = '有报错记录或工具明确标记失败的调用。'
        if tool_failures_by_span:
            failure_note += f'其中 {tool_failures_by_span} 个按步骤计数。'
        add('工具调用', '工具调用观测数' if tool_by_span else '工具调用次数',
            len(tool_calls), '个' if tool_by_span else '次', tool_note)
        add('工具调用', '工具失败观测数' if tool_failures_by_span else '工具调用失败次数',
            sum(tool_failures.values()), '个' if tool_failures_by_span else '次', failure_note)
        add('工具调用', 'Skill 调用观测数' if skills_by_span else 'Skill 调用次数',
            sum(skills.values()), '个' if skills_by_span else '次', '包含在工具调用统计中。')
        breakdown('各工具调用观测数' if tool_by_span else '各工具调用次数', tools, '个' if tool_by_span else '次')
        breakdown('各工具失败观测数' if tool_failures_by_span else '各工具失败次数',
                  tool_failures, '个' if tool_failures_by_span else '次')
        breakdown('各 Skill 调用观测数' if skills_by_span else '各 Skill 调用次数',
                  skills, '个' if skills_by_span else '次', '从该调用的参数 name 读取。')
        if self.requested_skills:
            counts = Counter(skill for _, skill in self.requested_skills)
            add('提示词指定的 Skill', '明确指定 Skill 的链路数',
                len({trace for trace, _ in self.requested_skills}), '个',
                '在根会话或模型的输入中识别开头的 Load [skill 名称]。')
            breakdown('各 Skill 被指定的链路数', counts, '个',
                      '同一链路同一名称计一个。已执行的调用按工具记录另外统计。')

        valid_attachments = [types for types in self.attachments.values() if types != CONFLICT]
        sizes = Counter(kind for kinds in valid_attachments for kind in kinds)
        add('附件', '可读取输入的会话根链路', len(valid_attachments), '个', '只看输入表的会话根行，排除附件标记冲突。')
        add('附件', '有附件标记的会话链路', sum(bool(types) for types in valid_attachments), '个')
        add('附件', '附件标记有冲突的会话链路', len(self.attachments) - len(valid_attachments), '个')
        breakdown('附件扩展名', sizes, '个', '按根输入中的附件标记计数。')

        model_calls = observed_calls(self.models)
        model_by_span = sum(call.counted_by_span for call in model_calls)
        model_failures_by_span = sum(call.counted_by_span and call.failed for call in model_calls)
        model_note = '合并两表。同一链路内按引擎模型调用编号去重。'
        if model_by_span:
            model_note += f'其中 {model_by_span} 个按引擎模型步骤计数。'
        model_failure_note = '只计模型调用本身的报错。'
        if model_failures_by_span:
            model_failure_note += f'其中 {model_failures_by_span} 个按引擎模型步骤计数。'
        add('模型调用', '引擎模型调用观测数' if model_by_span else '引擎模型调用次数',
            len(model_calls), '个' if model_by_span else '次', model_note)
        add('模型调用', '引擎模型失败观测数' if model_failures_by_span else '引擎模型调用失败次数',
            sum(call.failed for call in model_calls), '个' if model_failures_by_span else '次', model_failure_note)
        for index, (field, label) in enumerate(zip(MODEL_FIELDS, ('引擎记录模型名', '路由记录模型名', '执行 Agent 名称'))):
            counts = Counter(call.labels[index] for call in model_calls)
            missing = counts.pop('', 0)
            if counts:
                if missing:
                    counts[f'未记录（调用缺少{label}）'] = missing
                breakdown(label, counts, '个' if model_by_span else '次', f'同本批引擎模型调用的统计方式。来源字段 {field}。')
        for label in ('模型调用记录', '工具调用记录'):
            if self.unkeyed[label]:
                add('数据范围', f'缺少关联编号的{label}', self.unkeyed[label], '个', '无法可靠去重，另记原始记录数。')
        return {'date': day, 'schema_version': STATS_SCHEMA_VERSION, 'rows': rows}
