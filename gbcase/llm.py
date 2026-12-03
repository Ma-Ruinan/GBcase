"""One bounded review pass. A failed request stays queued and is not retried."""
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

from .pipeline import read_jsonl, write_line


def scrub(value):
    value=re.sub(r'(?i)\b(?:Bearer\s+)[A-Za-z0-9._~+/=-]{8,}','[授权信息]',value)
    value=re.sub(r'(?i)(?:api[_ -]?key|access[_ -]?token|secret|password|密码)\s*[:=]\s*["\']?[A-Za-z0-9._~+/=-]{6,}','[凭据]',value)
    value=re.sub(r'https?://[^\s，。<>"\']+','[链接]',value)
    value=re.sub(r'[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}','[邮箱]',value)
    value=re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)','[手机号]',value)
    value=re.sub(r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)','[地址]',value)
    return re.sub(r'\b(?:ses|msg)_[A-Za-z0-9_-]{8,}\b','[记录编号]',value)


def api_reviews(url,key,model,timeout):
    def invoke(rubric, records):
        body={'model':model,'temperature':0,'stream':False,'max_tokens':2000,
              'messages':[{'role':'system','content':rubric},
                          {'role':'user','content':json.dumps({'records':records},ensure_ascii=False)}]}
        entries={'id':{'type':'string','enum':[record['id'] for record in records]},
                 'grade':{'type':'string','enum':['',*sorted({g for record in records for g in record['grades']})]},
                 'evidence':{'type':'string'},'reason':{'type':'string'},'issue':{'type':'string'}}
        body['response_format']={'type':'json_schema','json_schema':{'name':'gbcase_review','strict':True,
               'schema':{'type':'object','required':['results'],'additionalProperties':False,'properties':{
                   'results':{'type':'array','items':{'type':'object','properties':entries,
                               'required':list(entries),'additionalProperties':False}}}}}}
        body['chat_template_kwargs']={'enable_thinking':False}
        req=urllib.request.Request(url.rstrip('/')+'/chat/completions',
            json.dumps(body,ensure_ascii=False).encode('utf-8'),
            headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
        with urllib.request.urlopen(req,timeout=timeout) as response:
            choice=json.load(response)['choices'][0]
        if choice.get('finish_reason')=='length':
            raise ValueError('返回不完整')
        return json.loads(choice['message']['content'])['results']
    return invoke


def from_environment(timeout):
    required=('MW_REVIEW_BASE_URL','MW_REVIEW_API_KEY','MW_REVIEW_MODEL')
    if any(not os.getenv(name) for name in required):
        raise ValueError('启用 LLM 须设置 MW_REVIEW_BASE_URL、MW_REVIEW_API_KEY、MW_REVIEW_MODEL')
    endpoint=urlsplit(os.environ[required[0]])
    if endpoint.scheme not in {'http','https'} or not endpoint.hostname:
        raise ValueError('MW_REVIEW_BASE_URL 须为 HTTP 或 HTTPS 地址')
    return api_reviews(*(os.environ[name] for name in required),timeout)


def verify_batch(batch,rubric,invoke):
    try:
        raw=invoke(rubric,batch)
        expected={item['id'] for item in batch}
        results={item['id']:item for item in raw}
        if set(results)!=expected or len(raw)!=len(expected):
            return {},'返回记录 ID 不一致'
        return results,None
    except urllib.error.HTTPError as error:
        return {},f'HTTP {error.code}'
    except (ValueError,KeyError,TypeError,TimeoutError,urllib.error.URLError) as error:
        return {},type(error).__name__


def review_day(output_dir,book,rubric,invoke,daily_limit):
    queue=output_dir/'llm_queue.jsonl'
    queued=sum(1 for _ in read_jsonl(queue))
    budget=min(daily_limit,int(queued*book.llm['max_queue_fraction']))
    picked=[]
    oversized=0
    for ordinal,item in enumerate(read_jsonl(queue)):
        if len(picked)>=budget:
            break
        output=item.get('attr.output.value','')
        if not output.strip() or len(item['input_value'])>book.llm['max_input_chars'] or len(output)>book.llm['max_output_chars']:
            oversized+=1
            continue
        packet={'id':str(ordinal),'input_value':scrub(item['input_value']),
                'output_value':scrub(output),'grades':book.llm['allowed_grades'][item['direction']]}
        picked.append((ordinal,item,packet))

    processed={}
    size=book.llm['batch_size']
    items=iter(picked)
    batches=[]
    while (group:=list(islice(items,size))):
        batches.append([packet for _,_,packet in group])
    with ThreadPoolExecutor(max_workers=book.llm['workers']) as pool:
        responses=pool.map(lambda batch:verify_batch(batch,rubric,invoke),batches)
        for batch,(entries,error) in zip(batches,responses,strict=True):
            for packet in batch:
                processed[packet['id']]=(entries.get(packet['id']),error)

    selected={ordinal:(item,packet) for ordinal,item,packet in picked}
    accepted=0
    errors=0
    with (output_dir/'cases.jsonl').open('a',encoding='utf-8',newline='\n') as final, \
         (output_dir/'llm_remaining.jsonl').open('w',encoding='utf-8',newline='\n') as remain:
        for ordinal,item in enumerate(read_jsonl(queue)):
            if ordinal not in selected:
                write_line(remain,item)
                continue
            _,packet=selected[ordinal]
            result,error=processed[packet['id']]
            if error:
                errors+=1
                item['review_note']=error
                write_line(remain,item)
                continue
            grade=result.get('grade')
            evidence=result.get('evidence')
            reason=result.get('reason')
            if (isinstance(evidence,str) and 6<=len(evidence.strip())<=100 and isinstance(reason,str)
                    and reason.strip() and grade in packet['grades'] and evidence in packet['output_value']):
                accepted+=1
                item.update(grade=grade,action='graded',evidence=evidence,reason=reason,decision_source='字段初筛 + LLM复核')
                item['evidence_redacted'] = evidence not in item.get('attr.output.value', '')
                issue = result.get('issue')
                if isinstance(issue, str) and issue.strip():
                    item['issue'] = issue.strip()[:160]
                write_line(final,item)
            else:
                item['review_note']=reason if isinstance(reason,str) else '未取得可校验等级'
                write_line(remain,item)
    return {'queued':queued,'budget':budget,'sent':len(picked),'requests':len(batches),'graded':accepted,
            'request_error_cases':errors,'ineligible_encountered':oversized}
