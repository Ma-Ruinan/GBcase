#!/usr/bin/env python
"""用两张表直接跑案例筛选。

    python run.py --input_file input_values.csv --error_file error_spans.csv

默认输出全部定级案例并生成四页 Excel。输出目录不指定时，按输入文件名加时间戳
放在 output 下。批次日期不指定时，从输入表的 start_time 推断。
"""

import argparse
import csv
import json
import re
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_RULES = ROOT / 'rules' / 'rules.json'
DEFAULT_OUTPUT_ROOT = ROOT / 'output'


class RunError(Exception):
    """可预期的运行失败，由 main 转成退出码，不用 sys.exit。"""


class Tick:
    """解析阶段的长循环只回报少量进度，否则几百万行的读取看起来像卡死。"""

    def __init__(self, seconds=10):
        self.seconds = seconds
        self.stage = None
        self.mark = time.perf_counter()

    def __call__(self, stage, count):
        now = time.perf_counter()
        if stage != self.stage:
            self.stage, self.mark = stage, now
            print(f'[{stage}] 开始', flush=True)
        elif now - self.mark >= self.seconds:
            self.mark = now
            print(f'[{stage}] 已读 {count:,} 行', flush=True)


def as_csv(path, workdir):
    """CSV 原样返回；工作簿转成临时 CSV 后再按同一路径读取。"""
    if path.suffix.lower() not in ('.xlsx', '.xlsm'):
        return path
    import openpyxl

    target = workdir / f'{path.stem}.csv'
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book.active
        with target.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.writer(handle)
            for row in sheet.iter_rows(values_only=True):
                writer.writerow(['' if value is None else value for value in row])
    finally:
        book.close()
    return target


def guess_day(path, column='start_time'):
    """按输入表里的开始日期推断批次标记，取其中最新的一天，并返回覆盖到的全部日期。"""
    days = Counter()
    with path.open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.reader(handle)
        headers = next(reader, [])
        if column not in headers:
            raise RunError(f'输入表缺少 {column} 列，请用 --day 指定批次日期')
        index = headers.index(column)
        for values in reader:
            if len(values) > index:
                stamp = str(values[index]).strip()
                if len(stamp) >= 10 and stamp[4] == '-' and stamp[7] == '-':
                    days[stamp[:10]] += 1
    if not days:
        raise RunError('输入表的 start_time 没有可用日期，请用 --day 指定批次日期')
    covered = sorted(days)
    return covered[-1].replace('-', ''), covered


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python run.py',
        description='用输入表和错误表筛选 Good Case 与 Bad Case，导出四页 Excel')
    parser.add_argument('--input_file', type=Path, required=True, help='输入表，CSV 或 XLSX')
    parser.add_argument('--error_file', type=Path, required=True, help='错误表，CSV 或 XLSX')
    parser.add_argument('--out', type=Path, help='输出目录，默认 output/<输入文件名>_<时间戳>')
    parser.add_argument('--rules', type=Path, default=DEFAULT_RULES, help='规则库，默认 rules/rules.json')
    parser.add_argument('--day', help='批次日期 YYYYMMDD，默认从输入表推断')
    parser.add_argument('--judge', '--llm', dest='judge', choices=('auto', 'on', 'off'), default='auto',
                        help='模型判定开关：auto 跟随 rules.json 的 judge.enabled，on 强制开启，off 强制关闭')
    parser.add_argument('--judge-cache', type=Path, help='判定缓存，默认放在输出目录旁')
    parser.add_argument('--judge-limit', type=int, default=0, help='最多判定多少条候选，0 表示全部')
    parser.add_argument('--no-judge', action='store_true', help='等同 --judge off，保留旧写法')
    parser.add_argument('--sample', action='store_true', help='按可见特征分组取样，默认输出全部案例')
    parser.add_argument('--no-xlsx', action='store_true', help='只写 CSV 和 JSON，不生成 Excel')
    return parser


def run(args):
    for path in (args.input_file, args.error_file):
        if not path.is_file():
            raise RunError(f'找不到文件：{path}')
    if args.day and not re.fullmatch(r'\d{8}', args.day):
        raise RunError('--day 须为 YYYYMMDD')
    if args.judge_limit < 0:
        raise RunError('--judge-limit 不能小于 0')

    from gbcase.rules import RuleBook

    book = RuleBook(args.rules)
    if book.observation is None:
        raise RunError('规则库缺少 observation 段')

    out = args.out or DEFAULT_OUTPUT_ROOT / f'{args.input_file.stem}_{time.strftime("%Y%m%d-%H%M%S")}'
    if out.exists() and any(out.iterdir()):
        raise RunError(f'输出目录非空，请换一个：{out}')
    out.mkdir(parents=True, exist_ok=True)

    from gbcase.trial import run_trial

    with tempfile.TemporaryDirectory(dir=out, prefix='.input-') as work:
        workdir = Path(work)
        input_path = as_csv(args.input_file, workdir)
        error_path = as_csv(args.error_file, workdir)
        if args.day:
            day = args.day
        else:
            day, covered = guess_day(input_path)
            if len(covered) > 1:
                print(f'输入表覆盖 {covered[0]} 至 {covered[-1]}，批次标记取最新一天 {day}；'
                      f'需要换标记请用 --day', flush=True)
        print(f'批次 {day}；输入表 {args.input_file.name}；错误表 {args.error_file.name}', flush=True)

        judge = None
        mode = args.judge
        if args.no_judge:
            if mode == 'on':
                raise RunError('--no-judge 与 --judge on 冲突，只保留一个')
            mode = 'off'
        from gbcase.judge import from_config, switch

        if switch(mode, book.judge):
            judge = from_config(book.judge, args.judge_cache or out.parent / '.judge-cache.jsonl')
            print(f'提示词判定模型：{judge.model} @ {judge.url}（--judge {mode}）', flush=True)
        else:
            why = '命令行 --judge off' if mode == 'off' else 'rules.json 的 judge.enabled 为 false 或没有 judge 段'
            print(f'提示词判定：已关闭（{why}）', flush=True)

        staging = workdir / day
        result = run_trial(None, staging, day, book, {}, None, not args.sample, judge, args.judge_limit,
                           input_file=input_path, error_file=error_path, progress=Tick(), judge_mode=mode)
        target = out / day
        if target.exists():
            raise RunError(f'结果目录已存在：{target}')
        staging.rename(target)

    print(json.dumps(result, ensure_ascii=False), flush=True)
    if not args.no_xlsx:
        try:
            from gbcase.excel import export_xlsx
        except ImportError as error:
            print(f'[Excel] 已跳过：{error}', flush=True)
            print(f'[Excel] 结果已写入 {out}；装好 openpyxl 后补导：'
                  f'python -m gbcase export --out "{out}" --dates {day}', flush=True)
        else:
            print('[Excel] 生成中…', flush=True)
            print(export_xlsx(out, [day], book), flush=True)
    return 0


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return int(stop.code or 0)
    try:
        return run(args)
    except KeyboardInterrupt:
        print('已中断', flush=True)
        return 130
    except (RunError, OSError, ValueError, KeyError, TypeError, ImportError) as error:
        print(f'运行失败：{error}', flush=True)
        return 1


if __name__ == '__main__':
    # 退出码要能被 cmd、CI 读到；被当成模块 import 时这段不执行，不会杀掉宿主进程。
    EXIT_CODE = main()
    raise SystemExit(EXIT_CODE)
