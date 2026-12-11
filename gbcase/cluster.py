"""案例聚类与代表选题。

融合自 https://github.com/Ma-Ruinan/Case-Cluster 的
mobilework-case-representatives/scripts/cluster.py（commit 07969d5），算法原样保留：
先按任务类型（Good）或故障类别（Bad）分层，再用字符 n-gram 哈希向量配合加权 KMeans
分簇，每簇挑一条真实记录作为代表，优先覆盖不同任务、来源用户和会话。随机种子固定 1124。
"""

import collections as c
import math
import re
import unicodedata
from zlib import crc32

import numpy as np


def ascii_terms(terms):
    """Match Latin names next to Chinese text without matching longer identifiers."""
    return rf'(?<![a-z0-9_])(?:{terms})(?![a-z0-9_])'


TABLE_FORMAT = ascii_terms(r'xlsx?|excel|csv|tsv')
DOCUMENT_FORMAT = ascii_terms(r'docx?|word')
SLIDE_FORMAT = ascii_terms(r'pptx?|powerpoint')
FILE_FORMAT = ascii_terms(r'xlsx?|excel|csv|tsv|docx?|word|pdf|pptx?|powerpoint|png|jpe?g|txt|markdown')
COMMAND_NAME = ascii_terms(r'python(?:[23](?:\.\d+)*)?|powershell')
CLAUSE = r'[^，,。！？；;：:\n]'
CONVERT = (rf'(?:转成|转为|转换成|转换为|另存为)\s*(?:一个|一份|标准的)?\s*(?:{FILE_FORMAT}|(?:高清)?图片|纯文本)'
           rf'|{FILE_FORMAT}\s*转(?:换)?(?:成|为)?\s*{FILE_FORMAT}')

FAMILIES = [
    ('知识库与资料入库', rf'{ascii_terms("llmwiki")}|知识入库|(?<!无)知识库|知识检索|知识图谱|资料入库|知识沉淀'),
    ('邮件与消息', r'邮件|邮箱|收件箱|发件|回复函|企业微信|短信|飞书消息|智信消息|消息提醒'),
    ('办公系统与流程', r'工单|审批|公文|报账|报销|待办|打卡|OA门户|政企平台|业务系统|办公系统|办理|流程审批'),
    ('表格与数据分析', rf'{TABLE_FORMAT}|表格|表单|台账|报表|数据分析|数据清洗|数据统计|透视表|统计分析'),
    ('演示文稿与视觉内容', rf'{SLIDE_FORMAT}|幻灯片|演示文稿|课件|海报|生成图片|制作图片|绘制|视频|漫剧|动画|视觉设计'),
    ('文件管理与格式转换', rf'批量{CLAUSE}{{0,10}}(?:文件|重命名)|合并{CLAUSE}{{0,10}}{ascii_terms("pdf")}|{CONVERT}|格式转换|重命名|解压|压缩(?:包|文件|图片|视频)|移动文件|清理{CLAUSE}{{0,5}}磁盘|目录清理|本地打卡日志'),
    ('开发调试与系统运维', rf'代码|脚本|{COMMAND_NAME}|程序|开发|调试|安装|部署|运行环境|命令行|终端|接口|渲染|电脑|端口'),
    ('定时任务与工作流配置', r'(?:建立|新增|创建|设置|修改|优化|配置|删除|启动|暂停|管理).{0,14}(?:定时任务|自动化任务|自动化工作流|工作流|专家|技能|skill)|技能包|技能配置|自动化配置'),
    ('检索与资讯', r'检索|搜索|查找|查询|资讯|新闻|天气|舆情|热点|市场情报|监测'),
    ('文档报告与写作', rf'撰写|起草|润色|改写|翻译|写(?:一篇|一段|几句)|转成更正式的表达|(?:提炼|汇总|压缩)成一句话|汇报|报告|纪要|文案|方案|通报|(?<!汇)总结|周报|日报|月报|数据字典|{DOCUMENT_FORMAT}|文档'),
    ('咨询与知识问答', r'怎么|如何|是什么|什么意思|为什么|请解释|请介绍|有什么|怎么办|能否|能不能|分析原因|解读|区别|帮我理解'),
]
PATTERNS = [(label,re.compile(p,re.I)) for label,p in FAMILIES]
INTENT_PATTERNS = [(label,re.compile(pattern,re.I)) for label,pattern in (
    ('邮件与消息', rf'(?:发送|发至|发到|转发|回复|查收|读取|检查|起草|写一封){CLAUSE}{{0,12}}(?:邮件|邮箱|收件箱|短信)|发(?:一封)?邮件|邮件发给'),
    ('表格与数据分析', rf'(?:统计|汇总|聚类|去重|清洗|透视){CLAUSE}{{0,14}}(?:数据|表格|工单|记录|明细|台账|销量|金额|订单)|按{CLAUSE}{{1,12}}(?:统计|汇总|分组|排序)|(?:导出|输出|保存为)\s*(?:为|一个)?\s*{TABLE_FORMAT}'),
    ('办公系统与流程', rf'(?:提交|办理|审批|报销|处理(?!过|了|完成)|更新){CLAUSE}{{0,12}}(?:工单|待办|公文|审批单|报销单)|(?:执行|运行)\s*(?:oa\s*)?(?:待办巡检|工单巡检|公文巡检)'),
    ('文件管理与格式转换', rf'{CONVERT}|(?:执行{CLAUSE}{{0,10}})?本地打卡日志'),
    ('开发调试与系统运维', rf'(?:编写|重构|开发|调试|修复|安装|部署|排查){CLAUSE}{{0,14}}(?:代码|脚本|程序|接口|运行环境|服务器|电脑|系统故障|崩溃|断网|启动失败)'),
    ('定时任务与工作流配置', rf'(?:新建|建立|创建|设置|配置|修改|暂停|取消|删除){CLAUSE}{{0,12}}(?:定时任务|自动化任务|自动化工作流|工作流|技能|专家(?!建议|意见|观点|级别|评审)|{ascii_terms("skill")})'),
    ('演示文稿与视觉内容', rf'(?:生成|制作|做成|设计|创建){CLAUSE}{{0,14}}(?:幻灯片|课件|演示文稿|海报|视频|图片|{SLIDE_FORMAT})'),
)]
OTHER = '其他任务'
TRUNCATED = '原始提示词已截断'
ANNEX = re.compile(r'(?:[（(]\s*执行附注[：:]\s*除非上文明确指定了保存位置|<mobilework-attachment-policy>).*?(?:[）)]|</mobilework-attachment-policy>)',re.S|re.I)
ATTACHMENTS=re.compile(r'\[附件文件:([^\]]*)\]',re.I)
MEMORY=re.compile(r'<memory_context>[\s\S]*?</memory_context>',re.I)
PATHS=re.compile(r'(?i)(?:[a-z]:\\|/(?:media|home|mnt|tmp|work|data)/)[^\s\'"`<>，。；]+')
DATES=re.compile(r'(?<!\d)(?:20\d{2}[年./_-]\d{1,2}[月./_-]\d{1,2}日?|\d{1,2}月\d{1,2}日)(?!\d)')
URLS=re.compile(r'https?://[^\s<>，。；\"\']+',re.I)
KEYS=re.compile(r'\bses_[A-Za-z0-9]+\b|\b[a-z0-9_-]{18,}\b|\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b',re.I)
EXTENSION=re.compile(r'\.(xlsx?|csv|tsv|pdf|docx?|pptx?|md|txt|json|html?|png|jpe?g|mp4|zip)\b',re.I)
SKILL = re.compile(r'^\s*(?:please\s+)?load\s*\[skill\s+([a-z0-9_-]+)\]',re.I)
SKILL_HEADER = re.compile(r'^\s*(?:please\s+)?load\s*\[skill\s+[^\]\n]+\]\s*(?:and follow its instructions\.?)?',re.I)
FOCUS = re.compile(r'任务目标|我的需求|帮我|请你|任务是|本次任务|你需要|具体要求|我需要|输出要求|验收标准|交付物|expected output|your task',re.I)
REQUEST_OPENING = re.compile(r'^\s*(?:(?:任务目标|我的需求|具体要求)[\s:：]+|(?:请帮我|麻烦帮我|请你|请将|请把|帮我|我需要|请|把|将)\s*)*')
NEGATED_ACTION = re.compile(r'(?:不要|不用|无需|不必|不得|禁止|避免|不|别)\s*$')
PRIVATE_VALUE=re.compile(r'(?i)\bbearer\s+[a-z0-9_.-]{12,}|(?:授权码|密码|api[_ -]?key)\s*(?:为|是|[:：=])\s*[a-z0-9_.@-]{8,}')


def body_and_metadata(row):
    p = row['preview']
    if row['rawn']>len(p) and row.get('tail'):
        p+='\n'+row['tail']
    p=unicodedata.normalize('NFKC',p).replace('\\n','\n')
    attachments=ATTACHMENTS.findall(p)
    exts=set(x.lower() for a in attachments for x in EXTENSION.findall(a))
    p=MEMORY.sub(' ',ANNEX.sub(' ',p))
    p=ATTACHMENTS.sub(' ',p)
    match=SKILL.match(p)
    skill=match[1].lower() if match else ''
    p=PATHS.sub(lambda m:' '+('文件'+EXTENSION.findall(m[0])[-1].lower() if EXTENSION.search(m[0]) else '路径')+' ',p)
    p=KEYS.sub(' 标识 ',URLS.sub(' 链接 ',DATES.sub(' 日期 ',p)))
    return p,skill,tuple(sorted(exts))


def task_family(body, skill):
    if re.match(r'^llmwiki(?:[-_]|$)',skill):
        return '知识库与资料入库'
    if skill:
        body=SKILL_HEADER.sub('',body,count=1)
    weights=c.Counter()
    focus = ' '.join(body[m.start():m.start()+96] for m in list(FOCUS.finditer(body))[:5])
    opening = body[:260]
    for index,(key,pattern) in enumerate(PATTERNS):
        words=matched_terms(pattern,body)
        if words:
            weights[key] = min(len(words),4) + min(len(matched_terms(pattern,opening)),3) + min(len(matched_terms(pattern,focus)),2)*1.1 - index*.014
    request_start=REQUEST_OPENING.match(opening).end()
    for key,pattern in INTENT_PATTERNS:
        if pattern.match(opening,request_start):
            weights[key]+=7.3
        elif matched_terms(pattern,opening) or matched_terms(pattern,focus):
            weights[key]+=3.3
    if skill:
        segments=set(re.split(r'[-_]',skill))
        if segments & {'mail','email','outlook'}:
            weights['邮件与消息']+=3.2
        if segments & {'knowledge','wiki','rag'}:
            weights['知识库与资料入库']+=3.2
    return weights.most_common(1)[0][0] if weights else OTHER


def matched_terms(pattern, body):
    return {match[0].casefold() for match in pattern.finditer(body)
            if not NEGATED_ACTION.search(body[max(0,match.start()-6):match.start()])}


def normalized(body):
    return re.sub(r'[^\w\u4e00-\u9fff]+',' ',body.casefold()).strip()


def choose_quotas(groups, target, weights=None):
    counts = {key:len(records) for key,records in groups.items()}
    quota = dict.fromkeys(counts,0)
    volume = weights or counts
    while sum(quota.values()) < min(target, sum(counts.values())):
        def priority(key):
            importance = math.sqrt(volume[key]) / (quota[key]+2)
            return (quota[key] == 0, importance, key)
        key=max((key for key in groups if quota[key]<counts[key]),key=priority)
        quota[key]+=1
    return quota


def select_member(members, used_users, used_sessions, prefer_clear=True):
    def score(row):
        s = (len(row['cluster_text'])>=14)*0.18 if prefer_clear else 0
        if prefer_clear:
            s += min(len(row['cluster_text']),140)/1000
            s += (row['raw_prompt_match'] is True)*0.12
            s -= min(3, max(0, row['rawn']-900)/1000)*0.12
            s -= bool(PRIVATE_VALUE.search(row['preview']+' '+(row['tail'] or '')))*0.7
        s-= 0.145 * used_users[row['user']] + 0.38 * used_sessions[row['sess']]
        return (s - row.get('dist',0)*0.82, -row['no'])
    row=max(members,key=score)
    used_users[row['user']]+=1
    used_sessions[row['sess']]+=1
    return row


def truncated_groups(rows):
    groups=c.defaultdict(list)
    for row in rows:
        opening=row['preview'][:100]
        format_key='tool' if re.match(r'^\s*Called the \w+ tool with the following input:',opening,re.I) else 'material'
        groups[(row['grade'],row.get('fault',''),format_key)].append(row)
    return groups


def stratified_quotas(raw_groups, templates, target, side):
    weights={key:len(items) for key,items in templates.items()}
    if side=='Good Case':
        return choose_quotas(raw_groups,target,weights)
    by_fault=c.defaultdict(list)
    strata=c.defaultdict(dict)
    volume=c.Counter()
    for key,items in raw_groups.items():
        fault=key[2]
        by_fault[fault].extend(items)
        strata[fault][key]=items
        volume[fault]+=weights[key]
    quotas=choose_quotas(by_fault,target,volume)
    return {key:n for fault,groups in strata.items()
            for key,n in choose_quotas(groups,quotas[fault],weights).items()}


def text_vectors(templates):
    docfreq=c.Counter()
    profiles=[]
    for item in templates:
        text=item['text'][:920].replace(' ','')
        profile=c.Counter(text[i:i+n] for n in (2,3) for i in range(max(0,len(text)-n+1)))
        profiles.append(profile)
        docfreq.update(profile.keys())
    width=176
    index={}
    for gram,d in docfreq.items():
        if d<2:
            continue
        hashed=crc32(gram.encode('utf-8'))
        index[gram]=(hashed%width,(1 if hashed & 4096 else -1)*math.log1p(len(templates)/(1+d)))
    for item,profile in zip(templates,profiles):
        vector=np.zeros(width+1,dtype=np.float32)
        for gram,n in profile.items():
            mapped=index.get(gram)
            if mapped:
                vector[mapped[0]]+=mapped[1]*(1+math.log(n))
        norm=float(np.linalg.norm(vector))
        if norm:
            vector/=norm
        vector[-1]=np.median([r['step_band'] for r in item['members']])*0.16
        item['vector']=vector


def weighted_clusters(x,k,w):
    rng=np.random.default_rng(1124)
    centers=[x[int(rng.choice(len(x),p=w/w.sum()))]]
    min_dist=np.full(len(x),np.inf,dtype=np.float32)
    for _ in range(1,k):
        min_dist=np.minimum(min_dist,np.sum((x-centers[-1])**2,axis=1))
        chances=min_dist*w
        centers.append(x[int(rng.choice(len(x),p=chances/chances.sum()))] if chances.sum()>0 else x[rng.integers(len(x))])
    centers=np.vstack(centers)
    previous=None
    for _ in range(22):
        matrix=x @ centers.T - np.sum(centers**2,axis=1)*0.5
        assignments=matrix.argmax(axis=1)
        if previous is not None and np.array_equal(assignments,previous):
            break
        previous=assignments
        weighted=np.bincount(assignments,weights=w,minlength=k)
        new=np.zeros_like(centers)
        np.add.at(new,assignments,x*w[:,None])
        for i in range(k):
            if weighted[i]>0:
                centers[i]=new[i]/weighted[i]
    distances=np.linalg.norm(x-centers[assignments],axis=1)
    return assignments,distances


def failure_bucket(row):
    message=row['error']
    grade=row['grade'] or '未标等级'
    issue=row['issue'] or row['rule'] or '其他报错'
    if grade=='B5':
        match=re.search(r'Model not found:\s*[\"\']?([\w./-]+)',message,re.I)
        model=match[1].rstrip('.') if match else row['model']
        return f'{grade} {issue}／{model or "模型未标注"}'
    if grade=='B4':
        match=re.search(r'insert into\s+["\\]*([a-z_]+)',message,re.I)
        if match:
            issue+=f'／{match[1]}'
        elif re.search(r'no owning assistant message',message,re.I):
            issue+='／工具结果关联'
    if grade=='B2':
        match=re.search(r'\b(502|503|504|429|500)\b',message)
        if match:
            issue+=f'／HTTP {match[1]}'
    return f'{grade} {issue}'


def select_cases(records, limit, side):
    """Produce 1 representative per cluster, with transparent counts by task or failure."""
    if not 0<=limit<len(records):
        raise ValueError('Clustering only applies to sheets larger than their limit')
    cohorts=c.defaultdict(dict)
    raw_cohorts=c.defaultdict(list)
    truncated=[]
    for r in records:
        body,skill,exts=body_and_metadata(r)
        r['cluster_text']=normalized(body)
        r['exts']=exts
        r['step_band']=min(1.0,math.log2(max(2,r['mobile'].get('SpanCount',2)))/6)
        r['fault']=failure_bucket(r) if side=='Bad Case' else ''
        if (r['tail'] or r['preview']).rstrip().endswith('…(truncated)'):
            r['family']=TRUNCATED
            truncated.append(r)
            continue
        r['family']=task_family(body,skill)
        key=(r['family'],r['grade'],r['fault'])
        raw_cohorts[key].append(r)
        # These are repeated invocations of one documented workflow with varying file inputs.
        # File format is retained as a feature to distinguish ways of using that workflow.
        if skill=='llmwiki-ingest' and re.search(r'\binput\s*=',r['preview'],re.I):
            source_shape=re.search(r'''input\s*=\s*['"]?([^'"\n]+)''',r['preview'],re.I)
            ext=EXTENSION.findall(source_shape[1])[-1].lower() if source_shape and EXTENSION.search(source_shape[1]) else 'unspecified'
            template=f'llmwiki ingest 批量知识库写入 {ext}'
            fingerprint=template
        else:
            template=r['cluster_text'] or '其他任务正文'
            fingerprint=(template,exts)
        r['prototype']=fingerprint
        if fingerprint not in cohorts[key]:
            cohorts[key][fingerprint]={'text':template,'members':[]}
        cohorts[key][fingerprint]['members'].append(r)
    groups={key:list(group.values()) for key,group in cohorts.items()}
    trunc_groups=truncated_groups(truncated)
    trunc_target=min(len(truncated), max(len(trunc_groups),limit//60), limit//6) if groups else limit
    trunc_target=max(trunc_target, limit-sum(map(len,raw_cohorts.values())))
    trunc_quota=choose_quotas(trunc_groups,trunc_target)
    target=limit-sum(trunc_quota.values())
    target_by_group=stratified_quotas(raw_cohorts,groups,target,side)

    flat=[x for key,g in groups.items() if target_by_group[key]>0 for x in g]
    if flat:
        text_vectors(flat)
    ranked_clusters=[]
    for key,templates in groups.items():
        k=min(len(templates),target_by_group[key])
        if not k:
            continue
        x=np.vstack([item['vector'] for item in templates])
        w=np.array([min(3.0,1.0+math.log(len(item['members']))*.45) for item in templates],dtype=np.float32)
        if len(x)<=k:
            assignments=np.arange(len(x))
            distances=np.zeros(len(x))
        else:
            assignments,distances=weighted_clusters(x,k,w)
            missing=set(range(k))-set(assignments)
            if missing:
                sizes=c.Counter(assignments)
                for label in sorted(missing):
                    far=max((i for i,a in enumerate(assignments) if sizes[a]>1),key=lambda i:float(distances[i]))
                    sizes[assignments[far]]-=1
                    assignments[far]=label
                    sizes[label]=1
                    distances[far]=0.0
        parts=c.defaultdict(list)
        for a,template,distance in zip(assignments,templates,distances):
            for r in template['members']:
                r['dist']=float(distance)
                parts[int(a)].append(r)
        ranked_clusters.extend((key,part) for part in parts.values())

    used_users,used_sessions=c.Counter(),c.Counter()
    chosen=[]
    selected_per_key=c.Counter()
    chosen_rows=set()
    for key,cluster in sorted(ranked_clusters,key=lambda pair:(pair[0],-len(pair[1]),min(r['no'] for r in pair[1]))):
        eligible=cluster
        if len(cluster)>3:
            dominant,frequency=c.Counter(r['prototype'] for r in cluster).most_common(1)[0]
            if frequency*2>len(cluster):
                eligible=[r for r in cluster if r['prototype']==dominant]
        representative=select_member(eligible,used_users,used_sessions)
        chosen.append(representative)
        chosen_rows.add(representative['row'])
        selected_per_key[key]+=1

    for key,candidates in sorted(raw_cohorts.items()):
        remaining=target_by_group[key]-selected_per_key[key]
        for _ in range(remaining):
            row=select_member([r for r in candidates if r['row'] not in chosen_rows],used_users,used_sessions)
            chosen.append(row)
            chosen_rows.add(row['row'])
    for key,candidates in sorted(trunc_groups.items()):
        available=list(candidates)
        for _ in range(trunc_quota[key]):
            row=select_member(available,used_users,used_sessions,False)
            chosen.append(row)
            available.remove(row)

    assert len(chosen)==len({r['row'] for r in chosen})==limit
    field='family' if side=='Good Case' else 'fault'
    return sorted(chosen,key=lambda r:r['row']),c.Counter(r[field] for r in records),c.Counter(r[field] for r in chosen)
