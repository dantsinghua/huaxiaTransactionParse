"""Account-bound, read-only QTrade native presence. Never routes a message."""
import ipaddress
import json
import math
import os
import re
import ssl
import stat
import threading
import time
from urllib import parse, request

from reader_common import NoRedirect
from redroid_reader.source import SourceError


def is_fresh(checked, now=None):
    return type(checked) in (int, float) and math.isfinite(checked) and 0 <= (time.time() if now is None else now) - checked <= 60


def status_url(base, keyfile, slot):
    if not base and not keyfile:
        return None
    if not base or keyfile is None:
        raise SourceError('STATUS_URL_AND_KEY_FILE_REQUIRED')
    parts = parse.urlsplit(base)
    if (parts.scheme not in ('https', 'http') or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.fragment or parts.query or re.search(r'[\x00-\x20\x7f]', base)):
        raise SourceError('STATUS_URL_INVALID')
    port = parts.port
    if parts.scheme == 'http':
        host = parts.hostname
        if host == 'localhost':
            # Keep a plaintext token on loopback even with a customized hosts file.
            parts = parts._replace(netloc='127.0.0.1' + (':' + str(port) if port is not None else ''))
        else:
            try:
                safe = ipaddress.ip_address(host).is_loopback
            except ValueError:
                safe = False
            if not safe:
                raise SourceError('STATUS_HTTP_REQUIRES_LOOPBACK')
    return parts._replace(path=parts.path.rstrip('/') + '/accounts/' + slot + '/session-reset').geturl()


def read_token(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SourceError('STATUS_KEY_FILE_INVALID')
        raw = stream.read(8193)
    token = raw.removesuffix(b'\n').removesuffix(b'\r')
    if not token or len(raw) > 8192 or any(ch < 33 or ch > 126 for ch in token):
        raise SourceError('STATUS_KEY_FILE_INVALID')
    return token.decode('ascii')


def fetch(cfg):
    client = request.build_opener(request.ProxyHandler({}), NoRedirect(),
                                  request.HTTPSHandler(context=ssl.create_default_context(cafile=cfg.ca)))
    req = request.Request(cfg.presence_url, headers={'Accept':'application/json',
                                                    'Authorization':'Bearer ' + read_token(cfg.presence_key)})
    with client.open(req, timeout=2) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise SourceError('STATUS_RESPONSE_TOO_LARGE')
    return json.loads(raw)


def unknown(reason):
    return dict(client_running=None, logged_in=None, online=None, presence_evidence='qtrade_native_' + reason)


def evaluate(body, slot, uid, now):
    data = body.get('data') if isinstance(body, dict) and body.get('ok') is True else None
    if not isinstance(data, dict) or data.get('available') is not True:
        return unknown('unavailable')
    if data.get('account_id') != slot or not uid or data.get('account_uid') != uid:
        return unknown('identity_mismatch')
    channel = data.get('channel_status')
    if not isinstance(channel, dict):
        return unknown('invalid')
    checked = channel.get('native_checked_at')
    if not is_fresh(checked, now):
        return unknown('stale')
    state = channel.get('native_state')
    if state not in ('online', 'offline'):
        return unknown('unknown')
    online = state == 'online'
    return dict(client_running=True if online else None, logged_in=True if online else None, online=online,
                presence_evidence='qtrade_native_status', native_checked_at=checked)


class Probe:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.worker = None
        self.key = None
        self.next_check = 0.0
        self.result = unknown('pending')

    def _refresh(self, uid):
        try:
            result = evaluate(fetch(self.cfg), self.cfg.slot, uid, time.time())
        except Exception:
            # Bodies, auth failures and request exceptions can contain private values.
            result = unknown('unavailable')
        with self.lock:
            self.result = result

    def sample(self, uid, wait=False):
        if not uid:
            return unknown('identity_mismatch')
        with self.lock:
            now = time.monotonic()
            if ((self.worker is None or not self.worker.is_alive())
                    and (self.key != uid or now >= self.next_check)):
                if self.key != uid:
                    self.result = unknown('pending')
                self.key = uid
                self.next_check = now + 5
                self.worker = threading.Thread(target=self._refresh, args=(uid,), daemon=True)
                self.worker.start()
            worker = self.worker
        if wait and worker:
            worker.join(timeout=2.5)
        with self.lock:
            if self.key != uid:
                return unknown('identity_mismatch')
            result = dict(self.result)
        checked = result.get('native_checked_at')
        if checked is not None and not is_fresh(checked):
            return unknown('stale')
        return result
