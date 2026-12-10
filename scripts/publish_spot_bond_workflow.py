#!/usr/bin/env python3
"""把 dify/huaxia-spot-bond-context.yml 覆盖导入到已有的本地/测试 Dify 应用并发布（不新建应用、不换 API Key）。

用法（本地联调实例，管理员凭据文件只读）：
    python3 scripts/publish_spot_bond_workflow.py \
        --console http://127.0.0.1:18094 \
        --admin-file ~/.config/huaxia-dify-collateral-20261116/administrator.json

只做三件事：控制台登录 -> 按应用名找到现券工作流应用 -> 用 YAML 覆盖导入并发布，最后回读已发布工作流做哈希核对。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = '华夏现券多券上下文识别'


def _request(base: str, route: str, body=None, token: str | None = None, method: str | None = None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(
        base + route,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers=headers,
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=120) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', errors='replace')[:400]
        raise SystemExit(f'HTTP {exc.code} {route}: {detail}') from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--console', default='http://127.0.0.1:18094')
    ap.add_argument('--admin-file', required=True)
    ap.add_argument('--dsl', default=str(ROOT / 'dify/huaxia-spot-bond-context.yml'))
    ap.add_argument('--app-name', default=APP_NAME)
    ap.add_argument(
        '--provider-alias',
        default='',
        help='仅用于本地旧版 Dify（如 0.15.x 无插件体系）：把 DSL 里的 langgenius/openai_api_compatible/openai_api_compatible '
             '在内存中改写成该提供商名再导入（仓库 DSL 不变，代码节点不变）',
    )
    ap.add_argument(
        '--model-alias',
        default='',
        help='仅用于本地测试实例：把 DSL 里的模型名 Qwen3.8-27B 在内存中改写成该实例已注册的模型别名（如经 token plan 代理的 huaxia-qwen-tokenplan）',
    )
    args = ap.parse_args(argv)

    admin = json.loads(Path(args.admin_file).expanduser().read_text(encoding='utf-8'))
    token = _request(args.console, '/console/api/login', {
        'email': admin['email'], 'password': admin['password'], 'remember_me': False,
    })['data']['access_token']

    apps = _request(args.console, '/console/api/apps?page=1&limit=100', token=token).get('data') or []
    matched = [a for a in apps if a.get('name') == args.app_name and a.get('mode') == 'workflow']
    if len(matched) != 1:
        raise SystemExit(f'APP_NOT_UNIQUE: {args.app_name} -> {[a.get("id") for a in matched]}')
    app_id = matched[0]['id']

    dsl_text = Path(args.dsl).read_text(encoding='utf-8')
    repo_dsl_sha = hashlib.sha256(dsl_text.encode('utf-8')).hexdigest()
    if args.provider_alias:
        dsl_text = dsl_text.replace('langgenius/openai_api_compatible/openai_api_compatible', args.provider_alias)
    if args.model_alias:
        dsl_text = dsl_text.replace('name: Qwen3.8-27B', f'name: {args.model_alias}')
    result = _request(args.console, '/console/api/apps/imports', {
        'mode': 'yaml-content', 'yaml_content': dsl_text, 'app_id': app_id,
    }, token)
    if result.get('status') == 'pending':
        result = _request(args.console, f"/console/api/apps/imports/{result['id']}/confirm", {}, token)
    if result.get('status') not in ('completed', 'completed-with-warnings') or result.get('app_id') != app_id:
        raise SystemExit(f'IMPORT_FAILED: {result}')

    published = _request(args.console, f'/console/api/apps/{app_id}/workflows/publish', {}, token)
    if published.get('result') != 'success':
        raise SystemExit(f'PUBLISH_FAILED: {published}')
    active = _request(args.console, f'/console/api/apps/{app_id}/workflows/publish', token=token)
    nodes = (active.get('graph') or {}).get('nodes') or []
    pre = next((n for n in nodes if n.get('id') == 'pre'), None)
    code_sha = hashlib.sha256(((pre or {}).get('data') or {}).get('code', '').encode('utf-8')).hexdigest()
    print(json.dumps({
        'app_id': app_id,
        'workflow_id': active.get('id'),
        'dsl_sha256': repo_dsl_sha,
        'provider_alias': args.provider_alias or None,
        'model_alias': args.model_alias or None,
        'pre_code_sha256': code_sha,
        'node_count': len(nodes),
        'published': True,
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
