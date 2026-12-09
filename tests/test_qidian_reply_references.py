"""Synthetic Windows wire and in-memory SQLite only; no live capture/model."""
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "deploy/intranet") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy/intranet"))

from windows_reader import source as reader_source
from windows_reader.native import messages as capture


def varint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    return bytes(out + bytes([value]))


def scalar(field, value):
    return varint(field << 3) + varint(value)


def data(field, value):
    return varint((field << 3) | 2) + varint(len(value)) + value


def tlv(tag, value):
    return bytes([tag]) + len(value).to_bytes(2, 'little') + value


def msg(text='current', extra=b''):
    return b'MSG\0' + bytes(24) + tlv(1, tlv(1, text.encode('utf-16le'))) + extra


def seq(value=42, name='dwMsgSeq'):
    raw = name.encode('utf-16le')
    return tlv(0, b'TD\x01\x01\x01\0\x06' + len(raw).to_bytes(2, 'little') +
               bytes(255 ^ b ^ len(raw) for b in raw) + b'\x04\0\0\0' + value.to_bytes(4, 'little'))


def source(sequences=(42,), sender=200, time=1700000000, extra=b''):
    return b''.join(scalar(1, s) for s in sequences) + scalar(2, sender) + scalar(3, time) + extra


def reply(payload=None):
    return tlv(25, tlv(1, data(45, source() if payload is None else payload)))


def no_images(_account_dir, _descriptors):
    return []


def normalize(row, table='buddy_200', account='100'):
    return capture.normalize_row(Path('synthetic') / account, table, row, no_images,
                                 captured_at=1700000200, historical=False)


class ReplyReferenceTests(unittest.TestCase):
    def database(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        for table in ('buddy_200', 'group_300'):
            db.execute(f'CREATE TABLE {table} (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)')
        return db

    def insert(self, db, body, *, table='buddy_200', time=1700000000, sender=200, rand=99):
        rowid = db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,NULL)',
                          (time, rand, sender, body)).lastrowid
        return (rowid, time, rand, sender, body, None)

    def page(self, db, *, account='100'):
        candidates = []
        for table in ('buddy_200', 'group_300'):
            for row in db.execute(f'SELECT rowid,Time,Rand,SenderUin,MsgContent,Info FROM "{table}" WHERE Time >= 1700000100 ORDER BY Time, rowid'):
                candidates.append((row[1], table, row))
        candidates.sort(key=lambda item: (item[0], item[1], item[2][0]))
        _, table, row = candidates[0]
        value = normalize(row, table=table, account=account)
        capture._resolve_references(db, [value])
        self.assertIn('reply_reference', value)
        return value

    def assert_unlinked(self, message, status='unresolved'):
        self.assertIn('reply_reference', message)
        self.assertEqual(message['reply_reference']['status'], status)
        self.assertIsNone(message['reply_reference']['message_id'])
        self.assertNotIn('reply_to_message_id', message)

    def test_proven_fields_and_summary_do_not_enter_current_body(self):
        preview = data(5, data(1, data(1, 'quoted only'.encode())))
        row = normalize((1, 1700000100, 99, 100, msg(extra=reply(source(extra=preview + scalar(10, 100)))), None))
        self.assert_unlinked(row)
        ref = row['reply_reference']
        self.assertEqual(ref['native_reference']['orig_seqs'], [42])
        self.assertEqual(ref['native_reference']['sender_uin'], '200')
        self.assertEqual(ref['native_reference']['time'], 1700000000)
        self.assertEqual(ref['native_reference']['to_uin'], '100')
        self.assertEqual(ref['native_reference']['namespace'], 'qidian_windows_source_msg')
        self.assertEqual(ref['text'], 'quoted only')
        self.assertEqual(row['text'], 'current')
        self.assertEqual(row['decode_status'], 'partial')

    def test_reference_outside_page_resolves_to_same_row_identity_read_only(self):
        db = self.database()
        original = self.insert(db, msg('original', seq()))
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        before = db.serialize()
        db.execute('PRAGMA query_only=ON')
        value = self.page(db)
        self.assertEqual(value['reply_reference']['status'], 'resolved')
        self.assertEqual(value['reply_reference']['message_id'], normalize(original)['message_id'])
        self.assertEqual(value['reply_to_message_id'], normalize(original)['message_id'])
        self.assertEqual(value['reply_reference']['source_account_id'], '100')
        self.assertEqual(value['reply_reference']['conversation_id'], 'qidian:100:buddy_200')
        self.assertEqual(before, db.serialize())
        self.assertEqual(value['decode_status'], 'partial')

    def test_rand_text_rowid_and_unknown_td_are_never_sequence_fallbacks(self):
        for extension in (b'', seq(41), seq(42, 'dwBeginSeq')):
            with self.subTest(extension=extension):
                db = self.database()
                self.insert(db, msg('current', extension), rand=42)
                self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
                self.assert_unlinked(self.page(db))

    def test_sender_time_and_table_mismatch_never_fallback(self):
        for kwargs in ({'sender': 100}, {'time': 1699999999}, {'table': 'group_300'}):
            with self.subTest(kwargs=kwargs):
                db = self.database()
                self.insert(db, msg(extra=seq()), **kwargs)
                self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
                self.assert_unlinked(self.page(db))

    def test_multiple_exact_matches_are_ambiguous(self):
        db = self.database()
        for text in ('first', 'second'):
            self.insert(db, msg(text, seq()))
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        self.assert_unlinked(self.page(db), 'ambiguous')

    def test_insufficient_malformed_and_duplicate_fields_remain_unresolved(self):
        payloads = [scalar(1, 42), source(extra=scalar(2, 200)), source(extra=b'\x80'),
                    source(sequences=()), source(sender=0), source(time=0),
                    source(extra=data(1, b'\x80')), source(extra=data(2, b'200'))]
        for payload in payloads:
            with self.subTest(payload=payload):
                db = self.database()
                self.insert(db, msg(extra=seq()))
                self.insert(db, msg(extra=reply(payload)), time=1700000100, sender=100)
                self.assert_unlinked(self.page(db))

    def test_multiple_source_sequences_or_source_messages_are_not_guessed(self):
        for extra in (reply(source(sequences=(42, 43))), reply() + reply()):
            db = self.database()
            self.insert(db, msg(extra=seq()))
            self.insert(db, msg(extra=extra), time=1700000100, sender=100)
            self.assert_unlinked(self.page(db), 'ambiguous')

    def test_packed_sequence_wire_is_supported(self):
        db = self.database()
        original = self.insert(db, msg(extra=seq()))
        self.insert(db, msg(extra=reply(source(sequences=(), extra=data(1, b'\x2a')))),
                    time=1700000100, sender=100)
        self.assertEqual(self.page(db)['reply_to_message_id'], normalize(original)['message_id'])

    def test_sender_signed_storage_is_resolved_and_account_identity_is_scoped(self):
        db = self.database()
        original = self.insert(db, msg(extra=seq()), table='group_300', sender=-1)
        self.insert(db, msg(extra=reply(source(sender=4294967295))), table='group_300', time=1700000100)
        one, two = self.page(db), self.page(db, account='101')
        self.assertEqual(one['reply_to_message_id'], normalize(original, table='group_300')['message_id'])
        self.assertNotEqual(one['reply_to_message_id'], two['reply_to_message_id'])

    def test_reference_to_current_row_or_future_time_never_resolves(self):
        db = self.database()
        self.insert(db, msg(extra=seq() + reply(source(time=1700000100))), time=1700000100)
        self.assert_unlinked(self.page(db))

    def test_candidate_limit_does_not_resolve_from_incomplete_search(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        for i in range(65):
            self.insert(db, msg(extra=seq(100 + i)))
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        self.assert_unlinked(self.page(db))

    def test_byte_budget_exhaustion_does_not_resolve_and_leaves_db_usable(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        with patch.object(capture, 'REFERENCE_LOOKUP_MAX_BYTES', 1, create=True):
            self.assert_unlinked(self.page(db))
        self.assertEqual(db.execute('SELECT count(*) FROM buddy_200').fetchone()[0], 2)

    def test_unknown_extension_keeps_source_incomplete_after_resolution(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        self.insert(db, msg(extra=reply() + tlv(99, b'opaque')), time=1700000100, sender=100)
        value = self.page(db)
        self.assertEqual(value['reply_reference']['status'], 'resolved')
        self.assertEqual(value['unsupported_types'], [25, 99])
        self.assertFalse(value['fully_text'])

    def test_unrelated_broken_extension_does_not_invent_reply_evidence(self):
        for extra in (tlv(25, b'\xff'), tlv(25, tlv(1, b'\x80'))):
            row = normalize((1, 1700000100, 99, 100, msg(extra=extra), None))
            self.assertNotIn('reply_reference', row)

    def test_damaged_reply_envelope_keeps_evidence_but_cannot_resolve(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        broken = tlv(25, tlv(1, data(45, source()) + b'\x80'))
        self.insert(db, msg(extra=broken), time=1700000100, sender=100)
        value = self.page(db)
        self.assert_unlinked(value)
        self.assertEqual(value['reply_reference']['native_reference']['orig_seqs'], [42])

    def test_unverifiable_competing_sequence_blocks_false_unique_match(self):
        for extension in (seq() + seq(41), seq() + seq(42, 'dwBeginSeq')):
            db = self.database()
            self.insert(db, msg(extra=seq()))
            self.insert(db, msg(extra=extension))
            self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
            self.assert_unlinked(self.page(db))

    def test_private_recipient_conflict_blocks_resolution(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        self.insert(db, msg(extra=reply(source(extra=scalar(10, 999)))), time=1700000100, sender=100)
        self.assert_unlinked(self.page(db))

    def test_sql_work_limit_interrupts_lookup_without_breaking_page(self):
        db = self.database()
        self.insert(db, msg(extra=seq()))
        for i in range(400):
            self.insert(db, msg(), time=1699999000 + i)
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        with patch.object(capture, 'REFERENCE_LOOKUP_MAX_STEPS', 1000, create=True):
            value = self.page(db)
        self.assert_unlinked(value)
        self.assertEqual(value['reply_reference']['native_reference']['lookup_status'], 'query_incomplete')
        self.assertEqual(db.execute('SELECT count(*) FROM buddy_200').fetchone()[0], 402)

    def test_wire_preserves_reference_and_id_but_not_quoted_body(self):
        db = self.database()
        self.insert(db, msg('quoted only', seq()))
        self.insert(db, msg(extra=reply()), time=1700000100, sender=100)
        row = self.page(db)
        value = reader_source._wire(row)
        self.assertEqual(value['reply_reference'], row['reply_reference'])
        self.assertEqual(value['reply_to_message_id'], row['reply_to_message_id'])
        self.assertEqual(value['message_id'], row['message_id'])
        self.assertEqual(value['raw_text'], 'current')
        self.assertFalse(value['source_text_complete'])


if __name__ == '__main__':
    unittest.main()
