import copy
import json
import unittest

import quality


def record(**overrides):
    """A complete synthetic record with no numbers in it."""
    base = {
        "frames": ["frame-a", "frame-b"],
        "speech_en": "mix the batter",
        "ocr": [{"text": "mix"}],
        "public_transcript": "mix the batter",
        "caption": "easy batter",
    }
    base.update(overrides)
    return base


def conflicts(**overrides):
    return quality.assess(record(**overrides))["number_conflicts"]


class ChannelTests(unittest.TestCase):
    def test_complete_record_has_no_flags_but_claims_no_completeness(self):
        self.assertEqual(
            quality.assess(record()),
            {
                "needs_human_review": False,
                "missing_channels": [],
                "malformed_channels": [],
                "number_conflicts": [],
                "semantic_completeness": "not_assessed",
            },
        )

    def test_empty_record_reports_every_channel_in_order(self):
        result = quality.assess({})
        self.assertEqual(
            result["missing_channels"],
            ["frames", "speech_en", "ocr", "public_transcript", "caption"],
        )
        self.assertTrue(result["needs_human_review"])

    def test_none_empty_and_blank_values_are_missing(self):
        cases = {
            "frames": [None, []],
            "speech_en": [None, "", " \n\t"],
            "ocr": [None, [], [{"text": ""}, {"text": "  "}]],
            "public_transcript": [None, "", "  "],
            "caption": [None, "", "  "],
        }
        for channel, values in cases.items():
            for value in values:
                with self.subTest(channel=channel, value=value):
                    result = quality.assess(record(**{channel: value}))
                    self.assertEqual(result["missing_channels"], [channel])
                    self.assertEqual(result["malformed_channels"], [])

    def test_wrong_types_are_malformed_not_missing(self):
        cases = {
            "frames": ["frame-a", 3],
            "speech_en": [["words"], 5],
            "ocr": ["words", {"text": "x"}, ["words"], [{}], [{"text": 5}]],
            "public_transcript": [{"text": "x"}],
            "caption": [False],
        }
        for channel, values in cases.items():
            for value in values:
                with self.subTest(channel=channel, value=value):
                    result = quality.assess(record(**{channel: value}))
                    self.assertEqual(result["malformed_channels"], [channel])
                    self.assertEqual(result["missing_channels"], [])
                    self.assertTrue(result["needs_human_review"])

    def test_good_ocr_items_are_still_compared_beside_a_bad_one(self):
        result = quality.assess(
            record(speech_en="bake 10 minutes", ocr=[{}, {"text": "20 min"}])
        )
        self.assertEqual(result["malformed_channels"], ["ocr"])
        self.assertEqual(len(result["number_conflicts"]), 1)

    def test_non_dict_record_is_rejected_without_echoing_it(self):
        with self.assertRaises(TypeError) as caught:
            quality.assess("private words")
        self.assertNotIn("private", str(caught.exception))


class NumberTests(unittest.TestCase):
    def test_known_unit_conflict_names_channels_unit_and_values(self):
        self.assertEqual(
            conflicts(speech_en="bake 10 minutes", ocr=[{"text": "20 min"}]),
            [
                {
                    "unit": "minutes",
                    "values": {"speech_en": ["10"], "ocr": ["20"]},
                }
            ],
        )

    def test_every_text_channel_is_compared(self):
        found = conflicts(
            speech_en="1 cup",
            ocr=[{"text": "2 cups"}],
            public_transcript="3 cups",
            caption="4 cups",
        )
        pairs = [tuple(item["values"]) for item in found]
        self.assertEqual(
            pairs,
            [
                ("speech_en", "ocr"),
                ("speech_en", "public_transcript"),
                ("speech_en", "caption"),
                ("ocr", "public_transcript"),
                ("ocr", "caption"),
                ("public_transcript", "caption"),
            ],
        )

    def test_equivalent_formats_agree(self):
        pairs = [
            ("10,000 followers", "10K followers"),
            ("$1.50", "1.5 dollars"),
            ("$2 million", "$2M"),
            ("50%", "50 percent"),
            ("1 step", "1 steps"),
            ("5-step", "5 steps"),
            ("\uff15\uff10\uff05", "50%"),
        ]
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertEqual(conflicts(speech_en=left, caption=right), [])
                # Guard against passing only because neither side was parsed.
                changed = conflicts(speech_en=left, caption="9" + right.lstrip("$"))
                if not left.startswith("$") and right[0] in "0123456789":
                    self.assertEqual(len(changed), 1)

    def test_currency_and_percent_conflicts(self):
        self.assertEqual(
            conflicts(speech_en="costs $5", caption="costs $1.2k"),
            [{"unit": "dollars", "values": {"speech_en": ["5"], "caption": ["1200"]}}],
        )
        self.assertEqual(
            conflicts(speech_en="down -5%", caption="\u770150%")[0]["values"],
            {"speech_en": ["-5"], "caption": ["50"]},
        )

    def test_extra_number_in_one_channel_is_omission_not_conflict(self):
        self.assertEqual(
            conflicts(speech_en="5 minutes then 9 minutes", caption="5 minutes"), []
        )

    def test_partly_overlapping_sets_report_only_the_differences(self):
        self.assertEqual(
            conflicts(
                speech_en="5 minutes then 10 minutes",
                caption="5 minutes then 12 minutes",
            )[0]["values"],
            {"speech_en": ["10"], "caption": ["12"]},
        )

    def test_different_units_and_unlabelled_numbers_are_not_compared(self):
        self.assertEqual(conflicts(speech_en="5 eggs", caption="7 minutes"), [])
        self.assertEqual(conflicts(speech_en="it is 5.", caption="it is 7."), [])
        self.assertEqual(conflicts(speech_en="5 of them", caption="7 of them"), [])

    def test_dates_times_ranges_versions_and_ids_are_skipped(self):
        for text in (
            "12/29 minutes",
            "2026-12-29 minutes",
            "10:30 minutes",
            "3-5 minutes",
            "3\u20135 minutes",
            "1.2.3 minutes",
            "abc7 minutes",
            "5\u00bd minutes",
            "1234567890123456 minutes",
        ):
            with self.subTest(text=text):
                self.assertEqual(conflicts(speech_en=text, caption="99 minutes"), [])

    def test_frames_are_never_parsed_for_numbers(self):
        self.assertEqual(
            conflicts(frames=["10 minutes"], speech_en="20 minutes"), []
        )


class PrivacyAndPurityTests(unittest.TestCase):
    def test_output_has_no_source_words(self):
        result = quality.assess(
            record(
                speech_en="Zebediah has 5 quokkas",
                caption="Zebediah has 7 quokkas",
                ocr=[{"text": "secretword"}, {"text": 8, "leakkey": "x"}],
                extrafield="hidden",
            )
        )
        self.assertEqual(
            result["number_conflicts"],
            [
                {
                    "unit": "unlisted",
                    "values": {"speech_en": ["5"], "caption": ["7"]},
                }
            ],
        )
        rendered = json.dumps(result).lower()
        for word in ("zebediah", "quokka", "secretword", "leakkey", "extrafield", "hidden"):
            self.assertNotIn(word, rendered)

    def test_input_is_unchanged_and_result_repeatable(self):
        value = record(speech_en="5 eggs", caption="7 eggs")
        before = copy.deepcopy(value)
        self.assertEqual(quality.assess(value), quality.assess(value))
        self.assertEqual(value, before)


if __name__ == "__main__":
    unittest.main()
