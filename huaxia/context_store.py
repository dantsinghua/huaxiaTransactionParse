"""Task-owned durable inbox/state. Never writes the native QiDian database."""
import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from huaxia.context_amendments import am_reference

from huaxia.context_engine import validate_message, initial_state, _date, _instant, _scope_date


def scope_key(message):
    return hashlib.sha256((message['source_account_id']+'|'+message['conversation_id']+'|'+_scope_date(message)).encode()).hexdigest()


MUTABLE_MESSAGE_FIELDS = {'original_images', 'source_text_complete'}


def immutable_content_differs(old_message, new_message):
    return ({k: v for k, v in old_message.items() if k not in MUTABLE_MESSAGE_FIELDS}
            != {k: v for k, v in new_message.items() if k not in MUTABLE_MESSAGE_FIELDS})


def mark_failed_state(state, message_id):
    state.setdefault('blocked_inquiries', {}).update(
        {i['inquiry_id']: message_id for i in state['inquiries'] if i['status'] != 'cancelled'}
    )
    state.setdefault('issues', []).append({'message_id': message_id, 'code': 'DIFY_CALL_FAILED_REVIEW_REQUIRED'})
    state['issues'] = state['issues'][-20:]
    return state


def response_status(claim, response):
    """Validate response scope/date/version/security contract and return persisted message status."""
    message = claim['message']
    previous = claim['state']
    state = response['state']
    if response.get('message_id') != message['message_id']:
        raise ValueError('RESPONSE_MESSAGE_MISMATCH')
    if state.get('conversation_id') != message['conversation_id'] or state.get('source_account_id') != message['source_account_id']:
        raise ValueError('RESPONSE_SCOPE_MISMATCH')
    if state.get('business_date') != previous.get('business_date'):
        raise ValueError('RESPONSE_DATE_MISMATCH')
    processing = response.get('processing_status')
    changes = response.get('changes')
    if processing == 'security_blocked' and (state != previous or changes or response.get('security', {}).get('verdict') != 'block'):
        raise ValueError('SECURITY_BLOCK_STATE_CHANGED')
    mid = message['message_id']
    applied = (
        state.get('last_message_id') == mid
        and mid in state.get('seen_message_ids', [])
        and mid not in previous.get('seen_message_ids', [])
    )
    unchanged = processing in ('duplicate', 'security_blocked') or (processing == 'needs_clarification' and not applied)
    expected = claim['version'] + (0 if unchanged else 1)
    if type(state.get('version')) is not int or state['version'] != expected:
        raise ValueError('STATE_VERSION_INVALID')
    if 'version' in response and (type(response['version']) is not int or response['version'] != expected):
        raise ValueError('STATE_VERSION_INVALID')
    if unchanged:
        def business_state(value):
            result = dict(value)
            if processing == 'needs_clarification':
                for key in ('issues', 'blocked_inquiries'):
                    result.pop(key, None)
            for key, empty in (('business_quotes', {}), ('message_quote_links', {}),
                               ('collateral_records', []), ('collateral_seen_ids', [])):
                result.setdefault(key, empty)
            return result
        if changes or business_state(state) != business_state(previous):
            raise ValueError('STATE_VERSION_INVALID')
    return 'security_blocked' if processing == 'security_blocked' else 'needs_review' if processing == 'needs_clarification' else 'processed'


class ContextStore:
    def __init__(self,path):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.path,timeout=20)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS messages(
          message_id TEXT PRIMARY KEY,scope_key TEXT NOT NULL,occurred_at TEXT NOT NULL,
          source_sequence INTEGER NOT NULL,raw_json TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',
          received_at REAL NOT NULL,parsed_json TEXT,error TEXT,attempts INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS messages_scope_order ON messages(scope_key,occurred_at,source_sequence);
        CREATE TABLE IF NOT EXISTS conversations(
          scope_key TEXT PRIMARY KEY,version INTEGER NOT NULL,state_json TEXT NOT NULL,
          lease_id TEXT,lease_until REAL NOT NULL DEFAULT 0,updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS revisions(
          scope_key TEXT NOT NULL,inquiry_id TEXT NOT NULL,version INTEGER NOT NULL,
          message_id TEXT NOT NULL,revision_json TEXT NOT NULL,
          PRIMARY KEY(scope_key,inquiry_id,version));
        CREATE TABLE IF NOT EXISTS runs(
          run_id TEXT PRIMARY KEY,scope_key TEXT NOT NULL,message_id TEXT NOT NULL,
          started_at REAL NOT NULL,elapsed_seconds REAL NOT NULL,result_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cursors(
          source_id TEXT PRIMARY KEY,cursor_json TEXT NOT NULL,updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS attachments(
          message_id TEXT PRIMARY KEY,metadata_json TEXT NOT NULL,updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS source_quality(
          message_id TEXT PRIMARY KEY,complete INTEGER NOT NULL,updated_at REAL NOT NULL);
        ''')

    def close(self):self.db.close()

    def _message_scope(self,message):
        key=scope_key(message)
        reference,_,error=am_reference(message)
        if not reference or error:return key
        row=self.db.execute('SELECT scope_key,raw_json FROM messages WHERE message_id=?',(reference,)).fetchone()
        if row:
            source=json.loads(row['raw_json'])
            if (all(source.get(k)==message[k] for k in ('source_account_id','conversation_id'))
                    and _instant(source)<=_instant(message)):
                return row['scope_key']
        return key

    def ingest(self,messages):
        inserted=0
        with self.db:
            for message in messages:
                validate_message(message);key=self._message_scope(message)
                encoded=json.dumps(message,ensure_ascii=False,sort_keys=True)
                old=self.db.execute('SELECT scope_key,raw_json FROM messages WHERE message_id=?',(message['message_id'],)).fetchone()
                if old:key=old['scope_key']
                if 'source_text_complete' in message:
                    if not isinstance(message['source_text_complete'],bool):raise ValueError('SOURCE_QUALITY_NOT_BOOLEAN')
                    self.db.execute('INSERT INTO source_quality VALUES(?,?,?) ON CONFLICT(message_id) DO UPDATE SET complete=excluded.complete,updated_at=excluded.updated_at',
                                    (message['message_id'],int(message['source_text_complete']),time.time()))
                if message.get('original_images'):
                    self.db.execute('INSERT INTO attachments VALUES(?,?,?) ON CONFLICT(message_id) DO UPDATE SET metadata_json=excluded.metadata_json,updated_at=excluded.updated_at',
                                    (message['message_id'],json.dumps(message['original_images'],ensure_ascii=False),time.time()))
                if old:
                    # The caller must issue a distinct revision ID for changed source bytes.
                    if immutable_content_differs(json.loads(old['raw_json']), message):
                        raise ValueError('MESSAGE_ID_CONTENT_CONFLICT')
                    if message.get('source_text_complete') is False:
                        conv=self.db.execute('SELECT state_json FROM conversations WHERE scope_key=?',(key,)).fetchone()
                        prior=json.loads(conv['state_json'])
                        affected=[i['inquiry_id'] for i in prior['inquiries'] if any(message['message_id'] in proof.get('message_ids',[]) for proof in i.get('field_sources',{}).values())]
                        if affected:
                            prior.setdefault('blocked_inquiries',{}).update({iid:message['message_id'] for iid in affected})
                            if message['message_id'] in prior.get('sources',{}):prior['sources'][message['message_id']]['source_text_complete']=False
                            self.db.execute('UPDATE conversations SET state_json=? WHERE scope_key=?',(json.dumps(prior,ensure_ascii=False),key))
                    continue
                seq=message.get('source_sequence',0)
                if isinstance(seq,bool) or not isinstance(seq,int):raise ValueError('SOURCE_SEQUENCE_INVALID')
                self.db.execute('INSERT INTO messages(message_id,scope_key,occurred_at,source_sequence,raw_json,received_at) VALUES(?,?,?,?,?,?)',
                                (message['message_id'],key,_instant(message).isoformat(),seq,encoded,time.time()))
                self.db.execute('INSERT OR IGNORE INTO conversations(scope_key,version,state_json,updated_at) VALUES(?,?,?,?)',
                                (key,0,json.dumps(initial_state(message),ensure_ascii=False),time.time()))
                inserted+=1
        return inserted

    def claim(self,scope=None,lease_seconds=180):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            now=time.time();params=[now]
            sql='''SELECT c.* FROM conversations c WHERE c.lease_until<? AND EXISTS
            (SELECT 1 FROM messages m WHERE m.scope_key=c.scope_key AND m.status='pending')'''
            if scope:sql+=' AND c.scope_key=?';params.append(scope)
            sql+=' ORDER BY c.updated_at LIMIT 1'
            conv=self.db.execute(sql,params).fetchone()
            if conv is None:self.db.commit();return None
            row=self.db.execute("SELECT * FROM messages WHERE scope_key=? AND status='pending' ORDER BY occurred_at,source_sequence,received_at,message_id LIMIT 1",(conv['scope_key'],)).fetchone()
            lease=uuid.uuid4().hex
            self.db.execute('UPDATE conversations SET lease_id=?,lease_until=? WHERE scope_key=?',(lease,now+lease_seconds,conv['scope_key']))
            self.db.execute('UPDATE messages SET attempts=attempts+1 WHERE message_id=?',(row['message_id'],))
            self.db.commit()
            history=self.db.execute('''SELECT raw_json FROM messages WHERE scope_key=? AND message_id<>? AND status<>'security_blocked'
                AND COALESCE(json_extract(parsed_json,'$.privacy_filtered'),0)=0 AND
                (occurred_at<? OR (occurred_at=? AND source_sequence<?) OR
                 (occurred_at=? AND source_sequence=? AND received_at<?))
                ORDER BY occurred_at DESC,source_sequence DESC,received_at DESC LIMIT 16''',
                (conv['scope_key'],row['message_id'],row['occurred_at'],row['occurred_at'],row['source_sequence'],
                 row['occurred_at'],row['source_sequence'],row['received_at'])).fetchall()
            message=json.loads(row['raw_json'])
            attachments=self.db.execute('SELECT metadata_json FROM attachments WHERE message_id=?',(row['message_id'],)).fetchone()
            if attachments:message['original_images']=json.loads(attachments['metadata_json'])
            quality=self.db.execute('SELECT complete FROM source_quality WHERE message_id=?',(row['message_id'],)).fetchone()
            if quality:message['source_text_complete']=bool(quality['complete'])
            return {'scope_key':conv['scope_key'],'lease_id':lease,'version':conv['version'],
                    'message':message,'state':json.loads(conv['state_json']),
                    'history':[json.loads(h['raw_json']) for h in reversed(history)]}
        except Exception:self.db.rollback();raise

    def commit_result(self,claim,response,elapsed_seconds,run_id=None):
        state=response['state'];message=claim['message']
        status=response_status(claim,response)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            live=self.db.execute('SELECT * FROM conversations WHERE scope_key=?',(claim['scope_key'],)).fetchone()
            stored=self.db.execute('SELECT scope_key,status FROM messages WHERE message_id=?',(message['message_id'],)).fetchone()
            if (not live or not stored or stored['scope_key']!=claim['scope_key'] or stored['status']!='pending'
                    or live['lease_id']!=claim['lease_id'] or live['version']!=claim['version']
                    or json.loads(live['state_json'])!=claim['state']):
                raise ValueError('STALE_RESPONSE_NOT_COMMITTED')
            self.db.execute('UPDATE conversations SET version=?,state_json=?,lease_id=NULL,lease_until=0,updated_at=? WHERE scope_key=?',
                            (state['version'],json.dumps(state,ensure_ascii=False),time.time(),claim['scope_key']))
            self.db.execute('UPDATE messages SET status=?,parsed_json=?,error=NULL WHERE message_id=?',
                            (status,json.dumps({k:v for k,v in response.items() if k!='state'},ensure_ascii=False),message['message_id']))
            for change in response.get('changes',[]):
                if 'revision' not in change:continue
                rev=change['revision']
                self.db.execute('INSERT INTO revisions VALUES(?,?,?,?,?)',
                                (claim['scope_key'],change['inquiry_id'],rev['version'],message['message_id'],json.dumps(rev,ensure_ascii=False)))
            self.db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)',(run_id or uuid.uuid4().hex,claim['scope_key'],message['message_id'],time.time()-elapsed_seconds,elapsed_seconds,json.dumps(response,ensure_ascii=False)))
            self.db.commit()
        except Exception:self.db.rollback();raise

    def fail(self,claim,error,retry=True):
        with self.db:
            row=self.db.execute('SELECT lease_id,state_json FROM conversations WHERE scope_key=?',(claim['scope_key'],)).fetchone()
            if row and row['lease_id']==claim['lease_id']:
                state=mark_failed_state(json.loads(row['state_json']),claim['message']['message_id'])
                self.db.execute('UPDATE conversations SET lease_id=NULL,lease_until=0,state_json=? WHERE scope_key=?',
                                (json.dumps(state,ensure_ascii=False),claim['scope_key']))
                self.db.execute('UPDATE messages SET status=?,error=? WHERE message_id=?',
                                ('pending' if retry else 'needs_review',error,claim['message']['message_id']))

    def stats(self):
        return {'messages':self.db.execute('SELECT count(*) FROM messages').fetchone()[0],
                'message_status':{r[0]:r[1] for r in self.db.execute('SELECT status,count(*) FROM messages GROUP BY status')},
                'conversations':self.db.execute('SELECT count(*) FROM conversations').fetchone()[0],
                'revisions':self.db.execute('SELECT count(*) FROM revisions').fetchone()[0],
                'runs':self.db.execute('SELECT count(*) FROM runs').fetchone()[0]}

    def states(self):
        return [{'scope_key':r['scope_key'],'state':json.loads(r['state_json'])} for r in self.db.execute('SELECT scope_key,state_json FROM conversations ORDER BY updated_at DESC')]
