"""スナップショット（golden）比較ユーティリティ。

全スナップショットは tests/golden.json の1ファイルに {名前: データ} で集約する。
使い方:
  通常実行: golden と一致しなければテスト失敗（diff を表示する）。
  golden の生成・更新: 環境変数 UPDATE_SNAPSHOTS=1 を付けて実行した時だけ書き込む。
  golden の更新は「意図した変更」として承認とセットで行うこと（無条件の更新は番人を無効化する）。

注意: golden.json は .gitignore の *.json に引っかかるため、初回の追加だけ
git add -f が必要。追跡が始まれば以降は通常通り更新できる。
"""

import difflib
import json
import os

GOLDEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden.json")


def _load_store() -> dict:
    if os.path.exists(GOLDEN_PATH):
        with open(GOLDEN_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _dump(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)


def assert_snapshot(testcase, name: str, data) -> None:
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        store = _load_store()
        store[name] = data
        with open(GOLDEN_PATH, "w", encoding="utf-8") as f:
            f.write(_dump(store) + "\n")
        return
    store = _load_store()
    if name not in store:
        testcase.fail(
            f"golden がありません: {name}\n"
            "意図した変更の場合のみ UPDATE_SNAPSHOTS=1 を付けて再実行し、golden を生成してください。"
        )
    expected = store[name]
    if data != expected:
        diff = "\n".join(
            difflib.unified_diff(
                _dump(expected).splitlines(),
                _dump(data).splitlines(),
                fromfile=f"golden/{name}",
                tofile="actual",
                lineterm="",
            )
        )
        testcase.fail(f"スナップショットが一致しません: {name}\n{diff[:6000]}")
