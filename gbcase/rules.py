"""Load and compile the data-only rule language. No runtime eval or callbacks."""
import json
import operator
import re
from dataclasses import dataclass


ACTIONS = {'drop', 'graded', 'model_review', 'local_review'}
DIRECTIONS = {'good', 'bad'}


def condition(spec):
    if not isinstance(spec, dict):
        raise ValueError('条件须为对象')
    for key in ('all', 'any', 'not'):
        if key in spec:
            if set(spec) != {key}:
                raise ValueError(f'组合条件 {key} 不能混用其他键')
            if key == 'not':
                test = condition(spec[key])
                return lambda row: not test(row)
            if not isinstance(spec[key], list) or not spec[key]:
                raise ValueError(f'{key} 必须是非空条件列表')
            tests = tuple(condition(part) for part in spec[key])
            collect = all if key == 'all' else any
            return lambda row: collect(test(row) for test in tests)

    if set(spec) - {'field', 'op', 'value'}:
        raise ValueError('单个条件只允许 field、op、value')
    name, action, value = spec['field'], spec['op'], spec.get('value')
    if not isinstance(name, str) or not name:
        raise ValueError('field 必须是非空列名')
    if action == 'equals':
        return lambda row: row.get(name)==value
    if action in {'in', 'subset_of'}:
        if not isinstance(value,list):
            raise ValueError(f'{action} 的 value 必须为列表')
        values = frozenset(value)
        if action == 'in':
            return lambda row: row.get(name) in values
        return lambda row: set(row.get(name) or ()).issubset(values)
    if action == 'contains':
        return lambda row: value in (row.get(name) or ())
    if action in {'empty','not_empty'}:
        return lambda row: bool(row.get(name)) == (action=='not_empty')
    if action in {'regex','fullmatch'}:
        pattern = re.compile(value, re.IGNORECASE | re.DOTALL)
        match = pattern.search if action=='regex' else pattern.fullmatch
        return lambda row: bool(match(row.get(name) or ''))
    if action == 'length_at_least':
        if type(value) is not int or value<0:
            raise ValueError('length_at_least 的 value 须为非负整数')
        return lambda row: len(row.get(name) or '')>=value
    if action in {'at_least','at_most'}:
        if not isinstance(value,(int,float)):
            raise ValueError(f'{action} 的 value 须为数字')
        compare=operator.ge if action=='at_least' else operator.le
        def check(row):
            try:
                return compare(float(row.get(name)),value)
            except (TypeError,ValueError):
                return False
        return check
    raise ValueError(f'未知比较操作 {action}')


def names_in(spec):
    if 'field' in spec:
        return {spec['field']}
    if 'not' in spec:
        return names_in(spec['not'])
    return set().union(*(names_in(item) for item in spec.get('all',spec.get('any',[]))))


class ObservationRules:
    """Ordered rules evaluated against facts from both exports."""

    facts = {
        'base_action', 'base_rule', 'input_body', 'input_conflict', 'root_status',
        'root_conflict', 'status_message', 'error_rows', 'engine_steps',
        'summary_errors', 'model_steps', 'model_not_ok', 'model_stops',
        'tool_steps', 'tool_not_ok', 'reply_length', 'reviewed',
        'prompt_bad', 'resume', 'greeting', 'followup', 'judged', 'origin_found',
    }
    other_routes = {'限制事件', '待核查', '未入选'}

    def __init__(self, spec):
        self.version = spec['version']
        self.grades = spec['grades']
        self.directions = {grade: direction for direction, levels in self.grades.items() for grade in levels}
        if set(self.grades) != DIRECTIONS or len(self.directions) != sum(map(len, self.grades.values())):
            raise ValueError('演练等级须分别定义 Good 和 Bad，且不能重名')
        self.rules = []
        ids = set()
        for item in spec['rules']:
            identifier = item['id']
            if identifier in ids or item['grade'] not in self.directions.keys() | self.other_routes:
                raise ValueError(f'演练规则编号重复或去向无效：{identifier}')
            ids.add(identifier)
            unknown = names_in(item['when']) - self.facts
            if unknown:
                raise ValueError(f'{identifier} 使用了未定义的观测字段：{sorted(unknown)}')
            test = condition(item['when'])
            if item.get('enabled', True):
                self.rules.append((test, item))
        self.fallback = {'id': '', 'grade': '未入选', 'reason': '未命中判定条件', 'issue': ''}

    def match(self, row):
        return next((item for test, item in self.rules if test(row)), self.fallback)


@dataclass(frozen=True)
class Rule:
    id: str
    action: str
    direction: str | None
    grade: str | None
    reason: str
    priority: int
    when: object
    spans: frozenset
    statuses: frozenset
    issue: str
    review_question: str


class RuleBook:
    derived = {'input_body','action','direction','root_statuses','input_conflict'}

    def __init__(self, filename):
        raw=json.loads(filename.read_text(encoding='utf-8'))
        self.observation = ObservationRules(raw['observation']) if 'observation' in raw else None
        self.version=raw['version']
        self.grades=raw['grades']
        if set(self.grades)!=DIRECTIONS or any(not isinstance(levels,dict) or not levels
                or not all(level.strip() and isinstance(description,str) and description.strip()
                           for level,description in levels.items())
                for levels in self.grades.values()):
            raise ValueError('grades 须为 good 和 bad 分别定义等级和说明')
        all_grades=[grade for levels in self.grades.values() for grade in levels]
        if len(set(all_grades))!=len(all_grades):
            raise ValueError('等级不能重名')
        self.cleanups=tuple(re.compile(pattern,re.IGNORECASE | re.DOTALL) for pattern in raw.get('input_cleanup',[]))
        self.anchor_spans=frozenset(raw['anchor_spans'])
        self.llm=raw['llm']
        if not (0<float(self.llm['max_queue_fraction'])<1) or any(int(self.llm[key])<1 for key in ('batch_size','workers','timeout_seconds','max_input_chars','max_output_chars')):
            raise ValueError('LLM 队列抽取比例须在 0 和 1 之间，其余限制须为正数')
        if set(self.llm['allowed_grades'])!=DIRECTIONS or any(not set(levels)<=set(self.grades[k]) for k,levels in self.llm['allowed_grades'].items()):
            raise ValueError('LLM 可用等级须来自对应方向的等级定义')
        self.judge=raw.get('judge')
        if self.judge is not None:
            if not isinstance(self.judge,dict) or not all(isinstance(self.judge.get(field),str) and self.judge[field].strip()
                    for field in ('base_url','api_key','model')):
                raise ValueError('judge 段须配置 base_url、api_key、model 三个非空字符串')
            for field,floor in (('batch_size',1),('workers',1),('timeout_seconds',1),('max_tokens',1),
                                ('max_body_chars',0),('attempts',1)):
                if field in self.judge and (type(self.judge[field]) is not int or self.judge[field]<floor):
                    raise ValueError(f'judge.{field} 须为不小于 {floor} 的整数')
            if 'enabled' in self.judge and type(self.judge['enabled']) is not bool:
                raise ValueError('judge.enabled 须为 true 或 false')
        self.required_input={'trace_id','session_id','span_id','span_name','status_code','start_time','input_value','attr.input.x_msg_id'}
        self.guard_fields={'span_name','status_code'}
        kinds={}
        ids=set()
        for name in ('rules','after_join'):
            group=[]
            for item in raw.get(name,[]):
                identifier=item['id']
                if identifier in ids:
                    raise ValueError(f'重复规则编号 {identifier}')
                ids.add(identifier)
                action=item['action']
                grade=item.get('grade')
                direction=item.get('direction')
                if action not in ACTIONS or direction not in DIRECTIONS|{None}:
                    raise ValueError(f'{identifier} 的动作或方向不受支持')
                if (action=='graded' and grade not in self.grades.get(direction,[])) or (action!='graded' and grade is not None):
                    raise ValueError(f'{identifier} 的等级无效')
                if action=='model_review' and direction is None:
                    raise ValueError(f'{identifier} 的内容复核需指定方向')
                if action=='model_review' and item.get('enabled',True) and not self.llm['allowed_grades'][direction]:
                    raise ValueError(f'{identifier} 的方向未配置允许 LLM 判定的等级')
                scope=item.get('scope',{})
                if set(scope)-{'span_name','status_code'} or any(not isinstance(v,list) or not all(isinstance(x,str) for x in v) for v in scope.values()):
                    raise ValueError(f'{identifier} 的 scope 只能指定步骤名和状态的列表')
                test=condition(item['when'])
                if not item.get('enabled',True):
                    continue
                fields=names_in(item['when'])
                self.required_input.update(fields-self.derived)
                if name=='after_join':
                    self.guard_fields.update(fields)
                reason = item['reason']
                issue = item.get('issue', '')
                review_question = item.get('review_question', '')
                if not all(isinstance(value, str) for value in (reason, issue, review_question)):
                    raise ValueError(f'{identifier} 的理由、问题和复核线索须为文字')
                group.append(Rule(identifier,action,direction,grade,reason,int(item['priority']),test,
                                  frozenset(scope.get('span_name',[])),frozenset(scope.get('status_code',[])),
                                  issue,review_question))
            kinds[name]=sorted(group,key=lambda rule:rule.priority,reverse=True)
        self.rules=kinds['rules']
        self.guards=kinds['after_join']
        self.index={}

    def candidates(self, name, status):
        key=name,status
        if key not in self.index:
            self.index[key]=tuple(r for r in self.rules if (not r.spans or name in r.spans) and (not r.statuses or status in r.statuses))
        return self.index[key]

    def clean_input(self, value):
        for pattern in self.cleanups:
            value=pattern.sub('',value)
        return value.strip()

    def match(self, row, rules):
        return next((rule for rule in rules if (not rule.spans or row.get('span_name') in rule.spans)
                     and (not rule.statuses or row.get('status_code') in rule.statuses) and rule.when(row)),None)
