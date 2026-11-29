"""Pure protocol validation; these fixtures are not real business quotations."""

import copy
import unittest

from sourcing_mcp.core.merchant_protocol import PROTOCOL, quantity_field, requirements_field, validate_snapshot


def envelope():
    return {
        "protocol": PROTOCOL, "request_id": "request-1", "agent_id": "merchant-a",
        "status": "quoted", "revision": 1, "questions": [],
        "quotes": [{"quote_id": "quote-1", "unit_price": "12.500001", "currency": "USD",
                    "moq": 100, "lead_time_days": 20, "trade_term": "FOB",
                    "valid_until": "2099-01-01T08:00:00+08:00"}],
    }


class MerchantProtocolTests(unittest.TestCase):
    def check(self, data):
        return validate_snapshot(data, request_id="request-1", agent_id="merchant-a")

    def test_unknown_tax_and_issuer_are_preserved_and_data_is_detached(self):
        data = envelope()
        result = self.check(data)
        self.assertEqual("12.500001", result["quotes"][0]["unit_price"])
        self.assertEqual("2099-01-01T00:00:00+00:00", result["quotes"][0]["valid_until"])
        for field in ("tax_included", "tax_rate", "quoted_by_name", "incoterm_place"):
            self.assertIsNone(result["quotes"][0][field])
        result["quotes"][0]["unit_price"] = "99"
        self.assertEqual("12.500001", data["quotes"][0]["unit_price"])

    def test_response_identity_revision_and_state_are_strict(self):
        for change in ({"protocol": "other"}, {"request_id": "another"}, {"agent_id": "another"},
                       {"revision": True}, {"revision": -1}, {"revision": 1.0}, {"revision": 2**31},
                       {"status": "pending"}, {"status": "purchased"}, {"extra": "untrusted"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check({**envelope(), **change})
        data = envelope()
        data["quotes"] *= 2
        with self.assertRaises(ValueError):
            self.check(data)

    def test_precision_and_numeric_overflow_rejected_instead_of_rounded(self):
        for price in ("0", "-1", "NaN", "Infinity", "1e10", "1.0000001", "100000000000000", 1.25, True):
            data = envelope()
            data["quotes"][0]["unit_price"] = price
            with self.subTest(price=price), self.assertRaises(ValueError):
                self.check(data)
        data = envelope()
        data["quotes"][0]["unit_price"] = "99999999999999.999999"
        self.assertEqual(data["quotes"][0]["unit_price"], self.check(data)["quotes"][0]["unit_price"])

    def test_quote_bounds_and_timezone_required(self):
        for change in ({"moq": True}, {"moq": 0}, {"lead_time_days": -1}, {"lead_time_days": 36501},
                       {"valid_until": "2099-01-01"}, {"currency": "usd"}, {"quote_id": "  "},
                       {"trade_term": "ANY"}, {"quoted_by_name": " "}):
            data = envelope()
            data["quotes"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(data)

    def test_explicit_tax_and_term_details_round_trip(self):
        data = envelope()
        data["quotes"][0].update(tax_included=True, tax_rate="0.1300", quoted_by_name="Sales desk",
                                 incoterm_place="Shanghai")
        result = self.check(data)["quotes"][0]
        self.assertIs(result["tax_included"], True)
        self.assertEqual("0.1300", result["tax_rate"])
        for change in ({"tax_rate": None}, {"tax_rate": "1.01"}, {"tax_rate": 0.13},
                       {"tax_included": "yes"}, {"tax_rate": "0.12345"}):
            bad = copy.deepcopy(data)
            bad["quotes"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(bad)

    def test_not_found_never_implies_a_revision_or_an_empty_offer(self):
        data = {"protocol": PROTOCOL, "request_id": "request-1", "agent_id": "merchant-a", "status": "not_found"}
        self.assertEqual(data, self.check(data))
        with self.assertRaises(ValueError):
            self.check({**data, "revision": 0})
        with self.assertRaises(ValueError):
            self.check({**data, "quotes": []})

    def test_needs_details_requires_a_nonblank_bounded_question(self):
        data = {**envelope(), "status": "needs_details", "quotes": []}
        for questions in ([], [" "], ["a" * 1001], ["why"] * 21, "question"):
            with self.subTest(questions=questions), self.assertRaises(ValueError):
                self.check({**data, "questions": questions})
        self.assertEqual(["Which length?"], self.check({**data, "questions": ["Which length?"]})["questions"])

    def test_fractional_quantity_is_exact_and_boolean_float_rejected(self):
        for value, expected in ((200, "200"), ("200.500000", "200.5"), ("0.000001", "0.000001")):
            self.assertEqual(expected, quantity_field(value))
        for value in (True, 200.5, "1e3", "0", "-1", "1000000000.000001", "0.0000001", "NaN"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                quantity_field(value)

    def test_unrepresentable_text_is_rejected_before_postgres_persistence(self):
        for field in ("quote_id", "quoted_by_name", "payment_terms", "specification_notes"):
            data = envelope()
            data["quotes"][0][field] = "text\0suffix"
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(data)
        for requirements in ({"notes": "text\0suffix"}, {"\0key": "value"}, {1: "invalid key"},
                             {"nested": [{"note": "bad\ud800"}]}):
            with self.subTest(requirements=repr(requirements)), self.assertRaises(ValueError):
                requirements_field(requirements)


if __name__ == "__main__":
    unittest.main()
