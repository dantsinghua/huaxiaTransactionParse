import copy,json,math,tempfile,unittest
from pathlib import Path
from huaxia.master_data import MasterData
from huaxia.entity_resolution import resolve_entity
from huaxia.release_policy import assess_release
from huaxia.context_engine import apply_events
from huaxia.context_workflow import prepare_context,prepare_prompt
from scripts.check_intranet_readiness import check

class ProductionMatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.store=MasterData(Path(self.tmp.name)/'master.sqlite');self.addCleanup(self.store.close)
        self.store.upsert_many([{'entity_id':'a','entity_type':'account','name':'青林理财稳健3号','aliases':['青林3号'],'metadata':{'institution_id':'org-a','active':True}}],reviewed=True)
    def test_pending_alias_not_used_until_independent_review(self):
        pending=self.store.propose_alias('a','稳三','maker','m1')
        self.assertNotEqual(resolve_entity('稳三','account',self.store.snapshot())['match_status'],'matched')
        with self.assertRaisesRegex(ValueError,'MAKER_CHECKER_REQUIRED'):self.store.review_alias(pending['proposal_id'],'maker',True,1)
        self.store.review_alias(pending['proposal_id'],'checker',True,1)
        r=resolve_entity('稳三','account',self.store.snapshot());self.assertEqual(r['entity_id'],'a');self.assertEqual(r['entity_version'],2)
    def test_stale_review_cannot_overwrite_newer_master(self):
        pending=self.store.propose_alias('a','稳三','maker','m1')
        self.store.upsert_many([{'entity_id':'a','entity_type':'account','name':'青林理财稳健3号新名'}],True)
        before=self.store.snapshot()
        with self.assertRaisesRegex(ValueError,'ENTITY_VERSION_CONFLICT'):self.store.review_alias(pending['proposal_id'],'checker',True,1)
        self.assertEqual(before,self.store.snapshot())
    def test_rejection_does_not_change_master(self):
        p=self.store.propose_alias('a','别名','maker','m1');before=self.store.snapshot();self.store.review_alias(p['proposal_id'],'checker',False,1);self.assertEqual(before,self.store.snapshot())
    def test_alias_collision_rolls_back_and_does_not_promote(self):
        import copy
        import secrets
        import tempfile
        from pathlib import Path
        from huaxia.master_data import MasterData
        from huaxia.entity_resolution import resolve_entity
    
        def label():
            return ''.join((chr(19968 + secrets.randbelow(1800)) for _ in range(10)))
        records = [{'entity_id': secrets.token_hex(10), 'entity_type': 'account', 'name': label(), 'aliases': [label()], 'metadata': {}} for _ in range(3)]
        shared = label()
    
        def assert_entities_preserved(rows):
            snapshot = db.snapshot()
            actual = {r['entity_id']: r for r in snapshot['records']}
            self.assertEqual(set(actual), {r['entity_id'] for r in rows})
            for row in rows:
                stored = actual[row['entity_id']]
                self.assertEqual(stored['name'], row['name'])
                self.assertEqual(set(stored['aliases']), set(row['aliases']))
                self.assertEqual(resolve_entity(row['name'], 'account', snapshot)['entity_id'], row['entity_id'])
            match = resolve_entity(shared, 'account', snapshot)
            self.assertEqual(match['match_status'], 'ambiguous')
            self.assertIsNone(match['entity_id'])
            self.assertEqual({r['entity_id'] for r in match['candidates']}, {r['entity_id'] for r in rows if shared in r['aliases']})
            self.assertEqual({r[0] for r in db.db.execute('SELECT entity_id FROM alias WHERE entity_type=? AND label=?', ('account', shared))}, {r['entity_id'] for r in rows if shared in r['aliases']})
        with tempfile.TemporaryDirectory() as directory:
            db = MasterData(Path(directory) / 'alias-policy-v2.db')
            try:
                rows = copy.deepcopy(records[:2])
                rows[0]['aliases'].append(shared)
                db.upsert_many([rows[0]], reviewed=True)
                self.assertEqual(resolve_entity(shared, 'account', db.snapshot())['entity_id'], rows[0]['entity_id'])
                rows[1]['aliases'].append(shared)
                db.upsert_many([rows[1]], reviewed=True)
                assert_entities_preserved(rows)
                before = db.snapshot()
                implicit = copy.deepcopy(rows[1])
                implicit.pop('entity_id')
                implicit['name'] = secrets.token_hex(10)
                with self.assertRaises(ValueError):
                    db.upsert_many([implicit], reviewed=True)
                self.assertEqual(db.snapshot(), before)
            finally:
                db.close()
    def test_product_is_separate_from_account(self):
        self.store.upsert_many([{'entity_id':'p','entity_type':'product','name':'青林产品'}],True)
        self.assertEqual(resolve_entity('青林产品','product',self.store.snapshot())['entity_id'],'p')
        self.assertNotEqual(resolve_entity('青林产品','account',self.store.snapshot())['match_status'],'matched')
    def test_invalid_status_is_not_implicitly_active(self):
        snapshot=self.store.snapshot();snapshot['records'][0]['status']='unknown_status'
        self.assertEqual(resolve_entity('青林3号','account',snapshot)['match_status'],'invalid_master_data')
    def test_master_matching_is_postparse_and_not_in_model_prompt(self):
        m=dict(message_id='m',source_account_id='a',conversation_id='c',sender_id='a',message_direction='sent',message_time='2026-11-24T09:00:00+08:00',raw_text='青林3号出7D 3000万1.5%')
        seeded=apply_events(m,None,[{'event_type':'open','fields':{'our_account_raw':'青林3号','funding_direction':'出','tenor':'7D','amount_wan':3000,'rate_pct':1.5}}])['state']
        m=dict(m,message_id='m2',raw_text='好');out=prepare_context(json.dumps(m),json.dumps(seeded),master_data_json=json.dumps(self.store.snapshot()));r=json.loads(out['result_json'])
        self.assertEqual(r['current_results'][0]['fields']['our_account_raw'],'青林3号')
        match=next(x for x in r['entity_matches'] if x['field']=='our_account_raw');self.assertEqual(match['standard_name'],'青林理财稳健3号')
        self.assertFalse(r['release_decision']['automatic_business_write_allowed'])
        payload=prepare_prompt(json.dumps(m),out['state_json'])['payload_json'];self.assertNotIn('青林理财稳健3号',payload);self.assertNotIn('master_data_json',payload)
    def test_default_intranet_template_is_blocked_not_fake_ready(self):
        cfg=json.loads((Path(__file__).parents[1]/'deploy/intranet/config.example.json').read_text());r=check(cfg);self.assertFalse(r['ready']);self.assertIn('CROSS_BOUNDARY_TRANSPORT_DOCUMENTED_AND_TESTED',r['blockers'])
    def test_public_model_endpoint_rejected(self):
        cfg=json.loads((Path(__file__).parents[1]/'deploy/intranet/config.example.json').read_text());cfg['services']['llm_inference']['base_url']='https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1';self.assertIn('LLM_INFERENCE_ENDPOINT_NOT_APPROVED',check(cfg)['blockers'])
    def test_unresolved_name_or_amendment_cannot_be_auto_written(self):
        r=assess_release({'processing_status':'ok','source_text_complete':True,'current_results':[{'status':'needs_clarification','fields':{}}]},[{'match_status':'matched'}],'configured',runtime_verified=True)
        self.assertEqual(r['status'],'hold');self.assertFalse(r['automatic_business_write_allowed']);self.assertFalse(r['trade_execution_allowed'])
