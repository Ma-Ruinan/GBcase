"""融合自 Case-Cluster 的聚类选样，确认能在本项目的记录结构上跑通。"""

import unittest

from gbcase.cluster import OTHER, select_cases


def record(number, prompt, grade='G1', error='', issue='', rule='OBS-G1-STEPS', session=None):
    """按 representative.rows() 的字段形状构造一条案例记录。"""
    return {
        'row': number, 'no': number, 'grade': grade, 'trace': f'trace-{number}',
        'preview': prompt[:720], 'tail': prompt[-160:] if len(prompt) > 720 else None,
        'rawn': len(prompt), 'mobile': {'SpanCount': 4}, 'raw_prompt_match': True,
        'user': f'user-{number}', 'sess': session or f'session-{number}',
        'issue': issue, 'rule': rule, 'model': 'jt236b', 'error': error,
    }


class ClusterTests(unittest.TestCase):
    def test_good_side_keeps_requested_count_and_returns_source_rows(self):
        prompts = [
            '把这份区县经营明细按金额汇总成一张表',
            '给客户起草一封回复邮件，说明交付时间',
            '把这批工单导出为 Excel 并统计每天的数量',
            '整理会议纪要，提炼成三条结论',
            '写一个脚本批量重命名下载目录里的文件',
            '查一下明天北京的天气',
        ]
        records = [record(i, prompt, grade='G1' if i % 2 else 'G2') for i, prompt in enumerate(prompts, 1)]
        chosen, pool, kept = select_cases(records, 2, 'Good Case')
        self.assertEqual(len(chosen), 2)
        self.assertEqual(len({row['row'] for row in chosen}), 2)
        self.assertTrue({row['row'] for row in chosen} <= {row['row'] for row in records})
        # Good 侧的 pool 按任务类型计数，代表数不超过源表总数。
        self.assertEqual(sum(pool.values()), len(records))
        self.assertEqual(sum(kept.values()), 2)

    def test_bad_side_splits_by_failure_then_task(self):
        records = [
            record(1, '统计这张工单表', grade='B5', error='Model not found: qwen-max', issue='指定模型无法解析'),
            record(2, '起草一封邮件', grade='B5', error='Model not found: qwen-max', issue='指定模型无法解析'),
            record(3, '渲染这段视频', grade='B5', error='Model not found: kling-v2', issue='指定模型无法解析'),
            record(4, '查询下季度订单', grade='B2', error='HTTP 502 Bad Gateway', issue='网关故障'),
        ]
        chosen, pool, _ = select_cases(records, 2, 'Bad Case')
        self.assertEqual(len(chosen), 2)
        self.assertEqual(len({row['row'] for row in chosen}), 2)
        # 故障类别数多于名额时，代表应覆盖不同类别。
        self.assertGreaterEqual(len(pool), 2)
        self.assertTrue(all(row['fault'] for row in chosen))

    def test_limit_over_sheet_size_is_rejected(self):
        records = [record(1, '把这份台账统计一下')]
        with self.assertRaises(ValueError):
            select_cases(records, 1, 'Good Case')

    def test_unmatched_prompt_falls_back_to_other(self):
        from gbcase.cluster import task_family

        self.assertEqual(task_family('今天心情不错', ''), OTHER)


if __name__ == '__main__':
    unittest.main()
