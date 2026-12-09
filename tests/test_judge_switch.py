import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gbcase.judge import switch
from gbcase.rules import RuleBook

RULES = Path(__file__).resolve().parent.parent / 'rules' / 'rules.json'


class JudgeSwitchTests(unittest.TestCase):
    def test_command_line_wins_over_config(self):
        self.assertFalse(switch('off', {'enabled': True, 'base_url': 'u', 'api_key': 'k', 'model': 'm'}))
        self.assertTrue(switch('on', {'enabled': False, 'base_url': 'u', 'api_key': 'k', 'model': 'm'}))

    def test_auto_follows_config(self):
        self.assertTrue(switch('auto', {'enabled': True}))
        self.assertFalse(switch('auto', {'enabled': False}))
        # 没有 enabled 字段时按开启处理，兼容旧规则库。
        self.assertTrue(switch('auto', {'base_url': 'u', 'api_key': 'k', 'model': 'm'}))
        # 完全没有 judge 段就跳过模型。
        self.assertFalse(switch('auto', None))

    def test_rules_json_carries_the_switch(self):
        book = RuleBook(RULES)
        self.assertIsInstance(book.judge.get('enabled'), bool)
        self.assertTrue(switch('auto', book.judge))

    def test_enabled_must_be_boolean(self):
        raw = json.loads(RULES.read_text(encoding='utf-8'))
        raw['judge']['enabled'] = 'yes'
        with TemporaryDirectory() as work:
            path = Path(work) / 'rules.json'
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ValueError):
                RuleBook(path)


if __name__ == '__main__':
    unittest.main()
