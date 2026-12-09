"""数据构建器自检和反例；不是被测上下文产品的验收或模型准确率测试。"""
from copy import deepcopy
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
loader = importlib.util.spec_from_file_location("context_fixture_builder", ROOT / "scripts/build_context_dataset.py")
builder = importlib.util.module_from_spec(loader)
loader.loader.exec_module(builder)


class ContextDatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payloads, cls.report = builder.build()
        cls.cases = {c["case_id"]: c for c in map(json.loads, cls.payloads["cases.jsonl"].decode().splitlines())}
        cls.inventory = list(map(json.loads, cls.payloads["source-inventory.jsonl"].decode().splitlines()))

    def case(self, name):
        return deepcopy(self.cases[name])

    def test_counts_are_not_old_single_message_result(self):
        self.assertEqual((self.report["original_cases_total"], self.report["original_messages_total"]), (46, 848))
        self.assertEqual((self.report["original_cases_annotated"], self.report["original_cases_pending_business_review"]), (9, 37))
        self.assertEqual((self.report["synthetic_cases"], self.report["scored_cases"]), (18, 27))
        self.assertFalse(self.report["old_single_message_491_result_reused"])
        self.assertEqual(self.report["product_model_run"], "not_executed")
        self.assertIsNone(self.report["accuracy"])

    def test_all_848_source_cells_roles_accounts_and_times_preserved(self):
        extract = json.loads((ROOT / "datasets/source-extract.json").read_bytes())
        rows = {}
        for sheet in extract:
            if sheet["sheet"]["name"] not in builder.SHEETS:
                continue
            for row in sheet["rows"]:
                values = {cell["cell"]: cell["value"] for cell in row["cells"]}
                number = row["row"]
                if values.get("B" + number) in ("发送", "接收") and values.get("K" + number) is not None:
                    rows[(sheet["sheet"]["name"], "K" + number)] = values
        seen = set()
        for case in self.inventory:
            for message in case["messages"]:
                source = message["source"]
                key = source["sheet"], source["cell"]
                self.assertNotIn(key, seen)
                seen.add(key)
                raw = rows[key]
                row = str(source["row"])
                self.assertEqual(source["stored_value"], raw["K" + row])
                self.assertEqual(source["time_raw"], raw["J" + row])
                self.assertEqual(source["role_raw"], raw["B" + row])
                self.assertEqual(message["message_direction"], {"发送": "sent", "接收": "received"}[raw["B" + row]])
                self.assertEqual(message["source_account_id"], raw["C" + row])
                self.assertEqual(message["sender_id"], raw[("C" if raw["B" + row] == "发送" else "G") + row])
                self.assertEqual(message["message_time"], builder.excel_time(raw["J" + row]))
                if not source["display_format_applied"]:
                    self.assertEqual(message["raw_text"], raw["K" + row])
                for cell, value in source["original_cells"].items():
                    self.assertEqual(value, raw[cell])
        self.assertEqual(seen, set(rows))

    def test_case1_exact_final_27_messages_and_confirmation_boundary(self):
        case = self.case("original_positive_case1")
        self.assertEqual(len(case["messages"]), 27)
        self.assertEqual([m["source"]["cell"] for m in case["messages"]], [f"K{i}" for i in range(3, 30)])
        expected = {"our_account_raw": "国金证券2号", "funding_direction": "借", "huaxia_repo_direction": "正回购",
                    "tenor": "1D", "amount_wan": 18500, "rate_pct": 1.51,
                    "counterparty_account_raw": "外贸信托—3号", "status": "confirmed"}
        self.assertEqual({k: case["expected_final"][0][k] for k in expected}, expected)
        for message, checkpoint in zip(case["messages"], case["checkpoints"]):
            row = message["source"]["row"]
            state = checkpoint["expected"]
            if row < 11:
                self.assertEqual(state, [])
            elif row < 24:
                self.assertIsNone(state[0]["counterparty_account_raw"])
                self.assertEqual(state[0]["status"], "draft")
            else:
                self.assertEqual(state[0]["status"], "confirmed")
            if state:
                self.assertEqual(state[0]["rate_pct"], 1.51)

    def test_percent_display_restores_source_not_100x_error(self):
        case = self.case("original_reverse_case1")
        messages = {m["source"]["cell"]: m for m in case["messages"]}
        self.assertEqual(messages["K8"]["raw_text"], "1.45%")
        self.assertEqual(messages["K8"]["source"]["stored_value"], "0.0145")
        self.assertEqual(messages["K14"]["raw_text"], "1.43%")
        result = case["expected_final"][0]
        self.assertEqual((result["amount_wan"], result["rate_pct"], result["status"]), (12000, 1.43, "confirmed"))
        self.assertIsNone(result["counterparty_account_raw"])

    def test_each_prefix_has_only_available_field_evidence(self):
        for case in self.cases.values():
            positions = {m["message_id"]: i for i, m in enumerate(case["messages"])}
            for i, checkpoint in enumerate(case["checkpoints"]):
                for record in checkpoint["expected"]:
                    for field, refs in record["field_sources"].items():
                        self.assertTrue(all(positions[r] <= i for r in refs), (case["case_id"], field))

    def test_future_evidence_mutation_is_rejected(self):
        case = self.case("synthetic_01")
        case["checkpoints"][0]["expected"][0]["field_sources"]["our_account_raw"] = [case["messages"][-1]["message_id"]]
        with self.assertRaisesRegex(ValueError, "Future or missing evidence"):
            builder.validate_case(case)

    def test_complete_borrow_needs_counterparty_but_lend_does_not(self):
        self.assertEqual(self.cases["synthetic_03"]["expected_final"][0]["status"], "confirmed")
        case = self.case("synthetic_17")
        self.assertTrue(all(cp["expected"][0]["status"] == "draft" for cp in case["checkpoints"]))
        case["checkpoints"][0]["expected"][0]["status"] = "confirmed"
        with self.assertRaisesRegex(ValueError, "Confirmed requires"):
            builder.validate_case(case)

    def test_conflict_cannot_be_marked_confirmed(self):
        case = self.case("synthetic_06")
        record = case["checkpoints"][2]["expected"][0]
        self.assertEqual(record["rate_pct"], 1.47)
        record["status"] = "confirmed"
        with self.assertRaisesRegex(ValueError, "Confirmed requires"):
            builder.validate_case(case)

    def test_missing_image_is_not_invented(self):
        case = self.case("synthetic_08")
        self.assertTrue(case["messages"][1]["contains_image_placeholder"])
        self.assertFalse(case["messages"][1]["image_available"])
        record = case["expected_final"][0]
        self.assertEqual(record["status"], "needs_clarification")
        self.assertIsNone(record["rate_pct"])
        self.assertIsNone(record["counterparty_account_raw"])

    def test_original_split_and_interleaved_records_not_merged(self):
        final = self.cases["original_reverse_case26"]["expected_final"]
        self.assertEqual([r["amount_wan"] for r in final], [8900, 29300])
        self.assertEqual([r["counterparty_account_raw"] for r in final], ["金穗9", "金穗9"])
        states = self.cases["synthetic_05"]["expected_final"]
        self.assertEqual([(r["amount_wan"], r["rate_pct"], r["status"]) for r in states],
                         [(7950, 1.49, "cancelled"), (2650, 1.552, "confirmed")])

    def test_duplicate_delivery_keeps_latest_state_and_distinct_ids_add_twice(self):
        case = self.case("synthetic_11")
        self.assertEqual(case["delivery_replay"][-1]["expected"], case["expected_final"])
        self.assertEqual(case["expected_final"][0]["amount_wan"], 4800)
        self.assertEqual(self.cases["synthetic_12"]["expected_final"][0]["amount_wan"], 5500)
        case["delivery_replay"][-1]["expected"] = deepcopy(case["checkpoints"][0]["expected"])
        with self.assertRaisesRegex(ValueError, "rolled back"):
            builder.validate_case(case)

    def test_canonical_duplicate_ids_rejected(self):
        case = self.case("synthetic_11")
        case["messages"].append(deepcopy(case["messages"][0]))
        with self.assertRaisesRegex(ValueError, "Duplicate canonical"):
            builder.validate_case(case)

    def test_cross_day_new_record_does_not_steal_old_rate(self):
        case = self.case("synthetic_09")
        self.assertNotEqual(datetime.fromisoformat(case["messages"][0]["message_time"]).date(),
                            datetime.fromisoformat(case["messages"][1]["message_time"]).date())
        intermediate = case["checkpoints"][1]["expected"]
        self.assertEqual(len(intermediate), 2)
        self.assertEqual(intermediate[0]["rate_pct"], 1.46)
        self.assertIsNone(intermediate[1]["rate_pct"])
        self.assertEqual(len(self.cases["synthetic_10"]["expected_final"]), 1)

    def test_unannotated_sources_never_count_as_empty_success(self):
        pending = [c for c in self.inventory if c["annotation_status"] == "pending_business_review"]
        self.assertEqual(len(pending), 37)
        for case in pending:
            self.assertFalse(case["expectation_available"])
            self.assertEqual(case["checkpoints"], [])
            self.assertTrue(case["review_notes"])
            self.assertNotIn(case["case_id"], self.cases)

    def test_routing_ids_can_be_renamed_without_changing_answers(self):
        case = self.case("synthetic_05")
        before = deepcopy(case["expected_final"])
        case["conversation_id"] = "opaque-route-replaced"
        for message in case["messages"]:
            message["conversation_id"] = case["conversation_id"]
        builder.validate_case(case)
        self.assertEqual(case["expected_final"], before)

    def test_build_is_deterministic_and_generated_files_are_current(self):
        again, report = builder.build()
        self.assertEqual(self.payloads, again)
        self.assertEqual(self.report, report)
        for name, data in self.payloads.items():
            self.assertEqual((ROOT / "datasets/context" / name).read_bytes(), data, name)


if __name__ == "__main__":
    unittest.main()
