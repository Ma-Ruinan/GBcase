import unittest

from gbcase.statistics import DailyStatistics, MODEL, MODEL_FIELDS, SESSION


class DailyStatisticsTests(unittest.TestCase):
    def test_explicit_skill_request_is_distinct_from_execution(self):
        stats = DailyStatistics()
        request = {'trace_id': 'trace-1', 'span_id': 'root', 'span_name': SESSION,
                   'parent_span_id': '', 'status_code': 'Ok',
                   'input_value': 'Load [skill demo-ingest] and follow its instructions.'}
        stats.observe_input(request)
        stats.observe_input({**request, 'span_id': 'model', 'span_name': MODEL, 'parent_span_id': 'root',
                             'input_value': 'Please load [skill DEMO-ingest]。'})
        stats.observe_input({**request, 'trace_id': 'quoted', 'input_value': '例如：Load [skill demo-ingest]'})
        stats.observe_input({**request, 'trace_id': 'child', 'parent_span_id': 'root'})
        stats.observe_input({**request, 'trace_id': 'tool-only', 'span_name': 'mobile_work.tool.skill',
                             'input_value': '{"name":"different-skill"}'})
        items = {(row['group'], row['item']): row['count'] for row in stats.report('20261125')['rows']}
        self.assertEqual(items['提示词指定的 Skill', '明确指定 Skill 的链路数'], 1)
        self.assertEqual(items['各 Skill 被指定的链路数', 'demo-ingest'], 1)
        self.assertEqual(items['各 Skill 调用观测数', 'different-skill'], 1)
        self.assertNotIn(('各 Skill 调用次数', 'demo-ingest'), items)

    def test_scope_deduplication_and_optional_dimensions(self):
        stats = DailyStatistics()
        root = {'trace_id': 'task', 'span_id': 'root', 'span_name': SESSION,
                'parent_span_id': '', 'status_code': 'Ok', 'trace_root_span_name': SESSION,
                'input_value': '总结 [附件文件:报告.PDF] [附件文件:图片.jpeg]'}
        for _ in range(2):
            stats.observe_input(root)
        skill = {**root, 'span_id': 'tool', 'span_name': 'mobile_work.tool.skill',
                 'input_value': '{"name":"quick-notes"}'}
        stats.observe_input(skill)
        stats.observe_input({**root, 'span_id': 'model', 'span_name': MODEL,
                             MODEL_FIELDS[0]: 'auto', 'input_value': '[附件文件:历史数据.csv]'})
        tool_error = {**skill, 'root_span_name': SESSION, 'root_status': 'Error',
                      'start_time': '2026-11-24 23:59:00', 'status_message': '',
                      'input_value': '', 'attr.error.type': 'TimeoutError'}
        stats.observe_error(tool_error)
        stats.observe_error({**tool_error, 'attr.error.type': ''})
        stats.observe_error({**tool_error, 'trace_id': 'gateway', 'span_id': 'auth',
                             'span_name': 'mobile_work.yunxi.auth.userinfo',
                             'root_span_name': 'mobile_work.yunxi.auth.userinfo',
                             'trace_root_span_name': '', 'start_time': 'bad stamp',
                             'status_message': 'ContextOverflowError: budget'})
        stats.observe_error({**tool_error, 'span_id': ''})

        rows = {(row['group'], row['item']): row['count']
                for row in stats.report('20261125')['rows']}
        self.assertEqual(rows['数据范围', '错误表原始记录'], 4)
        self.assertEqual(rows['数据范围', '错误表可识别步骤'], 2)
        self.assertEqual(rows['数据范围', '错误表重复记录'], 1)
        self.assertEqual(rows['数据范围', '错误表缺少关联编号的记录'], 1)
        self.assertEqual(rows['会话根状态', 'Ok 和 Error 冲突'], 1)
        self.assertEqual(rows['会话根状态', '可观察的会话链路'], 1)
        self.assertEqual(rows['错误类型', 'TimeoutError'], 1)
        self.assertEqual(rows['错误类型', '上下文超限'], 1)
        self.assertEqual(rows['报错范围', '非会话链路'], 1)
        self.assertEqual(rows['报错时段', '2026-11-24 23:00'], 1)
        self.assertEqual(rows['报错时段', '时间缺失或格式无效'], 1)
        self.assertEqual(rows['各 Skill 调用观测数', 'quick-notes'], 1)
        self.assertEqual(rows['附件扩展名', 'pdf'], 1)
        self.assertEqual(rows['附件扩展名', 'jpg'], 1)
        self.assertNotIn(('附件扩展名', 'csv'), rows)
        self.assertEqual(rows['引擎记录模型名', 'auto'], 1)
        self.assertFalse(any(group == '路由记录模型名' for group, _ in rows))

    def test_call_ids_merge_distinct_spans_and_missing_names(self):
        stats = DailyStatistics()
        error = {'trace_id': 'trace', 'span_id': 'span-end', 'span_name': 'mobile_work.tool.read',
                 'root_status': 'Error', 'attr.tool.id': 'tool-1'}
        stats.observe_error(error)
        stats.observe_error({**error, 'span_id': 'span-abort'})
        stats.observe_input({**error, 'attr.tool.id': '', 'status_code': 'Ok'})
        stats.observe_input({**error, 'span_id': 'span-other', 'attr.tool.id': '', 'status_code': 'Ok',
                             'attr.tool.success': 'false'})
        model = {**error, 'span_name': MODEL, 'span_id': 'model-1', 'status_code': 'Ok',
                 'attr.input.x_model_call_id': 'call-1', 'input_value': '请总结工单', MODEL_FIELDS[0]: 'demo'}
        stats.observe_input(model)
        stats.observe_error({**model, 'span_id': 'model-1-error'})
        stats.observe_input({**model, 'span_id': 'model-2', 'attr.input.x_model_call_id': 'call-2',
                             MODEL_FIELDS[0]: ''})
        report = stats.report('20261125')
        rows = {(row['group'], row['item']): (row['count'], row['unit']) for row in report['rows']}
        self.assertEqual(rows['工具调用', '工具调用观测数'], (2, '个'))
        self.assertEqual(rows['各工具失败观测数', 'read'], (2, '个'))
        self.assertEqual(rows['数据范围', '错误表可识别步骤'], (3, '个'))
        self.assertEqual(rows['模型调用', '引擎模型调用次数'], (2, '次'))
        self.assertEqual(rows['模型调用', '引擎模型调用失败次数'], (1, '次'))
        self.assertEqual(rows['引擎记录模型名', '未记录（调用缺少引擎记录模型名）'], (1, '次'))
        self.assertNotIn(('引擎记录模型名', '未记录'), rows)


if __name__ == '__main__':
    unittest.main()
