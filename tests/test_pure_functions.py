"""純粋関数（入力が決まれば出力が必ず同じになる関数）の単体テスト。

対象はすべて「過去に実際に起きた崩れ方への対策」として作られた決定的処理。
LLM は呼ばない。物語の質は判定しない（それはログ検証の役割）。
"""

import copy
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import beat
import dice
import history
import lang
import main
import plot as plot_mod


class TestDiceDifficulty(unittest.TestCase):
    def setUp(self):
        dice.set_difficulty_preset("normal")

    def tearDown(self):
        dice.set_difficulty_preset("normal")

    def test_mid_mid_is_base(self):
        self.assertEqual(dice._compute_difficulty("mid", "mid"), 7)

    def test_low_low_clamped_to_min(self):
        # 7 -2 -2 = 3 → 下限6にクランプ
        self.assertEqual(dice._compute_difficulty("low", "low"), 6)

    def test_high_high(self):
        self.assertEqual(dice._compute_difficulty("high", "high"), 11)

    def test_mixed_axes(self):
        self.assertEqual(dice._compute_difficulty("high", "low"), 7)
        self.assertEqual(dice._compute_difficulty("low", "high"), 7)

    def test_unknown_level_counts_as_zero(self):
        self.assertEqual(dice._compute_difficulty("", ""), 7)
        self.assertEqual(dice._compute_difficulty("???", "mid"), 7)

    def test_preset_offset(self):
        dice.set_difficulty_preset("hard")
        self.assertEqual(dice._compute_difficulty("mid", "mid"), 9)
        dice.set_difficulty_preset("easy")
        # 7 -2 = 5 → 下限6にクランプ
        self.assertEqual(dice._compute_difficulty("mid", "mid"), 6)

    def test_intensity_boundaries(self):
        self.assertEqual(dice._determine_intensity(20, 12), "decisive")  # margin +8（境界）
        self.assertEqual(dice._determine_intensity(14, 7), "normal")     # margin +7
        self.assertEqual(dice._determine_intensity(1, 7), "normal")      # margin -6（境界）
        self.assertEqual(dice._determine_intensity(1, 8), "severe")      # margin -7


def _base_plot() -> dict:
    return {
        "protagonist": {"name": "レン", "wound": "", "goal_surface": "", "goal_deep": ""},
        "characters": [],
        "misconceptions": [],
        "failures": [],
        "choices": [],
        "twists": [],
        "conflicts": [],
        "climax": {"setting": "塔", "conflict_type": "対立", "loss": "x", "gain": "y", "peak": "z"},
        "ending": "結末",
    }


class TestPlotRepair(unittest.TestCase):
    def test_nested_keys_extracted_from_choice(self):
        p = _base_plot()
        p["choices"] = [{
            "description": "選ぶ",
            "cost": "代償",
            "twists": [{"content": "実は別人だった", "timing": "中盤"}],
        }]
        result = plot_mod._validate_and_repair(p)
        self.assertEqual(result["twists"], [{"content": "実は別人だった", "timing": "中盤"}])
        self.assertNotIn("twists", result["choices"][0])
        self.assertEqual(result["choices"][0]["description"], "選ぶ")

    def test_protagonist_string_becomes_dict(self):
        p = _base_plot()
        p["protagonist"] = "レン"
        result = plot_mod._validate_and_repair(p)
        self.assertEqual(result["protagonist"]["name"], "レン")
        self.assertEqual(result["protagonist"]["wound"], "")

    def test_characters_non_dict_becomes_name_dict(self):
        p = _base_plot()
        p["characters"] = ["ミオ", {"name": "番人"}]
        result = plot_mod._validate_and_repair(p)
        # 文字列要素は {"name": ...} 化され、先頭には主人公が補完される
        self.assertEqual(result["characters"], [
            {"name": "レン", "role": "主人公"},
            {"name": "ミオ"},
            {"name": "番人"},
        ])

    def test_conflicts_single_dict_becomes_list(self):
        p = _base_plot()
        p["conflicts"] = {"type": "対人", "content": "対立"}
        result = plot_mod._validate_and_repair(p)
        self.assertEqual(result["conflicts"], [{"type": "対人", "content": "対立"}])

    def test_non_list_field_becomes_empty_list(self):
        p = _base_plot()
        p["misconceptions"] = "文字列で返ってきた"
        result = plot_mod._validate_and_repair(p)
        self.assertEqual(result["misconceptions"], [])

    def test_ending_dict_normalized_to_str(self):
        p = _base_plot()
        p["ending"] = {"scene": "塔を出る"}
        result = plot_mod._validate_and_repair(p)
        self.assertIsInstance(result["ending"], str)
        self.assertIn("塔を出る", result["ending"])


class TestHistorySanitize(unittest.TestCase):
    def test_consecutive_same_role_merged(self):
        h = [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "A"},
            {"role": "user", "content": "B"},
            {"role": "assistant", "content": "C"},
        ]
        original = copy.deepcopy(h)
        result = history.sanitize(h)
        self.assertEqual(result, [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "A\n\nB"},
            {"role": "assistant", "content": "C"},
        ])
        self.assertEqual(h, original)  # 元の履歴は書き換えない

    def test_system_moved_to_front(self):
        h = [
            {"role": "user", "content": "A"},
            {"role": "system", "content": "S"},
            {"role": "assistant", "content": "B"},
        ]
        result = history.sanitize(h)
        self.assertEqual([m["role"] for m in result], ["system", "user", "assistant"])


class TestBeat(unittest.TestCase):
    def test_norm_timing_aliases(self):
        self.assertEqual(beat._norm_timing("early", "中盤"), "序盤")
        self.assertEqual(beat._norm_timing("midpoint", "序盤"), "中盤")
        self.assertEqual(beat._norm_timing("クライマックス直目", "中盤"), "クライマックス直前")
        self.assertEqual(beat._norm_timing("climax", "中盤"), "クライマックス")

    def test_norm_timing_fallback(self):
        self.assertEqual(beat._norm_timing("終盤", "中盤"), "終盤")  # 未知の表記はそのまま
        self.assertEqual(beat._norm_timing(None, "中盤"), "中盤")
        self.assertEqual(beat._norm_timing(5, "中盤"), "中盤")

    def test_build_queue_order_and_climax_last(self):
        from fixtures import FIXTURE_PLOT
        queue = beat.build_queue(copy.deepcopy(FIXTURE_PLOT))
        self.assertEqual(
            [b["type"] for b in queue],
            ["misconception", "character", "failure", "choice", "twist", "climax"],
        )

    def test_build_queue_excludes_protagonist_from_characters(self):
        p = _base_plot()
        p["characters"] = [{"name": "レン"}, {"name": "ミオ"}]
        queue = beat.build_queue(p)
        names = [b.get("name") for b in queue if b["type"] == "character"]
        self.assertEqual(names, ["ミオ"])

    def test_build_queue_climax_defaults(self):
        p = _base_plot()
        p["climax"] = {"peak": "山場だけある"}
        queue = beat.build_queue(p)
        climax = queue[-1]
        self.assertEqual(climax["type"], "climax")
        self.assertEqual(climax["setting"], "物語の最深部")

    def test_build_queue_skips_blank_content(self):
        p = _base_plot()
        p["misconceptions"] = [
            {"timing": "序盤", "content": ""},
            {"timing": "序盤", "content": "誤認がある"},
        ]
        p["failures"] = [
            {"timing": "序盤", "content": "  "},
            {"timing": "中盤", "content": None},
        ]
        p["choices"] = [{"timing": "中盤", "description": "", "cost": "代償"}]
        p["twists"] = [{"timing": "中盤", "content": "転回がある"}]
        queue = beat.build_queue(p)
        types = [b["type"] for b in queue]
        self.assertEqual(types.count("misconception"), 1)
        self.assertNotIn("failure", types)
        self.assertNotIn("choice", types)
        self.assertEqual(types.count("twist"), 1)

    def test_filter_output_removes_empty_quote_lines(self):
        text = "地の文。\n「」\n「本当の台詞」\n\n「」\n続きの文。"
        result = beat.filter_output(text)
        self.assertNotIn("「」", result)
        self.assertIn("「本当の台詞」", result)
        self.assertIn("地の文。", result)

    def test_detect_character(self):
        self.assertTrue(beat.detect_character("みおが現れた", "ミオ"))       # カタカナ⇔ひらがな同一視
        self.assertTrue(beat.detect_character("ウサギが跳ねた", "うさぎ"))
        self.assertTrue(beat.detect_character("ハルトが来た", "ミオ・ハルト"))  # 複合表記の分割照合
        self.assertFalse(beat.detect_character("誰も来なかった", "ミオ"))


class TestLangLocalize(unittest.TestCase):
    def setUp(self):
        self._orig = lang.LANG

    def tearDown(self):
        lang.LANG = self._orig

    def test_ja_mode_unchanged(self):
        lang.LANG = "ja"
        self.assertEqual(lang.localize_text("300字以内で書く"), "300字以内で書く")

    def test_en_mode_replaces_length_units(self):
        lang.LANG = "en"
        self.assertEqual(lang.localize_text("300字以内"), "150語（words）以内")
        self.assertEqual(lang.localize_text("500字以内"), "250語（words）以内")

    def test_en_mode_replaces_language_rule(self):
        lang.LANG = "en"
        result = lang.localize_text("日本語で応答すること。日本語以外の混入禁止")
        self.assertTrue(result.startswith("英語（English）で応答すること"))

    def test_non_str_passthrough(self):
        lang.LANG = "en"
        self.assertIsNone(lang.localize_text(None))


class TestEndingMarker(unittest.TestCase):
    def test_variants_normalized(self):
        for variant in ("【エンディング】", "[エンディング]", "［エンディング］",
                        "【Ending】", "［Ending］", "[ENDING]"):
            self.assertEqual(main._normalize_ending_marker(f"本文\n{variant}"), "本文\n[Ending]")

    def test_canonical_unchanged(self):
        self.assertEqual(main._normalize_ending_marker("本文\n[Ending]"), "本文\n[Ending]")


if __name__ == "__main__":
    unittest.main()
