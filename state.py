"""
ゲームの現在状態を保持するモジュール。
フルスナップショット管理。更新は必ずupdate()経由。
将来的にengine.pyがここを通じて状態を制御する。
"""
import lang as _lang

_state: dict = {}

def _default_state() -> dict:
    """state のデフォルト値一式。init と load_from（欠損キー補完）で共用する。"""
    return {
        "genre": "",
        "title": "",
        "plot": {},
        "plot_mode": "off",
        "use_dice": True,
        "difficulty_preset": "normal",
        "summary": "",
        "beat_queue": [],
        "beat_ptr": 0,
        "ending_suppressed": False,
        "deviation_count": 0,
        "deviation_turns": [],
        "warp_retries": [],
        "ending_deferred": False,  # エンディング誘導の1回目を判定失敗で次のターンへ回したか（1回だけ）  # strong のクライマックスで強制移動を検出して描き直したターン
        "lang": _lang.LANG,
        "peak_deviation_count": 0,
        "adaptive_replotted": False,
        "gm_character": "none",
        "turning_point_triggered": False,
        "turning_point_injected": False,
        "beat_just_advanced": False,
        "gm_char_log": [],
        "dice_log": [],
    }

def init(genre: str, title: str, plot: dict, plot_mode: str = "off") -> None:
    global _state
    _state = _default_state()
    _state.update({
        "genre": genre,
        "title": title,
        "plot": plot,
        "plot_mode": plot_mode,
    })

def get() -> dict:
    return _state

def update(partial: dict) -> None:
    _state.update(partial)

def set_summary(summary: str) -> None:
    _state["summary"] = summary

def get_plot() -> dict:
    return _state.get("plot", {})

def get_plot_mode() -> str:
    return _state.get("plot_mode", "off")

def load_from(data: dict) -> None:
    global _state
    # 古いセーブ等でキーが欠けていても参照がずれないよう、デフォルトで補完してから差し替える
    merged = _default_state()
    merged.update(data)
    _state = merged
