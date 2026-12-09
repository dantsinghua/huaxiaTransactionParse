#!/usr/bin/env python3
"""Real Dify evaluation: entity/source-code ablations and independent conversation checks."""
import argparse,copy,hashlib,json,re,time,sys,urllib.request
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from huaxia.context_client import DifyContextClient
from huaxia.evaluation import checkpoint_score, deref, entity_score, partial, path_value, selected
from scripts.publish_collateral_context import console_token
from scripts.setup_dify_collateral_env import request

def main():
    p=argparse.ArgumentParser();p.add_argument('--apps-dir',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--dataset',type=Path,default=ROOT/'datasets/production-evaluation-20261125.jsonl');a=p.parse_args()
    cases=[json.loads(l) for l in a.dataset.read_text().splitlines()];assert len({c['case_id'] for c in cases})==len(cases);a.output.mkdir(parents=True,exist_ok=False)
    apps={name:json.loads((a.apps_dir/(name+'.json')).read_text()) for name in ['baseline-context','candidate-context','mechanism-comparison']};token=console_token()
    for app in apps.values():assert request('/console/api/apps/'+app['app_id']+'/workflows/publish',token=token)['id']==app['workflow_id']
    (a.output/'manifest.json').write_text(json.dumps({'dataset_sha256':hashlib.sha256(a.dataset.read_bytes()).hexdigest(),'apps':{k:{n:v for n,v in d.items() if n!='key_file'} for k,d in apps.items()},'note':'Expected values never enter Dify inputs. Entity queries and hand-authored candidate fields are explicit module tests, not model-generated results.'},ensure_ascii=False,indent=2))
    jobs=[]
    for c in cases:
        if c['suite']=='live_dify':jobs.extend((c,s) for s in ['baseline-context','candidate-context'])
        else:jobs.append((c,'mechanism-comparison'))
    def execute(job):
        c,suite=job;app=apps[suite];rows=[]
        if c['suite']=='live_dify':
            client=DifyContextClient(app['base_url'],app['key_file'],timeout=180);state={};history=c['input'].get('initial_history',[]);bindings={};checkpoints={x['after_message_id']:x for x in c['expected']['checkpoints']}
            for msg in c['input']['messages']:
                req={'message':msg,'state':state,'history':history[-16:]};row={'suite':c['suite'],'variant':suite,'case_id':c['case_id'],'message_id':msg['message_id'],'request':copy.deepcopy(req),'master_data':c['input'].get('master_data'),'matched':False,'execution':'failed'}
                try:
                    result,proof=client.parse(**req,master_data=c['input'].get('master_data'));row.update(result=result,evidence=proof,execution='succeeded');state=result['state']
                    row['matched'],row['differences']=checkpoint_score(result,checkpoints[msg['message_id']],bindings)
                except Exception as exc:row.update(error=type(exc).__name__,attempts=getattr(exc,'attempts',[]))
                rows.append(row);history=history+[msg]
        else:
            if c['suite']=='entity_matching':
                query=c['input']['entity_queries'][0];task=dict(mode='entity',raw_name=query['raw_name'],entity_type=query['entity_type'],master_data=c['input']['master_data'],context=query.get('context',c['input'].get('context')))
            else:task=dict(mode='grounding',raw_text=c['input']['message']['raw_text'],candidate_fields=dict(c['input']['candidate_fields'],funding_direction=None),message_direction=c['input']['message']['message_direction'])
            row={'suite':c['suite'],'variant':suite,'case_id':c['case_id'],'request':{'inputs':{'task_json':json.dumps(task,ensure_ascii=False)}},'execution':'failed','matched':False};start=time.monotonic()
            try:
                key=Path(app['key_file']).read_text().strip();payload={'inputs':row['request']['inputs'],'response_mode':'blocking','user':'huaxia-accuracy-comparison'}
                req=urllib.request.Request(app['base_url']+'/workflows/run',data=json.dumps(payload,ensure_ascii=False).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=180) as reply:body=json.load(reply)
                d=body['data'];row['evidence']={'workflow_run_id':body.get('workflow_run_id') or d['id'],'workflow_id':d['workflow_id'],'workflow_status':d['status'],'elapsed_seconds':time.monotonic()-start}
                if d['status']!='succeeded':raise RuntimeError('WORKFLOW_FAILED')
                result=json.loads(d['outputs']['result_json']);row.update(execution='succeeded',result=result);scores={}
                for variant in ['baseline','candidate']:
                    value=result[variant]
                    if c['suite']=='entity_matching':
                        normalized=dict(value,field=query['field'],entity_type=query['entity_type'],raw_name=query['raw_name'],snapshot_version=c['input']['master_data']['version'])
                        # Candidate snapshot_version is an output contract, not an input-derived answer.
                        if variant=='candidate':normalized['snapshot_version']=value.get('snapshot_version')
                        scores[variant]=dict(zip(['matched','differences'],entity_score(normalized,c['expected']['entity_matches'][0])))
                    else:
                        check=result.get('candidate_source_gate') if variant=='candidate' else None
                        allow=check['status']=='grounded' if check else value['processing_status'] not in ('parse_error','unsupported')
                        issues=check['issues'] if check else value.get('issues',[])
                        ok=allow==c['expected']['allow'] and (variant=='baseline' or all(x in issues for x in c['expected'].get('issues_contains',[])))
                        scores[variant]={'matched':ok,'allow':allow,'issues':issues,'expected_allow':c['expected']['allow']}
                row['scores']=scores;row['matched']=scores['candidate']['matched']
            except Exception as exc:row['error']=type(exc).__name__
            rows.append(row)
        return rows
    rows=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for future in as_completed([pool.submit(execute,j) for j in jobs]):
            batch=future.result();rows+=batch
            with (a.output/'results.jsonl').open('a') as f:
                for r in batch:f.write(json.dumps(r,ensure_ascii=False)+'\n')
            print(json.dumps({'case':batch[0]['case_id'],'variant':batch[0]['variant'],'messages':len(batch),'matched':sum(r['matched'] for r in batch),'total_completed':len(rows)}),flush=True)
    summaries={}
    for suite in ['entity_matching','source_gate','live_dify']:
        relevant=[r for r in rows if r['suite']==suite]
        if suite=='live_dify':
            summaries[suite]={variant:{'checkpoints':len(rs:=[r for r in relevant if r['variant']==variant]),'matched':sum(r['matched'] for r in rs),'failed_execution':sum(r['execution']!='succeeded' for r in rs),'failed_messages':[r['message_id'] for r in rs if not r['matched']]} for variant in ['baseline-context','candidate-context']}
        else:summaries[suite]={variant:{'cases':len(relevant),'matched':sum(r.get('scores',{}).get(variant,{}).get('matched',False) for r in relevant),'failed_cases':[r['case_id'] for r in relevant if not r.get('scores',{}).get(variant,{}).get('matched',False)]} for variant in ['baseline','candidate']}
    assert all(request('/console/api/apps/'+x['app_id']+'/workflows/publish',token=token)['id']==x['workflow_id'] for x in apps.values())
    (a.output/'summary.json').write_text(json.dumps(summaries,ensure_ascii=False,indent=2));print(json.dumps(summaries,ensure_ascii=False))
if __name__=='__main__':main()
