"""安琳2026-11-14方向裁决的独立验收；不调用模型、不改变实现。"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from huaxia.context_engine import apply_events
from huaxia.context_workflow import prepare_context


def message(mid, text, direction='received', minute=0):
    return {'message_id': mid, 'source_account_id': 'local', 'conversation_id': 'direction-ruling',
            'sender_id': 'peer' if direction == 'received' else 'local',
            'message_direction': direction, 'message_time': f'2026-11-14T10:{minute:02d}:00+08:00',
            'raw_text': text}


class DirectionQuestionAcceptance(unittest.TestCase):
    def test_engine_question_direction_has_sent_received_mirror(self):
        for direction, funding, repo in (('received', '出', '逆回购'), ('sent', '借', '正回购')):
            with self.subTest(direction=direction):
                msg = message('question', '7天3000万，出不？', direction)
                out = apply_events(msg, None, [{'event_type': 'open', 'fields': {
                    'tenor': '7D', 'amount_wan': 3000, 'funding_direction': funding}}])
                self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
                self.assertEqual(len(out['current_results']), 1)
                record = out['current_results'][0]
                self.assertEqual((record['fields']['funding_direction'],
                                  record['fields']['huaxia_repo_direction'], record['status']),
                                 (funding, repo, 'draft'))
                self.assertEqual(out['final_results'], [])

    def test_bare_question_updates_existing_terms_with_sent_received_mirror(self):
        for direction, funding, repo in (('received', '出', '逆回购'), ('sent', '借', '正回购')):
            with self.subTest(direction=direction):
                prior = prepare_context(json.dumps(message('terms', '3.82e 7d', direction)))
                result = prepare_context(json.dumps(message('question', '出不', direction, 1)), prior['state_json'])
                self.assertEqual(result['fast'], 'yes')
                out = json.loads(result['result_json'])
                self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
                self.assertEqual(len(out['current_results']), 1)
                record = out['current_results'][0]
                self.assertEqual((record['fields']['amount_wan'], record['fields']['tenor']), (38200, '7D'))
                self.assertEqual((record['fields']['funding_direction'], record['fields']['huaxia_repo_direction'], record['status']),
                                 (funding, repo, 'draft'))
                self.assertEqual(out['final_results'], [])

    def test_workflow_without_direction_keeps_both_directions_null(self):
        for direction in ('received', 'sent'):
            with self.subTest(direction=direction):
                result = prepare_context(json.dumps(message('terms', '3.82e 7d', direction)))
                self.assertEqual(result['fast'], 'yes')
                out = json.loads(result['result_json'])
                self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
                self.assertEqual(len(out['current_results']), 1)
                record = out['current_results'][0]
                self.assertIsNone(record['fields']['funding_direction'])
                self.assertIsNone(record['fields']['huaxia_repo_direction'])
                self.assertEqual(record['status'], 'draft')
                self.assertEqual(out['final_results'], [])

    def test_original_k533_k534_direction_prefix_matches_gold(self):
        cases = [json.loads(line) for line in (ROOT/'datasets/context/cases.jsonl').read_text().splitlines()]
        case = next(c for c in cases if c['case_id'] == 'original_reverse_case26')
        checkpoints = {p['after_message_id']: p for p in case['checkpoints']}
        state = '{}'
        for msg in case['messages'][:2]:
            with self.subTest(message_id=msg['message_id']):
                result = prepare_context(json.dumps(msg), state)
                self.assertEqual(result['fast'], 'yes')
                out = json.loads(result['result_json'])
                self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
                self.assertEqual(len(out['current_results']), 1)
                actual = out['current_results'][0]
                expected = checkpoints[msg['message_id']]['expected'][0]
                for key in ('our_account_raw', 'counterparty_account_raw', 'funding_direction',
                            'huaxia_repo_direction', 'tenor', 'amount_wan', 'rate_pct'):
                    self.assertEqual(actual['fields'][key], expected[key], key)
                self.assertEqual(actual['status'], expected['status'])
                self.assertEqual(out['final_results'], [])
                state = result['state_json']

    def test_without_direction_remains_unknown_and_cannot_accept_model_guess(self):
        for direction in ('received', 'sent'):
            msg = message('bare', '7天3000万', direction)
            fields = {'tenor': '7D', 'amount_wan': 3000}
            out = apply_events(msg, None, [{'event_type': 'open', 'fields': fields}])
            record = out['current_results'][0]
            self.assertEqual(record['status'], 'draft')
            self.assertIsNone(record['fields']['funding_direction'])
            self.assertIsNone(record['fields']['huaxia_repo_direction'])
            for guessed in ('借', '出'):
                bad = apply_events(msg, None, [{'event_type': 'open', 'fields': dict(fields, funding_direction=guessed)}])
                self.assertEqual(bad['final_results'], [])
                self.assertFalse(any(r['fields']['funding_direction'] is not None for r in bad['current_results']))

    def test_gold_k534_changes_direction_only_and_preserves_source_terms(self):
        cases = [json.loads(line) for line in (ROOT/'datasets/context/cases.jsonl').read_text().splitlines()]
        case = next(c for c in cases if c['case_id'] == 'original_reverse_case26')
        checkpoints = {p['after_message_id']: p for p in case['checkpoints']}
        before = checkpoints['src-reverse-K533']['expected'][0]
        after = checkpoints['src-reverse-K534']['expected'][0]
        self.assertIsNone(before['funding_direction'])
        self.assertEqual((after['funding_direction'], after['huaxia_repo_direction'], after['status']), ('出', '逆回购', 'draft'))
        self.assertEqual((after['amount_wan'], after['tenor']), (38200, '7D'))
        self.assertEqual(after['field_sources']['funding_direction'], ['src-reverse-K534'])
        self.assertIn('安琳2026-11-14裁决', checkpoints['src-reverse-K534']['note'])
        self.assertIsNone(after['our_account_raw'])
        self.assertIsNone(after['rate_pct'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
