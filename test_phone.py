"""Synthetic Android Type 4 exchanges. No hardware or real card identifiers."""

import threading
import unittest
from unittest.mock import Mock

from nfc_monitor import card_label, phone_label, read_phone
from workflows import Pairing, is_card


KEY = bytes(range(32))
CC = bytes.fromhex("000f20003b00340406e10400ff00ff")


def text_record(label=b"nfcwf:work", language=b"en"):
    payload = bytes([len(language)]) + language + label
    return b"\xd1\x01" + bytes([len(payload)]) + b"T" + payload


def exchange(message, cc=CC):
    raw = Mock()
    replies = [b"", b"", cc, b"", len(message).to_bytes(2, "big")]
    replies.extend(message[i:i+59] for i in range(0, len(message), 59))
    raw.recv.side_effect = [b"\0" + data + b"\x90\0" for data in replies]
    return raw


class PhoneTests(unittest.TestCase):
    def test_two_presentations_different_uids_match(self):
        pair = Pairing()
        for suffix in (b"abc", b"xyz"):
            self.assertEqual(card_label({7: b"\x08"+suffix}, KEY), "random")
            raw = exchange(text_record())
            label = read_phone(raw, KEY, threading.Event())
            self.assertTrue(is_card(label))
            self.assertNotIn("work", label)
            self.assertEqual([call.args[0][1] for call in raw.sendall.call_args_list],
                             [0xa4, 0xa4, 0xb0, 0xa4, 0xb0, 0xb0])
            pair.tap(label, {})
            pair.lift()
        self.assertEqual(pair.card, label)
        self.assertNotEqual(label, phone_label(text_record(b"nfcwf:study"), KEY))
        self.assertNotEqual(label, phone_label(text_record(), bytes(32)))
        self.assertEqual(label, phone_label(text_record(language=b"de"), KEY))

    def test_decline_other_records_and_malformed_input(self):
        record = text_record()
        for invalid in (b"", record[:-1], record+record, record.replace(b"T", b"U"),
                        text_record(b"hello world"), text_record(b"nfcwf:"),
                        text_record(b"nfcwf:work\n"), text_record(b"nfcwf:https://example.org"),
                        text_record(b"nfcwf:" + b"a"*49), record[:4]+b"\x82"+record[5:]):
            self.assertEqual(phone_label(invalid, KEY), "random")

    def test_no_read_after_denied_access_timeout_or_oversize(self):
        for err in (TimeoutError(), b"\0\x69\x82"):
            raw = Mock()
            raw.recv.side_effect = [err]
            expected = "phone_link" if isinstance(err, TimeoutError) else "phone_select"
            self.assertEqual(read_phone(raw, KEY, threading.Event()), expected)
            self.assertEqual(raw.sendall.call_count, 1)
        for raw, count in ((exchange(text_record(), CC[:13]+b"\xff\xff"), 3),
                           (exchange(b"a"*123), 5)):
            self.assertEqual(read_phone(raw, KEY, threading.Event()), "phone_file")
            self.assertEqual(raw.sendall.call_count, count)

    def test_short_text_matches_two_independent_presentations(self):
        cc = bytes.fromhex("000f2000ff00ff0406e1040fff00ff")
        msg = text_record(b"work")
        self.assertEqual(len(msg), 11)
        first = read_phone(exchange(msg, cc), KEY, threading.Event())
        self.assertTrue(is_card(first))
        self.assertEqual(first, read_phone(exchange(msg, cc), KEY, threading.Event()))
        self.assertNotEqual(first, phone_label(text_record(b"nfcwf:work"), KEY))
        self.assertNotEqual(first, phone_label(text_record(b"play"), KEY))

    def test_nfc_bro_v1_saved_text_matches_maxsoft_across_taps(self):
        # Model v1.0.0 NdefHceService's file selection and offset reads.
        message = text_record(b"work")
        files = {0xe103: bytes.fromhex("000f20003b00340406e1047fff00ff"),
                 0xe104: len(message).to_bytes(2, "big") + message}
        selected = None
        raw = Mock()

        def send(command):
            nonlocal selected
            data = b""
            if command == bytes.fromhex("00a4040007d276000085010100"):
                selected = None
            elif command.startswith(bytes.fromhex("00a4000c02")):
                selected = files[int.from_bytes(command[5:], "big")]
            else:
                self.assertEqual(command[:2], b"\x00\xb0")
                offset = int.from_bytes(command[2:4], "big")
                data = selected[offset:offset + command[4]]
            raw.recv.return_value = b"\0" + data + b"\x90\0"

        raw.sendall.side_effect = send
        expected = read_phone(exchange(message), KEY, threading.Event())
        self.assertTrue(is_card(expected))
        for _ in range(3):
            self.assertEqual(read_phone(raw, KEY, threading.Event()), expected)
