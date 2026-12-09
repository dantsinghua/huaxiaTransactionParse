"""Synthetic protocol, identity, image, and read-only source tests against windows_reader."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "deploy/intranet") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy/intranet"))

from windows_reader import source as reader_source
from windows_reader.native import elements, messages as capture


def tlv(tag, value):
    return bytes([tag]) + len(value).to_bytes(2, "little") + value


def msg(text="synthetic", extra=b""):
    return b"MSG\0" + bytes(24) + tlv(1, tlv(1, text.encode("utf-16le"))) + extra


def sequence_td(name="dwMsgSeq", value=b"\x34\x12\0\0", kind=6):
    raw = name.encode("utf-16le")
    encoded = bytes(255 ^ b ^ len(raw) for b in raw)
    return b"TD\x01\x01\x01\0" + bytes([kind]) + len(raw).to_bytes(2, "little") + encoded + len(value).to_bytes(4, "little") + value


class PayloadTests(unittest.TestCase):
    def test_independent_literal_nested_wire_fixture(self):
        wire = bytes.fromhex(
            "4d5347000000000000000000000000000000000000000000"
            "020066000000010b0001080041002d4e3dd800de"
        )
        decoded = capture.decode_message(wire)
        self.assertEqual(decoded["text"], "A\u4e2d\U0001f600")
        self.assertEqual(decoded["image_count"], 0)

    def test_preserves_segments_newline_and_trailing_spaces(self):
        body = msg("  x\n") + tlv(1, tlv(1, "y \0".encode("utf-16le")))
        value = capture.decode_message(body)
        self.assertEqual(value["text"], "  x\ny \0")
        self.assertEqual(len(value["segments"]), 2)

    def test_text_is_nested_not_whole_outer_value(self):
        with self.assertRaises(capture.CaptureError):
            capture.decode_message(b"MSG\0" + bytes(24) + tlv(1, b"A\0B\0"))

    def test_no_salvage_from_non_msg_or_truncated_headers(self):
        for body in (b"x\0y\0", b"MSG\0", b"MSG\0" + bytes(23)):
            with self.subTest(length=len(body)), self.assertRaises(capture.CaptureError):
                capture.decode_message(body)

    def test_font_bounds_and_odd_font_length(self):
        for size in (1, 200):
            header = bytearray(b"MSG\0" + bytes(24))
            struct.pack_into("<H", header, 24, size)
            with self.assertRaises(capture.CaptureError):
                capture.decode_message(bytes(header))

    def test_strict_utf16_not_lossy_repair(self):
        for raw in (b"x", b"\x00\xd8", b"\x00\xdc"):
            with self.subTest(raw=raw), self.assertRaisesRegex(capture.CaptureError, "encoding"):
                capture.decode_message(b"MSG\0" + bytes(24) + tlv(1, tlv(1, raw)))

    def test_unknown_and_reply_text_never_become_message_body(self):
        decoded = capture.decode_message(msg("mine", tlv(25, tlv(1, b"X\0")) + tlv(18, b"N\0")))
        self.assertEqual(decoded["text"], "mine")
        self.assertEqual(decoded["unsupported_types"], [18, 25])

    def test_ambiguous_nested_text_and_damaged_trailer_rejected(self):
        for inner in (tlv(1, b"a\0") + tlv(1, b"b\0"), tlv(1, b"a\0") + b"\xff", tlv(9, b"a\0")):
            with self.assertRaises(capture.CaptureError):
                capture.decode_message(b"MSG\0" + bytes(24) + tlv(1, inner))
        with self.assertRaises(capture.CaptureError):
            capture.decode_message(msg() + b"\x02\xff\xff")

    def test_size_limit(self):
        with self.assertRaises(capture.CaptureError):
            capture.decode_message(b"MSG\0" + bytes(16 * 1024 * 1024))

    def test_element_count_limit_prevents_empty_tlv_expansion(self):
        with self.assertRaisesRegex(capture.CaptureError, "element_limit"):
            capture.decode_message(b"MSG\0" + bytes(24) + b"\xff\0\0" * 4097)

    def test_only_evidenced_metadata_can_be_fully_text(self):
        wire = msg("body", tlv(0, sequence_td()) + tlv(18, tlv(2, "PRIVATE-NICKNAME".encode("utf-16le"))))
        parsed = capture.decode_message(wire)
        self.assertTrue(parsed["fully_text"])
        self.assertEqual(parsed["text"], "body")
        self.assertEqual(parsed["unsupported_types"], [])
        self.assertNotIn("PRIVATE-NICKNAME", json.dumps(parsed))

    def test_td_opaque_or_trailing_fields_never_inferred_from_field_names(self):
        for td in (sequence_td("arrPackets", b"PRIVATE", 12), sequence_td("dwBeginSeq"),
                   sequence_td() + b"hidden-body", sequence_td(value=b"\0", kind=6)):
            parsed = capture.decode_message(msg("body", tlv(0, td)))
            self.assertFalse(parsed["fully_text"])
            self.assertEqual(parsed["unsupported_types"], [0])
            self.assertNotIn("PRIVATE", json.dumps(parsed))

    def test_empty_tag14_is_not_evidence_of_metadata_semantics(self):
        empty = capture.decode_message(msg("body", tlv(14, b"")))
        self.assertFalse(empty["fully_text"])
        self.assertEqual(empty["element_classifications"][0]["classification"], "empty_extension_unverified")
        for extension in (tlv(14, b"X"), tlv(13, b""), tlv(99, b"")):
            self.assertFalse(capture.decode_message(msg("body", extension))["fully_text"])
        self.assertFalse(capture.decode_message(b"MSG\0" + bytes(24) + tlv(14, b""))["fully_text"])

    def test_protobuf_general_flags_metadata_requires_no_body_reference_or_opaque_bytes(self):
        good = tlv(25, tlv(1, bytes.fromhex("aa020430000803")))
        self.assertTrue(capture.decode_message(msg("body", good))["fully_text"])
        cases = {
            "long_text_reference_unresolved": "aa02023001",
            "general_flags_unverified": "aa02049a010178",
            "crm_payload_unverified": "ca01020801",
            "reply_reference_unresolved": "ea02020801",
            "extension_structure_invalid": "aa02ff",
        }
        for classification, hex_data in cases.items():
            with self.subTest(classification=classification):
                parsed = capture.decode_message(msg("body", tlv(25, tlv(1, bytes.fromhex(hex_data)))))
                self.assertFalse(parsed["fully_text"])
                self.assertEqual(parsed["element_classifications"][0]["classification"], classification)
                self.assertEqual(parsed["text"], "body")

    def test_duplicate_general_flags_and_unknown_scalar_are_not_trusted(self):
        for raw in ("aa020430003000", "aa0202f801", "aa02038a0100"):
            self.assertFalse(capture.decode_message(msg("body", tlv(25, tlv(1, bytes.fromhex(raw)))))["fully_text"])

    def test_face_content_is_not_ignored_as_metadata(self):
        parsed = capture.decode_message(msg("body", tlv(2, tlv(1, b"\x01\x02"))))
        self.assertFalse(parsed["fully_text"])
        self.assertEqual(parsed["element_classifications"][0]["face_id"], 258)
        self.assertEqual(parsed["element_classifications"][0]["classification"], "face_content_unrendered")

    def test_nested_mention_or_unknown_text_extension_keeps_partial(self):
        for tag in (6, 7, 99):
            body = b"MSG\0" + bytes(24) + tlv(1, tlv(1, b"@\0x\0") + tlv(tag, b""))
            parsed = capture.decode_message(body)
            self.assertEqual(parsed["text"], "@x")
            self.assertFalse(parsed["fully_text"])

    def test_protobuf_bounds_do_not_return_overflow_or_truncated_fields(self):
        for raw in (b"\0", b"\x0a\xff", b"\x08" + b"\xff" * 10, b"\x0d\0"):
            with self.assertRaises(capture.CaptureError):
                list(capture._protobuf_fields(raw))

    def test_crm_scalar_flags_are_evidenced_metadata_not_body(self):
        for literal in ("ca01021801", "ca0106180120012800", "ca01060a0012001801"):
            parsed = capture.decode_message(msg("body", tlv(25, tlv(1, bytes.fromhex(literal)))))
            self.assertTrue(parsed["fully_text"])
            self.assertEqual(parsed["unsupported_types"], [])
            self.assertEqual(parsed["element_classifications"][0]["classification"], "crm_flags_metadata")

    def test_crm_buffer_reference_unknown_duplicate_and_wrong_wire_stay_partial(self):
        cases = {
            "buffer": "ca01030a0178", "reference": "ca0103120178",
            "unknown": "ca01023000", "duplicate": "ca010418011800",
            "wrong_wire": "ca01021a00", "uint32_overflow": "ca0106188080808010",
        }
        for name, literal in cases.items():
            with self.subTest(case=name):
                parsed = capture.decode_message(msg("body", tlv(25, tlv(1, bytes.fromhex(literal)))))
                self.assertFalse(parsed["fully_text"])
                self.assertEqual(parsed["unsupported_types"], [25])
                if name == "reference":
                    self.assertEqual(parsed["element_classifications"][0]["classification"], "crm_message_reference_unresolved")

    def test_supported_crm_flags_do_not_mask_other_unknown_tags(self):
        parsed = capture.decode_message(msg("body", tlv(25, tlv(1, bytes.fromhex("ca01021801"))) + tlv(14, b"")))
        self.assertFalse(parsed["fully_text"])
        self.assertEqual(parsed["unsupported_types"], [14])


class IdentityTests(unittest.TestCase):
    def normalize(self, *, account="100", table="buddy_200", row=None, historical=True):
        return capture.normalize_row(
            Path("client/Files") / account,
            table,
            row or (3, 1700000000, 4, 200, msg(), b""),
            reader_source._images,
            captured_at=1700000200,
            historical=historical,
        )

    def test_sender_peer_account_are_distinct(self):
        message = self.normalize()
        self.assertEqual((message["source_account_id"], message["sender_id"], message["peer"]), ("100", "200", "200"))
        self.assertEqual(message["direction"], "received")
        sent = self.normalize(row=(3, 1700000000, 4, 100, msg(), b""))
        self.assertEqual(sent["direction"], "sent")
        self.assertEqual(sent["peer"], "200")

    def test_group_id_is_not_a_person_or_external_group_code(self):
        message = self.normalize(table="group_300")
        self.assertEqual(message["sender_id"], "200")
        self.assertEqual(message["peer"], "300")
        self.assertEqual(message["peer_id_kind"], "group_internal_id")
        self.assertEqual(message["conversation_id"], "qidian:100:group_300")

    def test_refuse_third_person_in_private_conversation(self):
        with self.assertRaisesRegex(capture.CaptureError, "mismatch"):
            self.normalize(row=(3, 1700000000, 4, 300, msg(), b""))

    def test_id_stable_across_repeat_capture_and_historical_flag(self):
        self.assertEqual(self.normalize()["message_id"], self.normalize(historical=False)["message_id"])

    def test_ids_separate_account_table_row_replacement_and_metadata(self):
        base = self.normalize()["message_id"]
        variants = [
            self.normalize(account="101"),
            self.normalize(table="group_200"),
            self.normalize(row=(4, 1700000000, 4, 200, msg(), b"")),
            self.normalize(row=(3, 1700000001, 4, 200, msg(), b"")),
            self.normalize(row=(3, 1700000000, 4, 200, msg("edited"), b"")),
        ]
        self.assertEqual(len({base, *(v["message_id"] for v in variants)}), 6)
        self.assertNotEqual(self.normalize()["conversation_id"], variants[0]["conversation_id"])

    def test_signed_uint_sender_from_upstream_contract(self):
        message = self.normalize(account="4294967295", row=(1, 1700000000, -1, -1, msg(), b""))
        self.assertEqual(message["direction"], "sent")
        self.assertEqual(message["sender_id"], "4294967295")

    def test_invalid_account_table_and_sender_fail_closed(self):
        for kwargs in (
            {"account": "unknown"}, {"account": "01"}, {"table": "person_200"},
            {"table": "buddy_0"}, {"table": "buddy_4294967296"},
            {"row": (1, 1700000000, 0, True, msg(), b"")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(capture.CaptureError):
                self.normalize(**kwargs)

    def test_time_is_utc_seconds_and_rejects_milliseconds_future_bool(self):
        message = self.normalize()
        self.assertEqual(message["sent_at"], "2023-11-14T22:13:20+00:00")
        self.assertTrue(message["historical"])
        for value in (0, True, 1700000000000, 1700000501):
            with self.assertRaises(capture.CaptureError):
                self.normalize(row=(1, value, 0, 200, msg(), b""))

    def test_source_evidence_never_contains_raw_info_or_contacts(self):
        value = self.normalize(row=(1, 1700000000, 0, 200, msg(), b"private-marker"))
        evidence = value["source_evidence"]
        self.assertEqual(evidence["payload_sha256"], hashlib.sha256(msg()).hexdigest())
        self.assertNotIn("private-marker", json.dumps(value))

    def test_missing_image_retained_without_fake_original(self):
        image = tlv(3, tlv(2, "UserDataImage:absent.png".encode("utf-16le")))
        value = self.normalize(row=(1, 1700000000, 0, 200, msg("caption", image), b""))
        self.assertEqual(value["message_type"], "mixed")
        self.assertEqual(value["decode_status"], "partial")
        self.assertEqual(value["images"][0]["status"], "missing_original")
        self.assertTrue(any(reason.startswith("image:") for reason in value["partial_reasons"]))

    def test_partial_reasons_identify_live_blocker_without_body(self):
        wire = msg("PRIVATE-BODY", tlv(14, b"") + tlv(25, tlv(1, bytes.fromhex("ca01021801"))))
        value = self.normalize(row=(1, 1700000000, 0, 200, wire, b""))
        self.assertEqual(value["decode_status"], "partial")
        self.assertEqual(value["partial_reasons"], ["tag_14:empty_extension_unverified"])
        self.assertNotIn("PRIVATE-BODY", json.dumps(value["partial_reasons"]))

    def test_exact_original_bytes_and_digest_no_copy(self):
        data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "100"
            (root / "Image").mkdir(parents=True)
            image = root / "Image" / "original.png"
            image.write_bytes(data)
            descriptor = {
                "path": "UserDataImage:original.png",
                "message_hash": hashlib.md5(data).hexdigest(),
                "file_size": len(data),
                "width": 1,
                "height": 1,
            }
            if importlib.util.find_spec("PIL") is None:
                self.skipTest("Pillow not installed in local environment")
            result = reader_source._images(root, [descriptor])[0]
            self.assertEqual(result["status"], "available")
            self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(base64.b64decode(result["data_base64"]), data)
            descriptor["message_hash"] = "0" * 32
            self.assertEqual(reader_source._images(root, [descriptor])[0]["reason"], "original_digest_mismatch")
            broken = data[:55] + bytes([data[55] ^ 1]) + data[56:]
            image.write_bytes(broken)
            descriptor["message_hash"] = hashlib.md5(broken).hexdigest()
            self.assertEqual(reader_source._images(root, [descriptor])[0]["reason"], "image_decode_failed")

    def test_unsafe_image_locator_and_remote_url_not_returned(self):
        for path in ("UserDataImage:../secret", "https://host/path?token=private"):
            image = tlv(6, tlv(2, path.encode("utf-16le")))
            value = self.normalize(row=(1, 1700000000, 0, 200, msg("", image), b""))
            self.assertNotIn(path, json.dumps(value))
            self.assertEqual(value["images"][0]["status"], "missing_original")

    def test_exception_reason_does_not_echo_private_payload(self):
        self.assertEqual(capture._reason(RuntimeError("PRIVATE SECRET /path")), "native_read_failed")


class SourceBatchTests(unittest.TestCase):
    def _create_db(self, root):
        account = Path(root) / "100"
        account.mkdir(parents=True)
        db_path = account / "Msg3.0.db"
        with sqlite3.connect(db_path) as db:
            for table in ("buddy_200", "group_300"):
                db.execute(f'CREATE TABLE "{table}" (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)')
        return SimpleNamespace(account_dir=account, db=db_path, key_file=None)

    def test_load_batch_orders_chronologically_and_verifies_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._create_db(tmp)
            with sqlite3.connect(settings.db) as db:
                db.execute('INSERT INTO "buddy_200" VALUES (?,?,200,?,NULL)', (1700000000, 1, msg("first")))
                db.execute('INSERT INTO "group_300" VALUES (?,?,200,?,NULL)', (1700000001, 2, msg("second")))
                db.execute('INSERT INTO "buddy_200" VALUES (?,?,200,?,NULL)', (1700000002, 3, msg("third")))
            batch = reader_source.load_batch(settings, {}, 2)
            self.assertEqual([item[2]["raw_text"] for item in batch], ["first", "second"])
            watermarks = {"buddy_200": batch[0][1], "group_300": batch[1][1]}
            anchors = {"buddy_200": batch[0][2]["message_id"], "group_300": batch[1][2]["message_id"]}
            nxt = reader_source.load_batch(settings, watermarks, 2, anchors=anchors)
            self.assertEqual([item[2]["raw_text"] for item in nxt], ["third"])
            with self.assertRaisesRegex(ValueError, "SOURCE_CHECKPOINT_IDENTITY_CHANGED"):
                reader_source.load_batch(settings, watermarks, 2, anchors={"buddy_200": "wrong-id"})


if __name__ == "__main__":
    unittest.main()
