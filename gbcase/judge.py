"""Ask the configured model whether a prompt is a task of its own."""
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

RUBRIC = (
    '你是任务质检员。对每条用户输入，判断它【脱离上下文】时本身是否是一个完整、可执行的任务或可回答的问题。分三类：\n'
    'complete——本身有明确目标或问题，独立可理解，允许简短，例如「今天北京天气」「查一下token相关的邮件」「介绍strata」；\n'
    'incomplete——只有续接、确认、应答或指代，例如「继续」「恢复了吗」「再运行一次」「再高级一点」「按上一版改」'
    '「A+B+C都做」「可以了」，离开上文不知道要做什么；\n'
    'not_question——不是任务也不是问题，例如乱码、数字串、无意义的词、纯符号、残缺片段。\n'
    '判定只看输入本身，不要替用户补全意图；只有原句已经说清要做什么才算 complete。\n'
    '只输出 JSON，不要任何解释：'
    '{"results":[{"id":"0","kind":"complete","reason":"不超过20字"}]}\n'
    '必须覆盖全部输入，kind 只能是 complete、incomplete、not_question。'
)
KINDS = ('complete', 'incomplete', 'not_question')
THINK = re.compile(r'[\s\S]*</think>')
# Constrained decoding keeps the reply inside this shape. Without it the model spends its whole
# budget on visible reasoning and the verdicts never arrive.
SCHEMA = {
    'type': 'object',
    'properties': {'results': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'string'},
                       'kind': {'type': 'string', 'enum': list(KINDS)},
                       'reason': {'type': 'string'}},
        'required': ['id', 'kind', 'reason']}}},
    'required': ['results'],
}


def parse(content, expected):
    """Read the verdicts out of a reply that may carry reasoning before the JSON."""
    cut = content.rfind('</think>')
    if cut >= 0:
        content = content[cut + len('</think>'):]
    start, end = content.find('{'), content.rfind('}')
    if start < 0 or end <= start:
        raise ValueError('返回中没有 JSON')
    data = json.loads(content[start:end + 1])
    results = data.get('results')
    if not isinstance(results, list):
        raise ValueError('返回缺少 results')
    found = {}
    for item in results:
        if isinstance(item, dict) and str(item.get('id')) in expected and item.get('kind') in KINDS:
            found[str(item['id'])] = (item['kind'], str(item.get('reason') or '').strip()[:60])
    if set(found) != expected:
        raise ValueError('返回记录 ID 不一致')
    return found


class Judge:
    """Batched, cached, bounded-concurrency prompt completeness check."""

    def __init__(self, config, cache_path=None):
        self.url = str(config['base_url']).rstrip('/')
        self.key = str(config['api_key'])
        self.model = str(config['model'])
        self.timeout = int(config.get('timeout_seconds', 90))
        self.size = int(config.get('batch_size', 16))
        self.workers = int(config.get('workers', 6))
        self.max_tokens = int(config.get('max_tokens', 1600))
        self.attempts = int(config.get('attempts', 2))
        self.cache_path = cache_path
        self.cache = {}
        self.stats = Counter()
        if cache_path and cache_path.exists():
            for line in cache_path.read_text(encoding='utf-8').splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get('kind') in KINDS and isinstance(item.get('key'), str):
                    self.cache[item['key']] = (item['kind'], item.get('reason', ''))

    def _post(self, records):
        # Every verdict needs its own short JSON object, so the budget has to grow with the batch.
        budget = min(self.max_tokens, 150 * len(records) + 400)
        body = {
            'model': self.model, 'temperature': 0, 'max_tokens': budget,
            'messages': [{'role': 'system', 'content': RUBRIC},
                         {'role': 'user', 'content': json.dumps({'records': records}, ensure_ascii=False)}],
            'chat_template_kwargs': {'enable_thinking': False},
            'response_format': {'type': 'json_schema', 'json_schema': {'name': 'verdicts', 'schema': SCHEMA}},
        }
        request = urllib.request.Request(
            self.url + '/chat/completions', json.dumps(body, ensure_ascii=False).encode('utf-8'),
            headers={'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = json.load(response)
        return payload['choices'][0]['message']['content']

    def _run(self, batch):
        """Judge one batch; raise when the reply stays unusable after the retries."""
        records = [{'id': key, 'prompt': text} for key, text in batch]
        expected = {key for key, _ in batch}
        failure = '无返回'
        for _ in range(self.attempts):
            try:
                return parse(self._post(records), expected)
            except urllib.error.HTTPError as error:
                if error.code in (401, 403):
                    raise ValueError(f'模型鉴权失败 HTTP {error.code}')
                failure = f'HTTP {error.code}'
            except (ValueError, KeyError, IndexError, TypeError, TimeoutError, urllib.error.URLError) as error:
                failure = type(error).__name__
        raise ValueError(failure)

    def _attempt(self, batch):
        """Return the verdicts, or None so the caller can retry the batch in smaller pieces."""
        try:
            return self._run(batch)
        except ValueError:
            return None

    def verdicts(self, pending):
        """pending: list of (key, text). Returns key -> (kind, reason)."""
        results, todo = {}, []
        for key, text in pending:
            hit = self.cache.get(key)
            if hit:
                results[key] = hit
                self.stats['cached'] += 1
            else:
                todo.append((key, text))
        self.stats['asked'] = len(todo)
        if not todo:
            return results
        waves = []
        stream = iter(todo)
        while (group := list(islice(stream, self.size))):
            waves.append(group)
        # Each failed batch is split in half and retried together with the next wave, so the
        # fallback stays concurrent instead of turning into a serial walk over single items.
        total, done, started, next_note = len(todo), 0, time.time(), 20.0
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            while waves:
                retry = []
                for batch, found in zip(waves, pool.map(self._attempt, waves), strict=True):
                    if found is not None:
                        for key, _ in batch:
                            results[key] = found[key]
                            self.stats[found[key][0]] += 1
                        done += len(batch)
                    elif len(batch) > 1:
                        self.stats['split'] += 1
                        middle = len(batch) // 2
                        retry += [batch[:middle], batch[middle:]]
                    else:
                        self.stats['failed'] += 1
                        done += 1
                    waited = time.time() - started
                    if total and waited >= next_note:
                        if done:
                            rate = done / waited
                            print(f'[判定] {done}/{total} 条 ({done * 100 // total}%) '
                                  f'{rate:.1f} 条/秒 剩余约 {(total - done) / rate / 60:.1f} 分钟', flush=True)
                        next_note = waited + 20
                waves = retry
            print(f'[判定] 完成 {done}/{total} 条，用时 {time.time()-started:.0f}s', flush=True)
        self.cache.update(results)
        return results

    def save_cache(self):
        if not self.cache_path:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        known = set()
        if self.cache_path.exists():
            for line in self.cache_path.read_text(encoding='utf-8').splitlines():
                try:
                    known.add(json.loads(line)['key'])
                except (ValueError, KeyError):
                    continue
        with self.cache_path.open('a', encoding='utf-8', newline='\n') as stream:
            for key, (kind, reason) in self.cache.items():
                if key not in known:
                    stream.write(json.dumps({'key': key, 'kind': kind, 'reason': reason}, ensure_ascii=False) + '\n')


def switch(mode, config):
    """Decide whether to call the model this run.

    `on` forces it on, `off` forces it off, `auto` follows `judge.enabled` in
    rules.json so a config file alone can turn the check off without extra flags.
    """
    if mode == 'off':
        return False
    if mode == 'on':
        return True
    return bool(config) and config.get('enabled', True) is not False


def from_config(config, cache_path=None):
    """Model settings come from rules.json, overridable by MW_JUDGE_* variables."""
    merged = dict(config or {})
    for field, name in (('base_url', 'MW_JUDGE_BASE_URL'), ('api_key', 'MW_JUDGE_API_KEY'),
                        ('model', 'MW_JUDGE_MODEL')):
        if os.getenv(name):
            merged[field] = os.environ[name]
    if not all(merged.get(field) for field in ('base_url', 'api_key', 'model')):
        raise ValueError('模型判定缺少 base_url、api_key、model：'
                         '请配置 rules.json 的 judge 段或 MW_JUDGE_* 环境变量；不判定请加 --judge off')
    return Judge(merged, cache_path)
