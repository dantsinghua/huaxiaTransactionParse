"""Prepare a dedicated test index; never overwrite, remove, or reconfigure an existing index."""

import json
import urllib.error
import urllib.request

from suite_data import SuiteError


def prepare(env_file, expected_index, fixture, checksum):
    from envfile import load_env
    from runtime.feed import fetch_json
    from transport import opener as make_opener
    from runtime.es_search import load_es
    from runtime.entity_sync import index_definition, to_action

    if not env_file.is_file():
        raise SuiteError("ENV_FILE_REQUIRED")
    load_env(env_file)
    opener = make_opener(internal=True)
    es = load_es(opener)
    if (
        es is None
        or es.index != expected_index
        or expected_index != expected_index.lower()
    ):
        raise SuiteError("ES_TEST_INDEX_MISMATCH")
    es.ping()
    actions = [to_action(r) for r in fixture]
    docs = {r["entity_id"]: r["document"] for r in actions if r["op"] == "index"}
    if not docs or len(docs) > 200:
        raise SuiteError("ES_FIXTURE_INVALID")
    prefix = es.base + "/" + es.index
    owner = {"huaxia_accuracy_fixture": checksum}
    from runtime.es_search import es_authorization

    def request(method, path, body=None, ndjson=False):
        headers = {
            "Content-Type": "application/x-ndjson" if ndjson else "application/json"
        }
        if es.key:
            headers["Authorization"] = es_authorization(es.key)
        data = None
        if body is not None:
            data = body if ndjson else json.dumps(body, ensure_ascii=False).encode()
        return fetch_json(
            opener,
            urllib.request.Request(
                prefix + path, data=data, method=method, headers=headers
            ),
            es.timeout,
        )

    def verify_owner():
        mapping = request("GET", "/_mapping")
        if (
            set(mapping) != {es.index}
            or mapping[es.index]["mappings"].get("_meta") != owner
        ):
            raise SuiteError("EXISTING_INDEX_NOT_SUITE_OWNED")

    try:
        verify_owner()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        definition = index_definition()
        definition["mappings"]["_meta"] = owner
        request("PUT", "", definition)
        verify_owner()

    def missing():
        result = request("POST", "/_mget", {"ids": list(docs)})["docs"]
        if len(result) != len(docs) or {r["_id"] for r in result} != set(docs):
            raise SuiteError("ES_FIXTURE_READBACK_INVALID")
        absent = []
        for r in result:
            if r.get("found") is False:
                absent.append(r["_id"])
            elif r.get("found") is not True or r.get("_source") != docs[r["_id"]]:
                raise SuiteError("EXISTING_FIXTURE_CONTENT_MISMATCH")
        return absent

    absent = missing()
    if absent:
        lines = []
        for mid in absent:
            lines.extend(
                [
                    json.dumps({"create": {"_id": mid}}),
                    json.dumps(docs[mid], ensure_ascii=False),
                ]
            )
        result = request(
            "POST", "/_bulk?refresh=wait_for", ("\n".join(lines) + "\n").encode(), True
        )
        if len(result["items"]) != len(absent) or any(
            r.get("create", {}).get("status") not in (201, 409) for r in result["items"]
        ):
            raise SuiteError("ES_FIXTURE_INSERT_FAILED")
    if missing() or request("GET", "/_count")["count"] != len(docs):
        raise SuiteError("ES_FIXTURE_COUNT_MISMATCH")
    return len(docs)
