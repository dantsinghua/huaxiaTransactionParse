"""Independent review counterexamples; synthetic messages, no gold or model I/O.

These tests exercise the reducer's boundary against plausible erroneous model
events, plus the real local and embedded workflow adapters. They do not prove
published Dify behavior or performance.
"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from huaxia.context_engine import apply_events
from huaxia.context_workflow import prepare_context


def message(mid, text, minute=0, direction='sent', sender=None, group=False):
    value = {'message_id': mid, 'source_account_id': 'review-local',
             'conversation_id': 'review-conversation',
             'sender_id': sender or ('review-local' if direction == 'sent' else 'review-peer'),
             'message_direction': direction, 'message_time': f'2026-11-14T09:{minute:02d}:00+08:00',
             'raw_text': text}
    if group:
        value['conversation_type'] = 'group'
    return value


def event(kind, fields=None, target=None, **extra):
    value = {'event_type': kind, 'fields': fields or {}, **extra}
    if target:
        value['target_id'] = target
    return value


class ContextReviewRegressions(unittest.TestCase):
    def parent(self):
        fields = {'our_account_raw': '甲产品一号', 'counterparty_account_raw': '乙产品二号',
                  'our_trader_raw': '甲员', 'counterparty_trader_raw': '乙员',
                  'funding_direction': '出', 'tenor': '4D', 'amount_wan': 6050, 'rate_pct': 1.6}
        result = apply_events(message('parent', '甲产品一号出4D 6050万 1.6% 对手方户乙产品二号 本方交易员甲员 对手交易员乙员'),
                              None, [event('open', fields)])
        self.assertEqual(result['current_results'][0]['status'], 'confirmed')
        return result

    def limited_quote(self, adapter=prepare_context):
        prepared = adapter(json.dumps(message('quote', '出隔夜 1.5% 单笔5000万起')))
        self.assertEqual(prepared['fast'], 'yes')
        state = json.loads(prepared['state_json'])
        self.assertEqual(state['quotes'][0]['min_ticket_wan'], 5000)
        return state

    def lend(self, state, amount, minute=1, proposed=None, sources=None):
        fields = proposed or {'our_account_raw': '甲产品一号', 'funding_direction': '出',
                              'tenor': '1D', 'amount_wan': amount}
        return apply_events(message('lend', f'甲产品一号出隔夜{amount}万', minute), state,
                            [event('open', fields, field_sources=sources or {})])

    def assert_no_inherited_price(self, result):
        self.assertEqual(result['final_results'], [])
        for inquiry in result['current_results']:
            self.assertIsNone(inquiry['fields']['rate_pct'])
            self.assertNotEqual(inquiry['status'], 'confirmed')

    def test_quote_minimum_blocks_original_small_amount_counterexample(self):
        self.assert_no_inherited_price(self.lend(self.limited_quote(), 1000))

    def test_minimum_boundary_and_larger_amount_can_inherit(self):
        for amount in (5000, 6000):
            with self.subTest(amount=amount):
                result = self.lend(self.limited_quote(), amount)
                self.assertEqual(len(result['current_results']), 1)
                inquiry = result['current_results'][0]
                self.assertEqual(inquiry['fields']['amount_wan'], amount)
                self.assertEqual(inquiry['fields']['rate_pct'], 1.5)
                self.assertEqual(inquiry['status'], 'confirmed')
        self.assert_no_inherited_price(self.lend(self.limited_quote(), 4999.99))

    def test_embedded_code_keeps_quote_minimum(self):
        # build() returns a document in memory; never invoke the publishing main().
        from scripts.build_context_workflow import build
        document = build()
        code = next(n['data']['code'] for n in document['workflow']['graph']['nodes'] if n['id'] == 'pre')
        namespace = {}
        exec(compile(code, '<review-embedded-pre>', 'exec'), namespace)
        state = self.limited_quote(namespace['main'])
        self.assert_no_inherited_price(self.lend(state, 1000))
        self.assertEqual(self.lend(state, 5000)['current_results'][0]['status'], 'confirmed')

    def test_historical_price_reference_checks_normalized_amount_in_any_field_order(self):
        for price_first in (True, False):
            with self.subTest(price_first=price_first):
                terms = {'our_account_raw': '甲产品一号', 'funding_direction': '出', 'tenor': '1D', 'amount_wan': 6000}
                proposed = dict(rate_pct=1.5, **terms) if price_first else dict(terms, rate_pct=1.5)
                result = self.lend(self.limited_quote(), 1000, proposed=proposed,
                                   sources={'rate_pct': ['quote']})
                self.assert_no_inherited_price(result)
                if result['current_results']:
                    self.assertEqual(result['current_results'][0]['fields']['amount_wan'], 1000)

    def test_reduction_below_minimum_invalidates_previously_inherited_price(self):
        original = self.lend(self.limited_quote(), 5000)
        inquiry = original['current_results'][0]
        reduced = apply_events(message('reduce', '金额改为1000万', 2), original['state'],
                               [event('update', {'amount_wan': 1000}, inquiry['inquiry_id'])])
        self.assertEqual(reduced['current_results'][0]['fields']['amount_wan'], 1000)
        self.assert_no_inherited_price(reduced)

    def test_pure_price_update_does_not_erase_minimum(self):
        state = self.limited_quote()
        updated = apply_events(message('reprice', '1.6%', 1), state,
                               [event('quote', {'funding_direction': '出', 'tenor': '1D', 'rate_pct': 1.6},
                                      field_sources={'funding_direction': ['quote'], 'tenor': ['quote'], 'rate_pct': ['reprice']})])
        self.assertEqual(updated['state']['quotes'][-1]['min_ticket_wan'], 5000)
        self.assert_no_inherited_price(self.lend(updated['state'], 1000, minute=2))
        eligible = self.lend(updated['state'], 5000, minute=2)['current_results'][0]
        self.assertEqual((eligible['fields']['rate_pct'], eligible['status']), (1.6, 'confirmed'))

    def test_unquantified_minimum_cannot_supply_a_price(self):
        quote = apply_events(message('q', '出隔夜1.5%，最低量另议'), None,
                             [event('quote', {'funding_direction': '出', 'tenor': '1D', 'rate_pct': 1.5})])
        self.assertTrue(quote['state']['quotes'][0]['unresolved_quote_conditions'])
        self.assert_no_inherited_price(self.lend(quote['state'], 10000))

    def asked_amount(self):
        parent = self.parent()
        target = parent['current_results'][0]['inquiry_id']
        asked = apply_events(message('question', '这笔多少万？', 1), parent['state'],
                             [event('question', target=target, question_field='amount_wan')])
        return asked, target

    def test_same_amount_answer_clears_pending_and_one_is_ack(self):
        asked, target = self.asked_amount()
        answered = apply_events(message('answer', '6050', 2, 'received'), asked['state'],
                                [event('update', {'amount_wan': 6050}, target)])
        self.assertIsNone(answered['state']['pending_question'])
        prepared = prepare_context(json.dumps(message('ack', '1', 3, 'received')), json.dumps(answered['state']))
        self.assertEqual(prepared['fast'], 'yes')
        inquiry = json.loads(prepared['result_json'])['current_results'][0]
        self.assertEqual((inquiry['fields']['amount_wan'], inquiry['status']), (6050, 'confirmed'))

    def test_ungrounded_same_value_does_not_clear_pending_but_new_open_does(self):
        asked, target = self.asked_amount()
        ungrounded = apply_events(message('unanswered', '收到', 2, 'received'), asked['state'],
                                  [event('update', {'amount_wan': 6050}, target)])
        self.assertIsNotNone(ungrounded['state']['pending_question'])
        new = apply_events(message('new', '丙产品三号出4D 2000万 1.7%', 3), ungrounded['state'],
                           [event('open', {'our_account_raw': '丙产品三号', 'funding_direction': '出',
                                           'tenor': '4D', 'amount_wan': 2000, 'rate_pct': 1.7})])
        self.assertEqual(len(new['current_results']), 2)
        self.assertIsNone(new['state']['pending_question'])
        self.assertEqual(new['current_results'][0]['fields']['amount_wan'], 6050)

    def test_collateral_transition_clears_pending_before_numeric_ack(self):
        asked, _ = self.asked_amount()
        prepared = prepare_context(json.dumps(message('collateral', '我押农行存单', 2, 'received')),
                                   json.dumps(asked['state']))
        state = json.loads(prepared['state_json'])
        self.assertEqual(prepared['fast'], 'yes')
        self.assertIsNone(state['pending_question'])
        ack = prepare_context(json.dumps(message('ack', '1', 3, 'received')), json.dumps(state))
        self.assertEqual(json.loads(ack['result_json'])['current_results'][0]['fields']['amount_wan'], 6050)

    def test_follow_on_ignores_extra_updates_and_opens_without_copying_accounts(self):
        for first in ('open', 'update'):
            with self.subTest(first=first):
                parent = self.parent()
                original = deepcopy(parent['current_results'][0])
                target = original['inquiry_id']
                proposals = [event(first, {'amount_wan': 3000}, target if first == 'update' else None),
                             event('update', {'amount_wan': 3000}, target),
                             event('open', {'amount_wan': 3000, 'our_account_raw': '甲产品一号'})]
                result = apply_events(message('follow', '再来3000万', 1, 'received'), parent['state'], proposals)
                self.assertEqual(result['processing_status'], 'ok')
                self.assertEqual(len(result['current_results']), 2)
                old, new = result['current_results']
                self.assertEqual(old, original)
                self.assertEqual([change['event_type'] for change in result['changes']], ['open'])
                self.assertEqual((new['fields']['amount_wan'], new['fields']['tenor'],
                                  new['fields']['funding_direction'], new['fields']['rate_pct']), (3000, '4D', '出', 1.6))
                for field in ('our_account_raw', 'counterparty_account_raw', 'our_trader_raw', 'counterparty_trader_raw'):
                    self.assertIsNone(new['fields'][field])
                self.assertEqual(new['status'], 'draft')

    def test_group_foreign_tenor_rejected_for_fallback_and_explicit_sources(self):
        quote = apply_events(message('peerA-quote', '借7D 1.5%', direction='received', sender='peerA', group=True),
                             None, [event('quote', {'funding_direction': '出', 'tenor': '7D', 'rate_pct': 1.5})])
        for sources in ({}, {'tenor': ['peerA-quote']}):
            with self.subTest(sources=sources):
                result = apply_events(message('peerB-request', '借3000万 1.5%', 1, 'received', 'peerB', True),
                                      quote['state'], [event('open', {'funding_direction': '出', 'tenor': '7D',
                                                                    'amount_wan': 3000, 'rate_pct': 1.5}, field_sources=sources)])
                self.assertEqual(result['processing_status'], 'needs_clarification')
                self.assertEqual(result['current_results'], [])
                self.assertEqual(result['final_results'], [])

    def test_group_same_sender_or_local_quote_may_supply_tenor(self):
        for direction, sender, text in (('received', 'peerB', '借7D 1.5%'), ('sent', 'review-local', '出7D 1.5%')):
            with self.subTest(direction=direction):
                quote = apply_events(message('allowed-quote', text, direction=direction, sender=sender, group=True),
                                     None, [event('quote', {'funding_direction': '出', 'tenor': '7D', 'rate_pct': 1.5})])
                opened = apply_events(message('request', '借3000万 1.5%', 1, 'received', 'peerB', True), quote['state'],
                                      [event('open', {'funding_direction': '出', 'tenor': '7D', 'amount_wan': 3000, 'rate_pct': 1.5})])
                self.assertEqual(opened['processing_status'], 'ok')
                inquiry = opened['current_results'][0]
                self.assertEqual(inquiry['fields']['tenor'], '7D')
                completed = apply_events(message('account', '发甲产品一号', 2, group=True), opened['state'],
                                         [event('update', {'our_account_raw': '甲产品一号'}, inquiry['inquiry_id'])])
                self.assertEqual(completed['current_results'][0]['status'], 'confirmed')


if __name__ == '__main__':
    unittest.main(verbosity=2)
