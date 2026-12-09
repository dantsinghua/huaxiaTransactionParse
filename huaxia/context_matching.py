"""Attach catalog matches and independently recognized message mentions."""
import json


def attach_entity_matches(output, master_data_json='[]', message=None):
    preparer = globals().get('prepare_master')
    if preparer is None:
        from huaxia.entity_resolution import prepare_master as preparer
    handler = globals().get('match_item_entities')
    if handler is None:
        from huaxia.entity_resolution import match_item_entities as handler
    classifier = globals().get('classify_message_entities')
    if classifier is None:
        from huaxia.entity_resolution import classify_message_entities as classifier
    gate = globals().get('assess_release')
    if gate is None:
        from huaxia.release_policy import assess_release as gate
    invalid = False
    errors = []
    try:
        snapshot = json.loads(master_data_json) if isinstance(master_data_json, str) else master_data_json
        records = snapshot.get('records') if isinstance(snapshot, dict) else snapshot
        configured = isinstance(records, list) and bool(records)
        contexts = snapshot.get('context_by_field', {}) if isinstance(snapshot, dict) else {}
        if not isinstance(contexts, dict):
            raise ValueError('MASTER_CONTEXT_INVALID')
    except (ValueError, TypeError):
        snapshot, configured, contexts, invalid = {}, False, {}, True
        errors = ['MASTER_DATA_INVALID']
    items, locations = [], []
    for array in ('current_results', 'quote_results', 'collateral_results'):
        for index, item in enumerate(output.get(array, [])):
            if item.get('status') == 'cancelled':
                continue
            fields = item.get('fields', {}) if array != 'collateral_results' else item
            items.append(fields)
            locations.append(f'{array}[{index}]' + ('.fields' if array != 'collateral_results' else ''))
    try:
        prepared = preparer(snapshot)
        matches, version = handler(items, snapshot, contexts, _prepared=prepared)
        mentions = classifier(message, snapshot, _prepared=prepared) if message is not None and output.get('privacy_filtered') is not True else []
    except (ValueError, TypeError, AttributeError, KeyError):
        matches, mentions, version, configured, invalid = [], [], None, False, True
        errors = ['MASTER_DATA_INVALID']
    for match in matches:
        match['result_path'] = locations[match['item_index']] + '.' + match['field']
    invalid = invalid or any(m['match_status'] == 'invalid_master_data' for m in [*matches, *mentions])
    if invalid and not errors:
        errors = ['MASTER_DATA_INVALID']
    status = 'invalid' if invalid else 'configured' if configured else 'not_configured'
    evidence = [*matches, *mentions]
    resolved = status == 'configured' and bool(evidence) and all(m['match_status'] == 'matched' for m in evidence)
    resolution_status = 'not_applicable' if not invalid and not evidence else 'matched' if resolved else 'needs_clarification'
    output.update(entity_matches=matches, entity_mentions=mentions, master_data_version=version if configured and not invalid else None, master_data_status=status, master_data_errors=errors, entity_resolution_status=resolution_status)
    output['release_decision'] = gate(output, matches, status)
    if any(m['match_status'] != 'matched' for m in mentions):
        decision = output['release_decision']
        decision.update(status='hold', business_checks_passed=False)
        if 'ENTITY_MATCH_REQUIRES_REVIEW' not in decision['reasons']:
            decision['reasons'].append('ENTITY_MATCH_REQUIRES_REVIEW')
    return output
