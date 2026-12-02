"""Aggregate observed daily telemetry independently of case grades."""

import json
import re
from collections import Counter
from datetime import datetime
from functools import lru_cache


SESSION = 'mobile_work.session'
MODEL = 'mobile_work.llm'
TOOL_PREFIX = 'mobile_work.tool.'
MODEL_FIELDS = ('attr.llm.model_name', 'attr.llm.moma.model', 'attr.agent.name')
INPUT_FIELDS = {*MODEL_FIELDS, 'parent_span_id', 'trace_root_span_name', 'attr.tool.parameters'}
ERROR_FIELDS = {
    *MODEL_FIELDS, 'span_id', 'span_name', 'parent_span_id', 'root_span_name',
    'trace_root_span_name', 'status_message', 'attr.error.type', 'start_time',
    'attr.tool.parameters', 'attr.input.value', 'input_value',
}
UNKNOWN = '未记录'
CONFLICT = '记录冲突'
ATTACHMENT = re.compile(r'\[附件文件[:：]([^\]\r\n]*)\]')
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


def combine_fields(records, key, values):
    old = records.get(key)
    records[key] = tuple(map(combine, old, values)) if old is not None else values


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
        self.input_columns = set()
        self.error_columns = set()
        self.input_rows = self.error_rows = 0
        self.input_traces = set()
        self.root_status = {}
        self.errors = {}
        self.models = {}
        self.tools = {}
        self.attachments = {}
        self.unkeyed = Counter()

    def observe_root(self, trace, status):
        status = status.strip().casefold()
        bit = {'ok': 1, 'error': 2}.get(status, 0)
        self.root_status[trace] = self.root_status.get(trace, 0) | bit

    def observe_execution(self, row, trace, span):
        name = row.get('span_name', '')
        if name != MODEL and not name.startswith(TOOL_PREFIX):
            return
        if not trace or not span:
            self.unkeyed['模型行' if name == MODEL else '工具行'] += 1
            return
        key = trace, span
        if name == MODEL:
            identifiers = (identifier(row.get(field)) for field in MODEL_FIELDS)
            combine_fields(self.models, key, tuple('' if value.casefold() == 'unknown' else value for value in identifiers))
        else:
            tool = identifier(name.removeprefix(TOOL_PREFIX)) or UNKNOWN
            combine_fields(self.tools, key, (tool, skill_name(row) if tool == 'skill' else ''))

    def observe_input(self, row):
        self.input_rows += 1
        trace = row['trace_id'].strip()
        span = row['span_id'].strip()
        if trace:
            self.input_traces.add(trace)
        self.observe_execution(row, trace, span)
        if (trace and row['span_name'] == SESSION and row.get('parent_span_id') == ''
                and row.get('trace_root_span_name', '') in ('', SESSION)):
            self.observe_root(trace, row['status_code'])
            text = row['input_value']
            if text.strip():
                self.attachments[trace] = combine(self.attachments.get(trace), attachment_types(text))

    def observe_error(self, row):
        self.error_rows += 1
        trace = row['trace_id'].strip()
        span = row.get('span_id', '').strip()
        self.observe_execution(row, trace, span)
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
            rows.append({'group': group, 'item': item, 'count': count, 'unit': unit, 'note': note})

        def breakdown(group, counts, unit, note=''):
            for label, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
                add(group, label, count, unit, note)

        add('数据范围', '输入表原始记录', self.input_rows, '行')
        add('数据范围', '输入表可识别链路', len(self.input_traces), '条链路', '按 trace_id 去重，含会话和工具等记录。')
        add('数据范围', '错误表原始记录', self.error_rows, '行')
        add('数据范围', '错误表可识别步骤', len(self.errors), '个步骤', '按 trace_id + span_id 去重，作为错误类型和时段的统计范围。')
        add('数据范围', '错误表重复记录', self.error_rows - len(self.errors) - self.unkeyed['错误行'], '行')
        add('数据范围', '错误表缺少关联编号', self.unkeyed['错误行'], '行', '无法可靠去重，另记原始行数。')

        roots = Counter(self.root_status.values())
        add('会话根状态', '可观察的会话链路', len(self.root_status), '条链路', '合并两表中可识别的会话根状态，按 trace_id 去重。')
        for bit, text in [(2, 'Error'), (1, 'Ok'), (3, 'Ok 和 Error 冲突'), (0, '未明确状态')]:
            add('会话根状态', text, roots[bit], '条链路')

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
        breakdown('错误类型', error_types, '个步骤', '已知签名优先，其他使用错误类型字段或报错类别。')
        breakdown('报错范围', error_scopes, '个步骤', '按错误表所在的根链路和步骤区分。')
        add('时段口径', '开始于批次日期之外的报错步骤', out_of_day, '个步骤', '以下按实际记录日期和小时展示。')
        for hour, count in sorted(hours.items()):
            add('报错时段', hour, count, '个步骤', '取报错步骤的开始时间，沿用 CSV 日期和时区标记。')
        for hour, count in sorted(session_hours.items()):
            add('会话报错时段', hour, count, '个步骤', '只含会话根步骤及其链路内的报错。')

        tools = Counter(tool for tool, _ in self.tools.values())
        skills = Counter(name or UNKNOWN for tool, name in self.tools.values() if tool == 'skill')
        add('工具和技能', '观察到工具步骤的链路', len({trace for trace, _ in self.tools}), '条链路', '合并两表，样本可能没有收齐其他步骤。')
        add('工具和技能', '观察到 Skill 调用的链路', len({trace for (trace, _), (tool, _) in self.tools.items() if tool == 'skill'}), '条链路')
        add('工具和技能', '观察到的 Skill 调用', sum(skills.values()), '次', '只统计实际出现的 skill 工具步骤，按步骤编号去重。')
        breakdown('Skill 名称', skills, '次', '从该调用的参数 name 读取。')
        breakdown('工具名称', tools, '个步骤')

        valid_attachments = [types for types in self.attachments.values() if types != CONFLICT]
        sizes = Counter(kind for kinds in valid_attachments for kind in kinds)
        add('附件', '可读取输入的会话根链路', len(valid_attachments), '条链路', '只看输入表的会话根行，排除附件标记冲突。')
        add('附件', '观察到附件标记', sum(bool(types) for types in valid_attachments), '条链路')
        add('附件', '附件标记有冲突', len(self.attachments) - len(valid_attachments), '条链路')
        breakdown('附件扩展名', sizes, '个标记', '按根输入中的附件标记计数，不读取附件。')

        add('模型和模式', '观察到的引擎模型步骤', len(self.models), '个步骤', '合并两表的 mobile_work.llm 步骤，按步骤编号去重。')
        for index, (field, label) in enumerate(zip(MODEL_FIELDS, ('引擎记录模型名', '路由记录模型名', '执行 Agent 名称'))):
            if field in self.input_columns or field in self.error_columns:
                breakdown(label, Counter(values[index] or UNKNOWN for values in self.models.values()), '个步骤', f'来源字段 {field}。')
            else:
                add(label, '未统计', None, '', f'当前两表缺少 {field}。')
        add('统计边界', '客户端所选模式', None, '', '现有样例无明确字段，执行 Agent 名称单独展示。')
        add('统计边界', '记忆使用及纯问答', None, '', '现有样例无明确记忆标记，且缺少完整执行步骤覆盖。')
        for label in ('模型行', '工具行'):
            if self.unkeyed[label]:
                add('统计边界', f'{label}缺少关联编号', self.unkeyed[label], '行', '无法可靠去重，未纳入执行步骤统计。')
        return {'date': day, 'schema_version': 1, 'rows': rows}
