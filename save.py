"""
セーブ・ロードモジュール。
state + history を同期して保存する。
バージョン管理付き（将来の互換性のため）。
"""

import json
import os
import tempfile
from config import SAVE_FILE
import lang as _lang
from display import system_print, error_print

SAVE_VERSION = 1

def atomic_write_json(filepath: str, data) -> None:
    """JSONを一時ファイルに書いてから os.replace で原子的に置き換える。
    書き込み途中で落ちても既存ファイルは無傷で残る（検証用ログ・セーブの保全）。"""
    dir_name = os.path.dirname(os.path.abspath(filepath))
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, filepath)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

def save(state: dict, history: list, filepath: str = SAVE_FILE) -> None:
    data = {
        "version": SAVE_VERSION,
        "state": state,
        "history": history,
    }
    try:
        atomic_write_json(filepath, data)
        system_print(_lang.t(f"セーブしました: {filepath}", f"Saved: {filepath}"))
    except Exception as e:
        error_print(_lang.t(f"セーブ失敗: {e}", f"Save failed: {e}"))

def load(filepath: str = SAVE_FILE) -> tuple[dict | None, list | None]:
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        version = data.get("version", 0)
        if version != SAVE_VERSION:
            error_print(_lang.t(f"セーブデータのバージョンが異なります（v{version} → v{SAVE_VERSION}）。ロードできません。",
                                f"Save data version mismatch (v{version} → v{SAVE_VERSION}). Cannot load."))
            return None, None
        return data.get("state"), data.get("history")
    except FileNotFoundError:
        return None, None
    except Exception as e:
        error_print(_lang.t(f"ロード失敗: {e}", f"Load failed: {e}"))
        return None, None

def exists(filepath: str = SAVE_FILE) -> bool:
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return bool(data.get("state") and data.get("history"))
    except Exception:
        return False

def delete(filepath: str = SAVE_FILE) -> None:
    """セーブデータを削除する。"""
    import os
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass
