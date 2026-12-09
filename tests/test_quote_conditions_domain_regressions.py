"""Consolidated quote conditions domain regressions (merged from 3 micro regression modules; all assertions preserved)."""
import json
import unittest

from huaxia.context_engine import apply_events
from huaxia.context_workflow import contextual_result, prepare_context
from huaxia.quote_conditions import qc_rules


class QuoteBaseScope(unittest.TestCase):
    @staticmethod
    def _m(mid, text, minute=0, sender='peer', direction='received'):
        return dict(message_id=mid, source_account_id='local', conversation_id='base-scope', sender_id=sender,
                    message_direction=direction, message_time=f'2026-11-16T09:{minute:02d}:00+08:00', raw_text=text)

    def test_rate_comparison_is_not_a_principal_comparison(self):
        rules, _ = qc_rules('出7D 1.55%，利率小于2的+2bp')
        self.assertEqual(rules, [])

    def test_explicit_amount_condition_without_unit_defaults_to_wan(self):
        out = prepare_context(json.dumps(self._m('unitless', '出7D 1.55%，单笔小于6000的+2bp')))
        rule = json.loads(out['result_json'])['quote_results'][0]['fields']['pricing_conditions'][0]
        self.assertEqual(rule['amount_lt_wan'], 6000)
        self.assertEqual(rule['rate_expression'], '1.55+0.02')

    def test_explicit_new_direction_and_amount_cannot_inherit_old_basis(self):
        old = prepare_context(json.dumps(self._m('old', '出7D 1亿 1.55%')))
        new = prepare_context(json.dumps(self._m('new', '借5000w，单笔小于6000w +2bp', 1)), old['state_json'])
        out = json.loads(new['result_json'])
        f = out['quote_results'][0]['fields']
        self.assertEqual(f['funding_direction'], '出')
        self.assertEqual(f['huaxia_repo_direction'], '逆回购')
        self.assertEqual(f['amount_wan'], 5000)
        self.assertIsNone(f['rate_pct'])
        self.assertEqual(f['pricing_conditions'][0]['rate_expression'], 'x.xx+0.02')
        self.assertIsNone(f['pricing_conditions'][0]['effective_rate_pct'])

    def test_pure_adjacent_rule_can_use_actual_previous_quote(self):
        old = prepare_context(json.dumps(self._m('old', '出7D 1亿 1.55%')))
        new = prepare_context(json.dumps(self._m('new', '单笔小于6000w +2bp', 1)), old['state_json'])
        f = json.loads(new['result_json'])['quote_results'][0]['fields']
        self.assertEqual(f['amount_wan'], 10000)
        self.assertEqual(f['pricing_conditions'][0]['rate_expression'], '1.55+0.02')


class ConditionalRepricing(unittest.TestCase):
    @staticmethod
    def _message(mid, text, minute=0):
        return dict(message_id=mid, source_account_id='local', conversation_id='reprice-rule', sender_id='peer',
                    message_direction='received', message_time=f'2026-11-16T09:{minute:02d}:00+08:00', raw_text=text)

    def test_price_change_keeps_amount_rule_and_recomputes_expression(self):
        first = prepare_context(json.dumps(self._message('first', '出7D 1.55%\n单笔小于6000w +2bp')))
        proposal = {'events': [{'event_type': 'quote', 'fields': {'funding_direction': '借', 'tenor': '7D', 'rate_pct': 1.60},
                                'field_sources': {'funding_direction': ['first']}}]}
        out = contextual_result(json.dumps(proposal), json.dumps(self._message('new-price', '7D涨1.60', 1)), first['state_json'])
        quote = json.loads(out['result_json'])['quote_results'][0]
        rule = quote['fields']['pricing_conditions'][0]
        self.assertEqual(rule['amount_lt_wan'], 6000)
        self.assertEqual(rule['rate_expression'], '1.60+0.02')
        self.assertEqual(rule['effective_rate_pct'], 1.62)
        self.assertTrue(quote['condition_evaluation_required'])
        self.assertIn('first', rule['condition_source_message_ids'])
        self.assertIn('new-price', rule['base_source_message_ids'])


class QuoteConditionRevision(unittest.TestCase):
    @staticmethod
    def _m(mid, text, direction='sent', minute=0):
        return dict(message_id=mid, raw_text=text, source_account_id='local', conversation_id='revision',
                    sender_id='local' if direction == 'sent' else 'peer', message_direction=direction,
                    message_time=f'2026-11-16T09:{minute:02d}:00+08:00')

    def seed(self):
        a = prepare_context(json.dumps(self._m('base', '出7D 1.55%')))
        b = prepare_context(json.dumps(self._m('small', '小于6000w +2bp', minute=1)), a['state_json'])
        return json.loads(b['state_json'])

    def test_new_inquiry_does_not_fall_back_to_superseded_unconditional_price(self):
        state = self.seed()
        out = apply_events(self._m('loan', '甲产品借7D 5000万', 'received', 2), state,
                           [{'event_type': 'open', 'fields': {'counterparty_account_raw': '甲产品', 'funding_direction': '出', 'tenor': '7D', 'amount_wan': 5000}}])
        self.assertIn(out['current_results'][0]['fields']['rate_pct'], (None, 1.57))
        self.assertNotEqual(out['current_results'][0]['fields']['rate_pct'], 1.55)

    def test_new_rule_retains_different_old_predicate_without_compounding(self):
        out = prepare_context(json.dumps(self._m('large', '大于1e -1bp', minute=2)), json.dumps(self.seed()))
        rules = json.loads(out['result_json'])['quote_results'][0]['fields']['pricing_conditions']
        self.assertEqual(len(rules), 2)
        self.assertEqual({r['rate_expression'] for r in rules}, {'1.55+0.02', '1.55-0.01'})

    def test_same_predicate_updates_only_that_rule(self):
        out = prepare_context(json.dumps(self._m('change', '小于6000w +3bp', minute=2)), json.dumps(self.seed()))
        rules = json.loads(out['result_json'])['quote_results'][0]['fields']['pricing_conditions']
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]['rate_expression'], '1.55+0.03')


if __name__ == '__main__':
    unittest.main()
