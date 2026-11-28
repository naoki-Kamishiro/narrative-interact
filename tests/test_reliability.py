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


if __name__ == "__main__":
    unittest.main()
