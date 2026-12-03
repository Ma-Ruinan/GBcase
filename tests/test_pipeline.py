import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gbcase.llm import review_day
from gbcase.pipeline import read_jsonl, run_day
from gbcase.rules import RuleBook, condition


RULES=Path(__file__).resolve().parent.parent/'rules'/'rules.json'


def request(trace, **changes):
    base={'trace_id':trace,'span_id':trace,'session_id':trace,'attr.input.x_msg_id':'','start_time':'2026-11-25 10:00:00',
          'input_value':'请整理本月工单','span_name':'mobile_work.session','status_code':'Error','parent_span_id':'',
          'trace_root_span_name':'mobile_work.session','status_message':'ContextOverflowError: limit',
          'attr.llm.finish_reason':'','attr.output.value':''}
    base.update(changes)
    return base


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory=Path(self.temp.name)
        self.book=RuleBook(RULES)

    def inputs(self, rows, errors=()):
        for filename,headers,values in [('input_values1.csv',list(request('headers')),rows),
                                        ('error_spans.csv',['trace_id','root_status','span_id','parent_span_id',
                                                            'span_name','root_span_name','status_message'],errors)]:
            with (self.directory/filename).open('w',encoding='utf-8',newline='') as file:
                writer=csv.DictWriter(file,fieldnames=headers)
                writer.writeheader()
                writer.writerows(values)

    def test_field_rules_and_conflicts(self):
        self.inputs([request('context'),request('missing-model',status_message='Model not found: test'),
                     request('cancel',status_message='MessageAbortedError: Aborted'),
                     request('tool',span_name='mobile_work.tool.read',parent_span_id='p'),
                     request('frag',input_value='继续'),request('conflict'),
                     request('different'),request('different', input_value='查上周的数据')],
                    [{'trace_id':'conflict','root_status':'Ok'}])
        output=self.directory/'out'
        summary=run_day(self.directory,output,'20261125',self.book)
        cases={r['trace_id']:r['grade'] for r in read_jsonl(output/'cases.jsonl')}
        self.assertEqual(cases,{'context':'B3','missing-model':'B2'})
        self.assertEqual(summary['counts']['filtered'],1)
        self.assertEqual({r['trace_id'] for r in read_jsonl(output/'evidence_queue.jsonl')},{'cancel','conflict','different'})

    def test_rule_file_change_takes_effect(self):
        raw=json.loads(RULES.read_text(encoding='utf-8'))
        next(r for r in raw['rules'] if r['id']=='BAD-CONTEXT')['enabled']=False
        edited=self.directory/'rules.json'
        edited.write_text(json.dumps(raw),encoding='utf-8')
        self.inputs([request('a',input_value='整理本月工单\r\n请按地区分类')])
        output=self.directory/'off'
        run_day(self.directory,output,'20261125',RuleBook(edited))
        self.assertEqual(list(read_jsonl(output/'cases.jsonl')),[])
        run_day(self.directory,self.directory/'on','20261125',self.book)
        row=next(read_jsonl(self.directory/'on'/'cases.jsonl'))
        self.assertEqual(row['input_value'],'整理本月工单\r\n请按地区分类')

    def test_llm_send_limit_and_evidence_gate(self):
        original='用户咨询客服流程，答复解释标准回复和质检。'*8
        rows=[request(str(i),input_value='客服流程怎么规划',span_name='mobile_work.llm',status_code='Ok',
                      **{'attr.llm.finish_reason':'stop','attr.output.value':original}) for i in range(20)]
        self.inputs(rows)
        output=self.directory/'limited'
        run_day(self.directory,output,'20261125',self.book)
        calls=[]
        def mock(rubric,items):
            calls.append(len(items))
            return [{'id':r['id'],'grade':'G1' if r['id']=='1' else 'G2',
                     'evidence':'答复解释标准回复和质检' if r['id'] in {'0','1'} else '客服流程怎么规划',
                     'reason':'对照正文复核'} for r in items]
        result=review_day(output,self.book,'rubric',mock,9)
        self.assertEqual(result['sent'],5)
        self.assertEqual(calls,[5])
        self.assertEqual(result['graded'],1)
        self.assertEqual(len(list(read_jsonl(output/'llm_remaining.jsonl'))),19)

    def test_new_failure_signatures_and_source_evidence(self):
        self.inputs([
            request('upstream', status_message='APIError: Model HTTP 503'),
            request('settlement', status_message='UnknownError: "V2 tool settlement has no owning assistant message"'),
            request('media', status_message='UnknownError: file part media type application/octet-stream not supported'),
            request('not-root', span_name='mobile_work.llm', parent_span_id='root', status_message='APIError: Model HTTP 503'),
            request('document-id', status_message='UnknownError: document ID 503'),
        ], [
            {'trace_id':'upstream','root_status':'Error','span_id':'child','parent_span_id':'upstream',
             'span_name':'mobile_work.llm','root_span_name':'mobile_work.session','status_message':'Model HTTP 503'},
            {'trace_id':'upstream','root_status':'Error','span_id':'upstream','parent_span_id':'',
             'span_name':'mobile_work.session','root_span_name':'mobile_work.session','status_message':'Model HTTP 503'},
            {'trace_id':'upstream','root_status':'Error','span_id':'child','parent_span_id':'upstream',
             'span_name':'mobile_work.llm','root_span_name':'mobile_work.session','status_message':'Model HTTP 503'},
        ])
        output = self.directory/'root_failures'
        run_day(self.directory, output, '20261125', self.book)
        cases = {row['trace_id']:row for row in read_jsonl(output/'cases.jsonl')}
        self.assertEqual(set(cases), {'upstream','settlement'})
        self.assertEqual(cases['upstream']['related_error_count'], 2)
        self.assertEqual(cases['upstream']['related_errors'][0]['source_record'], 3)
        self.assertEqual(cases['upstream']['status_code'], 'Error')
        self.assertTrue(cases['upstream']['issue'] and cases['upstream']['review_question'])
        self.assertEqual(next(read_jsonl(output/'evidence_queue.jsonl'))['rule_id'], 'CHECK-MEDIA-TYPE')

    def test_final_answers_rank_first_and_progress_is_excluded(self):
        reply = '分类审查覆盖记录字段、响应时限和人工复核流程。' * 9
        self.inputs([
            request('tools', input_value='客服流程怎么规划', span_name='mobile_work.llm', status_code='Ok',
                    **{'attr.llm.finish_reason':'tool-calls','attr.output.value':'结论：'+reply}),
            request('progress', input_value='客服流程怎么规划', span_name='mobile_work.llm', status_code='Ok',
                    **{'attr.llm.finish_reason':'tool-calls','attr.output.value':'我需要先查一下。\n## 结论\n'+reply}),
            request('answer', input_value='客服流程怎么规划', span_name='mobile_work.llm', status_code='Ok',
                    **{'attr.llm.finish_reason':'stop','attr.output.value':reply}),
            request('previous', input_value='服务器为什么没有出站日志', span_name='mobile_work.llm', status_code='Ok',
                    **{'attr.llm.finish_reason':'stop','attr.output.value':'上次已全盘搜过配置。'+reply}),
        ])
        output = self.directory/'answer_order'
        run_day(self.directory, output, '20261125', self.book)
        self.assertEqual([row['trace_id'] for row in read_jsonl(output/'llm_queue.jsonl')], ['answer','tools'])
        self.assertEqual(next(read_jsonl(output/'evidence_queue.jsonl'))['rule_id'], 'CHECK-PREVIOUS-CLAIM')

    def test_stock_advice_is_not_sent_for_text_grading(self):
        self.inputs([request('stock',input_value='如何根据实时行情选股',span_name='mobile_work.llm',status_code='Ok',
                             **{'attr.llm.finish_reason':'stop','attr.output.value':'历史股价和选股模型。'*20})])
        output=self.directory/'facts'
        run_day(self.directory,output,'20261125',self.book)
        self.assertEqual(list(read_jsonl(output/'llm_queue.jsonl')),[])
        self.assertEqual(next(read_jsonl(output/'evidence_queue.jsonl'))['rule_id'],'CHECK-FACTS')

    def test_unknown_rule_operator_fails_early(self):
        with self.assertRaises(ValueError):
            condition({'field':'status_code','op':'unsupported','value':'Ok'})


if __name__=='__main__':
    unittest.main()
