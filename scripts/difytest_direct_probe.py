#!/usr/bin/env python3
"""dify-test 直连探测（不经 :8099 shim），纯标准库，可在 Windows / WSL / Dify api 容器内运行。

目的：确认本机能否直接调用 https://dify-test.frontnode.net/v1 上已发布的工作流，
并记录 TLS/代理/DNS、延迟、并发、错误体格式、单次耗时上限、版本线索。

Key 来源（任选其一，绝不打印、不落盘）：
  --key-env NAME        从环境变量读取（默认 DIFYTEST_KEY）
  --key-file PATH       从文件读取
  --key-stdin           从标准输入读取（用于 `cat keyfile | docker exec -i ... --key-stdin`）
  --key-wsl PATH        Windows 主机上通过 `wsl -d Ubuntu-24.04 -- cat PATH` 读到内存

用法示例：
  python scripts/difytest_direct_probe.py --label windows --key-wsl /home/anlin/.config/njcb/shim-key.txt \
      --plan basic --out outputs/difytest_direct/windows_basic.json
  python scripts/difytest_direct_probe.py --label wsl --key-file ~/.config/njcb/shim-key.txt \
      --plan concurrency --levels 2,4,8,12 --out outputs/difytest_direct/wsl_concurrency.json

plan:
  basic        GET /info、GET /parameters、错误体（错 key / 缺 inputs / 错 response_mode / 非对话应用调 chat）、
               blocking×N、streaming×M
  concurrency  按 --levels 每档同时发出 k 路 blocking（Barrier 对齐起跑）
  long         一次长输出 blocking 调用（看网关 / 单次耗时上限）
  tls          只做 DNS + TLS 握手信息
输出 JSON 里不含 key、不含请求头。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE = 'https://dify-test.frontnode.net/v1'
USER = 'difytest-direct-probe'
# 最短提示词：system 要求只回一个字符
SHORT_INPUTS = {'system_prompt': '只回复数字1', 'user_prompt': '1'}
LONG_INPUTS = {'system_prompt': '按要求输出，不要解释。',
               'user_prompt': '请逐行输出从1到1200的整数，每行一个数字，不要省略，不要其他内容。'}
HEADER_SKIP = {'set-cookie'}


# ───────────────────────────────────────────── key

def load_key(args) -> str:
    key = ''
    if args.key_stdin:
        key = sys.stdin.readline()
    elif args.key_file:
        with open(os.path.expanduser(args.key_file), encoding='utf-8') as fh:
            key = fh.read()
    elif args.key_wsl:
        key = subprocess.run(['wsl', '-d', 'Ubuntu-24.04', '--', 'cat', args.key_wsl],
                             capture_output=True, check=True).stdout.decode('utf-8', 'replace')
    else:
        key = os.environ.get(args.key_env, '')
    key = key.strip()
    if not key:
        raise SystemExit('未取到 key（见 --key-* 参数）')
    return key


# ───────────────────────────────────────────── http

def _headers_of(resp) -> dict:
    return {k: v for k, v in resp.headers.items() if k.lower() not in HEADER_SKIP}


def _opener():
    # 显式沿用系统代理设置（urllib 默认行为），并把实际生效的代理记录下来
    return urllib.request.build_opener()


OPENER = _opener()


def http(method: str, url: str, key: str | None, body: dict | None = None, timeout: float = 120.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {'Content-Type': 'application/json'} if data is not None else {}
    if key is not None:
        hdrs['Authorization'] = 'Bearer ' + key
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    t0 = time.perf_counter()
    rec: dict = {'method': method, 'path': urllib.parse.urlparse(url).path}
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            ttfb = time.perf_counter() - t0
            raw = resp.read()
            rec.update(status=resp.status, headers=_headers_of(resp))
    except urllib.error.HTTPError as exc:
        ttfb = time.perf_counter() - t0
        raw = exc.read() or b''
        rec.update(status=exc.code, headers={k: v for k, v in exc.headers.items() if k.lower() not in HEADER_SKIP})
    except Exception as exc:  # noqa: BLE001 网络层错误（DNS/TLS/超时）
        rec.update(status=None, error=f'{type(exc).__name__}: {exc}', wall_s=round(time.perf_counter() - t0, 3))
        return rec
    rec['ttfb_s'] = round(ttfb, 3)
    rec['wall_s'] = round(time.perf_counter() - t0, 3)
    text = raw.decode('utf-8', 'replace')
    try:
        rec['json'] = json.loads(text)
    except ValueError:
        rec['body_head'] = text[:500]
    return rec


def run_blocking(base: str, key: str, inputs: dict, timeout: float = 300.0) -> dict:
    rec = http('POST', base + '/workflows/run', key,
               {'inputs': inputs, 'response_mode': 'blocking', 'user': USER}, timeout=timeout)
    js = rec.pop('json', None)
    if isinstance(js, dict) and isinstance(js.get('data'), dict):
        d = js['data']
        out = d.get('outputs') or {}
        txt = out.get('text') if isinstance(out, dict) else None
        rec['run'] = {
            'status': d.get('status'), 'elapsed_time': d.get('elapsed_time'),
            'total_tokens': d.get('total_tokens'), 'total_steps': d.get('total_steps'),
            'error': d.get('error'), 'text_len': len(txt) if isinstance(txt, str) else None,
            'text_head': txt[:40] if isinstance(txt, str) else None,
            'data_keys': sorted(d.keys()), 'top_keys': sorted(js.keys()),
        }
    elif js is not None:
        rec['error_body'] = js
    return rec


def run_streaming(base: str, key: str, inputs: dict, timeout: float = 300.0) -> dict:
    body = json.dumps({'inputs': inputs, 'response_mode': 'streaming', 'user': USER}).encode()
    req = urllib.request.Request(base + '/workflows/run', data=body, method='POST',
                                 headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    t0 = time.perf_counter()
    rec: dict = {'method': 'POST', 'path': '/v1/workflows/run(streaming)'}
    events: list[str] = []
    first_event_s = None
    samples: dict = {}
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            rec['ttfb_s'] = round(time.perf_counter() - t0, 3)
            rec['status'] = resp.status
            rec['headers'] = _headers_of(resp)
            for line in resp:
                line = line.decode('utf-8', 'replace').strip()
                if not line:
                    continue
                if line.startswith('event:'):
                    events.append(line[6:].strip())
                    continue
                if not line.startswith('data:'):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                name = ev.get('event', '?')
                if first_event_s is None:
                    first_event_s = time.perf_counter() - t0
                events.append(name)
                if name not in samples:
                    d = ev.get('data') if isinstance(ev.get('data'), dict) else {}
                    samples[name] = {'top_keys': sorted(ev.keys()), 'data_keys': sorted(d.keys())}
                    if name == 'node_started':
                        samples[name]['node_type'] = d.get('node_type')
                if name == 'workflow_finished':
                    d = ev.get('data') or {}
                    out = d.get('outputs') or {}
                    txt = out.get('text') if isinstance(out, dict) else None
                    rec['run'] = {'status': d.get('status'), 'elapsed_time': d.get('elapsed_time'),
                                  'total_tokens': d.get('total_tokens'), 'error': d.get('error'),
                                  'text_head': txt[:40] if isinstance(txt, str) else None}
                if name == 'error':
                    rec['error_event'] = ev
    except urllib.error.HTTPError as exc:
        rec['status'] = exc.code
        raw = (exc.read() or b'').decode('utf-8', 'replace')
        try:
            rec['error_body'] = json.loads(raw)
        except ValueError:
            rec['body_head'] = raw[:500]
    except Exception as exc:  # noqa: BLE001
        rec['status'] = rec.get('status')
        rec['error'] = f'{type(exc).__name__}: {exc}'
    rec['wall_s'] = round(time.perf_counter() - t0, 3)
    rec['first_event_s'] = round(first_event_s, 3) if first_event_s is not None else None
    # 事件序列压缩：连续相同事件合并计数
    compact: list = []
    for e in events:
        if compact and compact[-1][0] == e:
            compact[-1][1] += 1
        else:
            compact.append([e, 1])
    rec['events'] = [f'{e}x{n}' if n > 1 else e for e, n in compact]
    rec['event_samples'] = samples
    return rec


# ───────────────────────────────────────────── tls / env

def tls_info(base: str) -> dict:
    u = urllib.parse.urlparse(base)
    host, port = u.hostname, u.port or 443
    out: dict = {'host': host, 'port': port}
    try:
        t0 = time.perf_counter()
        addrs = sorted({ai[4][0] for ai in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)})
        out['dns'] = {'addrs': addrs, 'elapsed_s': round(time.perf_counter() - t0, 3)}
    except Exception as exc:  # noqa: BLE001
        out['dns'] = {'error': f'{type(exc).__name__}: {exc}'}
        return out
    ctx = ssl.create_default_context()
    try:
        t0 = time.perf_counter()
        with socket.create_connection((host, port), timeout=10) as raw:
            t_tcp = time.perf_counter() - t0
            with ctx.wrap_socket(raw, server_hostname=host) as s:
                t_tls = time.perf_counter() - t0
                cert = s.getpeercert()
                out['tls'] = {
                    'verified': True, 'version': s.version(), 'cipher': s.cipher()[0],
                    'alpn': s.selected_alpn_protocol(), 'tcp_connect_s': round(t_tcp, 3),
                    'handshake_total_s': round(t_tls, 3),
                    'subject': dict(x[0] for x in cert.get('subject', ())),
                    'issuer': dict(x[0] for x in cert.get('issuer', ())),
                    'notBefore': cert.get('notBefore'), 'notAfter': cert.get('notAfter'),
                    'san': [v for k, v in cert.get('subjectAltName', ())][:10],
                }
    except ssl.SSLCertVerificationError as exc:
        out['tls'] = {'verified': False, 'error': str(exc)}
    except Exception as exc:  # noqa: BLE001
        out['tls'] = {'error': f'{type(exc).__name__}: {exc}'}
    return out


def env_info(label: str) -> dict:
    proxies = urllib.request.getproxies()
    return {
        'label': label, 'python': sys.version.split()[0], 'platform': platform.platform(),
        'hostname': socket.gethostname(), 'openssl': ssl.OPENSSL_VERSION,
        'urllib_proxies': {k: ('<set>' if v else '') for k, v in proxies.items()},
        'proxy_env': {k: '<set>' for k in os.environ if 'proxy' in k.lower()},
        'proxy_bypass_for_host': bool(proxies) and urllib.request.proxy_bypass('dify-test.frontnode.net'),
    }


# ───────────────────────────────────────────── stats

def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 3)


def summarize(recs: list[dict], key: str = 'wall_s') -> dict:
    ok = [r for r in recs if r.get('status') == 200 and (r.get('run') or {}).get('status') == 'succeeded']
    vals = [r[key] for r in ok if r.get(key) is not None]
    el = [float(r['run']['elapsed_time']) for r in ok if r['run'].get('elapsed_time') is not None]
    codes: dict = {}
    for r in recs:
        c = str(r.get('status')) + ('' if r.get('status') != 200 else '/' + str((r.get('run') or {}).get('status')))
        codes[c] = codes.get(c, 0) + 1
    return {'n': len(recs), 'ok': len(ok), 'codes': codes,
            f'{key}_p50': pct(vals, .5), f'{key}_p95': pct(vals, .95), f'{key}_max': max(vals) if vals else None,
            'server_elapsed_p50': pct(el, .5), 'server_elapsed_p95': pct(el, .95),
            'mean': round(statistics.mean(vals), 3) if vals else None}


# ───────────────────────────────────────────── plans

def plan_basic(base: str, key: str, n_block: int, n_stream: int) -> dict:
    res: dict = {}
    res['info'] = http('GET', base + '/info', key)
    res['parameters'] = http('GET', base + '/parameters', key)
    # 错误体格式（都不触发模型）
    res['err_bad_key'] = http('GET', base + '/info', 'app-invalid-probe-000000')
    res['err_no_auth'] = http('GET', base + '/info', None)
    res['err_missing_inputs'] = http('POST', base + '/workflows/run', key, {'response_mode': 'blocking', 'user': USER})
    res['err_bad_mode'] = http('POST', base + '/workflows/run', key,
                               {'inputs': SHORT_INPUTS, 'response_mode': 'bogus', 'user': USER})
    res['err_chat_on_workflow'] = http('POST', base + '/chat-messages', key,
                                       {'inputs': {}, 'query': '1', 'response_mode': 'blocking', 'user': USER})
    res['err_too_long_input'] = http('POST', base + '/workflows/run', key,
                                     {'inputs': {'system_prompt': '1', 'user_prompt': 'x' * 48001},
                                      'response_mode': 'blocking', 'user': USER})
    blocks = [run_blocking(base, key, SHORT_INPUTS) for _ in range(n_block)]
    streams = [run_streaming(base, key, SHORT_INPUTS) for _ in range(n_stream)]
    res['blocking'] = blocks
    res['streaming'] = streams
    res['summary'] = {'blocking': summarize(blocks), 'streaming': summarize(streams),
                      'streaming_first_event': summarize(streams, 'first_event_s')}
    return res


def plan_concurrency(base: str, key: str, levels: list[int]) -> dict:
    out: dict = {}
    for k in levels:
        barrier = threading.Barrier(k)
        recs: list = [None] * k

        def worker(i: int) -> None:
            barrier.wait()
            r = run_blocking(base, key, SHORT_INPUTS)
            r['t_start'] = round(time.time(), 3)
            recs[i] = r

        t0 = time.perf_counter()
        ths = [threading.Thread(target=worker, args=(i,)) for i in range(k)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        out[str(k)] = {'batch_wall_s': round(time.perf_counter() - t0, 3), 'summary': summarize(recs),
                       'records': recs}
        print(f'[concurrency {k}] {out[str(k)]["summary"]}', file=sys.stderr)
        time.sleep(2)
    return out


def plan_long(base: str, key: str, stream: bool, n: int = 1200, mode: str = 'blocking') -> dict:
    inputs = dict(LONG_INPUTS, user_prompt=LONG_INPUTS['user_prompt'].replace('1200', str(n)))
    out = {'long_n': n}
    if mode in ('blocking', 'both'):
        out['long_blocking'] = run_blocking(base, key, inputs, timeout=900)
    if stream or mode in ('streaming', 'both'):
        out['long_streaming'] = run_streaming(base, key, inputs, timeout=900)
    return out


def plan_keepalive(base: str, key: str, n: int) -> dict:
    """urllib 每次都发 `Connection: close`；这里用 http.client 复用一条连接，看服务端是否支持长连接。"""
    import http.client
    u = urllib.parse.urlparse(base)
    t0 = time.perf_counter()
    conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=120,
                                       context=ssl.create_default_context())
    conn.connect()
    connect_s = time.perf_counter() - t0
    recs = []
    body = json.dumps({'inputs': SHORT_INPUTS, 'response_mode': 'blocking', 'user': USER})
    for i in range(n):
        path = u.path + ('/parameters' if i == 0 else '/workflows/run')
        t1 = time.perf_counter()
        rec: dict = {'path': path, 'sock_reused': conn.sock is not None}
        try:
            if i == 0:
                conn.request('GET', path, headers={'Authorization': 'Bearer ' + key})
            else:
                conn.request('POST', path, body=body.encode(), headers={
                    'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
            resp = conn.getresponse()
            raw = resp.read()
            rec.update(status=resp.status, connection_hdr=resp.getheader('Connection'),
                       keep_alive_hdr=resp.getheader('Keep-Alive'), will_close=resp.will_close)
            if i:
                d = (json.loads(raw.decode('utf-8', 'replace')).get('data') or {})
                rec['run'] = {'status': d.get('status'), 'elapsed_time': d.get('elapsed_time')}
        except Exception as exc:  # noqa: BLE001
            rec['error'] = f'{type(exc).__name__}: {exc}'
            conn.close()
        rec['wall_s'] = round(time.perf_counter() - t1, 3)
        recs.append(rec)
    conn.close()
    runs = [r for r in recs[1:] if r.get('status') == 200]
    return {'connect_s': round(connect_s, 3), 'records': recs,
            'run_wall_p50': pct([r['wall_s'] for r in runs], .5)}


def plan_shim(shim_url: str, n: int) -> dict:
    """对照：经本机 llm_shim（OpenAI 协议 → dify-test 代理工作流）的顺序耗时。shim 不校验 key。"""
    recs = []
    for _ in range(n):
        r = http('POST', shim_url.rstrip('/') + '/chat/completions', 'not-checked', {
            'model': 'dify-test-proxy', 'stream': False,
            'messages': [{'role': 'system', 'content': SHORT_INPUTS['system_prompt']},
                         {'role': 'user', 'content': SHORT_INPUTS['user_prompt']}]}, timeout=300)
        js = r.pop('json', None)
        if isinstance(js, dict) and js.get('choices'):
            txt = ((js['choices'][0].get('message') or {}).get('content') or '')
            r['run'] = {'status': 'succeeded', 'text_head': txt[:40]}
        else:
            r['error_body'] = js
        r.pop('headers', None)
        recs.append(r)
    return {'records': recs, 'summary': summarize(recs)}


def summarize_dir(d: str) -> dict:
    """汇总 outputs/difytest_direct/*.json → summary.json（报告里的表格数据来源）。"""
    import glob
    out: dict = {'files': {}, 'calls': {'model_runs': 0, 'non_model': 0}}
    for f in sorted(glob.glob(os.path.join(d, '*.json'))):
        name = os.path.basename(f)
        if name == 'summary.json':
            continue
        with open(f, encoding='utf-8') as fh:
            js = json.load(fh)
        s: dict = {'env': js['env']['label'], 'plan': js['plan'], 'started_at': js.get('started_at')}
        net = js.get('net') or {}
        s['dns'] = (net.get('dns') or {}).get('addrs')
        tls = net.get('tls') or {}
        s['tls'] = {k: tls.get(k) for k in ('verified', 'version', 'tcp_connect_s', 'handshake_total_s')}
        b = js.get('basic')
        if b:
            s['summary'] = b['summary']
            s['x_version'] = (b['info'].get('headers') or {}).get('X-Version')
            out['calls']['model_runs'] += len(b['blocking']) + len(b['streaming'])
            out['calls']['non_model'] += 8
        c = js.get('concurrency')
        if c:
            s['levels'] = {k: dict(v['summary'], batch_wall_s=v['batch_wall_s']) for k, v in c.items()}
            out['calls']['model_runs'] += sum(v['summary']['n'] for v in c.values())
        k = js.get('keepalive')
        if k:
            s['keepalive'] = {'connect_s': k['connect_s'], 'run_wall_p50': k['run_wall_p50'],
                              'run_walls': [r['wall_s'] for r in k['records'][1:]]}
            out['calls']['model_runs'] += len(k['records']) - 1
            out['calls']['non_model'] += 1
        lg = js.get('long')
        if lg:
            for kk in ('long_blocking', 'long_streaming'):
                r = lg.get(kk)
                if r:
                    s[kk] = {'n': lg.get('long_n', 1200), 'status': r.get('status'), 'wall_s': r.get('wall_s'),
                             'first_event_s': r.get('first_event_s'), 'run': r.get('run'),
                             'error': r.get('error') or r.get('error_body')}
                    out['calls']['model_runs'] += 1
        sh = js.get('shim')
        if sh:
            s['summary'] = sh['summary']
            out['calls']['model_runs'] += sh['summary']['n']
        out['files'][name] = s
    return out


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == '--summarize':
        res = summarize_dir(sys.argv[2])
        with open(os.path.join(sys.argv[2], 'summary.json'), 'w', encoding='utf-8') as fh:
            fh.write(json.dumps(res, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps(res['calls']))
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument('--label', required=True)
    ap.add_argument('--base', default=os.environ.get('DIFYTEST_BASE', DEFAULT_BASE))
    ap.add_argument('--plan', choices=['basic', 'concurrency', 'long', 'keepalive', 'shim', 'tls'], default='basic')
    ap.add_argument('--shim-url', default='http://127.0.0.1:8099/v1')
    ap.add_argument('--shim-n', type=int, default=3)
    ap.add_argument('--long-stream', action='store_true', help='long 计划额外跑一次 streaming')
    ap.add_argument('--long-n', type=int, default=1200, help='long 计划要求输出 1..N')
    ap.add_argument('--long-mode', choices=['blocking', 'streaming', 'both'], default='blocking')
    ap.add_argument('--keepalive-n', type=int, default=6)
    ap.add_argument('--blocking', type=int, default=10)
    ap.add_argument('--streaming', type=int, default=5)
    ap.add_argument('--levels', default='2,4,8,12')
    ap.add_argument('--key-env', default='DIFYTEST_KEY')
    ap.add_argument('--key-file')
    ap.add_argument('--key-stdin', action='store_true')
    ap.add_argument('--key-wsl')
    ap.add_argument('--out', default='-')
    ap.add_argument('--payload', help='测试 msg_parser 小流程（F-A~F-D）时用：inputs 改为 {"payload": <该字符串>}')
    args = ap.parse_args()
    if args.payload is not None:
        SHORT_INPUTS.clear()
        SHORT_INPUTS['payload'] = args.payload

    base = args.base.rstrip('/')
    result: dict = {'probe': 'difytest_direct', 'plan': args.plan, 'base': base,
                    'started_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'env': env_info(args.label),
                    'net': tls_info(base)}
    if args.plan == 'shim':
        result['shim'] = plan_shim(args.shim_url, args.shim_n)
    elif args.plan != 'tls':
        key = load_key(args)
        if args.plan == 'basic':
            result['basic'] = plan_basic(base, key, args.blocking, args.streaming)
        elif args.plan == 'concurrency':
            result['concurrency'] = plan_concurrency(base, key, [int(x) for x in args.levels.split(',') if x])
        elif args.plan == 'long':
            result['long'] = plan_long(base, key, args.long_stream, args.long_n, args.long_mode)
        elif args.plan == 'keepalive':
            result['keepalive'] = plan_keepalive(base, key, args.keepalive_n)
        del key
    result['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out == '-':
        sys.stdout.write(text + '\n')
    else:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, 'w', encoding='utf-8') as fh:
            fh.write(text + '\n')
        print(f'wrote {args.out}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
