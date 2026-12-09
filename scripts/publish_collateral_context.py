#!/usr/bin/env python3
"""Publish the candidate only into the isolated collateral test instance."""
import hashlib
import json
from pathlib import Path
import sys
import yaml
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from scripts.setup_dify_collateral_env import request,PRIVATE,ARTIFACT

def console_token():
    admin=json.loads((PRIVATE/'administrator.json').read_text())
    value=request('/console/api/login',{'email':admin['email'],'password':admin['password'],'remember_me':False})['data']['access_token']
    path=PRIVATE/'console-token.txt';path.write_text(value);path.chmod(0o600)
    return value

def main():
    record=json.loads(ARTIFACT.read_text());assert record['base_url']=='http://127.0.0.1:18094/v1'
    assert record['model_policy']=='qwen_token_plan_only'
    token=console_token();app=request('/console/api/apps/'+record['app_id'],token=token)
    assert app['mode']=='workflow' and app['name'].startswith('华夏')
    dsl=(ROOT/'dify/huaxia-context.yml').read_text();parsed=yaml.safe_load(dsl)
    assert {n['data']['model']['name'] for n in parsed['workflow']['graph']['nodes'] if n['data']['type']=='llm'}=={'Qwen3.8-27B'}
    result=request('/console/api/apps/imports',{'mode':'yaml-content','yaml_content':dsl,'app_id':record['app_id']},token)
    if result.get('status')=='pending':result=request('/console/api/apps/imports/'+result['id']+'/confirm',{},token)
    assert result['status']=='completed' and result['app_id']==record['app_id']
    published=request('/console/api/apps/'+record['app_id']+'/workflows/publish',{},token)
    assert published['result']=='success'
    active=request('/console/api/apps/'+record['app_id']+'/workflows/publish',token=token)
    record.update(dsl_sha256=hashlib.sha256(dsl.encode()).hexdigest(),published_at=published.get('created_at'),publication_pending_main_controller=False,
                  workflow_id=active['id'],workflow_id_origin='published_workflow_read_back')
    ARTIFACT.write_text(json.dumps(record,ensure_ascii=False,indent=2))
    print(json.dumps({'app_id':record['app_id'],'base_url':record['base_url'],'dsl_sha256':record['dsl_sha256'],'published':True},ensure_ascii=False))
if __name__=='__main__':main()
