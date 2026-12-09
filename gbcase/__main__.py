import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .pipeline import run_day
from .rules import RuleBook


DEFAULT_RULES=Path(__file__).resolve().parent.parent/'rules'/'rules.json'


def date_list(parser,days):
    if len(set(days))!=len(days) or any(not re.fullmatch(r'\d{8}',day) for day in days):
        parser.error('日期须为不重复的 YYYYMMDD')
    for day in days:
        try:
            datetime.strptime(day, '%Y%m%d')
        except ValueError:
            parser.error(f'无效日期：{day}')


def input_directory(root, day):
    source = root / day
    if not (source / 'input_values1.csv').exists() and (source / day).is_dir():
        return source / day
    return source


def main(argv=None):
    parser=argparse.ArgumentParser(prog='python -m gbcase',description='MobileWork 日批案例筛选')
    parser.add_argument('--rules',type=Path,default=DEFAULT_RULES)
    actions=parser.add_subparsers(dest='command',required=True)
    actions.add_parser('validate',help='检查规则库语法')
    run=actions.add_parser('run',help='流式初筛指定日期')
    run.add_argument('--data-root',type=Path,required=True)
    run.add_argument('--out',type=Path,required=True)
    run.add_argument('--dates',nargs='+',required=True)
    run.add_argument('--llm-limit',type=int,default=0,help='每天允许发送的最多条数，0 表示关闭')
    run.add_argument('--review-prompt',type=Path)
    run.add_argument('--xlsx',action='store_true',help='另生成四页 Excel（需要 openpyxl）')
    export=actions.add_parser('export',help='从已完成的结果目录生成 Excel')
    export.add_argument('--out',type=Path,required=True)
    export.add_argument('--dates',nargs='+',required=True)
    trial=actions.add_parser('trial',help='离线演练故障类型和影响程度的新口径')
    trial.add_argument('--data-root',type=Path,required=True)
    trial.add_argument('--out',type=Path,required=True)
    trial.add_argument('--dates',nargs='+',required=True)
    trial.add_argument('--baseline',type=Path,help='可选的旧版运行结果目录')
    trial.add_argument('--reviews',type=Path,help='可选的本地已复核 G1 JSONL 文件')
    trial.add_argument('--all-cases',action='store_true',help='输出全部定级案例，不按分组取样')
    trial.add_argument('--judge','--llm',dest='judge',choices=('auto','on','off'),default='auto',
                       help='模型判定开关：auto 跟随 rules.json 的 judge.enabled，on 强制开启，off 强制关闭')
    trial.add_argument('--judge-limit',type=int,default=0,help='最多判定多少条候选提示词，0 表示全部')
    trial.add_argument('--judge-cache',type=Path,help='判定缓存文件，默认放在输出目录的同级')
    trial.add_argument('--no-judge',action='store_true',help='等同 --judge off，保留旧写法')
    trial.add_argument('--xlsx',action='store_true',help='生成演练汇总和案例工作簿（需要 openpyxl）')
    args=parser.parse_args(argv)
    try:
        book=RuleBook(args.rules)
        if args.command=='validate':
            print(f'规则版本 {book.version}；初筛规则 {len(book.rules)} 条，关联规则 {len(book.guards)} 条')
            if book.observation:
                print(f'观察规则 {book.observation.version}；启用 {len(book.observation.rules)} 条')
            return
        date_list(parser,args.dates)
        if args.command=='export':
            from .excel import export_xlsx
            print(export_xlsx(args.out,args.dates,book))
            return
        if args.command=='trial':
            from .trial import load_reviews, run_trial

            if args.judge_limit<0:
                parser.error('--judge-limit 不能小于 0')
            reviews = load_reviews(args.reviews)
            if reviews.keys() - set(args.dates):
                raise ValueError('复核文件包含未指定的批次')
            args.out.mkdir(parents=True, exist_ok=True)
            if any((args.out/day).exists() for day in args.dates):
                raise ValueError('目标日期结果目录已存在，请用新的 --out 复跑，保留已有结果')
            judge=None
            mode=args.judge
            if args.no_judge:
                if mode=='on':
                    parser.error('--no-judge 与 --judge on 冲突，只保留一个')
                mode='off'
            from .judge import from_config, switch

            if switch(mode, book.judge):
                judge=from_config(book.judge, args.judge_cache or args.out.parent/'.judge-cache.jsonl')
                print(f'提示词判定模型：{judge.model} @ {judge.url}（--judge {mode}）',flush=True)
            else:
                why='命令行 --judge off' if mode=='off' else 'rules.json 的 judge.enabled 为 false 或没有 judge 段'
                print(f'提示词判定：已关闭（{why}）',flush=True)
            for day in args.dates:
                with TemporaryDirectory(dir=args.out, prefix='.trial-') as temporary:
                    staging = Path(temporary)/day
                    result = run_trial(input_directory(args.data_root, day), staging, day, book,
                                       reviews[day], args.baseline, args.all_cases, judge, args.judge_limit,
                                       judge_mode=mode)
                    staging.rename(args.out/day)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if args.xlsx:
                from .excel import export_xlsx

                print(export_xlsx(args.out,args.dates,book))
            return
        if args.llm_limit<0:
            parser.error('--llm-limit 不能小于 0')
        invoke=None
        if args.llm_limit:
            from .llm import from_environment, review_day
            invoke=from_environment(book.llm['timeout_seconds'])
            rubric=(args.review_prompt or args.rules.with_name('review.txt')).read_text(encoding='utf-8')
        args.out.mkdir(parents=True,exist_ok=True)
        if any((args.out/day).exists() for day in args.dates):
            raise ValueError('目标日期结果目录已存在，请用新的 --out 复跑，保留已有结果')
        for day in args.dates:
            start=time.perf_counter()
            with TemporaryDirectory(dir=args.out,prefix='.work-') as work:
                staging=Path(work)/day
                source = input_directory(args.data_root, day)
                summary=run_day(source,staging,day,book)
                summary['field_seconds']=round(time.perf_counter()-start,3)
                if invoke:
                    model_start=time.perf_counter()
                    summary['llm']=review_day(staging,book,rubric,invoke,args.llm_limit)
                    summary['llm_seconds']=round(time.perf_counter()-model_start,3)
                else:
                    summary['llm']={'sent':0,'graded':0}
                (staging/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
                staging.rename(args.out/day)
            print(json.dumps(summary,ensure_ascii=False),flush=True)
        if args.xlsx:
            from .excel import export_xlsx
            print(export_xlsx(args.out,args.dates,book))
    except (OSError,ValueError,KeyError,TypeError,ImportError) as error:
        parser.exit(1,f'运行失败：{error}\n')


if __name__=='__main__':
    main()
