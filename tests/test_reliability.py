"""保存・ログの保全まわり（experiment/save-reliability）のテスト。

対象: 原子的書き込み（save.atomic_write_json / save.save / main.save_session_json）、
モデル名の記録（api.get_loaded_model_id）、state の欠損キー補完（state.load_from）。
LLM 本体は呼ばない（モデル取得はスタブで差し替える）。
"""

import glob
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import api
import main
import save as save_mod
import state


class TestAtomicSave(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "save.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_roundtrip(self):
        st = {"genre": "ホラー", "title": "塔"}
        h = [{"role": "user", "content": "調べる"}]
        save_mod.save(st, h, self.path)
        loaded_state, loaded_history = save_mod.load(self.path)
        self.assertEqual(loaded_state, st)
        self.assertEqual(loaded_history, h)

    def test_no_tmp_left_behind(self):
        save_mod.save({"a": 1}, [], self.path)
        leftovers = [f for f in os.listdir(self._tmp.name) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_failed_write_keeps_existing_file(self):
        save_mod.save({"v": "元"}, [], self.path)
        with open(self.path, encoding="utf-8") as f:
            before = f.read()

        def boom(obj, fp, **kwargs):
            fp.write('{"partial')
            raise IOError("書き込み中断を模擬")

        with mock.patch.object(save_mod.json, "dump", side_effect=boom):
            save_mod.save({"v": "新"}, [], self.path)  # save() 側で例外は握られる

        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)  # 既存ファイルは無傷
        leftovers = [f for f in os.listdir(self._tmp.name) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])  # 一時ファイルも残らない


class TestSessionJsonAtomic(unittest.TestCase):
    def setUp(self):
        self._orig_log_path = main._session_log_path
        main._session_log_path = None
        state.init("ホラー", "テスト塔", {}, "strong")
        self._logs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
        self._before = set(glob.glob(os.path.join(self._logs_dir, "*.json")))

    def tearDown(self):
        for p in set(glob.glob(os.path.join(self._logs_dir, "*.json"))) - self._before:
            os.remove(p)
        main._session_log_path = self._orig_log_path

    def test_session_json_written_and_overwritten_atomically(self):
        h = [{"role": "user", "content": "開始"}]
        main.save_session_json(h, "テスト塔", quiet=True)
        created = set(glob.glob(os.path.join(self._logs_dir, "*.json"))) - self._before
        self.assertEqual(len(created), 1)
        path = created.pop()
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("state", data)
        self.assertIn("history", data)

        h2 = h + [{"role": "assistant", "content": "応答"}]
        main.save_session_json(h2, "テスト塔", quiet=True)  # 同一セッションは同じファイルへ上書き
        with open(path, encoding="utf-8") as f:
            data2 = json.load(f)
        self.assertEqual(len(data2["history"]), 2)
        tmps = glob.glob(os.path.join(self._logs_dir, "*.tmp"))
        self.assertEqual(tmps, [])


class TestLoadedModelId(unittest.TestCase):
    def setUp(self):
        api._model_id_checked = False
        api._loaded_model_id = None

    def tearDown(self):
        api._model_id_checked = False
        api._loaded_model_id = None

    def test_returns_first_model_id_and_caches(self):
        from types import SimpleNamespace
        calls = {"n": 0}

        def list_models():
            calls["n"] += 1
            return SimpleNamespace(data=[SimpleNamespace(id="google/gemma-4-12b")])

        stub_client = SimpleNamespace(models=SimpleNamespace(list=list_models))
        with mock.patch.object(api, "get_client", return_value=stub_client):
            self.assertEqual(api.get_loaded_model_id(), "google/gemma-4-12b")
            self.assertEqual(api.get_loaded_model_id(), "google/gemma-4-12b")
        self.assertEqual(calls["n"], 1)  # 2回目はキャッシュ

    def test_failure_returns_none(self):
        from types import SimpleNamespace

        def list_models():
            raise RuntimeError("LM Studio に接続できない")

        stub_client = SimpleNamespace(models=SimpleNamespace(list=list_models))
        with mock.patch.object(api, "get_client", return_value=stub_client):
            self.assertIsNone(api.get_loaded_model_id())

    def test_empty_model_list_returns_none(self):
        from types import SimpleNamespace
        stub_client = SimpleNamespace(
            models=SimpleNamespace(list=lambda: SimpleNamespace(data=[]))
        )
        with mock.patch.object(api, "get_client", return_value=stub_client):
            self.assertIsNone(api.get_loaded_model_id())


class TestLoadFromMerge(unittest.TestCase):
    def test_missing_keys_filled_with_defaults(self):
        state.load_from({"genre": "SF", "title": "星の塔"})
        s = state.get()
        self.assertEqual(s["genre"], "SF")
        self.assertEqual(s["title"], "星の塔")
        # 欠けていたキーは init と同じデフォルトで補完される
        self.assertEqual(s["beat_queue"], [])
        self.assertEqual(s["beat_ptr"], 0)
        self.assertEqual(s["dice_log"], [])
        self.assertEqual(s["plot"], {})
        self.assertEqual(s["plot_mode"], "off")
        self.assertFalse(s["ending_deferred"])

    def test_existing_values_and_unknown_keys_preserved(self):
        state.load_from({"genre": "ホラー", "beat_ptr": 3, "custom_key": 123})
        s = state.get()
        self.assertEqual(s["beat_ptr"], 3)
        self.assertEqual(s["custom_key"], 123)

    def test_roundtrip_is_identity(self):
        state.init("ホラー", "塔", {"k": "v"}, "strong")
        before = dict(state.get())
        state.load_from(dict(before))
        self.assertEqual(state.get(), before)

    def test_init_produces_expected_keys(self):
        state.init("ホラー", "塔", {}, "off")
        s = state.get()
        for key in ("genre", "title", "plot", "plot_mode", "use_dice",
                    "difficulty_preset", "summary", "beat_queue", "beat_ptr",
                    "ending_suppressed", "deviation_count", "deviation_turns",
                    "warp_retries", "ending_deferred", "lang",
                    "peak_deviation_count", "adaptive_replotted", "gm_character",
                    "turning_point_triggered", "turning_point_injected",
                    "beat_just_advanced", "gm_char_log", "dice_log"):
            self.assertIn(key, s)


class TestSessionLogFilename(unittest.TestCase):
    def test_with_model(self):
        name = main._session_log_filename("象とパンダ", "manual", "20261129_081913", "746d788", "gemma-4-12b-it-qat")
        self.assertEqual(name, "象とパンダ_gemma-4-12b-it-qat_manual_20261129_081913_746d788.json")

    def test_without_model_keeps_old_format(self):
        name = main._session_log_filename("象とパンダ", "manual", "20261129_081913", "746d788", None)
        self.assertEqual(name, "象とパンダ_manual_20261129_081913_746d788.json")

    def test_empty_model_keeps_old_format(self):
        name = main._session_log_filename("象とパンダ", "manual", "20261129_081913", "746d788", "")
        self.assertEqual(name, "象とパンダ_manual_20261129_081913_746d788.json")

    def test_model_id_sanitized(self):
        name = main._session_log_filename("塔", "manual", "20261129_081913", "abc1234", "google/gemma-4 12b")
        self.assertEqual(name, "塔_google_gemma-4_12b_manual_20261129_081913_abc1234.json")

    def test_title_sanitized(self):
        name = main._session_log_filename("a/b:c", "manual", "20261129_081913", "abc1234", None)
        self.assertEqual(name, "a_b_c_manual_20261129_081913_abc1234.json")


class TestModelMismatchMessage(unittest.TestCase):
    def test_mismatch_warns_with_both_names(self):
        msg = main._model_mismatch_message("google/gemma-4-12b", "other/model-7b")
        self.assertIsNotNone(msg)
        self.assertIn("google/gemma-4-12b", msg)
        self.assertIn("other/model-7b", msg)

    def test_same_model_no_warning(self):
        self.assertIsNone(main._model_mismatch_message("google/gemma-4-12b", "google/gemma-4-12b"))

    def test_unknown_saved_model_no_warning(self):
        self.assertIsNone(main._model_mismatch_message(None, "other/model-7b"))

    def test_unknown_current_model_no_warning(self):
        self.assertIsNone(main._model_mismatch_message("google/gemma-4-12b", None))


if __name__ == "__main__":
    unittest.main()
