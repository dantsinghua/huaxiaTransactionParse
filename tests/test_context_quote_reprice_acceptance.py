"""独立改价边界复核：仅本地人工事件，不修改实现或gold，不调用Dify。"""
import unittest

from huaxia.context_engine import apply_events


def message(mid, text, minute=0, sender='peer', direction='received', complete=True):
    return dict(message_id=mid, raw_text=text, sender_id=sender,
                message_direction=direction, source_account_id='review-local',
                conversation_id='review-reprice', conversation_type='group',
                source_text_complete=complete,
                message_time=f'2026-11-14T09:{minute:02d}:00+08:00')


def quote_event(rate=1.51, direction='借', tenor='7D', sources=None):
    return dict(event_type='quote', fields=dict(funding_direction=direction,
                tenor=tenor, rate_pct=rate), field_sources=sources or {})


class QuoteRepriceAcceptance(unittest.TestCase):
    def seed(self, state=None, mid='q', minimum='5000万起', minute=0,
             complete=True, sender='peer', direction='received'):
        out = apply_events(message(mid, f'出7天 1.51% {minimum}', minute,
                                   sender, direction, complete), state,
                           [quote_event(direction='借' if direction == 'received' else '出')])
        self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
        return out['state']

    def reprice(self, state, minute=2, mid='reprice', sender='peer',
                direction='received', sources=None, tenor='7D'):
        return apply_events(message(mid, f'{tenor}涨1.62', minute, sender, direction), state,
                            [quote_event(1.62, '借' if direction == 'received' else '出', tenor, sources)])

    def inquiry(self, state, amount):
        return apply_events(message('request', f'甲产品借7天{amount}万 对手户乙产品',
                                    5, 'review-local', 'sent'), state,
                            [dict(event_type='open', fields=dict(our_account_raw='甲产品',
                                  counterparty_account_raw='乙产品', funding_direction='借',
                                  tenor='7D', amount_wan=amount))])

    def assert_no_price(self, out):
        self.assertEqual(out['final_results'], [])
        for row in out['current_results']:
            self.assertIsNone(row['fields']['rate_pct'])
            self.assertNotEqual(row['status'], 'confirmed')

    def test_same_issuer_sent_received_mirror_preserves_minimum(self):
        for direction, sender, funding in (('received', 'peer', '借'),
                                           ('sent', 'review-local', '出')):
            with self.subTest(direction=direction):
                state = self.seed(sender=sender, direction=direction)
                out = self.reprice(state, sender=sender, direction=direction)
                self.assertEqual(out['processing_status'], 'ok', out.get('issues'))
                q = out['state']['quotes'][-1]
                self.assertEqual((q['fields']['funding_direction'], q['min_ticket_wan']),
                                 (funding, 5000))
                self.assertIn('q', q['field_sources']['funding_direction']['message_ids'])

    def test_other_member_cannot_inherit_with_missing_or_explicit_sources(self):
        for sources in (None, {'funding_direction': ['q']}):
            with self.subTest(sources=sources):
                out = self.reprice(self.seed(), sender='stranger', sources=sources)
                self.assertEqual(out['processing_status'], 'needs_clarification')
                self.assertEqual(len(out['state']['quotes']), 1)

    def test_other_tenor_cannot_recover_direction(self):
        out = self.reprice(self.seed(), tenor='14D')
        self.assertEqual(out['processing_status'], 'needs_clarification')
        self.assertEqual(len(out['state']['quotes']), 1)

    def test_repeated_reprice_preserves_minimum_at_amount_boundary(self):
        first = self.reprice(self.seed())
        second = self.reprice(first['state'], mid='again', minute=3)
        self.assertEqual(second['processing_status'], 'ok', second.get('issues'))
        self.assertEqual(second['state']['quotes'][-1]['min_ticket_wan'], 5000)
        self.assert_no_price(self.inquiry(second['state'], 4999))
        eligible = self.inquiry(second['state'], 5000)
        self.assertEqual(len(eligible['final_results']), 1)
        self.assertEqual(eligible['final_results'][0]['fields']['rate_pct'], 1.62)

    def test_unresolved_minimum_still_blocks_inheritance_after_reprice(self):
        out = self.reprice(self.seed(minimum='最低量另议'))
        self.assertTrue(out['state']['quotes'][-1]['unresolved_quote_conditions'])
        self.assert_no_price(self.inquiry(out['state'], 10000))

    def test_partial_quote_cannot_lower_complete_minimum_via_reprice(self):
        state = self.seed()
        state = self.seed(state, mid='partial', minimum='1000万起', minute=1, complete=False)
        out = self.reprice(state)
        # 较新partial不能借下一条完整改价洗成可用的低起量报价。
        self.assert_no_price(self.inquiry(out['state'], 1000))

    def test_equal_timestamp_conflicting_minimum_cannot_silently_pick_lower(self):
        state = self.seed(minimum='1000万起')
        state = self.seed(state, mid='higher-minimum', minimum='5000万起')
        out = self.reprice(state)
        # 同时间先后收到不同起量：可以保守阻断或保留较新限制，不能默认旧低门槛。
        inquiry = self.inquiry(out['state'], 1000)
        # 不裁决旧1.51报价是否仍可用，只禁止新1.62价格配上旧低门槛。
        self.assertNotIn(1.62, [row['fields']['rate_pct'] for row in inquiry['current_results']])


if __name__ == '__main__':
    unittest.main(verbosity=2)
