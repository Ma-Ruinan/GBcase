import unittest

from gbcase.statistics import DailyStatistics, ERROR_FIELDS, MODEL, MODEL_FIELDS, SESSION


class DailyStatisticsTests(unittest.TestCase):
    def test_scope_deduplication_and_optional_dimensions(self):
        stats = DailyStatistics()
        stats.input_columns.update(MODEL_FIELDS[:1])
        stats.error_columns.update(ERROR_FIELDS - {MODEL_FIELDS[1], MODEL_FIELDS[2]})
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
        self.assertEqual(rows['数据范围', '错误表缺少关联编号'], 1)
        self.assertEqual(rows['会话根状态', 'Ok 和 Error 冲突'], 1)
        self.assertEqual(rows['会话根状态', '可观察的会话链路'], 1)
        self.assertEqual(rows['错误类型', 'TimeoutError'], 1)
        self.assertEqual(rows['错误类型', '上下文超限'], 1)
        self.assertEqual(rows['报错范围', '非会话链路'], 1)
        self.assertEqual(rows['报错时段', '2026-11-24 23:00'], 1)
        self.assertEqual(rows['报错时段', '时间缺失或格式无效'], 1)
        self.assertEqual(rows['Skill 名称', 'quick-notes'], 1)
        self.assertEqual(rows['附件扩展名', 'pdf'], 1)
        self.assertEqual(rows['附件扩展名', 'jpg'], 1)
        self.assertNotIn(('附件扩展名', 'csv'), rows)
        self.assertEqual(rows['引擎记录模型名', 'auto'], 1)
        self.assertIsNone(rows['路由记录模型名', '未统计'])


if __name__ == '__main__':
    unittest.main()
