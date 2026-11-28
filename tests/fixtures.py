"""テスト共通の固定材料。

実在のジャンル・プロットではなく、構造確認用の最小フィクスチャ。
スナップショットは「この材料で組み立てた結果が変わっていないか」を見るためのものなので、
材料そのものを変えると golden の再生成が必要になる。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prompt as prompt_mod

GENRE = "ホラー"
TITLE = "塔と青い鳥"

FIXTURE_PLOT = {
    "protagonist": {
        "name": "レン",
        "wound": "左腕の火傷",
        "goal_surface": "塔の鍵を手に入れる",
        "goal_deep": "姉の行方を知る",
    },
    "characters": [
        {"name": "ミオ", "role": "案内人"},
    ],
    "misconceptions": [
        {"content": "塔は無人だと思い込んでいる", "timing": "序盤"},
    ],
    "failures": [
        {"content": "橋が崩れ落ちる", "timing": "中盤"},
    ],
    "choices": [
        {"description": "鍵を奪うか、取引するか", "cost": "どちらも何かを失う", "timing": "中盤"},
    ],
    "twists": [
        {"content": "ミオは姉の使いだった", "timing": "クライマックス直前"},
    ],
    "conflicts": [
        {"type": "対人", "content": "番人との対立"},
    ],
    "climax": {
        "setting": "塔の最上階",
        "conflict_type": "番人との決着",
        "loss": "記憶の一部",
        "gain": "真実",
        "peak": "レンが鍵を扉に差し込む",
    },
    "ending": "レンは塔を出て朝の港町へ歩き出す",
    "hook": {
        "opening": "港に青い鳥が舞い降りる",
        "closing": "青い鳥が再び舞い降りる",
    },
}


def make_history(plot_mode: str, last_user: str = "塔の入口を調べる") -> list:
    """固定の会話履歴（system は実際の build_system_prompt で組み立てる）。"""
    return [
        {"role": "system", "content": prompt_mod.build_system_prompt(FIXTURE_PLOT, plot_mode, GENRE)},
        {"role": "user", "content": "物語を開始してください。"},
        {"role": "assistant", "content": "港町に朝が来た。レンは塔を見上げた。"},
        {"role": "user", "content": last_user},
    ]
