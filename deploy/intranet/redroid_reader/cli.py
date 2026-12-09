"""Forward verified QTrade message facts for exactly one configured Redroid slot."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from urllib import error, parse
from uuid import uuid4

from reader_common import (
    PROTOCOL,
    ReceiverTlsError,
    Sender,
    encode,
    stamp,
    valid_ascii_token,
    validate_receiver_url,
)
from redroid_reader import presence, source


def configuration():
    def absolute(key, required=True):
        value = os.getenv(key, '')
        if not value and not required:
            return None
        path = Path(value)
        if not path.is_absolute():
            raise source.SourceError(key + '_PATH_REQUIRED')
        return path

    slot = os.getenv('QTRADE_ACCOUNT_SLOT', '')
    src = os.getenv('QIDIAN_SOURCE_ID', '').strip()
    token = os.getenv('QIDIAN_API_KEY', '')
    url = os.getenv('RECEIVER_URL', '')
    if not re.fullmatch(r'qd[0-9]{2}', slot) or not src or len(src) > 255 or not valid_ascii_token(token):
        raise source.SourceError('SLOT_OR_SOURCE_CONFIG_INVALID')
    validate_receiver_url(url, source.SourceError)
    peer = os.getenv('QTRADE_PRIVATE_PEER') or None
    if peer is not None and not re.fullmatch(r'[1-9][0-9]{0,19}', peer):
        raise source.SourceError('PRIVATE_PEER_INVALID')
    mode = os.getenv('QTRADE_START_MODE', 'latest')
    if mode not in ('latest', 'history', 'latest_inbound', 'after_seq'):
        raise source.SourceError('START_MODE_INVALID')
    after = os.getenv('QTRADE_AFTER_EVENT_SEQ', '')
    if mode == 'after_seq' and (not re.fullmatch(r'[0-9]{1,19}', after) or int(after) > 2**63-1):
        raise source.SourceError('AFTER_EVENT_SEQ_INVALID')
    db = absolute('QTRADE_AGENT_DB')
    state = absolute('QIDIAN_STATE_DIR')
    ca = absolute('HTTP_CA_FILE', False)
    media = absolute('QTRADE_MEDIA_DIR', False)
    presence_key = absolute('QTRADE_STATUS_API_KEY_FILE', False)
    presence_url = presence.status_url(os.getenv('QTRADE_STATUS_BASE_URL'), presence_key, slot)
    stop = absolute('HX_READER_STOP_FILE', False)
    if stop and (stop.parent.resolve() != state.resolve() or stop.name in ('relay.sqlite3', 'relay.lock')):
        raise source.SourceError('STOP_PATH_INVALID')
    if ca and not ca.is_file():
        raise source.SourceError('CA_FILE_UNAVAILABLE')
    if state.resolve() == db.parent.resolve():
        raise source.SourceError('STATE_REQUIRES_SEPARATE_DIRECTORY')

    def number(key, default, upper):
        n = int(os.getenv(key) or default)
        if not 1 <= n <= upper:
            raise source.SourceError(key + '_INVALID')
        return n
    return SimpleNamespace(slot=slot, source=src, token=token, url=url, state=state, db=db, ca=ca,
                           media=media, presence_url=presence_url, presence_key=presence_key, stop=stop, mode=mode, peer=peer, after_seq=int(after) if mode=='after_seq' else None, limit=number('QTRADE_BATCH_SIZE', 20, 100),
                           interval=number('POLL_INTERVAL_SECONDS', 5, 3600),
                           heartbeat=number('HEARTBEAT_SECONDS', 30, 86400))


def code(exc):
    if isinstance(exc, error.HTTPError):
        return 'HTTP_' + str(exc.code)
    if isinstance(exc, (source.SourceError, ReceiverTlsError)):
        return str(exc)
    if type(exc) is ValueError and str(exc) in ('RECEIVER_ACK_TOO_LARGE', 'RECEIVER_ACK_MISMATCH'):
        return str(exc)
    return type(exc).__name__


def emit(event, **safe):
    print(encode(dict(event=event, **safe)), flush=True)


class Journal:
    def __init__(self, cfg):
        self.db = sqlite3.connect(cfg.state / 'relay.sqlite3', timeout=10)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL,
                cursor_json TEXT,heartbeat_at REAL NOT NULL DEFAULT 0,last_error TEXT);
            CREATE TABLE IF NOT EXISTS latest_presence (id INTEGER PRIMARY KEY CHECK(id=1), view_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sent_ids (wire_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS queue (seq INTEGER PRIMARY KEY,payload TEXT NOT NULL,count INTEGER NOT NULL);
        """)
        scope = [cfg.source, cfg.slot, str(cfg.db.resolve()), cfg.url]
        if cfg.peer is not None:
            scope.append(cfg.peer)
        binding = encode(scope)
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO meta(id,binding) VALUES(1,?)', (binding,))
            if self.db.execute('SELECT binding FROM meta').fetchone()[0] != binding:
                raise source.SourceError('STATE_BINDING_CONFLICT')
        self.cfg = cfg
        self.probe = presence.Probe(cfg) if cfg.presence_url else None

    def capture(self, force_heartbeat=False):
        cfg = self.cfg
        payload, last_heartbeat = self.db.execute('SELECT cursor_json,heartbeat_at FROM meta').fetchone()
        cursor = json.loads(payload) if payload is not None else None
        failure = None
        try:
            with closing(source.open_source(cfg.db)) as db:
                source.check_schema(db)
                status, messages, next_cursor = source.page(db, cfg, cursor, self.seen)
        except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, OverflowError) as exc:
            failure = code(exc)
            next_cursor = cursor
            messages = []
            status = dict(client_running=None, logged_in=None, online=None, account_id=None, observed_at=stamp(),
                          capture_status='source_unavailable', error_code=failure, source_mode='qtrade_normalized')
        native = self.probe.sample(status.get('account_id'), wait=force_heartbeat) if self.probe else None
        if native:
            status.update(native)
        now = time.time()
        with self.db:
            if native:
                self.db.execute('INSERT OR REPLACE INTO latest_presence VALUES(1,?)', (encode(native),))
            self.db.execute('UPDATE meta SET cursor_json=?,last_error=?',
                            (encode(next_cursor) if next_cursor is not None else None, failure))
            if messages or force_heartbeat or now - last_heartbeat >= cfg.heartbeat:
                batch = encode(dict(protocol=PROTOCOL, source_id=cfg.source, batch_id=uuid4().hex,
                                    status=status, messages=messages))
                if len(batch.encode()) > 64 * 1024 * 1024:
                    raise source.SourceError('WIRE_BATCH_LIMIT')
                if not messages:
                    self.db.execute('DELETE FROM queue WHERE count=0')
                self.db.execute('INSERT INTO queue(payload,count) VALUES(?,?)', (batch, len(messages)))
                self.db.executemany('INSERT INTO sent_ids VALUES(?)', ((m['message_id'],) for m in messages))
                self.db.execute('UPDATE meta SET heartbeat_at=?', (now,))
        return len(messages), failure

    def seen(self, mid):
        return self.db.execute('SELECT 1 FROM sent_ids WHERE wire_id=?', (mid,)).fetchone() is not None

    def flush(self, sender):
        batches = messages = 0
        while batches < 8:
            row = self.db.execute('SELECT seq,payload,count FROM queue ORDER BY seq LIMIT 1').fetchone()
            if row is None:
                break
            sender.send(row[1])
            with self.db:
                self.db.execute('DELETE FROM queue WHERE seq=?', (row[0],))
            batches += 1
            messages += row[2]
        return batches, messages


@contextmanager
def single_instance(cfg):
    cfg.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (cfg.state / 'relay.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise source.SourceError('INSTANCE_RUNNING') from None
        journal = Journal(cfg)
        try:
            yield journal
        finally:
            journal.db.close()


def inspect_local(cfg):
    path = cfg.state / 'relay.sqlite3'
    if not path.is_file():
        return dict(status='uninitialized', queued_batches=0, queued_messages=0)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        queued, rows = db.execute('SELECT COUNT(*),COALESCE(SUM(count),0) FROM queue').fetchone()
        cursor, last_error = db.execute('SELECT cursor_json,last_error FROM meta').fetchone()
        info = dict(status='initialized', phase=json.loads(cursor)['phase'] if cursor else None,
                    queued_batches=queued, queued_messages=rows, source_error=last_error)
        if cfg.presence_url and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='latest_presence'").fetchone():
            stored = db.execute('SELECT view_json FROM latest_presence WHERE id=1').fetchone()
            if stored:
                native = json.loads(stored[0])
                checked = native.get('native_checked_at')
                if checked is not None and not presence.is_fresh(checked):
                    native = presence.unknown('stale')
                info.update(native)
        return info


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check-config', 'check-source', 'status', 'once', 'run'])
    action = parser.parse_args(argv).action
    os.umask(0o077)
    try:
        cfg = configuration()
        if action == 'check-config':
            Sender(cfg)
            emit(action, status='ok')
            return 0
        if action == 'check-source':
            with closing(source.open_source(cfg.db)) as db:
                source.check_schema(db)
                uid, _, row = source.identity(db, cfg.slot)
            view = presence.Probe(cfg).sample(uid, wait=True) if cfg.presence_url else {}
            emit(action, status='ok', recorded_account_state=row['state'], **view)
            return 0
        if action == 'status':
            emit(action, **inspect_local(cfg))
            return 0
        sender = Sender(cfg)
        done = threading.Event()
        if action == 'run':
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, lambda *_: done.set())
        with single_instance(cfg) as journal:
            while not done.is_set() and not (cfg.stop and cfg.stop.exists()):
                delivered = queued = batches = 0
                failure = None
                try:
                    # Retry one-shot send failures with the exact original bytes before any new capture.
                    pending = journal.db.execute('SELECT 1 FROM queue LIMIT 1').fetchone()
                    if action == 'run' or pending is None:
                        queued, failure = journal.capture(force_heartbeat=action == 'once')
                    batches, delivered = journal.flush(sender)
                except Exception as exc:
                    failure = code(exc)
                emit('cycle', captured=queued, acknowledged=delivered, batches=batches, error=failure)
                if action == 'once':
                    return int(bool(failure))
                if queued < cfg.limit or failure:
                    for _ in range(cfg.interval):
                        if done.wait(1) or cfg.stop and cfg.stop.exists():
                            break
        return 0
    except Exception as exc:
        emit('error', reason=code(exc))
        return 1


if __name__ == '__main__':
    sys.exit(main())
