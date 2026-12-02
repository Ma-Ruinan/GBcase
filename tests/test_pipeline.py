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
                                        ('error_spans.csv',['trace_id','root_status'],errors)]:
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
                      **{'attr.llm.finish_reason':'tool-calls','attr.output.value':original}) for i in range(20)]
        self.inputs(rows)
        output=self.directory/'limited'
        run_day(self.directory,output,'20261125',self.book)
        calls=[]
        def mock(rubric,items):
            calls.append(len(items))
            return [{'id':r['id'],'grade':'G1' if r['id']=='1' else 'G2',
                     'evidence':'答复解释标准回复和质检' if r['id'] in {'0','1'} else '凭空编出的证据',
                     'reason':'对照正文复核'} for r in items]
        result=review_day(output,self.book,'rubric',mock,9)
        self.assertEqual(result['sent'],5)
        self.assertEqual(calls,[5])
        self.assertEqual(result['graded'],1)
        self.assertEqual(len(list(read_jsonl(output/'llm_remaining.jsonl'))),19)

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
