"""Resumable experiment runner for an OpenAI-compatible Qwen endpoint."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Event
import time

from dotenv import dotenv_values
import httpx

MODEL = 'qwen-plus'


class TrialError(Exception):
    """An experiment failure whose label is safe to persist."""


class QwenBatch:
    def __init__(self, config):
        settings = dotenv_values(config)
        base = settings.get('MAIN_BASE_URL') or settings.get('BASE_URL') or ''
        key = settings.get('MAIN_API_KEY') or settings.get('API_KEY')
        if not base.startswith('https://') or not key:
            raise TrialError('missing_https_endpoint_or_key')
        self.url = base.rstrip('/')+'/chat/completions'
        self.stopped = Event()
        self.http = httpx.Client(timeout=40, follow_redirects=False,
                                 headers={'Authorization':'Bearer '+key})

    def complete(self, system, user, usage, limit=180):
        if self.stopped.is_set():
            raise TrialError('provider_halted')
        payload={'model':MODEL,'temperature':0,'max_tokens':limit,'enable_thinking':False,
                 'response_format':{'type':'json_object'},
                 'messages':[{'role':'system','content':'Return a JSON object. '+system},
                             {'role':'user','content':user}]}
        for retry in range(2):
            try:
                response=self.http.post(self.url,json=payload)
            except httpx.HTTPError as exc:
                raise TrialError(type(exc).__name__) from None
            if response.status_code in (401,402,403):
                self.stopped.set()
            if response.status_code==429 or response.status_code>=500:
                if retry==0:
                    time.sleep(2)
                    continue
            if response.is_error:
                raise TrialError(f'http_{response.status_code}')
            break
        try:
            data=response.json()
            counts=data.get('usage') or {}
            message=data['choices'][0]
            usage.append({'model':data.get('model'),'prompt':counts.get('prompt_tokens'),
                          'completion':counts.get('completion_tokens'),'total':counts.get('total_tokens'),
                          'finish_reason':message.get('finish_reason'),
                          'request_sha256':sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()})
            parsed=json.loads(message['message']['content'])
        except (KeyError,TypeError,IndexError,ValueError,AttributeError):
            raise TrialError('invalid_response_json') from None
        if isinstance(parsed,list):
            if all(isinstance(item,dict) and isinstance(item.get('tool'),str) for item in parsed):
                parsed={'actions':parsed}
            elif len(parsed)==1 and isinstance(parsed[0],dict):
                parsed=parsed[0]
        if not isinstance(parsed,dict):
            raise TrialError('response_not_object')
        return parsed


def run_matrix(cases, path, client, evaluate, workers):
    path.parent.mkdir(parents=True,exist_ok=True)
    seen={}
    if path.is_file():
        for line in path.read_text(encoding='utf-8').splitlines():
            row=json.loads(line)
            if row['status']=='ok':
                seen[row['id'],row['group']]=row
    remaining=[(q,g) for q in cases for g in 'ABCD' if (q['id'],g) not in seen]

    def attempt(entry):
        q,group=entry
        start=time.perf_counter()
        usage=[]
        row={'id':q['id'],'group':group,'kind':q['kind'],'usage':usage}
        try:
            row.update(evaluate(q,group,client,usage),status='ok')
        except TrialError as error:
            row.update(status='error',error=str(error))
        row['elapsed_ms']=round((time.perf_counter()-start)*1000)
        return row

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool, path.open('a',encoding='utf-8') as stream:
            for row in pool.map(attempt,remaining):
                stream.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n')
                stream.flush()
                if row['status']=='ok':
                    seen[row['id'],row['group']]=row
                else:
                    print(f'{row["group"]} {row["id"]}: {row["error"]}',flush=True)
                if len(seen)%12==0 or client.stopped.is_set():
                    print(f'{len(seen)}/{4*len(cases)} completed',flush=True)
                if client.stopped.is_set():
                    break
    finally:
        client.http.close()
    return list(seen.values())


def freeze_manifest(path: Path, data):
    canonical=json.dumps(data,sort_keys=True,ensure_ascii=False,indent=2)+'\n'
    if path.exists() and path.read_text(encoding='utf-8')!=canonical:
        raise ValueError('Run manifest differs; use a new report directory')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(canonical,encoding='utf-8')
