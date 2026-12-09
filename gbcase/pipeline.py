import csv
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .statistics import DailyStatistics, ERROR_FIELDS, INPUT_FIELDS


csv.field_size_limit(2**31-1)
OUTPUT_FIELDS = (
    'parent_span_id', 'span_name', 'status_code', 'trace_root_span_name', 'attr.input.x_msg_id',
    'attr.llm.finish_reason', 'attr.output.value', 'status_message', 'service_stats_json',
    'duration_ms', 'trace_duration_ms', 'res.app.version', 'res.os.type',
)
# Raw input columns carried into rehearsal cases for the case workbook's source-field block.
CASE_FIELDS = (*OUTPUT_FIELDS, 'attr.model', 'service_name', 'attr.error',
               'res.host.arch', 'res.service.version', 'res.user.name')


def explain_rule(rule):
    return {'rule_id': rule.id, 'action': rule.action, 'direction': rule.direction,
            'grade': rule.grade, 'reason': rule.reason, 'issue': rule.issue,
            'review_question': rule.review_question}


def csv_rows(path, required, optional=()):
    with path.open(encoding='utf-8-sig',newline='') as file:
        reader=csv.reader(file,strict=True)
        headers=next(reader,[])
        positions={name:i for i,name in enumerate(headers)}
        missing=set(required)-positions.keys()
        if missing or len(headers)!=len(positions):
            raise ValueError(f'{path} 缺列或存在重复列：{sorted(missing)}')
        fields=[(name,positions[name]) for name in set(required)|set(optional) if name in positions]
        for record,values in enumerate(reader,2):
            if len(values)!=len(headers):
                raise ValueError(f'{path} 第 {record} 条记录的列数与表头不一致')
            yield record,{name:values[index] for name,index in fields}


def setup_index(db):
    db.executescript('''
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA cache_size=-8192;
        CREATE TABLE anchor (
            trace TEXT PRIMARY KEY, signature BLOB NOT NULL,
            message TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE candidate (
            trace TEXT PRIMARY KEY, weight INTEGER NOT NULL, stamp TEXT NOT NULL,
            record INTEGER NOT NULL, payload TEXT NOT NULL
        );
    ''')


def index_anchor(db,row):
    data=(row['session_id']+'\0'+row['input_body']).encode('utf-8')
    signature=hashlib.blake2b(data,digest_size=16).digest()
    db.execute('''INSERT INTO anchor VALUES (?, ?, ?, 0)
        ON CONFLICT(trace) DO UPDATE SET
            conflict=anchor.conflict OR anchor.signature<>excluded.signature
                OR (anchor.message<>'' AND excluded.message<>'' AND anchor.message<>excluded.message),
            message=CASE WHEN anchor.message='' THEN excluded.message ELSE anchor.message END''',
        (row['trace_id'],signature,row['attr.input.x_msg_id']))


def keep_candidate(db,row,rule,day,number,guard_fields):
    item={'batch_date':day,'source_record':number,'source_file':'input_values1.csv',
          'trace_id':row['trace_id'],'session_id':row['session_id'],'span_id':row['span_id'],
          'start_time':row['start_time'],'input_value':row['input_value'],
          'priority':rule.priority, **explain_rule(rule),
          **{key:row[key] for key in OUTPUT_FIELDS if key in row}}
    # Carry optional rule fields through enrichment without re-reading the input.
    item['_condition_values']={key:row[key] for key in guard_fields if key in row and key!='input_value'}
    db.execute('''INSERT INTO candidate VALUES (?,?,?,?,?) ON CONFLICT(trace) DO UPDATE SET
        weight=excluded.weight,stamp=excluded.stamp,record=excluded.record,payload=excluded.payload
        WHERE (excluded.weight,excluded.stamp,excluded.record)>(candidate.weight,candidate.stamp,candidate.record)''',
        (row['trace_id'],rule.priority,row['start_time'],number,json.dumps(item,ensure_ascii=False)))


def collect_error_evidence(error, number, trace, seen, samples):
    span_id = error.get('span_id', '').strip()
    if not span_id or span_id in seen[trace]:
        return
    seen[trace].add(span_id)
    entries = samples[trace]
    step = error.get('span_name', '')
    root = error.get('root_span_name', '')
    is_root = bool(root) and step == root and error.get('parent_span_id') == ''
    if len(entries) == 3 and not is_root:
        return
    detail = {key: error.get(key, '') for key in ('span_id', 'span_name', 'parent_span_id',
              'service_name', 'root_span_name', 'root_status', 'attr.error.type', 'start_time', 'duration_ms')}
    detail.update(source_record=number, status_message=error.get('status_message', '')[:600])
    if is_root:
        entries.insert(0, detail)
        del entries[3:]
    else:
        entries.append(detail)


def run_day(input_dir, output_dir, day, book):
    counts=Counter()
    hits=Counter()
    statistics = DailyStatistics()
    output_dir.mkdir(parents=True,exist_ok=False)
    with TemporaryDirectory(prefix='gbcase-') as temp, closing(sqlite3.connect(Path(temp)/'index.sqlite3')) as db:
        setup_index(db)
        for number,row in csv_rows(input_dir/'input_values1.csv', book.required_input,
                                  {*OUTPUT_FIELDS, *INPUT_FIELDS}):
            counts['input_rows']+=1
            statistics.observe_input(row)
            row['trace_id']=row['trace_id'].strip()
            if not row['trace_id']:
                counts['no_trace']+=1
                continue
            row['input_body']=book.clean_input(row['input_value'])
            if row['span_name'] in book.anchor_spans and row['input_body']:
                index_anchor(db,row)
            options=book.candidates(row['span_name'],row['status_code'])
            rule=book.match(row,options)
            if rule is None:
                counts['no_rule']+=1
                continue
            hits[rule.id]+=1
            if rule.action=='drop':
                counts['filtered']+=1
                continue
            keep_candidate(db,row,rule,day,number,book.guard_fields)
        db.commit()

        selected={row[0] for row in db.execute('SELECT trace FROM candidate')}
        statuses=defaultdict(set)
        seen_errors = defaultdict(set)
        error_samples = defaultdict(list)
        for number,error in csv_rows(input_dir/'error_spans.csv', {'trace_id','root_status'},
                                     ERROR_FIELDS | {'service_name', 'duration_ms'}):
            counts['error_rows']+=1
            statistics.observe_error(error)
            trace=error['trace_id']
            if trace in selected or (trace!=trace.strip() and trace.strip() in selected):
                trace = trace.strip()
                statuses[trace].add(error['root_status'].strip())
                collect_error_evidence(error, number, trace, seen_errors, error_samples)

        with (output_dir/'cases.jsonl').open('w',encoding='utf-8',newline='\n') as cases, \
             (output_dir/'llm_queue.jsonl').open('w',encoding='utf-8',newline='\n') as llm, \
             (output_dir/'evidence_queue.jsonl').open('w',encoding='utf-8',newline='\n') as evidence:
            files={'graded':cases,'model_review':llm,'local_review':evidence}
            query='''SELECT c.trace,c.payload,COALESCE(a.conflict,0) FROM candidate c
                     LEFT JOIN anchor a USING(trace) ORDER BY c.weight DESC,c.record'''
            for trace,payload,conflict in db.execute(query):
                item=json.loads(payload)
                root_statuses=sorted(statuses[trace])
                values={**item.pop('_condition_values'),'root_statuses':root_statuses,'input_value':item['input_value'],
                        'input_conflict':bool(conflict),'direction':item['direction'],'action':item['action']}
                guard=book.match(values,book.guards)
                if guard:
                    hits[guard.id]+=1
                    item.update(prior_rule_id=item['rule_id'], **explain_rule(guard))
                counts[item['action']]+=1
                if item['action']=='drop':
                    continue
                item.update(rule_version=book.version,root_statuses=root_statuses,decision_source='字段规则',
                            related_error_count=len(seen_errors.get(trace, ())),
                            related_errors=error_samples.get(trace, []))
                write_line(files[item['action']],item)
                if item['grade']:
                    counts[item['grade']]+=1

    stats_path = output_dir / 'daily_stats.json'
    stats_path.write_text(json.dumps(statistics.report(day), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'date':day,'rule_version':book.version,'counts':dict(counts),'rule_hits':dict(hits)}


def write_line(handle,value):
    handle.write(json.dumps(value,ensure_ascii=False)+'\n')


def read_jsonl(filename):
    with filename.open(encoding='utf-8') as file:
        for line in file:
            if line.strip():
                yield json.loads(line)
