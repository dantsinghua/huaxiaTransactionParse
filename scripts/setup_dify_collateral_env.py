#!/usr/bin/env python3
"""Provision only the authorized, isolated 20261116 local Dify test instance."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PRIVATE = Path('/home/anlin/.config/huaxia-dify-collateral-20261116')
DATA = Path('/home/anlin/.local/share/huaxia-dify-collateral-20261116')
PREFIX = 'huaxia-collateral-20261116'
API_IMAGE = 'sha256:20a7c498bbbe4340f52b3d1ad10a0cff5b48670c9df634b4d37d2335b3a1fd5f'
BASE = 'http://127.0.0.1:18094'
ARTIFACT = ROOT / 'artifacts/dify-collateral-test-env-20261116.json'
LABEL = 'huaxia.task=collateral-20261116'


def private_write(name, content):
    path = PRIVATE / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(content)
    return path


def cmd(args, timeout=60):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        private_write('last-command-error.txt', result.stderr)
        raise RuntimeError('COMMAND_FAILED_SEE_PRIVATE_LOG')
    return result.stdout.strip()


def inspect(name):
    return json.loads(cmd(['docker', 'inspect', name]))[0]


def request(route, body=None, token=None, method=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(BASE + route,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode(),
        headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=360) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        private_write('last-http-error.json', exc.read().decode(errors='replace'))
        raise RuntimeError('HTTP_' + str(exc.code) + '_SEE_PRIVATE_LOG') from None


def wait_ready(name, probe, seconds=150):
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        try:
            if probe():
                print(name + ': ready', flush=True)
                return
        except (RuntimeError, OSError, ValueError):
            pass
        time.sleep(2)
    raise RuntimeError(name + '_NOT_READY')


def infrastructure():
    if PRIVATE.exists() or DATA.exists():
        raise RuntimeError('TASK_PATH_EXISTS_REFUSE_REINITIALIZATION')
    disk = os.statvfs('/home/anlin')
    if disk.f_bavail * disk.f_frsize < 10 * 1024**3:
        raise RuntimeError('INSUFFICIENT_DISK')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 18094))
    existing = cmd(['docker', 'ps', '-a', '--format', '{{.Names}}']).splitlines()
    if any(n.startswith(PREFIX) for n in existing):
        raise RuntimeError('CONTAINER_NAME_CONFLICT')
    PRIVATE.mkdir(mode=0o700)
    DATA.mkdir(mode=0o700)
    for name in ['postgres', 'redis', 'storage']:
        (DATA / name).mkdir(mode=0o700)
    # PGDATA is nested; the postgres UID needs traversal of the bind's parent.
    (DATA / 'postgres').chmod(0o755)
    original = json.loads(cmd(['docker', 'inspect', *existing]))
    baseline = {c['Name']: {k:c['State'][k] for k in ['Status','StartedAt','FinishedAt']}
                for c in original}
    private_write('original-container-states.json', json.dumps(baseline))
    old_api = next(c for c in original if c['Name'] == '/docker-api-1')
    old_env = dict(x.split('=', 1) for x in old_api['Config']['Env'])
    # Reuse only the sandbox credential needed to access the already-running sandbox.
    dbpass, redispass = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    private_write('postgres.env', f'POSTGRES_USER=postgres\nPOSTGRES_DB=dify_collateral\nPOSTGRES_PASSWORD={dbpass}\nPGDATA=/var/lib/postgresql/data/pgdata\n')
    private_write('redis.conf', 'bind 0.0.0.0\nprotected-mode yes\ndir /data\nappendonly yes\nrequirepass ' + redispass + '\n')
    env = {
        'MODE':'api', 'MIGRATION_ENABLED':'false', 'SECRET_KEY':secrets.token_hex(32),
        'DB_HOST':PREFIX+'-pg', 'DB_PORT':'5432', 'DB_USERNAME':'postgres',
        'DB_PASSWORD':dbpass, 'DB_DATABASE':'dify_collateral',
        'REDIS_HOST':PREFIX+'-redis', 'REDIS_PORT':'6379', 'REDIS_PASSWORD':redispass,
        'REDIS_DB':'0', 'REDIS_USE_SSL':'false',
        'CELERY_BROKER_URL':f'redis://:{redispass}@{PREFIX}-redis:6379/1',
        'STORAGE_TYPE':'local', 'STORAGE_LOCAL_PATH':'storage',
        'CONSOLE_WEB_URL':BASE, 'CONSOLE_API_URL':BASE, 'SERVICE_API_URL':BASE,
        'APP_WEB_URL':BASE, 'APP_API_URL':BASE, 'FILES_URL':BASE,
        'INTERNAL_FILES_URL':'http://'+PREFIX+'-api:5001',
        'CODE_EXECUTION_ENDPOINT':old_env['CODE_EXECUTION_ENDPOINT'],
        'CODE_EXECUTION_API_KEY':old_env['CODE_EXECUTION_API_KEY'],
        'CODE_MAX_STRING_LENGTH':'1000000',
        'SSRF_PROXY_HTTP_URL':old_env['SSRF_PROXY_HTTP_URL'],
        'SSRF_PROXY_HTTPS_URL':old_env['SSRF_PROXY_HTTPS_URL'],
        'SQLALCHEMY_POOL_SIZE':'20', 'SQLALCHEMY_MAX_OVERFLOW':'20',
        'SERVER_WORKER_AMOUNT':'1', 'SERVER_WORKER_CLASS':'gevent',
        'SERVER_WORKER_CONNECTIONS':'100', 'GUNICORN_TIMEOUT':'360',
        'LOG_LEVEL':'WARNING', 'DEBUG':'false', 'CHECK_UPDATE_URL':'',
        'INIT_PASSWORD':'', 'MAIL_TYPE':'', 'SENTRY_DSN':'',
        'CONSOLE_CORS_ALLOW_ORIGINS':BASE,
    }
    private_write('api.env', ''.join(k+'='+v+'\n' for k,v in env.items()))
    proxy_config = Path('/home/anlin/.config/huaxia-dify/tokenplan-proxy.json')
    from scripts.qwen_tokenplan_proxy import load_config
    cfg = load_config(proxy_config)
    if cfg['upstream_model'] != 'Qwen3.8-27B' or cfg['alias'] != 'Qwen3.8-27B':
        raise RuntimeError('QWEN_POLICY_MISMATCH')
    # Freeze executable code, retaining the existing secret config as a read-only bind.
    (DATA/'qwen_tokenplan_proxy.py').write_bytes((ROOT/'scripts/qwen_tokenplan_proxy.py').read_bytes())
    (DATA/'initial-context.yml').write_bytes((ROOT/'dify/huaxia-context.yml').read_bytes())
    cmd(['docker','network','create','--label',LABEL,PREFIX])
    common = ['--label',LABEL,'--network',PREFIX,'--restart','no','--log-opt','max-size=5m','--log-opt','max-file=2']
    pgimage = json.loads(cmd(['docker','image','inspect','postgres:15-alpine']))[0]['Id']
    redisimage = json.loads(cmd(['docker','image','inspect','redis:6-alpine']))[0]['Id']
    cmd(['docker','run','-d','--name',PREFIX+'-pg',*common,'--memory','768m',
         '--env-file',str(PRIVATE/'postgres.env'),'--mount',f'type=bind,src={DATA}/postgres,dst=/var/lib/postgresql/data',pgimage])
    cmd(['docker','run','-d','--name',PREFIX+'-redis',*common,'--memory','256m',
         '--user',f'{os.getuid()}:{os.getgid()}',
         '--mount',f'type=bind,src={DATA}/redis,dst=/data',
         '--mount',f'type=bind,src={PRIVATE}/redis.conf,dst=/run/redis.conf,readonly',
         redisimage,'redis-server','/run/redis.conf'])
    wait_ready('postgres',lambda:'accepting connections' in cmd(['docker','exec',PREFIX+'-pg','pg_isready','-U','postgres','-d','dify_collateral']))
    wait_ready('redis',lambda:'Ready to accept connections' in cmd(['docker','logs',PREFIX+'-redis']))
    cmd(['docker','run','-d','--name',PREFIX+'-qwen',*common,'--memory','256m',
         '--mount',f'type=bind,src={DATA}/qwen_tokenplan_proxy.py,dst=/opt/proxy.py,readonly',
         '--mount',f'type=bind,src={proxy_config},dst=/run/config.json,readonly',
         '--entrypoint','python',API_IMAGE,'-B','/opt/proxy.py','--config','/run/config.json'])
    # Explicitly initialize only the new task database. Persistent API always disables migration.
    cmd(['docker','run','-d','--name',PREFIX+'-init',*common,'--memory','2g',
         '--env-file',str(PRIVATE/'api.env'),'--mount',f'type=bind,src={DATA}/storage,dst=/app/api/storage',
         '--entrypoint','flask',API_IMAGE,'upgrade-db'])
    def migrated():
        state = inspect(PREFIX+'-init')['State']
        if state['Status']=='exited':
            private_write('migration.log',cmd(['docker','logs',PREFIX+'-init']))
            if state['ExitCode']:
                raise ValueError('TASK_MIGRATION_FAILED')
            return True
        return False
    wait_ready('new_database_schema',migrated,240)
    cmd(['docker','create','--name',PREFIX+'-api',*common,'--memory','2g',
         '--env-file',str(PRIVATE/'api.env'),'-p','127.0.0.1:18094:5001',
         '--mount',f'type=bind,src={DATA}/storage,dst=/app/api/storage',API_IMAGE])
    cmd(['docker','network','connect','docker_ssrf_proxy_network',PREFIX+'-api'])
    cmd(['docker','start',PREFIX+'-api'])
    wait_ready('api',lambda:request('/health').get('status')=='ok',180)
    private_write('runtime.json',json.dumps({'api':PREFIX+'-api','data_root':str(DATA),
        'images':{'api':API_IMAGE,'postgres':pgimage,'redis':redisimage}},indent=2))


def configure():
    import yaml
    if ARTIFACT.exists():
        raise RuntimeError('APP_ARTIFACT_EXISTS_REFUSE_DUPLICATE_IMPORT')
    adminfile=PRIVATE/'administrator.json'
    if adminfile.exists():
        admin=json.loads(adminfile.read_text())
    else:
        admin={'email':'collateral-20261116@example.invalid','name':'Collateral Test 20261116',
               'password':secrets.token_urlsafe(24)+'A7'}
        private_write('administrator.json',json.dumps(admin))
    if request('/console/api/setup')['step']=='not_started':
        request('/console/api/setup',admin)
    logged=request('/console/api/login',{'email':admin['email'],'password':admin['password'],'remember_me':False})
    token=logged['data']['access_token']
    tokenfile=private_write('console-token.txt',token)
    private_write('login-token-pair.json',json.dumps(logged['data']))
    config=json.loads(Path('/home/anlin/.config/huaxia-dify/tokenplan-proxy.json').read_text())
    credentials={'api_key':config['proxy_api_key'],'endpoint_url':'http://'+PREFIX+'-qwen:8080/v1',
        'mode':'chat','context_size':'131072','max_tokens_to_sample':'8192',
        'function_calling_type':'no_call','stream_function_calling':'not_supported','vision_support':'support',
        'stream_mode_delimiter':r'\n\n'}
    request('/console/api/workspaces/current/model-providers/openai_api_compatible/models',
            {'model':'Qwen3.8-27B','model_type':'llm','credentials':credentials},token)
    request('/console/api/workspaces/current/default-model',{'model_settings':[{
        'model_type':'llm','provider':'openai_api_compatible','model':'Qwen3.8-27B'}]},token)
    dsl=(DATA/'initial-context.yml').read_text()
    parsed=yaml.safe_load(dsl)
    models=[n['data']['model']['name'] for n in parsed['workflow']['graph']['nodes'] if n['data']['type']=='llm']
    if not models or set(models)!={'Qwen3.8-27B'}:
        raise RuntimeError('DSL_MODEL_POLICY_MISMATCH')
    imported=request('/console/api/apps/imports',{'mode':'yaml-content','yaml_content':dsl},token)
    if imported.get('status')=='pending':
        imported=request('/console/api/apps/imports/'+imported['id']+'/confirm',{},token)
    if imported.get('status')!='completed':
        raise RuntimeError('DSL_IMPORT_FAILED')
    app_id=imported['app_id']
    private_write('created-app.json',json.dumps({'app_id':app_id}))
    app=request('/console/api/apps/'+app_id,token=token)
    if app['mode']!='workflow':
        raise RuntimeError('APP_MODE_MISMATCH')
    key=request('/console/api/apps/'+app_id+'/api-keys',{},token)['token']
    keyfile=private_write('context-app-key.txt',key)
    publication=request('/console/api/apps/'+app_id+'/workflows/publish',{},token)
    if publication.get('result')!='success':
        raise RuntimeError('PUBLISH_FAILED')
    record={'environment_id':PREFIX,'instance_kind':'new_isolated_test_instance_not_original_recovery',
        'app_id':app_id,'name':app['name'],'base_url':BASE+'/v1','console_base':BASE,
        'key_file':str(keyfile),'console_token_file':str(tokenfile),'login_token_file':str(tokenfile),
        'login_token_pair_file':str(PRIVATE/'login-token-pair.json'),'administrator_file':str(adminfile),
        'model_policy':'qwen_token_plan_only','upstream_model':'Qwen3.8-27B',
        'model_alias':'Qwen3.8-27B','dsl_sha256':hashlib.sha256(dsl.encode()).hexdigest(),
        'dsl_snapshot':str(DATA/'initial-context.yml'),'published_at':publication.get('created_at'),
        'data_root':str(DATA),'runtime':json.loads((PRIVATE/'runtime.json').read_text()),
        'persistent_api_migration_enabled':False,'original_api_worker_started':False,
        'initial_database_schema_created':True,'smoke_status':'pending'}
    ARTIFACT.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'app_id':app_id,'base_url':record['base_url'],'configured':True}),flush=True)


def smoke():
    from huaxia.context_client import DifyContextClient
    record=json.loads(ARTIFACT.read_text())
    client=DifyContextClient(record['base_url'],record['key_file'],timeout=360)
    message={'message_id':'collateral-env-smoke-model-20261116','conversation_id':'synthetic-env-check',
        'source_account_id':'synthetic-local-test','sender_id':'synthetic-counterparty',
        'sender_name':'Synthetic Tester','message_direction':'received','message_time':'2026-11-16T15:00:00+08:00',
        'raw_text':'测试账户甲想借一笔资金，具体金额和期限稍后补充。','source_text_complete':True}
    result,evidence=client.parse(message)
    token=Path(record['console_token_file']).read_text()
    nodes=request('/console/api/apps/'+record['app_id']+'/workflow-runs/'+evidence['workflow_run_id']+'/node-executions',token=token)['data']
    model_nodes=[{'node_id':n['node_id'],'status':n['status'],
                  'model_name':(n.get('process_data') or {}).get('model_name'),
                  'provider':(n.get('process_data') or {}).get('model_provider')}
                 for n in nodes if n.get('node_type')=='llm']
    if not model_nodes or any(n['model_name']!='Qwen3.8-27B' or n['status']!='succeeded' for n in model_nodes):
        raise RuntimeError('REAL_MODEL_NODE_NOT_PROVEN')
    # Upload a synthetic PNG without running a second workflow/model request.
    from PIL import Image
    image=Image.new('RGB',(32,32),(255,255,255)); buf=io.BytesIO();image.save(buf,format='PNG')
    raw=buf.getvalue()
    uploaded,upload_proof=client.upload({'bytes':raw,'sha256':hashlib.sha256(raw).hexdigest()})
    proof={'scope':'one_synthetic_text_workflow_and_synthetic_png_upload_only','message':message,
        'workflow':evidence,'model_nodes':model_nodes,'result':result,'upload':{**uploaded,**upload_proof},
        'dsl_sha256':record['dsl_sha256'],'app_id':record['app_id']}
    proofpath=ROOT/'artifacts/dify-collateral-test-env-smoke-20261116.json'
    proofpath.write_text(json.dumps(proof,ensure_ascii=False,indent=2)+'\n')
    record.update(smoke_status='passed',smoke_evidence_file=str(proofpath),workflow_id=evidence['workflow_id'])
    ARTIFACT.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'smoke_status':'passed','workflow_run_id':evidence['workflow_run_id'],
        'model_nodes':len(model_nodes),'image_upload':True}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('phase',choices=['infrastructure','configure','smoke'])
    args=parser.parse_args()
    try:
        globals()[args.phase]()
    except Exception as exc:
        print('FAILED: '+type(exc).__name__,file=sys.stderr)
        if isinstance(exc,RuntimeError):
            print(str(exc),file=sys.stderr)
        sys.exit(1)
