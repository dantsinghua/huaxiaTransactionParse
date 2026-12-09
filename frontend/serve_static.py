#!/usr/bin/env python3
"""纯静态前端托管脚本（仅托管 frontend/ 下的 HTML/CSS/ES-Module JS 静态资源，零后端/BFF 业务逻辑）。

生产环境推荐直接由 Nginx 托管 `frontend/` 目录（参见 `deploy/nginx/huaxia-separated.conf`）。
"""
from __future__ import annotations

import argparse
from functools import partial
import http.server
from pathlib import Path
import socketserver

FRONTEND_DIR = Path(__file__).resolve().parent


class ThreadedStaticServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='托管 frontend/ 纯静态前端文件（零 BFF 耦合）')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=18180)
    args = ap.parse_args(argv)

    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(FRONTEND_DIR))
    with ThreadedStaticServer((args.host, args.port), handler) as srv:
        host, port = srv.server_address[:2]
        print(f'[FRONTEND] Serving pure static frontend ({FRONTEND_DIR}) on http://{host}:{port}')
        srv.serve_forever()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
