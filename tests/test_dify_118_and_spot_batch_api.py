"""Dify 1.18 (App DSL 0.7.0) 全工作流兼容性校验及现券 Dify 1.18 HTTP 接口跨会话并发/同会话串行跑批测试。"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import yaml


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from huaxia.context_workflow import contextual_result, prepare_context, prepare_prompt  # noqa: E402
from huaxia.spot_bond_workflow import finalize_spot_context, prepare_spot_context, prepare_spot_prompt  # noqa: E402
from scripts.build_workflow import DIFY_118_DSL_VERSION, DIFY_118_PROVIDER  # noqa: E402
from scripts.run_spot_bond_batch import run_batch  # noqa: E402


ALL_DSL_FILES = (
    "dify/huaxia-context.yml",
    "dify/huaxia-spot-bond-context.yml",
    "dify/huaxia-single-message.yml",
    "examples/dify/huaxia-context-dify-1.18.yml",
    "examples/dify/huaxia-spot-bond-context-dify-1.18.yml",
)


class Dify118AndSpotBatchTests(unittest.TestCase):
    def test_all_workflows_conform_to_dify_118_dsl_070_contract(self):
        """核验仓库内全部 5 份 Dify 工作流均符合 Dify 1.18 (version 0.7.0) 导入与节点规范。"""
        for rel in ALL_DSL_FILES:
            with self.subTest(dsl=rel):
                path = ROOT / rel
                self.assertTrue(path.is_file(), f"missing {rel}")
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(doc.get("version"), DIFY_118_DSL_VERSION)
                self.assertEqual(doc.get("kind"), "app")
                self.assertEqual(doc.get("dependencies"), [])
                self.assertEqual(doc["app"]["mode"], "workflow")

                graph = doc["workflow"]["graph"]
                nodes = {n["id"]: n for n in graph["nodes"]}
                self.assertIn("start", nodes)

                start_vars = {v["variable"]: v for v in nodes["start"]["data"]["variables"]}
                self.assertIn("images", start_vars)
                self.assertEqual(start_vars["images"]["type"], "file-list")
                self.assertEqual(start_vars["images"]["max_length"], 16)

                for nid, node in nodes.items():
                    data = node["data"]
                    ntype = data["type"]
                    if ntype == "llm":
                        self.assertEqual(data["model"]["provider"], DIFY_118_PROVIDER, f"{rel}:{nid}")
                        if data["vision"]["enabled"]:
                            self.assertEqual(data["vision"]["configs"]["variable_selector"], ["start", "images"])
                        else:
                            self.assertNotIn("configs", data["vision"], f"{rel}:{nid} disabled vision should omit empty configs")
                    elif ntype == "if-else":
                        for case in data["cases"]:
                            for cond in case["conditions"]:
                                self.assertTrue(cond.get("id"), f"{rel}:{nid} condition missing id")
                                self.assertIn("varType", cond)
                    elif ntype == "code":
                        for var in data.get("variables", []):
                            self.assertIn("value_type", var, f"{rel}:{nid} code var {var['variable']} missing value_type")
                            if var["value_selector"] == ["files", "result"]:
                                self.assertEqual(var["value_type"], "boolean")
                        # 静态编译检查
                        compile(data["code"], f"{rel}#{nid}", "exec")
                    elif ntype == "end":
                        for out in data.get("outputs", []):
                            self.assertEqual(out.get("value_type"), "string", f"{rel}:{nid} end output missing value_type")

                # Dify 1.18 UI 检查清单硬门禁：禁止引用 if-else 节点输出变量（如 ['files','result']），且仅允许单一 end 节点防止输出变量重名报错
                end_nodes = [n for n in graph["nodes"] if n["data"]["type"] == "end"]
                self.assertEqual(len(end_nodes), 1, f"{rel}: must have single unified end node to avoid Dify 1.18 duplicate output variable errors")
                end_out_names = [o["variable"] for o in end_nodes[0]["data"]["outputs"]]
                self.assertEqual(len(end_out_names), len(set(end_out_names)), f"{rel}: duplicate output variable names in end node")

                parents = {nid: set() for nid in nodes}
                for edge in graph["edges"]:
                    parents[edge["target"]].add(edge["source"])

                def _ancestors(target_id):
                    seen_anc = set()
                    stack = list(parents[target_id])
                    while stack:
                        cur = stack.pop()
                        if cur not in seen_anc:
                            seen_anc.add(cur)
                            stack.extend(parents[cur])
                    return seen_anc

                avail_vars = {}
                for nid, node in nodes.items():
                    d = node["data"]
                    nt = d["type"]
                    if nt == "start":
                        avail_vars[nid] = {(nid, v["variable"]) for v in d.get("variables", [])}
                    elif nt == "code":
                        avail_vars[nid] = {(nid, k) for k in (d.get("outputs") or {}).keys()}
                    elif nt == "llm":
                        avail_vars[nid] = {(nid, "text")}
                    elif nt == "variable-aggregator":
                        adv = d.get("advanced_settings") or {}
                        if adv.get("group_enabled"):
                            avail_vars[nid] = {(nid, grp["group_name"], "output") for grp in adv.get("groups", [])}
                        else:
                            avail_vars[nid] = {(nid, "output")}
                    else:
                        avail_vars[nid] = set()

                for nid, node in nodes.items():
                    d = node["data"]
                    nt = d["type"]
                    anc = _ancestors(nid)
                    sels = []
                    if nt == "code":
                        sels.extend(v["value_selector"] for v in d.get("variables", []))
                    elif nt == "if-else":
                        for cs in d.get("cases", []):
                            sels.extend(c["variable_selector"] for c in cs.get("conditions", []))
                    elif nt == "variable-aggregator":
                        adv = d.get("advanced_settings") or {}
                        if adv.get("group_enabled"):
                            for grp in adv.get("groups", []):
                                sels.extend(grp.get("variables", []))
                        else:
                            sels.extend(d.get("variables", []))
                    elif nt == "end":
                        sels.extend(o["value_selector"] for o in d.get("outputs", []))
                    for sel in sels:
                        tup = tuple(sel)
                        self.assertIn(tup[0], anc, f"{rel}:{nid} references non-ancestor {tup}")
                        self.assertIn(tup, avail_vars[tup[0]], f"{rel}:{nid} references invalid variable {tup}")

                for edge in graph["edges"]:
                    self.assertIn(edge["source"], nodes)
                    self.assertIn(edge["target"], nodes)
                    self.assertEqual(edge["data"]["sourceType"], nodes[edge["source"]]["data"]["type"])
                    self.assertEqual(edge["data"]["targetType"], nodes[edge["target"]]["data"]["type"])

    def test_dify_118_reasoning_wrappers_unwrapped_in_both_context_and_spot_workflows(self):
        """核验 Dify 1.18 推理模型输出的 <think>...</think> 与 <details...Thinking...</details> 均被正确剥离。"""
        html_think = (
            '<details style="color:gray;background-color: #f8f8f8;'
            'padding: 8px;border-radius: 4px;" open> '
            '<summary> Thinking... </summary>\n先推理一下上下文...\n</details>\n'
        )
        xml_think = "<think>\n让我核对债券要素与价格尾数...\n</think>\n"

        # 1. 现券 OCR + Finalize
        base_spot = prepare_spot_context(
            json.dumps({
                "message_id": "sp-img-1",
                "conversation_id": "sp-conv-1",
                "content_type": "image",
                "message_direction": "received",
                "raw_text": "[/pic/1.png]",
            }),
            images_present=True,
        )
        prep_spot = prepare_spot_prompt(
            base_spot["message_json"],
            base_spot["state_json"],
            ocr_output=xml_think + '```json\n{"transcription": "240210.IB 24国开10 1.985* 2000 / -- --"}\n```',
            security_base_state_json=base_spot["security_base_state_json"],
        )
        fin_spot = finalize_spot_context(
            html_think + '{"events": []}',
            prep_spot["message_json"],
            base_spot["state_json"],
            security_base_state_json=base_spot["security_base_state_json"],
        )
        self.assertEqual(fin_spot["processing_status"], "ok")
        quotes = json.loads(fin_spot["quote_results_json"])
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0]["fields"]["bid_yield_pct"], 1.985)

        # 2. 资金 OCR + Contextual Result
        mm_msg = {
            "message_id": "mm-img-1",
            "source_account_id": "a1",
            "conversation_id": "b1",
            "sender_id": "b1",
            "message_direction": "received",
            "message_time": "2026-12-08T09:00:00+08:00",
            "content_type": "image",
            "raw_text": "",
            "source_text_complete": True,
        }
        base_mm = prepare_context(json.dumps(mm_msg), images_present=True)
        prep_mm = prepare_prompt(
            base_mm["message_json"],
            base_mm["state_json"],
            ocr_output=html_think + '{"transcription": "出7D 5000万 1.65%"}',
            security_base_state_json=base_mm["security_base_state_json"],
        )
        fin_mm = contextual_result(
            xml_think + '```json\n{"events": [{"event_type": "open", "fields": {"funding_direction": "出", "tenor": "7D", "amount_wan": 5000, "rate_pct": 1.65}}]}\n```',
            prep_mm["message_json"],
            base_mm["state_json"],
            security_base_state_json=base_mm["security_base_state_json"],
        )
        self.assertEqual(fin_mm["processing_status"], "ok")

    def test_spot_bond_batch_script_calls_live_dify_118_api_parallel_across_sessions_serial_within_session(self):
        """端到端核验现券跑批脚本在 --mode dify 下对 Dify 1.18 /v1/workflows/run 实现跨会话并行、同会话严格串行。"""
        doc = yaml.safe_load((ROOT / "dify/huaxia-spot-bond-context.yml").read_text(encoding="utf-8"))
        pre_node = next(n for n in doc["workflow"]["graph"]["nodes"] if n["id"] == "pre")
        dsl_ns = {}
        exec(compile(pre_node["data"]["code"], "<dify-118-spot-pre>", "exec"), dsl_ns)
        pre_main = dsl_ns["main"]

        lock = threading.Lock()
        active_http = 0
        peak_http = 0
        active_per_conv = {"a1-b1": 0, "a1-b2": 0, "a1-b3": 0}
        max_per_conv = {"a1-b1": 0, "a1-b2": 0, "a1-b3": 0}
        versions_per_conv = {"a1-b1": [], "a1-b2": [], "a1-b3": []}
        hist_lens_per_conv = {"a1-b1": [], "a1-b2": [], "a1-b3": []}
        first_wave_barrier = threading.Barrier(3, timeout=3.0)
        first_wave_seen = set()
        run_seq = 0

        class MockDify118Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/info":
                    body = json.dumps({"name": "华夏现券多券上下文识别", "mode": "workflow"}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                nonlocal active_http, peak_http, run_seq
                assert self.path == "/v1/workflows/run"
                assert self.headers.get("Authorization") == "Bearer app-spot-118-key"
                length = int(self.headers.get("Content-Length", "0"))
                req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                inputs = req_body["inputs"]
                msg = json.loads(inputs["message_json"])
                st = json.loads(inputs.get("state_json") or "{}")
                hist = json.loads(inputs.get("history_json") or "[]")
                conv = msg["session_id"]

                with lock:
                    active_http += 1
                    peak_http = max(peak_http, active_http)
                    active_per_conv[conv] += 1
                    max_per_conv[conv] = max(max_per_conv[conv], active_per_conv[conv])
                    versions_per_conv[conv].append(st.get("version", 0))
                    hist_lens_per_conv[conv].append(len(hist))
                    is_first = conv not in first_wave_seen
                    if is_first:
                        first_wave_seen.add(conv)
                    run_seq += 1
                    rid = f"dify118-run-{run_seq:04d}"
                try:
                    if is_first:
                        first_wave_barrier.wait()
                    else:
                        time.sleep(0.015)
                    outputs = pre_main(
                        inputs["message_json"],
                        inputs.get("state_json", "{}"),
                        inputs.get("history_json", "[]"),
                        bool(inputs.get("images")),
                        inputs.get("master_data_json", "[]"),
                    )
                    resp = {
                        "workflow_run_id": rid,
                        "task_id": rid,
                        "data": {
                            "id": rid,
                            "workflow_id": "wf-spot-118",
                            "status": "succeeded",
                            "outputs": {
                                k: outputs[k]
                                for k in (
                                    "result_json",
                                    "state_json",
                                    "processing_status",
                                    "quote_results_json",
                                    "current_results_json",
                                    "amendment_results_json",
                                    "deal_results_json",
                                    "business_records_json",
                                    "message_analysis_json",
                                )
                            },
                            "elapsed_time": 0.02,
                        },
                    }
                    encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                finally:
                    with lock:
                        active_per_conv[conv] -= 1
                        active_http -= 1

            def log_message(self, fmt, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockDify118Handler)
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        host, port = server.server_address

        # 构造 3 个会话（a1-b1, a1-b2, a1-b3）交错排列的 9 条现券消息（多报价 -> 单券非标尾数回复 -> 改量）
        interleaved_msgs = []
        turns_spec = [
            ("received", "240210.IB 24国开10 2.00* 3000 / 1.99* 3000\n230026.IB 23附息国债26 2.15* 2000 / 2.14* 2000"),
            ("sent", "24国开10 985 bid 2k"),
            ("received", "988 ofr 1k"),
        ]
        for step_idx, (direction, raw_text) in enumerate(turns_spec, 1):
            for peer in ("b1", "b2", "b3"):
                sess = f"a1-{peer}"
                interleaved_msgs.append({
                    "source_sheet": "case1.0-0401",
                    "source_cell": f"C{step_idx}",
                    "case_id": f"case-{sess}",
                    "step_no": step_idx,
                    "session_pair": sess,
                    "session_id": sess,
                    "conversation_id": sess,
                    "message_id": f"{sess}-m{step_idx}",
                    "message_direction": direction,
                    "sender_name": "a1" if direction == "sent" else peer,
                    "counterparty_name": peer,
                    "message_time": f"2026-12-08T10:00:{step_idx:02d}+08:00",
                    "raw_text": raw_text,
                })

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                msg_file = tmp_dir / "spot_input.jsonl"
                msg_file.write_text(
                    "\n".join(json.dumps(m, ensure_ascii=False) for m in interleaved_msgs) + "\n",
                    encoding="utf-8",
                )
                out_dir = tmp_dir / "out"
                summary = run_batch(
                    out_dir,
                    max_workers=4,
                    mode="dify",
                    dify_base_url=f"http://{host}:{port}/v1",
                    dify_api_key="app-spot-118-key",
                    dify_workflow_name="华夏现券多券上下文识别",
                    messages_file=msg_file,
                    run_multi_quote_eval=False,
                )

                self.assertEqual(summary["execution_mode"], "dify")
                self.assertEqual(summary["total_messages"], 9)
                self.assertEqual(summary["concurrency_audit"]["intra_session_violations"], 0)
                self.assertGreaterEqual(peak_http, 3)

                for sess in ("a1-b1", "a1-b2", "a1-b3"):
                    self.assertEqual(max_per_conv[sess], 1)
                    self.assertEqual(versions_per_conv[sess], [0, 1, 2])
                    self.assertEqual(hist_lens_per_conv[sess], [0, 1, 2])

                runs = [json.loads(line) for line in (out_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(runs), 9)
                self.assertTrue(all(r["workflow_run_id"].startswith("dify118-run-") for r in runs))
                # 第 2 轮 "24国开10 985 bid 2k" 必须精准还原为 1.985% 与 2000万
                b1_turn2 = next(r for r in runs if r["message_id"] == "a1-b1-m2")
                inq = b1_turn2["result"]["current_results"][0]
                self.assertEqual(inq["fields"]["bond_code"], "240210")
                self.assertEqual(inq["fields"]["yield_pct"], 1.985)
                self.assertEqual(inq["fields"]["volume_wan"], 2000.0)
                self.assertTrue((out_dir / "现券语料_逐消息解析结果.xlsx").is_file())
                self.assertTrue((out_dir / "spot-bond-batch.log").is_file())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
