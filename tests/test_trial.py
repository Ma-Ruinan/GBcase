import csv
import json
import unittest
from collections import Counter
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from gbcase.rules import RuleBook
from gbcase.trial import load_reviews, run_trial


def input_record(trace, **fields):
    return {
        'trace_id': trace, 'span_id': trace, 'parent_span_id': '', 'session_id': 'session-' + trace,
        'attr.input.x_msg_id': '', 'trace_root_span_name': 'mobile_work.session',
        'status_code': 'Error', 'span_name': 'mobile_work.session',
        'start_time': '2026-11-24 09:00:01', 'input_value': '请生成分地区的工单统计报表',
        'status_message': '', 'attr.llm.finish_reason': '', 'attr.output.value': '',
        'service_stats_json': '{"mobilework":{"SpanCount":3,"ErrorCount":0}}',
    } | fields


class TrialTests(unittest.TestCase):
    def test_later_short_request_is_a_continuation_only_when_close_in_time(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            book = RuleBook(Path(__file__).resolve().parent.parent/'rules'/'rules.json')
            rows = [
                input_record('first', session_id='s1', status_code='Ok', start_time='2026-11-24 09:00:00'),
                input_record('close', session_id='s1', status_code='Ok', start_time='2026-11-24 09:05:00',
                             input_value='转成WORD'),
                input_record('later', session_id='s1', status_code='Ok', start_time='2026-11-24 11:30:00',
                             input_value='整理一下本周的销售数据'),
                input_record('greet', session_id='s3', status_code='Ok',
                             input_value='你好\n\n（执行附注：产出文件请保存在当前工作目录内。）'),
                input_record('resume', session_id='s4', status_code='Ok',
                             input_value='上一次模型调用未能完成。请结合本会话已保存的内容，从当前进度继续完成用户原任务。'),
                input_record('mid', session_id='s5', status_code='Ok', span_name='mobile_work.llm',
                             input_value='请写一份党课材料',
                             **{'attr.llm.finish_reason': 'tool-calls', 'attr.output.value': ''}),
                input_record('ctrl', session_id='s6', status_code='Ok', input_value='帮我做个报表\x0b结论如下'),
            ]
            with (root/'input_values1.csv').open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with (root/'error_spans.csv').open('w', newline='', encoding='utf-8') as stream:
                csv.writer(stream).writerow(['trace_id', 'root_status', 'span_id', 'span_name'])
            result = run_trial(root, root/'20261124', '20261124', book, {})
            counts = dict(result['total'])
            self.assertEqual(counts['未入选'], 5)
            self.assertEqual(counts['G1'], 2)
            cases = {row['trace_id']: row for row in map(json.loads, (root/'20261124'/'cases.jsonl').read_text(encoding='utf-8').splitlines())}
            self.assertEqual(set(cases), {'first', 'later'})

    def test_observation_threshold_is_loaded_from_rules(self):
        path = Path(__file__).resolve().parent.parent/'rules'/'rules.json'
        raw = json.loads(path.read_text(encoding='utf-8'))
        rule = next(rule for rule in raw['observation']['rules'] if rule['id']=='OBS-G1-STEPS')
        self.assertEqual(rule['grade'], 'G1')
        fields = {part['field']: part for part in rule['when']['all'] if 'field' in part}
        self.assertEqual(fields['engine_steps']['value'], 2)
        self.assertEqual(fields['error_rows']['value'], 0)
        self.assertEqual(fields['model_not_ok']['value'], 0)
        self.assertEqual(fields['tool_not_ok']['value'], 0)
        self.assertTrue(any('not' in part for part in rule['when']['all']))
        values = {'root_status':'Ok', 'input_body':'请详细介绍工单的归档流程', 'error_rows':0,
                  'summary_errors':0, 'model_stops':0, 'model_not_ok':0, 'tool_not_ok':0,
                  'tool_steps':0, 'reply_length':0, 'engine_steps':2}
        book = RuleBook(path)
        self.assertEqual(book.observation.match(values)['id'], 'OBS-G1-STEPS')
        self.assertEqual(book.observation.match({**values, 'error_rows':1})['grade'], 'G2')
        self.assertEqual(book.observation.match({**values, 'summary_errors':1})['grade'], 'G2')
        self.assertEqual(book.observation.match({**values, 'engine_steps':1})['grade'], '待核查')

    def test_trial_keeps_limits_and_conflicts_separate_and_exports_sources(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            book = RuleBook(Path(__file__).resolve().parent.parent/'rules'/'rules.json')
            rows = [
                input_record('upstream', status_message='APIError: Model HTTP 503'),
                input_record('blocked', status_message='ContextOverflowError: maximum context length'),
                input_record('limit', status_message='ContextOverflowError: preflight rejected: input too long'),
                input_record('storage', status_message='Failed query: insert into "session_message"'),
                input_record('model', status_message='Model not found: demo-model'),
                input_record('technical', status_code='Ok',
                             service_stats_json='{"mobilework":{"SpanCount":5,"ErrorCount":0}}'),
                input_record('conflict', status_code='Ok'),
                input_record('partial', status_code='Ok'),
                input_record('complete', status_code='Ok', input_value='请把工单报表导出成 Excel'),
                input_record('complete', status_code='Ok', span_name='mobile_work.llm', span_id='final',
                             parent_span_id='complete', input_value='', **{
                                 'attr.llm.finish_reason': 'stop', 'attr.output.value': '明确的答复内容。' * 15,
                             }),
                input_record('text', status_code='Ok', span_name='mobile_work.llm', parent_span_id='parent',
                             input_value='工单归档流程怎么制定？', **{
                                 'attr.llm.finish_reason': 'stop',
                                 'attr.output.value': '工单归档应按部门、时间和负责人建立索引。' * 4,
                             }),
                input_record('followup', status_code='Ok', input_value='继续'),
            ]
            with (root/'input_values1.csv').open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with (root/'error_spans.csv').open('w', newline='', encoding='utf-8') as stream:
                csv.writer(stream).writerows([
                    ['trace_id','root_status','span_id','span_name'],
                    ['upstream','Error','upstream','mobile_work.session'],
                    ['conflict','Error','child','mobile_work.tool.read'],
                    ['partial','Ok','child','mobile_work.tool.read'],
                    ['partial','Ok','child','mobile_work.tool.read'],
                ])
            review_file = root/'review.jsonl'
            review_file.write_text(json.dumps({'batch':'20261124', 'trace_id':'text', 'issue':'工单归档',
                                               'evidence':'工单归档应按部门、时间和负责人建立索引。',
                                               'basis':'正文给出了归档方案。'}, ensure_ascii=False)+'\n', encoding='utf-8')
            reviews = load_reviews(review_file)['20261124']
            result = run_trial(root, root/'20261124', '20261124', book, reviews)
            self.assertEqual(dict(result['total']), {
                '输入记录':12, '有编号链路':11, 'B2':1, 'B3':1, '限制事件':1, 'B4':1, 'B5':1,
                'G2':1, '待核查':1, 'G1':3, '未入选':1,
            })
            self.assertEqual(result['old_bad_by_day'], None)
            cases = {row['trace_id']:row for row in map(json.loads, (root/'20261124'/'cases.jsonl').read_text(encoding='utf-8').splitlines())}
            self.assertEqual(cases['upstream']['related_errors'][0]['source_record'], 2)
            self.assertEqual(cases['partial']['related_error_count'], 1)
            self.assertEqual(cases['partial']['rule_id'], 'OBS-G2-WITH-ERROR')
            self.assertEqual(cases['complete']['input_value'],
                             next(row['input_value'] for row in rows
                                  if row['trace_id'] == 'complete' and row['span_name'] == 'mobile_work.session'))
            self.assertEqual(cases['complete']['rule_id'], 'OBS-G1-STEPS')
            self.assertNotIn('limit', cases)
            self.assertNotIn('conflict', cases)

            if find_spec('openpyxl'):
                from openpyxl import load_workbook

                from gbcase.excel import export_xlsx

                workbook = load_workbook(export_xlsx(root, ['20261124'], book))
                self.assertEqual(workbook.sheetnames, ['说明及概况','每日统计','Good Case','Bad Case'])
                self.assertEqual(workbook['Good Case'].max_row, 5)
                self.assertEqual(workbook['Good Case']['C1'].value, '完整提示词')
                bad = workbook['Bad Case']
                self.assertEqual(bad['C1'].value, 'Bad case细分故障')
                self.assertEqual(bad['D1'].value, '完整提示词')
                self.assertEqual([cell.value for cell in bad['C'][1:]], [
                    '模型上游服务或网关故障／HTTP 503',
                    '上下文超限',
                    '会话或消息写入失败／session_message',
                    '指定模型无法解析／demo-model',
                ])
                self.assertEqual(bad.auto_filter.ref, 'A1:AS5')
                workbook.close()

    def test_judged_prompts_are_dropped_or_replaced_by_the_task_they_continue(self):
        class FakeJudge:
            kinds = {'3213213': 'not_question', '恢复了吗': 'incomplete'}

            def __init__(self):
                self.stats = Counter()
                self.saved = False

            def verdicts(self, pending):
                return {key: (self.kinds[body], '') for key, body in pending if body in self.kinds}

            def save_cache(self):
                self.saved = True

        with TemporaryDirectory() as work:
            root = Path(work)
            book = RuleBook(Path(__file__).resolve().parent.parent/'rules'/'rules.json')
            rows = [
                input_record('task', session_id='s1', status_code='Ok', start_time='2026-11-24 09:00:00'),
                input_record('resume', session_id='s1', status_code='Error', start_time='2026-11-24 12:00:00',
                             input_value='恢复了吗', status_message='APIError: Model HTTP 503'),
                input_record('junk', session_id='s2', status_code='Error', input_value='3213213',
                             status_message='Failed query: insert into "session_message"'),
                input_record('alone', session_id='s3', status_code='Error', input_value='恢复了吗',
                             status_message='Failed query: insert into "session_message"'),
            ]
            with (root/'input_values1.csv').open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with (root/'error_spans.csv').open('w', newline='', encoding='utf-8') as stream:
                csv.writer(stream).writerows([['trace_id', 'root_status', 'span_id', 'span_name']])
            judge = FakeJudge()
            result = run_trial(root, root/'20261124', '20261124', book, {}, judge=judge)
            counts = dict(result['total'])
            self.assertEqual(counts['未入选'], 2)
            self.assertEqual(counts['G1'], 1)
            self.assertEqual(counts['B2'], 1)
            self.assertEqual(result['judge']['not_question'], 1)
            self.assertEqual(result['judge']['incomplete'], 1)
            self.assertEqual(result['judge']['relocated'], 1)
            self.assertTrue(judge.saved)
            cases = {row['trace_id']: row for row in map(json.loads, (root/'20261124'/'cases.jsonl').read_text(encoding='utf-8').splitlines())}
            self.assertEqual(set(cases), {'task', 'resume'})
            self.assertEqual(cases['resume']['input_value'], cases['task']['input_value'])
            self.assertIn('同会话续接', cases['resume']['evidence'])


if __name__=='__main__':
    unittest.main()
