"""Deterministic identity and admission tests. All IDs are synthetic."""

import io
import unittest
from unittest.mock import Mock

from workflows import Pairing, TapGate
from nfc_monitor import card_label
from nfc_launcher import PkexecTagMonitor


A, B = "a"*32, "b"*32


class TestIdentity(unittest.TestCase):
    def test_installation_bound(self):
        fields = {7: b"\x04abcdef"}
        key = bytes(32)
        label = card_label(fields, key)
        self.assertEqual(label, card_label(fields, key))
        self.assertNotIn("abcdef", label)
        self.assertNotEqual(label, card_label(fields, b"x"*32))
        self.assertNotEqual(label, card_label({7: b"\x04abcdeg"}, key))

    def test_unsupported(self):
        for fields, result in [
            ({}, "missing"), ({7: bytes(4)}, "missing"), ({7: b"\x08xyz"}, "random"),
            ({7: b"\x1fxyz"}, "nonunique"), ({7: b"abcd", 27: bytes(8)}, "ambiguous")
        ]:
            self.assertEqual(card_label(fields, bytes(32)), result)

    def test_no_enrollment_by_holding(self):
        pairing = Pairing()
        pairing.tap(A, {})
        pairing.tap(A, {})
        self.assertIsNone(pairing.card)

    def test_reject_mismatch_duplicate_and_rotating(self):
        pairing = Pairing()
        pairing.tap(A, {})
        pairing.lift()
        pairing.tap(B, {})
        self.assertIsNone(pairing.first)
        pairing.tap(A, {A: Mock()})
        pairing.tap("random", {})
        self.assertIsNone(pairing.first)
        pairing.tap(B, {})
        pairing.lift()
        pairing.tap(B, {})
        self.assertEqual(pairing.card, B)

    def test_gate_startup_lift_bounce_and_swap(self):
        gate = TapGate()
        gate.ready(0)
        self.assertFalse(gate.present(A, 0.1))
        self.assertFalse(gate.present(A, 3))
        gate.lost(4)
        self.assertTrue(gate.present(A, 5))
        self.assertFalse(gate.present(A, 60))
        self.assertTrue(gate.present(B, 61))
        gate.lost(62)
        self.assertFalse(gate.present(B, 62.2))
        self.assertFalse(gate.present(B, 65))
        gate.lost(66)
        self.assertTrue(gate.present(B, 67))

    def test_parser_rejects_raw_uid(self):
        for value in (A, "random", "04abcd12"):
            callback = Mock()
            monitor = PkexecTagMonitor(callback, Mock(), key=bytes(32))
            monitor._process = Mock(stdout=io.BytesIO(f"sample {value}\n".encode()))
            monitor._read()
            if value == "04abcd12":
                callback.assert_not_called()
            else:
                callback.assert_called_once_with("sample", value)
