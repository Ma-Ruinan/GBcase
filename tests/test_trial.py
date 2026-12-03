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
                    ['conflict','Ok','child','mobile_work.tool.read'],
                ])
            review_file = root/'review.jsonl'
            review_file.write_text(json.dumps({'batch':'20261124', 'trace_id':'text', 'issue':'工单归档',
                                               'evidence':'工单归档应按部门、时间和负责人建立索引。',
                                               'basis':'正文给出了归档方案。'}, ensure_ascii=False)+'\n', encoding='utf-8')
            reviews = load_reviews(review_file)['20261124']
            result = run_trial(root, root/'out', '20261124', book, reviews)
            self.assertEqual(dict(result['total']), {
                '输入记录':9, 'B2':1, 'B3':1, '限制事件':1, 'B4':1, 'B5':1,
                'G2':1, '待核查':1, 'G1':1, '未入选':1,
            })
            self.assertEqual(result['old_bad_by_day'], None)
            cases = {item['trace']:item for item in result['samples']}
            self.assertEqual(cases['upstream']['error_record'], 2)
            self.assertEqual(cases['limit']['impact'], '整轮阻断')
            self.assertNotIn('conflict', cases)

            if find_spec('openpyxl'):
                from openpyxl import load_workbook

                from gbcase.trial_excel import export_trial_xlsx

                workbook = load_workbook(export_trial_xlsx(root, [result]))
                self.assertEqual(workbook.sheetnames, ['演练汇总','Good Case样例','Bad Case样例','限制事件样例'])
                self.assertEqual(workbook['Good Case样例'].max_row, 3)
                workbook.close()


if __name__=='__main__':
    unittest.main()
