"""Independent Counter-based rescoring audit helpers for public result views."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from scripts.test_context_dify import scope

FIELDS = (
    'our_account_raw', 'funding_direction', 'huaxia_repo_direction', 'tenor',
    'amount_wan', 'rate_pct', 'counterparty_account_raw', 'status',
)
MISSING = object()


def request(*args, **kwargs):
    raise RuntimeError('ONLINE_SERVER_VERIFICATION_DISABLED')


def counts(records):
    return Counter(
        tuple(dict(r.get('fields', r), status=r['status']).get(k, MISSING) for k in FIELDS)
        for r in records
    )


def response_view(row):
    """Independent extraction: no saved actual or reducer state projection."""
    result = row.get('result', {})
    message = row['request']['message']
    if result.get('message_id') != message['message_id']:
        raise ValueError('RETURNED_MESSAGE_MISMATCH')
    state = result.get('state', {})
    if tuple(state.get(k) for k in ('source_account_id', 'conversation_id', 'business_date')) != scope(message):
        raise ValueError('RETURNED_SCOPE_MISMATCH')
    view = result.get('current_results')
    if not isinstance(view, list) or any(
        not isinstance(r, dict) or not isinstance(r.get('fields'), dict) or not isinstance(r.get('status'), str)
        for r in view
    ):
        raise ValueError('RETURNED_CURRENT_RESULTS_UNAVAILABLE')
    return deepcopy(view)


def reconstruct_views(rows):
    views, invalid, reconstructed = {}, set(), []
    for row in rows:
        key = scope(row['request']['message'])
        other = deepcopy([r for other_key, view in views.items() if other_key != key for r in view])
        other_complete = not (invalid - {key})
        error = None
        if row['execution'] == 'succeeded':
            try:
                views[key] = response_view(row)
                invalid.discard(key)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                invalid.add(key)
                error = str(exc) if isinstance(exc, ValueError) else 'RETURNED_VIEW_INVALID'
        else:
            invalid.add(key)
            error = 'EXECUTION_INCOMPLETE'
        reconstructed.append({
            'actual': deepcopy([r for view in views.values() for r in view]),
            'other_scope_actual': other,
            'other_scopes_complete': other_complete,
            'complete': not invalid,
            'error': error,
        })
    return reconstructed


def rescore_saved_run(source):
    summary = json.loads((source / 'summary.json').read_text())
    gold = json.loads((source / 'gold-snapshot.json').read_text())
    rows, checkpoint_matches, final_matches = [], 0, 0
    differences, finals, gaps = [], [], []
    paths = sorted(source.glob('case-*/case.json'))
    assert len(paths) == len(gold)
    for path, case in zip(paths, gold):
        result = json.loads(path.read_text())
        assert result['case_id'] == case['case_id']
        assert [r['message_id'] for r in result['messages']] == [m['message_id'] for m in case['messages']]
        checkpoints = {p['after_message_id']: p['expected'] for p in case['checkpoints']}
        views = reconstruct_views(result['messages'])
        for row, view in zip(result['messages'], views):
            ok = (
                row['execution'] == 'succeeded'
                and view['complete']
                and counts(checkpoints[row['message_id']]) == counts(view['actual'])
            )
            old_match = row['comparison']['full_match']
            actual_changed = counts(row.get('actual', [])) != counts(view['actual'])
            if actual_changed or old_match != ok or not view['complete']:
                differences.append({
                    'case_id': case['case_id'], 'message_id': row['message_id'],
                    'saved_match': old_match, 'returned_view_match': ok,
                    'saved_actual_differs': actual_changed,
                    'returned_actual': view['actual'], 'expected': checkpoints[row['message_id']],
                })
            if not view['complete']:
                gaps.append({
                    'case_id': case['case_id'], 'message_id': row['message_id'],
                    'error': view['error'] or 'EARLIER_SCOPE_VIEW_UNAVAILABLE',
                })
            checkpoint_matches += ok
            rows.append(row)
        ok = (
            bool(views)
            and views[-1]['complete']
            and all(r['execution'] == 'succeeded' for r in result['messages'])
            and counts(case['expected_final']) == counts(views[-1]['actual'])
        )
        if ok != result['final']['full_match']:
            finals.append({
                'case_id': case['case_id'], 'saved_match': result['final']['full_match'],
                'returned_view_match': ok,
            })
        final_matches += ok
    score = {
        'actual_basis': 'latest_returned_current_results_per_scope',
        'rescored_checkpoint_matches': checkpoint_matches,
        'rescored_final_matches': final_matches,
        'logical_messages': len(rows),
        'cases': len(paths),
        'saved_checkpoint_matches': summary['checkpoints_matched'],
        'saved_final_matches': summary['final_cases_matched'],
        'scoring_differences': differences,
        'final_scoring_differences': finals,
        'returned_view_gaps': gaps,
        'saved_scoring_consistent': (
            not differences and not finals
            and checkpoint_matches == summary['checkpoints_matched']
            and final_matches == summary['final_cases_matched']
        ),
        'public_results_all_match': checkpoint_matches == len(rows) and final_matches == len(paths) and not gaps,
    }
    return score, rows


def audit_saved_main(source, output, offline=True):
    tracked = sorted(source.glob('case-*/case.json')) + [
        source / name for name in ('manifest.json', 'summary.json', 'gold-snapshot.json')
    ]
    tracked += sorted(source.glob('*.xlsx'))
    input_hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}
    manifest = json.loads((source / 'manifest.json').read_text())
    summary = json.loads((source / 'summary.json').read_text())
    score, rows = rescore_saved_run(source)
    assert len(rows) == summary['logical_messages']
    attempts = [(r, a) for r in rows for a in r['attempts']]
    assert len(attempts) == summary['actual_attempts_recorded']
    assert sum(a['status'] == 'failed' for _, a in attempts) == summary['failed_attempts']
    assert sum(len(r['attempts']) > 1 and r['execution'] == 'succeeded' for r in rows) == summary['retry_succeeded_messages']
    proof = []
    for row, attempt in attempts:
        run_id = attempt.get('workflow_run_id')
        entry = {
            'case_id': row['case_id'], 'message_id': row['message_id'],
            'attempt': attempt['attempt'], 'run_id': run_id, 'status': attempt['status'],
            'server_verification': 'not_requested_offline' if offline else 'unavailable_without_run_id',
        }
        if not offline and run_id:
            request('/console/api/apps/' + manifest['publication']['app_id'] + '/workflow-runs/' + run_id)
        proof.append(entry)
    assert input_hashes == {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in tracked}, 'AUDIT_SOURCE_CHANGED'
    report = {
        'source': str(source), 'source_files_sha256': input_hashes,
        'source_files_unchanged_during_audit': True,
        'logical_messages': len(rows), 'actual_attempts_recorded': len(attempts),
        'failed_attempts': summary['failed_attempts'],
        'retry_succeeded_messages': summary['retry_succeeded_messages'],
        'attempt_evidence_complete': summary['attempt_evidence_complete'],
        'attempts_without_run_id': summary['attempts_without_run_id'],
        **score, 'server_verification_requested': not offline,
        'gold_sha256': manifest['dataset_snapshot_sha256'], 'dsl_sha256': manifest['publication']['dsl_sha256'],
        'source_drift': manifest['changed_files'], 'runs': proof,
    }
    with output.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if score['public_results_all_match'] and score['saved_scoring_consistent'] else 1


def rescore_load_rows(base):
    rows = sorted(
        [json.loads(line) for line in (base / 'results.jsonl').read_text().splitlines()],
        key=lambda r: r['scheduled_offset_seconds'],
    )
    snapshots = json.loads((base / 'snapshots.json').read_text())
    assert len(rows) == len(snapshots)
    sources, differences, gaps, results = {}, [], [], []
    for row, snapshot in zip(rows, snapshots):
        assert (row['case_id'], row['message_id']) == (snapshot['case_id'], snapshot['message_id'])
        assert row['request'] == snapshot['request']
        path = snapshot['source_file']
        if path not in sources:
            frozen = json.loads(Path(path).read_text())
            assert frozen['case_id'] == row['case_id']
            sources[path] = {
                r['message_id']: (r, v)
                for r, v in zip(frozen['messages'], reconstruct_views(frozen['messages']))
            }
        old, view = sources[path][row['message_id']]
        assert row['request'] == old['request'] and row['expected'] == old['expected']
        assert old['workflow_run_id'] == row['source_run_id']
        actual = deepcopy(view['other_scope_actual'])
        complete, error = view['other_scopes_complete'], None
        if row['execution'] == 'succeeded':
            try:
                actual += response_view(row)
            except (ValueError, KeyError, TypeError, AttributeError):
                complete, error = False, 'RETURNED_CURRENT_RESULTS_UNAVAILABLE'
        else:
            complete, error = False, 'EXECUTION_INCOMPLETE'
        ok = complete and counts(row['expected']) == counts(actual)
        changed = counts(row.get('actual', [])) != counts(actual)
        other_changed = (
            counts(row.get('other_scope_actual', [])) != counts(view['other_scope_actual'])
            or counts(snapshot.get('other_scope_actual', [])) != counts(view['other_scope_actual'])
        )
        if changed or other_changed or row['comparison']['full_match'] != ok or not complete:
            differences.append({
                'case_id': row['case_id'], 'message_id': row['message_id'],
                'saved_match': row['comparison']['full_match'], 'returned_view_match': ok,
                'saved_actual_differs': changed, 'saved_other_scope_actual_differs': other_changed,
                'returned_actual': actual, 'expected': row['expected'],
            })
        if not complete:
            gaps.append({
                'case_id': row['case_id'], 'message_id': row['message_id'],
                'error': error or 'EARLIER_SCOPE_VIEW_UNAVAILABLE',
            })
        results.append(ok)
    score = {
        'matched': sum(results),
        'correct_under5s': sum(ok and row['elapsed_seconds'] < 5 for ok, row in zip(results, rows)),
        'scoring_differences': differences,
        'returned_view_gaps': gaps,
        'public_results_all_match': all(results) and not gaps,
        'saved_scoring_consistent': not differences,
        'actual_basis': 'latest_returned_current_results_per_scope',
    }
    return score, rows, snapshots
