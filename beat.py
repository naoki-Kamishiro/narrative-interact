"""
ビート注入モジュール（strongモード専用）。
プロットのビート待ち行列を管理し、毎ターン1ビートをAPIコピーに注入する。
"""

import re
import sys

# デバッグ出力フラグ（main.pyから beat_mod.DEBUG_MODE = True で有効化）
DEBUG_MODE: bool = False

def _debug(*args) -> None:
    if DEBUG_MODE:
        print(*args, file=sys.stderr)

import lang as _lang

# timingのソート辞書（表記ゆれ吸収）
TIMING_ORDER = {
    "序盤": 0,
    "中盤": 1,
    "クライマックス直前": 2,
    "クライマックス": 3,
}

# timing の表記ゆれ・英語表記を内部の値に揃える（英語版でプロットが英語の値を返した場合の保険）
_TIMING_ALIASES = {
    "early": "序盤", "beginning": "序盤", "opening": "序盤",
    "middle": "中盤", "mid": "中盤", "midpoint": "中盤",
    "before climax": "クライマックス直前", "pre-climax": "クライマックス直前", "クライマックス直目": "クライマックス直前",
    "climax": "クライマックス",
}


def _norm_timing(t, default):
    t = (t or default).strip() if isinstance(t, str) else default
    return _TIMING_ALIASES.get(t.lower(), _TIMING_ALIASES.get(t, t))


# 二次ソート: ビート種別の優先順
TYPE_ORDER = {
    "misconception": 0,
    "failure": 1,
    "choice": 2,
    "twist": 3,
    "character": 4,
}

# 注入文テンプレート（種別ごと）
_TEMPLATES = {
    "misconception": "今回の描写で、現在いる場所で{content}という出来事を起こすこと。ただし内面の変化ではなく外から観察できる出来事として描写すること。",
    "failure":       "今回の描写で、現在いる場所で{content}という状況を発生させること。プレイヤーの行動とは別に世界の側から引き起こすこと。内容が主人公の行動を含む場合、GMが主人公の代わりにその行動を行ってはならない。主人公がその行動を取れる状況を目の前に整え、プレイヤーの行動がそれに当たる場合はその結果として描写すること。",
    "choice":        "今回の描写で、{content}という局面をプレイヤーが直面する形で描写すること。選択を迫ること。代償は{cost}。",
    "twist":         "今回の描写で、{content}という出来事を世界の側から発生させること。プレイヤーが関係する行動をとらなくても起こすこと。内容が主人公の行動を含む場合、GMが主人公の代わりにその行動を行ってはならない。主人公がその行動を取れる状況を目の前に整え、プレイヤーの行動がそれに当たる場合はその結果として描写すること。",
    "character":     "{name}が現在地へ現れ、プレイヤーと接触すること。本文中で「{name}」という呼び名を明記すること。",
    # クライマックスビート（キューの最後に1つだけ追加）
    "climax":        "今回の描写で、現在いる場所でクライマックスの場面を描くこと。舞台の目安は{setting}。現在地が舞台と異なる場合も、場面を移さず、現在地から舞台につながる形で進めること。場面の再構成や処理内容の説明は書かないこと。対立は{conflict_type}。山場は「{peak}」。山場が主人公の行動を含む場合、GMが主人公の代わりにその行動を行ってはならない。主人公がその行動を取れる状況を目の前に整え、プレイヤーの行動がそれに当たる場合はその結果を描写すること。このターンでは物語を完結させず、[Ending]は出力しないこと。",
    # クライマックス2ターン目（山場の行動をプレイヤーが取る余地を残すための続き）
    "climax_cont":   "クライマックスの場面が続いている。山場は「{peak}」。山場が主人公の行動を含む場合、GMが主人公の代わりにその行動を行ってはならない。プレイヤーの行動が山場に当たる場合はその結果を描写し、当たらない場合は対立を続けたまま、主人公が山場の行動を取れる状況を保つこと。このターンでは物語を完結させず、[Ending]は出力しないこと。",
}

def _is_blank(text) -> bool:
    """ビート本文が空（未生成・空白のみ・文字列でない）かどうか。"""
    return not isinstance(text, str) or not text.strip()


def build_queue(plot: dict) -> list:
    """プロットからビート待ち行列を生成する。"""
    queue = []

    for i, item in enumerate(plot.get("misconceptions", [])):
        if not isinstance(item, dict):
            continue
        if _is_blank(item.get("content")):
            continue
        queue.append({
            "src": "misconceptions",
            "src_idx": i,
            "type": "misconception",
            "timing": _norm_timing(item.get("timing"), "序盤"),
            "content": item.get("content", ""),
            "done": False,
        })

    for i, item in enumerate(plot.get("failures", [])):
        if not isinstance(item, dict):
            continue
        if _is_blank(item.get("content")):
            continue
        queue.append({
            "src": "failures",
            "src_idx": i,
            "type": "failure",
            "timing": _norm_timing(item.get("timing"), "序盤"),
            "content": item.get("content", ""),
            "done": False,
        })

    for i, item in enumerate(plot.get("choices", [])):
        if not isinstance(item, dict):
            continue
        if _is_blank(item.get("description")):
            continue
        queue.append({
            "src": "choices",
            "src_idx": i,
            "type": "choice",
            "timing": _norm_timing(item.get("timing"), "中盤"),
            "content": item.get("description", ""),
            "cost": item.get("cost", ""),
            "done": False,
        })

    for i, item in enumerate(plot.get("twists", [])):
        if not isinstance(item, dict):
            continue
        if _is_blank(item.get("content")):
            continue
        queue.append({
            "src": "twists",
            "src_idx": i,
            "type": "twist",
            "timing": _norm_timing(item.get("timing"), "中盤"),
            "content": item.get("content", ""),
            "done": False,
        })

    # キャラクター登場ビート（charactersから生成）
    protagonist_raw = plot.get("protagonist", {})
    protagonist_name = protagonist_raw.get("name", "") if isinstance(protagonist_raw, dict) else ""
    for i, c in enumerate(plot.get("characters", [])):
        if not isinstance(c, dict):
            continue
        # {"name": "...", "role": "..."} 形式を優先し、
        # {"sword_master": "説明文"} のような異形式はフォールバックで解釈する
        if "name" in c:
            name = c.get("name", "").strip(": ").strip()
        else:
            first_key = next(iter(c), "")
            name = first_key.strip(": ").strip()
        if name and name != protagonist_name:
            queue.append({
                "src": "characters",
                "src_idx": i,
                "type": "character",
                "timing": "序盤",
                "name": name,
                "done": False,
            })

    # ソート: timing → type
    queue.sort(key=lambda b: (
        TIMING_ORDER.get(b["timing"], 99),
        TYPE_ORDER.get(b["type"], 99),
    ))

    # クライマックスビートをキューの最後に追加（エンディング誘導はこれを消化した後に始まる）
    climax = plot.get("climax", {})
    if isinstance(climax, dict) and (climax.get("setting") or climax.get("peak")):
        queue.append({
            "src": "climax",
            "src_idx": 0,
            "type": "climax",
            "timing": "クライマックス",
            "setting": climax.get("setting", "") or "物語の最深部",
            "conflict_type": climax.get("conflict_type", "") or "主要な対立の決着",
            "peak": climax.get("peak", "") or "主要な対立の決着",
            "done": False,
        })

    return queue


_NO_LANDING_YET = "着地点の場面と冒頭フックの回収はまだ描写しないこと。"
# 入力にない主人公の行動を注入文の近くで念押しする（システムプロンプトの同ルールは遠くて効きにくい）
_NO_PROTAG_ACTION = "プレイヤーの入力にない主人公の行動・台詞・移動は書かないこと。"


def make_injection(beat: dict) -> str:
    """ビートから注入文を生成する。"""
    # adaptive beat は独自の injection 文を持つ
    if "injection" in beat:
        return beat["injection"]
    t = beat["type"]
    tmpl = _TEMPLATES.get(t, "")
    if t == "character":
        text = tmpl.format(name=beat.get("name", ""))
    elif t == "choice":
        text = tmpl.format(content=beat.get("content", ""), cost=beat.get("cost", ""))
    elif t == "climax" and beat.get("held"):
        text = _TEMPLATES["climax_cont"].format(peak=beat.get("peak", ""))
    elif t == "climax":
        text = tmpl.format(setting=beat.get("setting", ""), conflict_type=beat.get("conflict_type", ""),
                           peak=beat.get("peak", ""))
    else:
        text = tmpl.format(content=beat.get("content", ""))
    # ビート注入中は着地点・フック回収を先取りさせない（エンディング誘導で初めて描かせる）
    return text + _NO_PROTAG_ACTION + _NO_LANDING_YET


def get_current_beat(queue: list, ptr: int) -> dict | None:
    """現在のポインタが指すビートを返す。キューが尽きたらNone。"""
    while ptr < len(queue):
        beat = queue[ptr]
        if not beat["done"]:
            return beat
        ptr += 1
    return None


def inject(messages: list, queue: list, ptr: int) -> tuple[list, str | None]:
    """
    API送信用メッセージリストの最後のuserメッセージに注入文を付加する。
    戻り値: (注入後メッセージリスト, 注入したビートのデバッグ情報 or None)
    """
    beat = get_current_beat(queue, ptr)
    if beat is None:
        return messages, None

    injection = make_injection(beat)
    if not injection:
        return messages, None

    # コピーを作って最後のuserメッセージに付加（元のhistoryは変更しない）
    msgs = [dict(m) for m in messages]
    for i in reversed(range(len(msgs))):
        if msgs[i]["role"] == "user":
            msgs[i] = dict(msgs[i])
            msgs[i]["content"] = msgs[i]["content"] + f"\n（GMへの場面指示: {injection}）"
            break

    beat_type = beat.get("type", "adaptive")
    debug = f"[BEAT] ptr={ptr} type={beat_type} timing={_lang.timing_label(beat.get('timing', '-'))}"
    return msgs, debug


def _kata_to_hira(text: str) -> str:
    """カタカナ（ァ〜ヶ）をひらがなに変換する。長音符などはそのまま。"""
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in text)


def detect_character(response: str, name: str) -> bool:
    """GM応答にキャラクター名が含まれるか照合する。
    複合表記（・／（）／または／()）を分割し、各トークンでも照合する。
    カタカナとひらがなは同一視する（例：ウサギ ⇔ うさぎ）。
    いずれかがresponseに含まれればTrue。
    """
    response = _kata_to_hira(response)
    name = _kata_to_hira(name)
    if name in response:
        return True
    # 区切り文字で分割してトークンを取り出す
    # 対象: ・ / （〜） / (〜) / または / or
    tokens = re.split(r'[・／/\s]|または|or|\(.*?\)|（.*?）', name)
    for token in tokens:
        token = token.strip()
        if token and token in response:
            return True
    return False


def advance(queue: list, ptr: int, response: str) -> tuple[list, int]:
    """
    現在ビートが描写されたか確認し、ポインタを進める。
    characterビートは名前照合で確認。それ以外は1回注入で信頼して進める。
    戻り値: (更新後queue, 新ptr)

    注意: get_current_beat() はdone済みをスキップして最初のundoneビートを返す。
    advance() も同じロジックで対象インデックスを特定し、queue[ptr]ではなく
    実際に注入されたビートのインデックスをdoneにする。
    """
    # 実際に注入されたビートのインデックスを特定する
    actual_idx = ptr
    while actual_idx < len(queue) and queue[actual_idx]["done"]:
        actual_idx += 1

    if actual_idx >= len(queue):
        return queue, ptr

    beat = queue[actual_idx]

    if beat.get("type") == "character":
        name = beat.get("name", "")
        if detect_character(response, name):
            queue[actual_idx]["done"] = True
            return queue, actual_idx + 1
        else:
            # 未検出: doneのまま保留、次ターンも再注入
            _debug(f"[BEAT] character '{name}' not detected, re-injecting next turn")
            return queue, ptr
    elif beat.get("type") == "climax" and not beat.get("held"):
        # クライマックスは1回目の注入では完了にせず、次のターンも続きとして注入する
        # （1回目は場を整えるだけで山場はプレイヤーの次の行動に委ねるため、即完了だと次ターンでエンディング誘導が入る）
        queue[actual_idx]["held"] = True
        _debug("[BEAT] climax held: continue next turn")
        return queue, ptr
    else:
        # 出来事系は1回注入で信頼して進める
        queue[actual_idx]["done"] = True
        return queue, actual_idx + 1


def filter_output(response: str) -> str:
    """GM出力から、全角括弧のみの段落（GMの判断理由漏れ）と空の台詞「」だけの行を除去する。"""
    lines = response.split("\n")
    filtered = []
    for line in lines:
        stripped = line.strip()
        # （...）だけの行を除去
        if re.fullmatch(r'（[^）]*）', stripped):
            continue
        # 「」だけの行（空の台詞）を除去
        if stripped == "「」":
            continue
        filtered.append(line)
    return "\n".join(filtered).strip()


def handle_ending_suppression(queue: list, ptr: int) -> tuple[list, int, bool]:
    """
    [Ending]が早出しされた場合の処理。
    未登場キャラクタービートのみ残し、それ以外を破棄。
    抑止は1回限り（ending_suppressedフラグはstate側で管理）。
    戻り値: (更新後queue, 新ptr, 抑止したか)
    """
    # 未完了のcharacterビートだけ抽出
    # クライマックスビートも未消化なら残す
    pending_chars = [b for b in queue[ptr:] if b.get("type") in ("character", "climax") and not b["done"]]

    if not pending_chars:
        # 注入するものがない: エンディングを通す
        return queue, ptr, False

    # characterビートだけを残し、残りは破棄（done=Trueにして読み飛ばす）
    for i in range(ptr, len(queue)):
        if queue[i].get("type") not in ("character", "climax"):
            queue[i]["done"] = True

    _debug(f"[BEAT] ending suppressed: {len(pending_chars)} character beat(s) remaining")
    return queue, ptr, True
