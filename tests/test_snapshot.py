"""スナップショットテスト：プロンプト組み立ての結果が変わっていないことを機械的に確認する。

対象は2つ。
1. prompt.build_system_prompt（モード別）— 凍結したプロンプト文字列の番人。
   誰かが1文字でも変えたら diff が出る。
2. main._build_api_messages（シナリオ別）— 履歴＋状態から GM へ送るメッセージ列と、
   呼び出しに伴う state の変化。注入文の内容・順序・有無がそのままモデルの挙動を決める場所。

golden の更新は UPDATE_SNAPSHOTS=1 の時だけ。更新は意図した変更の承認とセットで行うこと。
"""

import copy
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import beat
import main
import prompt as prompt_mod
import state

from fixtures import FIXTURE_PLOT, GENRE, TITLE, make_history
from snapshot_util import assert_snapshot

_STATE_KEYS = (
    "ending_prompted",
    "post_prompt_count",
    "ending_deferred",
    "ending_deferred_turn",
    "choice_log",
    "beat_ptr",
)


def _setup(plot_mode: str, **updates) -> list:
    state.init(GENRE, TITLE, copy.deepcopy(FIXTURE_PLOT), plot_mode)
    queue = beat.build_queue(copy.deepcopy(FIXTURE_PLOT))
    base = {"beat_queue": queue, "beat_ptr": 0}
    base.update(updates)
    state.update(base)
    return queue


def _capture(msgs: list) -> dict:
    s = state.get()
    return {
        "messages": msgs,
        "state_after": {k: s[k] for k in _STATE_KEYS if k in s},
        "climax_turn": main._CLIMAX_TURN,
    }


class TestSystemPromptSnapshot(unittest.TestCase):
    def test_strong(self):
        text = prompt_mod.build_system_prompt(FIXTURE_PLOT, "strong", GENRE)
        assert_snapshot(self, "system_prompt_strong", {"prompt": text})

    def test_adaptive(self):
        text = prompt_mod.build_system_prompt(FIXTURE_PLOT, "adaptive", GENRE)
        assert_snapshot(self, "system_prompt_adaptive", {"prompt": text})

    def test_off(self):
        text = prompt_mod.build_system_prompt(FIXTURE_PLOT, "off", GENRE)
        assert_snapshot(self, "system_prompt_off", {"prompt": text})

    def test_improv(self):
        text = prompt_mod.build_system_prompt({}, "improv", GENRE)
        assert_snapshot(self, "system_prompt_improv", {"prompt": text})


class TestBuildApiMessagesSnapshot(unittest.TestCase):
    def test_strong_normal_beat(self):
        _setup("strong")
        msgs = main._build_api_messages(make_history("strong"))
        assert_snapshot(self, "strong_normal_beat", _capture(msgs))

    def test_strong_climax_beat(self):
        queue = _setup("strong")
        state.update({"beat_ptr": len(queue) - 1})  # 最後のクライマックスビート
        msgs = main._build_api_messages(make_history("strong"))
        assert_snapshot(self, "strong_climax_beat", _capture(msgs))

    def test_strong_choice_hold(self):
        _setup(
            "strong",
            choice_hold=True,
            choice_log=[{"description": "鍵を奪うか、取引するか", "action": ""}],
        )
        msgs = main._build_api_messages(make_history("strong", last_user="取引する"))
        assert_snapshot(self, "strong_choice_hold", _capture(msgs))

    def test_strong_ending_first(self):
        queue = _setup("strong")
        state.update({"beat_ptr": len(queue)})  # キュー枯渇
        msgs = main._build_api_messages(make_history("strong"))
        assert_snapshot(self, "strong_ending_first", _capture(msgs))

    def test_strong_ending_forced(self):
        queue = _setup("strong")
        state.update({"beat_ptr": len(queue), "ending_prompted": True, "post_prompt_count": 1})
        msgs = main._build_api_messages(make_history("strong"))
        assert_snapshot(self, "strong_ending_forced", _capture(msgs))

    def test_strong_ending_deferred_on_failure(self):
        queue = _setup("strong")
        state.update({"beat_ptr": len(queue)})
        last_user = (
            "橋を渡る\n"
            "（判定結果: 障害物の突破 → 失敗。"
            "判定結果を受けてから、その結果に整合する物語を構築すること。"
            "判定結果を地の文に出力しないこと。）"
        )
        msgs = main._build_api_messages(make_history("strong", last_user=last_user))
        assert_snapshot(self, "strong_ending_deferred", _capture(msgs))

    def test_off_normal(self):
        _setup("off")
        msgs = main._build_api_messages(make_history("off"))
        assert_snapshot(self, "off_normal", _capture(msgs))


if __name__ == "__main__":
    unittest.main()
