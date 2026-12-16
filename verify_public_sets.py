"""Verify public gold-label inputs before exposing any unlabeled contexts to a model."""
from __future__ import annotations

import ast
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
from random import Random
import re
from zipfile import ZipFile

import duckdb

ROOT = Path(__file__).resolve().parent
RAW = ROOT/'data'/'raw'
OPS = {ast.Add:'+',ast.Sub:'-',ast.Mult:'*',ast.Div:'/'}


def sql_expression(formula):
    cleaned = formula.replace('[','(').replace(']',')').replace('−','-').replace('×','*').replace('÷','/')
    cleaned = re.sub(r'(?<=\d),(?=\d{3}(?!\d))','',cleaned)
    cleaned = re.sub(r'[$€£%]','',cleaned).strip()
    if len(cleaned)>160 or not re.fullmatch(r'[0-9.()+*/\-\s]+',cleaned):
        raise ValueError('The formula is outside the arithmetic subset')
    args=[]

    def compile_node(node):
        if isinstance(node,ast.Constant) and type(node.value) in (int,float) and math.isfinite(node.value):
            args.append(node.value)
            return 'CAST(? AS DOUBLE)'
        if isinstance(node,ast.BinOp) and type(node.op) in OPS:
            return f'({compile_node(node.left)} {OPS[type(node.op)]} {compile_node(node.right)})'
        if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.USub,ast.UAdd)):
            sign = '-' if isinstance(node.op,ast.USub) else '+'
            return f'({sign}{compile_node(node.operand)})'
        raise ValueError('The formula contains an unsupported operator')

    return 'SELECT '+compile_node(ast.parse(cleaned,mode='eval').body),args


def tatqa_candidates():
    raw=json.loads((RAW/'tatqa_dev.json').read_text(encoding='utf-8'))
    groups={'table':[],'table-text':[]}
    for ctx in raw:
        for q in ctx['questions']:
            if q['answer_type']!='arithmetic' or q['answer_from'] not in groups:
                continue
            try:
                sql_expression(q['derivation'])
                float(q['answer'])
            except (ValueError,SyntaxError,OverflowError):
                continue
            groups[q['answer_from']].append({'context_id':ctx['table']['uid'],'question':q})
    rng=Random(8126)
    return [item for bucket in groups.values() for item in rng.sample(bucket,20)]


def replay_gold_formulas(rows):
    results=[]
    with duckdb.connect(':memory:', config={'enable_external_access':'false'}) as conn:
        for entry in rows:
            q=entry['question']
            stmt,args=sql_expression(q['derivation'])
            value=conn.execute(stmt,args).fetchone()[0]
            true=float(q['answer'])
            candidates=[value]
            if q['scale']=='percent':
                candidates.append(value*100)
            modes=[scale for scale,n in zip(('as_written','fraction_x_100'),candidates)
                   if math.isfinite(n) and math.isclose(n,true,rel_tol=1e-9,abs_tol=.005000001)]
            results.append({'uid':q['uid'],'context_id':entry['context_id'],'answer_from':q['answer_from'],
                            'scale':q['scale'],'duckdb_value':value,'expected':true,'matching_conventions':modes})
    return results


def check_cuad_spans():
    with ZipFile(RAW/'cuad_baseline.zip') as archive:
        data=json.loads(archive.read('test.json'))['data']
    rng=Random(8126)
    groups={True:[],False:[]}
    for i, doc in enumerate(data):
        for j,p in enumerate(doc['paragraphs']):
            for q in p['qas']:
                groups[bool(q['answers'])].append((i,j,q,p['context']))
    sampled=[]
    for has_answer,pool in groups.items():
        for i,j,q,context in rng.sample(pool,15):
            spans=[{'start':a['answer_start'],'length':len(a['text']),
                    'exact_match':context[a['answer_start']:a['answer_start']+len(a['text'])]==a['text']}
                   for a in q['answers']]
            sampled.append({'document_index':i,'paragraph_index':j,'id':q['id'],
                            'expected_has_answer':has_answer,'spans':spans})
    return sampled,len(data)


if __name__=='__main__':
    output=ROOT/'reports'/'input_checks'
    output.mkdir(parents=True,exist_ok=True)
    manifest=json.loads((RAW/'manifest.json').read_text(encoding='utf-8'))
    for name,metadata in manifest.items():
        if sha256((RAW/name).read_bytes()).hexdigest()!=metadata['sha256']:
            raise ValueError(f'Checksum mismatch: {name}')
    math_rows=replay_gold_formulas(tatqa_candidates())
    contract_rows,contracts=check_cuad_spans()
    (output/'tatqa_oracle_replay.json').write_text(json.dumps(math_rows,indent=2),encoding='utf-8')
    (output/'cuad_annotation_check.json').write_text(json.dumps(contract_rows,indent=2),encoding='utf-8')
    summary={'tatqa':{'method':'replay published formulas only; no model inference',
                      'sample_size':len(math_rows),'matched':sum(bool(r['matching_conventions']) for r in math_rows),
                      'by_source':dict(Counter(r['answer_from'] for r in math_rows))},
             'cuad':{'test_contracts':contracts,'sample_questions':len(contract_rows),
                     'positive':sum(r['expected_has_answer'] for r in contract_rows),
                     'exact_spans':sum(s['exact_match'] for r in contract_rows for s in r['spans']),
                     'total_spans':sum(len(r['spans']) for r in contract_rows)}}
    (output/'summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
    print(json.dumps(summary,indent=2))
