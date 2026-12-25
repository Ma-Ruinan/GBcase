import re


def failure_bucket(row, *, include_grade=True):
    message=row['error']
    grade=row['grade'] or '未标等级'
    prefix = f'{grade} ' if include_grade else ''
    issue=row['issue'] or row['rule'] or '其他报错'
    if grade=='B5':
        match=re.search(r'Model not found:\s*[\"\']?([\w./-]+)',message,re.I)
        model=match[1].rstrip('.') if match else row['model']
        return f'{prefix}{issue}／{model or "模型未标注"}'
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
    return f'{prefix}{issue}'
