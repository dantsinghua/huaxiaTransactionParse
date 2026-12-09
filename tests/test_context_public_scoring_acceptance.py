"""独立评分反例；仅伪客户端和临时文件，不运行Dify或修改gold。"""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

from scripts import test_context_dify as runner
from scripts import load_context_dify as load
from tests import public_scoring_audit as audit

load_audit = audit


def message(mid, day=14, account='a', conversation='c', text='收到'):
    return dict(message_id=mid, source_account_id=account, conversation_id=conversation,
                sender_id=account, message_direction='sent',
                message_time=f'2026-11-{day}T09:00:00+08:00', raw_text=text)


def record(status='confirmed', amount=5000):
    return dict(inquiry_id='same-id-across-scopes', status=status,
                fields=dict(our_account_raw='甲户', counterparty_account_raw='乙户',
                            funding_direction='出', huaxia_repo_direction='逆回购',
                            tenor='7D', amount_wan=amount, rate_pct=1.5))


def response(msg, public='needs_clarification', internal='confirmed', day=None, amount=5000):
    state = dict(source_account_id=msg['source_account_id'], conversation_id=msg['conversation_id'],
                 business_date=day or msg['message_time'][:10], inquiries=[record(internal, amount)],
                 blocked_inquiries={'same-id-across-scopes': msg['message_id']})
    return dict(message_id=msg['message_id'], state=state,
                current_results=[record(public, amount)], processing_status='needs_clarification')


def proof(mid):
    return dict(workflow_run_id=mid, workflow_id='offline-workflow',
                attempts=[dict(attempt=1, workflow_run_id=mid, workflow_id='offline-workflow', status='succeeded')])


class PublicScoringAcceptance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.meta = self.root / 'meta.json'
        self.meta.write_text(json.dumps(dict(app_id='offline', dsl_sha256='offline')))

    def run_case(self, messages, responses, expected, name='run'):
        output = self.root / name
        output.mkdir()
        calls = []

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            def parse(self, **request):
                calls.append(deepcopy(request))
                return deepcopy(responses[len(calls)-1]), proof(request['message']['message_id'])

        case = dict(case_id='offline-case', messages=messages, expectation_available=True,
                    checkpoints=[dict(after_message_id=m['message_id'], expected=e)
                                 for m, e in zip(messages, expected)], expected_final=expected[-1])
        with patch.object(runner, 'DifyContextClient', Client), redirect_stdout(io.StringIO()):
            result = runner.run_case(case, dict(base_url='unused', key_file='unused'), self.meta, output, 1)
        return case, result, calls

    def source(self, case, result, name='source'):
        source = self.root / name
        (source / 'case-001').mkdir(parents=True)
        runner.write_json(source/'case-001/case.json', result)
        runner.write_json(source/'gold-snapshot.json', [case])
        runner.write_json(source/'manifest.json', dict(dataset_snapshot_sha256='fake-gold',
                          publication=dict(app_id='offline', dsl_sha256='offline'), changed_files=[]))
        runner.write_json(source/'summary.json', dict(same_version_all_green=True,
                          messages=len(result['messages']), checkpoints_matched=len(result['messages']),
                          final_cases_matched=1, **runner.attempt_summary(result['messages'])))
        return source

    def make_load_row(self, snapshot, result):
        class Client:
            def parse(self, **request):
                if request != snapshot['request']:
                    raise AssertionError('request changed')
                return deepcopy(result), proof(request['message']['message_id'])
        now = time.monotonic()
        return load.call_snapshot(snapshot, Client(), now, now, time.time(), self.meta,
                                  {'current': 0, 'peak': 0}, threading.Lock())

    def test_blocked_internal_confirmed_returned_needsclarification_fails_checkpoint_and_final(self):
        for internal in ('confirmed', 'draft'):
            with self.subTest(internal=internal):
                msgs = [message('first'), message('ack')]
                responses = [response(m, internal=internal) for m in msgs]
                _, result, calls = self.run_case(msgs, responses,
                    [[record(internal)], [record(internal)]], name=internal)
                self.assertTrue(all(r['execution'] == 'succeeded' for r in result['messages']))
                self.assertTrue(all(r['comparison']['full_match'] is False for r in result['messages']))
                self.assertFalse(result['final']['full_match'])
                self.assertEqual(calls[1]['state'], responses[0]['state'])
                self.assertEqual(calls[1]['state']['inquiries'][0]['status'], internal)
                self.assertEqual(set(calls[1]), {'message', 'state', 'history'})
                self.assertEqual(result['messages'][0]['actual'][0]['status'], 'needs_clarification')

    def test_multiscope_view_and_yesterday_routing_do_not_use_id_or_gold(self):
        msgs = [message('old', 13), message('today'), message('other-account', account='b'),
                message('other-chat', conversation='d'), message('correction', text='更正昨天金额')]
        responses = [response(m, 'needs_clarification', day='2026-11-13' if i in (0, 4) else None,
                              amount=8000 if i == 4 else 5000) for i, m in enumerate(msgs)]
        expected = [[record('needs_clarification')] * n for n in (1, 2, 3, 4)]
        expected.append([record('needs_clarification', 8000)] + [record('needs_clarification')] * 3)
        case, result, calls = self.run_case(msgs, responses, expected)
        self.assertTrue(result['final']['full_match'])
        self.assertEqual(calls[4]['state'], responses[0]['state'])
        self.assertEqual([m['message_id'] for m in calls[4]['history']], ['old'])
        self.assertEqual(len(result['messages'][4]['actual']), 4)
        # Poison legacy actual and comparison: source views must still come from result.
        legacy = deepcopy(result)
        for row in legacy['messages']:
            row['actual'] = [record('confirmed')] * len(row['actual'])
        snapshots, _, _ = load.load_snapshots(self.source(case, legacy))
        self.assertEqual(len(snapshots[1]['other_scope_actual']), 1)
        self.assertEqual(len(snapshots[4]['other_scope_actual']), 3)
        self.assertTrue(all(r['status'] == 'needs_clarification' for r in snapshots[4]['other_scope_actual']))
        self.assertEqual(snapshots[4]['request'], calls[4])

    def test_missing_public_view_is_execution_failure_not_empty_success(self):
        msg = message('missing')
        result = response(msg)
        del result['current_results']
        _, saved, _ = self.run_case([msg], [result], [[]])
        self.assertEqual(saved['messages'][0]['execution'], 'failed')
        self.assertFalse(saved['messages'][0]['comparison']['full_match'])
        self.assertFalse(saved['final']['full_match'])

    def test_empty_public_view_replaces_old_scope_even_with_internal_records(self):
        msgs = [message('first'), message('empty')]
        first, empty = response(msgs[0]), response(msgs[1])
        empty['current_results'] = []
        _, result, _ = self.run_case(msgs, [first, empty], [[record('needs_clarification')], []])
        self.assertEqual(result['messages'][-1]['actual'], [])
        self.assertTrue(result['final']['full_match'])

    def test_old_false_green_source_is_rejected_and_independent_audit_reports_difference(self):
        msg = message('blocked')
        case, result, _ = self.run_case([msg], [response(msg)], [[record()]])
        legacy = deepcopy(result)
        legacy['messages'][0]['actual'] = [record()]
        legacy['messages'][0]['comparison'] = runner.compare([record()], [record()])
        legacy['final'] = runner.compare([record()], [record()])
        source = self.source(case, legacy)
        with self.assertRaisesRegex(ValueError, 'SOURCE_RETURNED_VIEW_NOT_GREEN'):
            load.load_snapshots(source)
        with patch.object(runner, 'compare', side_effect=AssertionError('audit must be independent')):
            report, _ = audit.rescore_saved_run(source)
        self.assertEqual(report['rescored_checkpoint_matches'], 0)
        self.assertEqual(report['rescored_final_matches'], 0)
        self.assertFalse(report['saved_scoring_consistent'])
        self.assertFalse(report['public_results_all_match'])
        self.assertEqual(len(report['scoring_differences']), 1)
        self.assertEqual(json.loads((source/'case-001/case.json').read_text()), legacy)
        # Offline audit must not contact the server or silently overwrite old reports.
        with patch.object(audit, 'request', side_effect=AssertionError('network forbidden')), redirect_stdout(io.StringIO()):
            self.assertEqual(audit.audit_saved_main(source, self.root/'correction.json', offline=True), 1)
            with self.assertRaises(FileExistsError):
                audit.audit_saved_main(source, self.root/'correction.json', offline=True)

    def test_missing_saved_public_view_is_reported_as_gap(self):
        msg = message('gap')
        case, result, _ = self.run_case([msg], [response(msg, 'confirmed')], [[record()]])
        del result['messages'][0]['result']['current_results']
        report, _ = audit.rescore_saved_run(self.source(case, result))
        self.assertFalse(report['public_results_all_match'])
        self.assertEqual(len(report['returned_view_gaps']), 1)

    def test_load_and_legacy_load_audit_use_current_and_other_scope_public_views(self):
        msgs = [message('old', 13), message('current')]
        responses = [response(msgs[0]), response(msgs[1], 'confirmed')]
        expected = [[record('needs_clarification')], [record('needs_clarification'), record()]]
        case, saved, _ = self.run_case(msgs, responses, expected)
        source = self.source(case, saved)
        snapshots, _, _ = load.load_snapshots(source)
        returned = response(msgs[1])
        row = self.make_load_row(snapshots[1], returned)
        self.assertFalse(row['comparison']['full_match'])
        self.assertEqual([r['status'] for r in row['actual']], ['needs_clarification'] * 2)
        # Both historic other_scope_actual and actual are wrong in an old load file.
        row['actual'] = deepcopy(expected[-1])
        row['other_scope_actual'] = [record()]
        row['comparison'] = runner.compare(expected[-1], expected[-1])
        snapshots[1]['other_scope_actual'] = [record()]
        target = self.root/'load-audit'
        target.mkdir()
        runner.write_json(target/'snapshots.json', [snapshots[1]])
        (target/'results.jsonl').write_text(json.dumps(row)+'\n')
        with patch.object(runner, 'compare', side_effect=AssertionError('audit must be independent')):
            report, _, _ = load_audit.rescore_load_rows(target)
        self.assertEqual(report['matched'], 0)
        self.assertFalse(report['saved_scoring_consistent'])
        self.assertTrue(report['scoring_differences'][0]['saved_other_scope_actual_differs'])
        self.load_row, self.load_output = row, target

    def test_load_missing_view_cannot_score_raw_state(self):
        msg = message('missing')
        case, saved, _ = self.run_case([msg], [response(msg, 'confirmed')], [[record()]])
        snapshots, _, _ = load.load_snapshots(self.source(case, saved))
        result = response(msg, 'confirmed')
        del result['current_results']
        row = self.make_load_row(snapshots[0], result)
        self.assertEqual(row['execution'], 'failed')
        self.assertFalse(row['comparison']['full_match'])

    def xlsx_rows(self, path, sheet_number):
        with zipfile.ZipFile(path) as z:
            tree = ET.fromstring(z.read(f'xl/worksheets/sheet{sheet_number}.xml'))
        rows = tree.findall(f'{{{runner.NS}}}sheetData/{{{runner.NS}}}row')
        def values(row):
            return [''.join(c.itertext()) for c in row]
        headers = [value.rsplit('\n', 1)[-1] for value in values(rows[3])]
        return [dict(zip(headers, values(row))) for row in rows[4:]]

    def test_functional_excel_rescores_legacy_actual_and_status_cells(self):
        msg = message('blocked')
        case, saved, _ = self.run_case([msg], [response(msg)], [[record()]])
        saved['messages'][0]['actual'] = [record()]
        saved['messages'][0]['comparison'] = runner.compare([record()], [record()])
        saved['final'] = runner.compare([record()], [record()])
        result = runner.export_excel([saved], {'same_version_all_green': True}, self.root)
        rows = self.xlsx_rows(self.root/result['path'], 2)
        self.assertEqual(json.loads(rows[0]['actual'])[0]['status'], 'needs_clarification')
        checks = self.xlsx_rows(self.root/result['path'], 3)
        self.assertTrue(all(r['actual'] == 'needs_clarification' for r in checks if r['field'] == 'status'))

    def test_load_excel_rebuilds_legacy_other_scope_and_current_status(self):
        self.test_load_and_legacy_load_audit_use_current_and_other_scope_public_views()
        result = load.export_book([self.load_row], {'acceptance_passed': True}, self.load_output)
        rows = self.xlsx_rows(self.load_output/result['path'], 2)
        self.assertEqual([r['status'] for r in json.loads(rows[0]['actual'])], ['needs_clarification'] * 2)
        checks = self.xlsx_rows(self.load_output/result['path'], 3)
        self.assertTrue(all(r['actual'] == 'needs_clarification' for r in checks if r['field'] == 'status'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
