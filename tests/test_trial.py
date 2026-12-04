import csv
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from gbcase.rules import RuleBook
from gbcase.trial import load_reviews, run_trial


def input_record(trace, **fields):
    return {
        'trace_id': trace, 'span_id': trace, 'parent_span_id': '', 'session_id': 'session',
        'attr.input.x_msg_id': '', 'trace_root_span_name': 'mobile_work.session',
        'status_code': 'Error', 'span_name': 'mobile_work.session',
        'start_time': '2026-11-24 09:00:01', 'input_value': '请生成分地区的工单统计报表',
        'status_message': '', 'attr.llm.finish_reason': '', 'attr.output.value': '',
        'service_stats_json': '{"mobilework":{"SpanCount":3,"ErrorCount":0}}',
    } | fields


class TrialTests(unittest.TestCase):
    def test_observation_threshold_is_loaded_from_rules(self):
        path = Path(__file__).resolve().parent.parent/'rules'/'rules.json'
        raw = json.loads(path.read_text(encoding='utf-8'))
        values = {'root_status':'Ok', 'input_body':'请详细介绍工单的归档流程', 'error_rows':0,
                  'summary_errors':0, 'model_stops':1, 'model_not_ok':0, 'tool_not_ok':0,
                  'tool_steps':0, 'reply_length':100}
        self.assertEqual(RuleBook(path).observation.match(values)['grade'], 'G1')
        rule = next(rule for rule in raw['observation']['rules'] if rule['id']=='OBS-G1')
        threshold = next(part for part in rule['when']['all'] if 'any' in part)['any'][1]
        threshold['value'] = 101
        with TemporaryDirectory() as work:
            revised = Path(work)/'rules.json'
            revised.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
            self.assertEqual(RuleBook(revised).observation.match(values)['grade'], 'G2')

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
                input_record('technical', status_code='Ok'),
                input_record('conflict', status_code='Ok'),
                input_record('partial', status_code='Ok'),
                input_record('complete', status_code='Ok'),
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
                'G2':2, '待核查':1, 'G1':2, '未入选':1,
            })
            self.assertEqual(result['old_bad_by_day'], None)
            cases = {row['trace_id']:row for row in map(json.loads, (root/'20261124'/'cases.jsonl').read_text(encoding='utf-8').splitlines())}
            self.assertEqual(cases['upstream']['related_errors'][0]['source_record'], 2)
            self.assertEqual(cases['partial']['related_error_count'], 1)
            self.assertEqual(cases['partial']['rule_id'], 'OBS-G2-WITH-ERROR')
            self.assertEqual(cases['complete']['input_value'], rows[0]['input_value'])
            self.assertEqual(cases['complete']['rule_id'], 'OBS-G1')
            self.assertNotIn('limit', cases)
            self.assertNotIn('conflict', cases)

            if find_spec('openpyxl'):
                from openpyxl import load_workbook

                from gbcase.excel import export_xlsx

                workbook = load_workbook(export_xlsx(root, ['20261124'], book))
                self.assertEqual(workbook.sheetnames, ['说明及概况','每日统计','Good Case','Bad Case'])
                self.assertEqual(workbook['Good Case'].max_row, 5)
                self.assertEqual(workbook['Bad Case']['C1'].value, '完整提示词')
                workbook.close()


if __name__=='__main__':
    unittest.main()
