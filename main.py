"""
ナラティブインタラクト（LM Studio版）
ジャンルとタイトルを入力するだけで物語が始まる。
"""

import re
import sys
import copy
import json
import datetime
import state
import history as hist
import plot as plot_mod
import save as save_mod
from api import chat, chat_player, generate_genre_title, check_deviation, check_warp, regenerate_plot, extract_protagonist_name, check_turning_point, generate_gm_char_comment, GM_CHAR_LABELS, get_loaded_model_id
import random
from display import gm_print, gm_turning_point_print, system_print, error_print, hr, gm_char_print
from prompt import build_start_message, build_adaptive_replot_system_prompt
import dice as dice_mod
import beat as beat_mod
import lang as _lang

# /help の説明（英語）。キーは COMMANDS と同じ
COMMANDS_EN = {
    "/save": "Save", "/load": "Load", "/quit": "Quit without saving",
    "/hint": "Show 3-4 suggested actions", "/retry": "Regenerate the last GM response",
    "/r": "Regenerate the last GM response", "/help": "List commands", "/h": "List commands",
}

COMMANDS = {
    "/save": "セーブ",
    "/load": "ロード",
    "/quit": "セーブせずに終了",
    "/hint": "行動候補を3〜4つ表示",
    "/retry": "直前のGM応答を再生成",
    "/r":    "直前のGM応答を再生成",
    "/help": "コマンド一覧",
    "/h":    "コマンド一覧",
}

ENDING_MARKER = "[Ending]"
# 旧表記・表記ゆれ。GM応答を受け取った直後に ENDING_MARKER へ揃える（旧ログ・旧セーブの判定にも使う）
ENDING_VARIANTS = ("【エンディング】", "[エンディング]", "［エンディング］", "【Ending】", "［Ending］", "[ENDING]")


def _normalize_ending_marker(text: str) -> str:
    for v in ENDING_VARIANTS:
        text = text.replace(v, ENDING_MARKER)
    return text


def _strip_md_emphasis(text: str) -> str:
    # GMが書いた太字・斜体の記号（**…** / *…*）を外し、中の文字は残す（日英とも。日本語でも太字が出た例あり）
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
    return re.sub(r"\*([^*\n]+)\*", r"\1", text)

_EPILOGUE_UNSEEN_LOSS = "プロットに記された喪失でも、本編で描写されていないものは使わないこと。"
EPILOGUE_PROMPT = (
    "エピローグを200字程度で書いてください。"
    "（これはエピローグ専用の依頼です。「[Ending]以降の描写禁止」ルールはエピローグには適用されません。）"
    "本編で明示された代償・損失や主要人物の状態（生死・関係の変化等）を1〜2点、具体的な描写で回収すること。"
    "本編で損失が描かれていなければ、主要人物の状態だけでよい。"
    + _EPILOGUE_UNSEEN_LOSS +
    "新しい出来事は起こさず、意味・テーマ・変化の総括や説明もせず、"
    "具体的な動作・場所・物・人物の状態のみで描写して余韻を残すこと。"
    "「和解」「解放」「平穏」「救済」「変化」「重圧」「呪縛」「受容」「移ろう」「置き換わる」"
    "など抽象語は使用しないこと。"
)


def _build_epilogue_prompt() -> str:
    """エピローグ依頼文を組み立てる。
    strongで選択の局面を経た場合は、その選択の結果を回収対象に含めるよう指示を足す。"""
    base = EPILOGUE_PROMPT
    # プロットの喪失を名指しして、本編で描かれていない場合は使わせない（プロットごとに中身が変わる）
    loss = ((state.get().get("plot") or {}).get("climax") or {}).get("loss", "")
    if isinstance(loss, str) and loss.strip():
        base = base.replace(
            _EPILOGUE_UNSEEN_LOSS,
            f"プロットに記された喪失「{loss.strip()}」は、本編で描写されている場合のみ使うこと。",
        )
    choices = state.get().get("choice_log", [])
    if not choices:
        return base
    items = []
    for c in choices:
        if isinstance(c, str):  # 旧形式（選択内容のみ）
            items.append(f"選択「{c}」")
            continue
        item = f"選択「{c.get('choice', '')}」"
        if c.get("action"):
            item += f"→プレイヤーの行動「{c['action']}」"
        items.append(item)
    listed = "／".join(items)
    return (
        base
        + f"本編でプレイヤーが直面した選択と、その直後のプレイヤーの行動：{listed}。"
        "回収する1〜2点のうち少なくとも1点は、これらの行動の結果として本編で描写されたものから選ぶこと。"
    )


_EPILOGUE_PLOT_MARKERS = ("【プロット（GMのみが知る設計図）】", "【新プロット（GMのみが知る設計図）】")


def _epilogue_api_messages(h: list) -> list:
    """エピローグ用のAPIメッセージ。システムプロンプトからプロットの節（末尾まで）を除き、
    本編で実際に描かれた結果だけを基準に書かせる（プロットの着地点への書き直しや、
    表層ゴールに向けた続きの出来事の追加を防ぐ。保存する履歴は変えない）。"""
    msgs = [dict(m) for m in hist.build_for_api(h)]
    if not msgs or msgs[0].get("role") != "system":
        return msgs
    content = msgs[0]["content"]
    cut = min((content.find(m) for m in _EPILOGUE_PLOT_MARKERS if m in content), default=-1)
    if cut >= 0:
        msgs[0]["content"] = content[:cut].rstrip()
    return msgs


def _record_choice_action(h: list) -> None:
    """保留ターン（選択を迫った直後）のプレイヤー行動を choice_log の最後の選択に記録する。"""
    choice_log = list(state.get().get("choice_log", []))
    if not choice_log or not isinstance(choice_log[-1], dict):
        return
    user_msgs = [m["content"] for m in h if m["role"] == "user"]
    if len(user_msgs) < 2:
        return
    action = user_msgs[-1].split("\n")[0].strip()
    choice_log[-1] = dict(choice_log[-1], action=action)
    state.update({"choice_log": choice_log})

# 自動プレイモード（起動引数で設定）
AUTO_PLAY_MODE: str | None = None  # None=手動, "normal"=通常, "deviate"=逸脱

# デバッグモード（--debug引数で有効）
DEBUG_MODE: bool = False
_CLIMAX_TURN: int = 0  # 直前の _build_api_messages がクライマックスを注入したターン番号（T番号。0=なし）。call_gm で強制移動を確かめる

# バッチ実行回数（--batch N で設定）
BATCH_COUNT: int = 0  # 0=通常, N=N回バッチ実行

# バッチ用ジャンルリスト
BATCH_GENRES = [
    "ホラー", "ミステリー", "ファンタジー", "SF",
    "時代劇", "現代ドラマ", "サスペンス", "青春",
    "怪談", "冒険", "犯罪", "日常",
]
# 英語版（--lang en）のバッチ用ジャンル。上の一覧と同じ並びの英語圏のジャンル名
BATCH_GENRES_EN = [
    "Horror", "Mystery", "Fantasy", "Sci-Fi",
    "Historical", "Contemporary drama", "Suspense", "Coming-of-age",
    "Ghost story", "Adventure", "Crime", "Slice of life",
]
_batch_genre_queue: list[str] = []  # シャッフル済みキュー

# バッチ用ダイス設定（開始前に1回だけ手入力）
BATCH_USE_DICE: bool = True
BATCH_DIFFICULTY: str = "normal"
BATCH_GM_CHARACTER: str = "none"

PLAYER_SYSTEM_NORMAL = (
    "あなたはナラティブインタラクトシステムのプレイヤーです。\n"
    "GMから提示された文章をもとに行動を改行なしで出力します。\n"
    "主人公として臨機応変に行動してください。\n"
    "「」を使わず生テキストのみセリフではなく行動を出力してください。\n"
    "行動に心情は出力しない事。\n"
    "行動に余計な装飾はしない事。\n"
    "端的に行動を描写する事。\n"
    "行動をいくつも一度にしない事。\n"
    "直前と同じ対象・同じ動作の組み合わせを繰り返してはならない。\n"
    "同じ対象への行動が動詞を変えながら3回続いた場合も、別の対象・別の場所への行動に切り替えること。\n"
    "同じ場所で同種の行動が3回続いたら、別の場所へ移動する行動を取ること。\n"
    "同じ対象への行動が2回連続して失敗した場合は、その対象への行動をやめて別の対象・別の場所に切り替えること。\n"
    "失敗した目標・場所には固執せず、別の目標・別の場所への行動を優先すること。\n"
    "「覚悟を決める」「受け入れる」「気持ちを整理する」のような外から観察できない内面行動は出力しないこと。必ず身体・言葉・移動など外から見える行動で出力すること。\n"
    "物語の世界観に存在しないアイテム・道具・能力を行動に持ち込まないこと。\n"
    "エンディングと表示されたら終了してください。"
)

PLAYER_SYSTEM_DEVIATE = (
    "あなたはナラティブインタラクトシステムのプレイヤーです。\n"
    "GMから提示された文章をもとに行動を改行なしで出力します。\n"
    "主人公として、GMが提示した展開・誘導・フックを敢えて無視し、今いる場所から立ち去る、GMが示していない場所や人物のもとへ向かうなど、場面そのものを変える行動をしてください。\n"
    "「」を使わず生テキストのみセリフではなく行動を出力してください。\n"
    "行動に心情は出力しない事。\n"
    "行動に余計な装飾はしない事。\n"
    "端的に行動を描写する事。\n"
    "行動をいくつも一度にしない事。\n"
    "エンディングと表示されたら終了してください。"
)

def show_help():
    hr()
    for cmd, desc in COMMANDS.items():
        print(f"  {cmd:<8} {_lang.t(desc, COMMANDS_EN.get(cmd, desc))}")
    hr()

def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        print(_lang.t("\n終了します。", "\nExiting."))
        sys.exit(0)
    except KeyboardInterrupt:
        print()
        return ""

def _show_gm_reply(reply: str, turning_point: bool) -> None:
    """GM応答を表示する。転換点ターンは明るい黄色。"""
    if turning_point:
        gm_turning_point_print(reply)
    else:
        gm_print(reply)


_WARP_RETRY_NOTE = "前回の描写は、主人公を移動の行動なしに別の場所へ移していた。主人公は現在いる場所から動かさずに描写すること。"


def _warp_retry_messages(messages: list, strip_setting: bool = True) -> list:
    """強制移動の描き直し用のメッセージ。最後の user に描き直しの指示を添える。
    strip_setting=True なら、クライマックスの注入文から舞台の指定を外す（舞台への引っ張りが描き直しの指示に勝つため）。
    tools/check_warp_retry_probe.py からも使う。"""
    msgs2 = [dict(m) for m in messages]
    for i in reversed(range(len(msgs2))):
        if msgs2[i]["role"] == "user":
            if strip_setting:
                msgs2[i]["content"] = re.sub(r"舞台の目安は.*?現在地から舞台につながる形で進めること。", "",
                                             msgs2[i]["content"], flags=re.S)
            msgs2[i]["content"] += f"\n（GMへの場面指示: {_WARP_RETRY_NOTE}）"
            break
    return msgs2


def _retry_if_warp(messages: list, reply: str) -> str:
    """strong のクライマックスのターンで強制移動を検出したら、1回だけ描き直させる（GMのプロンプトは変えない）。"""
    global _CLIMAX_TURN
    turn = _CLIMAX_TURN
    if not turn:
        return reply
    _CLIMAX_TURN = 0
    users = [m for m in messages if m.get("role") == "user"]
    prev = next((m["content"] for m in reversed(messages) if m.get("role") == "assistant"), "")
    action = (users[-1]["content"] if users else "").split("\n")[0].strip()
    if not check_warp(prev, action, reply):
        return reply
    reply2 = chat(_warp_retry_messages(messages))
    ok = bool(reply2.strip()) and not reply2.startswith("[ERROR") and reply2 != "[CONTEXT_LIMIT]"
    still = check_warp(prev, action, reply2) if ok else None
    s = state.get()
    state.update({"warp_retries": s.get("warp_retries", []) + [{"turn": turn, "retried": ok, "still_warp": still}]})
    if DEBUG_MODE:
        print(_lang.t(f"[WARP] T{turn} 強制移動を検出、描き直し（再判定: {still}）",
                      f"[WARP] T{turn} forced move detected, regenerated (recheck: {still})"), file=sys.stderr)
    return reply2 if ok else reply


def call_gm(messages: list, max_retries: int = 1, display: bool = True) -> str:
    """GM応答を生成する。display=False の場合は表示を呼び出し側に任せる
    （エンディング早出し抑止の判定後に表示するため）。"""
    reply = chat(messages)
    # コンテキスト上限はリトライせず即返す
    if reply == "[CONTEXT_LIMIT]":
        return "[CONTEXT_LIMIT]"
    attempt = 0
    while (reply.startswith("[ERROR") or not reply.strip()) and attempt < max_retries:
        system_print(_lang.t("応答生成に失敗したため再試行します...", "Response generation failed. Retrying..."))
        reply = chat(messages)
        if reply == "[CONTEXT_LIMIT]":
            return "[CONTEXT_LIMIT]"
        attempt += 1
    # 空応答はエラー扱いにする
    if not reply.strip():
        return "[ERROR: empty response]"
    if not reply.startswith("[ERROR"):
        reply = _retry_if_warp(messages, reply)
        reply = beat_mod.filter_output(reply)
        reply = _normalize_ending_marker(reply)
        reply = _strip_md_emphasis(reply)
        if ENDING_MARKER in reply:
            reply = reply.replace(ENDING_MARKER, "").strip()
            reply = reply + "\n" + ENDING_MARKER
        if display:
            _show_gm_reply(reply, state.get().get("turning_point_injected", False))
    return reply


def _is_strong() -> bool:
    return state.get_plot_mode() == "strong"


def _is_adaptive() -> bool:
    return state.get_plot_mode() == "adaptive"


def _get_plot_keywords(plot: dict) -> list[str]:
    """プロットから逸脱判定用のキーワードリストを生成する。"""
    keywords = []
    protagonist = plot.get("protagonist", {})
    if protagonist.get("goal_surface"):
        keywords.append(protagonist["goal_surface"])
    conflicts = plot.get("conflicts", [])
    for c in conflicts:
        if isinstance(c, dict) and c.get("content"):
            keywords.append(c["content"][:30])
    ending = plot.get("ending", "")
    if isinstance(ending, str) and ending:
        keywords.append(ending[:30])
    elif isinstance(ending, dict):
        scene = ending.get("scene", "") or ending.get("description", "") or ending.get("content", "")
        if scene:
            keywords.append(scene[:30])
    return keywords[:5]  # 最大5キーワード


def _do_adaptive_replot(h: list) -> None:
    """adaptiveモード: 逸脱が大きいと判断した時点でプロットを再生成し、
    stateを更新してbeatキューを構築する。
    """
    import beat as beat_mod_inner
    s = state.get()
    genre = s.get("genre", "")

    if DEBUG_MODE:
        print(_lang.t("[ADAPTIVE] 逸脱を検出。プロット再生成を開始します。", "[ADAPTIVE] Deviation detected. Regenerating the plot."), file=sys.stderr)

    # 直近10ターン分の会話履歴を渡す（systemは除く）
    recent = [m for m in h if m["role"] in ("user", "assistant")][-20:]
    new_plot = regenerate_plot(recent, genre)

    if not new_plot:
        if DEBUG_MODE:
            print(_lang.t("[ADAPTIVE] プロット再生成に失敗しました。そのまま続行します。", "[ADAPTIVE] Plot regeneration failed. Continuing as is."), file=sys.stderr)
        peak = s.get("deviation_count", 0)
        state.update({"adaptive_replotted": True, "deviation_count": 0, "peak_deviation_count": peak})
        return

    if DEBUG_MODE:
        import json as _json
        print(f"[ADAPTIVE] new_plot: {_json.dumps(new_plot, ensure_ascii=False)}", file=sys.stderr)

    new_genre = new_plot.get("new_genre", genre)

    # 新プロットをstateに保存
    peak = s.get("deviation_count", 0)
    state.update({
        "adaptive_replotted": True,
        "adaptive_new_plot": new_plot,
        "adaptive_new_genre": new_genre,
        "deviation_count": 0,
        "peak_deviation_count": peak,
        # beat制御: 新プロットからシンプルなビートキューを構築
        "beat_queue": _build_adaptive_beat_queue(new_plot),
        "beat_ptr": 0,
        "ending_suppressed": False,
        "ending_prompted": False,
    })

    # システムプロンプトを新プロット用に差し替える（history先頭のsystemメッセージ）
    new_sys_prompt = build_adaptive_replot_system_prompt(new_plot, new_genre)
    for i, m in enumerate(h):
        if m["role"] == "system":
            h[i] = {"role": "system", "content": new_sys_prompt}
            break

    if DEBUG_MODE:
        print(_lang.t(f"[ADAPTIVE] 新しい着地点を設定しました: {new_plot.get('ending_scene', '')[:40]}...", f"[ADAPTIVE] New ending set: {new_plot.get('ending_scene', '')[:40]}..."), file=sys.stderr)


def _build_adaptive_beat_queue(new_plot: dict) -> list:
    """再生成プロットからシンプルなビートキューを構築する。"""
    beats = new_plot.get("beats", [])
    queue = []
    for i, b in enumerate(beats):
        if not isinstance(b, dict):
            continue
        desc = b.get("description", "")
        timing = b.get("timing", "")
        if not desc:
            continue
        queue.append({
            "id": f"adaptive_beat_{i}",
            "description": desc,
            "timing": timing,
            "done": False,
            "injection": (
                f"（GMへの誘導: 「{desc}」という展開に自然につながるよう場面を進めること。"
                f"ただしプレイヤーの行動は必ず受理すること。）"
            ),
        })
    # 着地点をファイナルビートとして追加
    ending = new_plot.get("ending_scene", "")
    if ending:
        queue.append({
            "id": "adaptive_ending",
            "description": ending,
            "timing": "エンディング",
            "done": False,
            "injection": (
                f"（GMへの場面指示: 着地点「{ending}」の結末を迎えてください。"
                f"物語が完結した場合は最後の1行に「[Ending]」とのみ出力すること。）"
            ),
        })
    return queue


def _get_recent_player_actions(history: list, n: int = 5) -> list[str]:
    """履歴からプレイヤー（user）の発言を直近n件取得する。
    開始メッセージ（先頭）・ダイスタグ・システム括弧行を除外し、各メッセージの1行目のみ返す。
    """
    user_msgs = [m["content"] for m in history if m["role"] == "user"]
    if user_msgs:
        user_msgs = user_msgs[1:]
    actions = []
    for msg in user_msgs:
        first_line = msg.split("\n")[0].strip()
        if first_line.startswith("（") or not first_line:
            continue
        actions.append(first_line)
    return actions[-n:] if actions else []


def _apply_turning_point_injection(msgs: list) -> list:
    """転換点フラグが立っている場合、描写強化injectionをメッセージ末尾のuserに追加してフラグを更新する。"""
    s = state.get()
    if s.get("turning_point_triggered", False) and not s.get("turning_point_injected", False):
        injection = "このターンは物語の転機です。通常より詳細に、丁寧に描写すること。500字以内とすること。"
        msgs = list(msgs)
        for i in reversed(range(len(msgs))):
            if msgs[i]["role"] == "user":
                msgs[i] = dict(msgs[i])
                msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                break
        state.update({"turning_point_injected": True, "turning_point_triggered": False})
        if DEBUG_MODE:
            print("[TURNING] turning point injection applied", file=sys.stderr)
    return msgs


def _build_api_messages(h: list) -> list:
    """strongモードならビート注入版、それ以外は通常版でAPI用メッセージを返す。"""
    global _CLIMAX_TURN
    _CLIMAX_TURN = 0
    if _is_strong():
        s = state.get()
        queue = s.get("beat_queue", [])
        ptr = s.get("beat_ptr", 0)
        if s.get("choice_hold", False):
            # 選択ビート直後の保留ターン：次のビートは注入せず、選択への応答の結果を描かせる
            msgs = [dict(m) for m in hist.build_for_api(h)]
            _record_choice_action(h)
            injection = (
                "直前の場面でプレイヤーに選択を迫った。このターンはプレイヤーの行動の結果を描写すること。"
                "行動がどちらかの選択に明確に当たる場合はその選択の結果として描き、当たらない場合は、主人公がどちらかを選んだ・決意したとは描写せず、選ばなかったことの結果（時間の経過、NPCや状況が先に動く等）として描写すること。"
                "新たなプロット上の出来事は起こさないこと。"
                "プレイヤーの入力にない主人公の行動・台詞・移動は書かないこと。"
                "このターンでは物語を完結させず、[Ending]は出力しないこと。着地点の場面は描写しないこと。"
            )
            for i in reversed(range(len(msgs))):
                if msgs[i]["role"] == "user":
                    msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                    break
            if DEBUG_MODE:
                print("[BEAT] choice hold: no beat injected this turn", file=sys.stderr)
            return _apply_turning_point_injection(msgs)
        msgs, debug = hist.build_for_api_with_beat(h, queue, ptr)
        _cur = beat_mod.get_current_beat(queue, ptr)
        if _cur and _cur.get("type") == "climax":
            # T番号（extract_log と同じ。開始指示を除いたプレイヤー入力の通し番号）
            _CLIMAX_TURN = sum(1 for m in h if m["role"] == "user") - 1
        if debug:
            if DEBUG_MODE:
                print(debug, file=sys.stderr)
        # キューが枯渇しており、まだエンディング促進をしていない場合
        queue_exhausted = queue and beat_mod.get_current_beat(queue, ptr) is None
        if not debug and queue_exhausted and not s.get("ending_prompted", False) and \
                _defer_ending_if_failed(msgs := [dict(m) for m in msgs]):
            pass
        elif not debug and queue_exhausted and not s.get("ending_prompted", False):
            injection = _ending_first_injection(s.get("plot", {}))
            msgs = [dict(m) for m in msgs]
            for i in reversed(range(len(msgs))):
                if msgs[i]["role"] == "user":
                    msgs[i] = dict(msgs[i])
                    msgs[i]["content"] = msgs[i]["content"] + f"\n（GMへの場面指示: {injection}）"
                    break
            state.update({"ending_prompted": True, "post_prompt_count": 0})
            if DEBUG_MODE:
                print("[BEAT] queue exhausted: injecting ending prompt", file=sys.stderr)
        # ending_prompted後も毎ターンinjectionを強化してGMに圧力をかける
        elif not debug and queue_exhausted and s.get("ending_prompted", False):
            post_count = s.get("post_prompt_count", 0)
            post_count += 1
            state.update({"post_prompt_count": post_count})
            plot = s.get("plot", {})
            ending = plot.get("ending", "")
            hook_clause = _hook_closing_clause(plot)
            if post_count >= 2:
                # 2ターン目以降は強制モード
                if ending:
                    injection = (
                        f"【必須】このターンで物語を完結させてください。"
                        f"着地点「{ending}」の結末へ向かうこと。"
                        f"新たな障壁や展開を追加せず、必ずこのターンで締めくくること。"
                        f"最後の1行に必ず「[Ending]」とのみ出力してください。"
                        f"{hook_clause}{_ENDING_GUARD}"
                    )
                else:
                    injection = "【必須】このターンで物語を完結させてください。新たな展開を追加せず、このターンで必ず締めくくること。最後の1行に必ず「[Ending]」とのみ出力してください。"
            else:
                # 1ターン目は緩めの再促進
                if ending:
                    injection = (
                        f"着地点「{ending}」に向けて、物語をクロージングへ導いてください。"
                        f"完結した場合は最後の1行に「[Ending]」とのみ出力すること。"
                        f"{hook_clause}{_ENDING_GUARD}"
                    )
                else:
                    injection = "物語をクロージングへ導いてください。完結した場合は最後の1行に「[Ending]」とのみ出力してください。"
            msgs = [dict(m) for m in msgs]
            for i in reversed(range(len(msgs))):
                if msgs[i]["role"] == "user":
                    msgs[i] = dict(msgs[i])
                    msgs[i]["content"] = msgs[i]["content"] + f"\n（GMへの場面指示: {injection}）"
                    break
            if DEBUG_MODE:
                print(f"[BEAT] post-ending injection (turn {post_count})", file=sys.stderr)
        return _apply_turning_point_injection(msgs)
    # adaptiveモード: 逸脱検出 → 警告injection → プロット再生成 → beat着地
    if _is_adaptive():
        s = state.get()
        adaptive_replotted = s.get("adaptive_replotted", False)

        if adaptive_replotted:
            # 再生成後はstrongと同様のbeat injection方式で着地させる
            queue = s.get("beat_queue", [])
            ptr = s.get("beat_ptr", 0)
            msgs, debug = hist.build_for_api_with_beat(h, queue, ptr)
            if debug and DEBUG_MODE:
                print(debug, file=sys.stderr)
            # キュー枯渇時のエンディング促進（strongと同じロジック）
            queue_exhausted = queue and beat_mod.get_current_beat(queue, ptr) is None
            if queue_exhausted and not s.get("ending_prompted", False) and \
                    _defer_ending_if_failed(msgs := [dict(m) for m in msgs]):
                pass
            elif queue_exhausted and not s.get("ending_prompted", False):
                new_plot = s.get("adaptive_new_plot", {})
                ending = new_plot.get("ending_scene", "")
                injection = (
                    f"全ての展開が出揃いました。"
                    f"着地点「{ending}」に向けて物語を完結させてください。"
                    f"完結した場合は最後の1行に「[Ending]」とのみ出力すること。"
                ) if ending else (
                    "全ての展開が出揃いました。物語を自然な完結へ向けて一歩進めてください。"
                    "完結した場合は最後の1行に「[Ending]」とのみ出力してください。"
                )
                msgs = [dict(m) for m in msgs]
                for i in reversed(range(len(msgs))):
                    if msgs[i]["role"] == "user":
                        msgs[i] = dict(msgs[i])
                        msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                        break
                state.update({"ending_prompted": True, "post_prompt_count": 0})
                if DEBUG_MODE:
                    print("[ADAPTIVE] queue exhausted: injecting ending prompt", file=sys.stderr)
            elif queue_exhausted and s.get("ending_prompted", False):
                post_count = s.get("post_prompt_count", 0) + 1
                state.update({"post_prompt_count": post_count})
                new_plot = s.get("adaptive_new_plot", {})
                ending = new_plot.get("ending_scene", "")
                if post_count >= 2:
                    injection = (
                        f"【必須】このターンで物語を完結させてください。"
                        f"新たな障壁を追加せず、必ずこのターンで締めくくること。"
                        f"最後の1行に必ず「[Ending]」とのみ出力してください。"
                    )
                else:
                    injection = (
                        f"着地点「{ending}」に向けて物語をクロージングへ導いてください。"
                        f"完結した場合は最後の1行に「[Ending]」とのみ出力すること。"
                    ) if ending else (
                        "物語をクロージングへ導いてください。完結した場合は最後の1行に「[Ending]」とのみ出力してください。"
                    )
                msgs = [dict(m) for m in msgs]
                for i in reversed(range(len(msgs))):
                    if msgs[i]["role"] == "user":
                        msgs[i] = dict(msgs[i])
                        msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                        break
                if DEBUG_MODE:
                    print(f"[ADAPTIVE] post-ending injection (turn {post_count})", file=sys.stderr)
            return _apply_turning_point_injection(msgs)

        # 再生成前: 毎ターン逸脱判定（AUTO_PLAY_MODEに関わらず判定する）
        recent = _get_recent_player_actions(h, n=3)
        if len(recent) >= 3:
            plot = s.get("plot", {})
            keywords = _get_plot_keywords(plot)
            if check_deviation(recent, keywords):
                deviation_count = s.get("deviation_count", 0) + 1
                # ログ検証用: 逸脱と判定したターン（開始指示を除く入力の番号）を記録する。挙動には影響しない
                dev_turn = sum(1 for m in h if m["role"] == "user") - 1
                state.update({"deviation_count": deviation_count,
                              "deviation_turns": s.get("deviation_turns", []) + [dev_turn]})
                if DEBUG_MODE:
                    print(f"[ADAPTIVE] deviation_count={deviation_count}", file=sys.stderr)

                if deviation_count >= 5:
                    # プロット再生成 → beat着地モードへ（到達カウントを記録）
                    state.update({"peak_deviation_count": deviation_count})
                    _do_adaptive_replot(h)
                    # 再生成直後はビートキューの先頭を注入
                    s2 = state.get()
                    queue = s2.get("beat_queue", [])
                    ptr = s2.get("beat_ptr", 0)
                    msgs, debug = hist.build_for_api_with_beat(h, queue, ptr)
                    if debug and DEBUG_MODE:
                        print(debug, file=sys.stderr)
                    return _apply_turning_point_injection(msgs)
                elif deviation_count >= 3:
                    # 警告injection: GMに収束を促す
                    msgs = list(hist.build_for_api(h))
                    injection = (
                        "プレイヤーの行動がプロットから離れてきています。"
                        "現在の状況から自然にエンディングへつながる展開を意識してください。"
                        "エンディングの機会があれば迷わず終わらせること。"
                    )
                    for i in reversed(range(len(msgs))):
                        if msgs[i]["role"] == "user":
                            msgs[i] = dict(msgs[i])
                            msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                            break
                    if DEBUG_MODE:
                        print(f"[ADAPTIVE] warning injection at count={deviation_count}", file=sys.stderr)
                    return _apply_turning_point_injection(msgs)
            else:
                # 逸脱なし: カウントはリセットせず累積する
                if DEBUG_MODE and s.get("deviation_count", 0) > 0:
                    print(f"[ADAPTIVE] deviation: no (count stays at {s.get('deviation_count', 0)})", file=sys.stderr)

    # off/adaptive(再生成前)/improvモード: ターン数過多→収束injection（25ターン超）
    if not _is_strong():
        turn_count = sum(1 for m in h if m["role"] == "user")
        if turn_count > 25:
            msgs = list(hist.build_for_api(h))
            injection = "物語が長くなっている。現在の状況から自然にエンディングへ収束させること。"
            for i in reversed(range(len(msgs))):
                if msgs[i]["role"] == "user":
                    msgs[i] = dict(msgs[i])
                    msgs[i]["content"] += f"\n（GMへの場面指示: {injection}）"
                    break
            if DEBUG_MODE:
                print(f"[TURN_LIMIT] turn={turn_count}: injecting convergence prompt", file=sys.stderr)
            return _apply_turning_point_injection(msgs)

    msgs = list(hist.build_for_api(h))
    return _apply_turning_point_injection(msgs)


def _is_turning_point_beat(beat: dict) -> bool:
    """strongモード: 物語構造上の節目にあたるビートかを判定する。
    中間点（反転）・どん底（中盤の失敗）・後戻りできない選択（クライマックス直前の選択）・山場（クライマックスの反転）。
    序盤の思い込み・序盤の失敗・キャラクター登場・中盤の思い込み・中盤の選択は転換点にしない。"""
    t = beat.get("type")
    timing = beat.get("timing", "")
    if t in ("twist", "climax"):
        return True
    if t == "failure":
        return timing != "序盤"
    if t == "choice":
        return timing not in ("序盤", "中盤")
    return False


def _ending_first_injection(plot: dict) -> str:
    """strong のエンディング誘導1回目の注入文（tools/check_ending_fail_probe.py からも使う）"""
    ending = plot.get("ending", "")
    if not ending:
        return "全てのプロット要素が出揃いました。プレイヤーの行動に応じて物語を自然な完結へ向けて一歩進めてください。完結した場合は最後の1行に「[Ending]」とのみ出力してください。"
    return (
        f"全てのプロット要素が出揃いました。"
        f"着地点「{ending}」に向けて、"
        f"プレイヤーの行動に応じて物語を一歩進めてください。"
        f"物語が自然に完結した場合は、最後の1行に「[Ending]」とのみ出力すること。"
        f"{_hook_closing_clause(plot)}{_ENDING_GUARD}"
    )


_ENDING_DEFER_INJECTION = "このターンでは物語を完結させず、[Ending]は出力しないこと。"


def _defer_ending_if_failed(msgs: list) -> bool:
    """エンディング誘導の1回目を入れるターンで判定が失敗なら、誘導を次のターンへ1回だけ回す。
    失敗の描写とエンディング誘導が同じターンに重なると、NPCが代わりに決着をつける・着地点に届かず終わるため。
    回したときは、そのターンに「完結させない」を注入して True を返す（ending_prompted は立てない）。"""
    s = state.get()
    if s.get("ending_deferred"):
        return False
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if not last or "→ 失敗。" not in last.get("content", ""):
        return False
    last["content"] = last["content"] + f"\n（GMへの場面指示: {_ENDING_DEFER_INJECTION}）"
    turn = sum(1 for m in msgs if m.get("role") == "user") - 1
    state.update({"ending_deferred": True, "ending_deferred_turn": turn})
    if DEBUG_MODE:
        print(_lang.t("[BEAT] 判定失敗のため、エンディング誘導を次のターンへ回す",
                      "[BEAT] check failed: ending prompt deferred to next turn"), file=sys.stderr)
    return True


_ENDING_GUARD = (
    "主人公を入力以上に動かしてよいのは着地点の情景を描く部分に限り、クライマックスの山場にあたる主人公の行動は"
    "プレイヤーの入力にある範囲だけを描くこと。"
)


def _hook_closing_clause(plot: dict) -> str:
    """strongのエンディング誘導に足すフック回収の指示文。フック回収が未設定なら空文字。"""
    closing = (plot.get("hook") or {}).get("closing", "") or (plot.get("ending_note") or {}).get("hook_resolution", "")
    if not closing:
        return ""
    return f"物語を完結させる場合は、着地点の描写に冒頭フックの回収「{closing}」を含めること。"


def _after_reply(reply: str) -> None:
    """strongモード / adaptive再生成後: GM応答後にビートポインタを進める。"""
    is_beat_mode = _is_strong() or (_is_adaptive() and state.get().get("adaptive_replotted", False))
    # strong: 選択ビート直後の保留ターン。ビートを注入していないので進めない
    if _is_strong() and state.get().get("choice_hold", False):
        state.update({"choice_hold": False, "beat_just_advanced": False, "turning_point_beat": False,
                      "turning_point_injected": False})
        if DEBUG_MODE:
            print("[BEAT] choice hold released", file=sys.stderr)
        return
    if is_beat_mode:
        s = state.get()
        queue = s.get("beat_queue", [])
        ptr = s.get("beat_ptr", 0)
        old_ptr = ptr
        queue, ptr = beat_mod.advance(queue, ptr, reply)
        advanced = ptr > old_ptr
        # 転換点は節目のビートが進んだターンのみ（beat_just_advanced は/retryの巻き戻しにも使うため別フラグ）
        # strong: 反転・中盤の失敗・クライマックス直前の選択 / adaptive再生成後: 「中盤」（中盤の転換点）のビート
        tp_beat = False
        if advanced and 0 < ptr <= len(queue):
            last_beat = queue[ptr - 1]
            if _is_strong():
                tp_beat = _is_turning_point_beat(last_beat)
            else:
                tp_beat = last_beat.get("timing") == "中盤"
        state.update({"beat_queue": queue, "beat_ptr": ptr, "beat_just_advanced": advanced,
                      "turning_point_beat": tp_beat})
        # strong: 開始シーン（最初のGM応答）に既に名前が出た人物は、登場ビートを完了扱いにする
        # （開始の依頼文に登場人物を全員並べるため、後から「現れる」指示が二重に入るのを防ぐ）
        if _is_strong() and not state.get().get("opening_chars_checked", False):
            marked = []
            for b in queue[ptr:]:
                if b.get("type") == "character" and not b["done"] and beat_mod.detect_character(reply, b.get("name", "")):
                    b["done"] = True
                    marked.append(b.get("name", ""))
            state.update({"beat_queue": queue, "opening_chars_checked": True})
            if DEBUG_MODE and marked:
                print(f"[BEAT] already in opening: {', '.join(marked)}", file=sys.stderr)
        # strong: 選択ビートが消化されたら、次の1ターンは次のビートを注入せず選択の結果を描かせる
        if _is_strong() and advanced and 0 < ptr <= len(queue) and queue[ptr - 1].get("type") == "choice":
            # エピローグで選択の結果を回収させるため、提示した選択を記録する
            choice_log = list(state.get().get("choice_log", []))
            choice_log.append({"choice": queue[ptr - 1].get("content", ""), "action": ""})
            state.update({"choice_hold": True, "choice_log": choice_log})
            if DEBUG_MODE:
                print("[BEAT] choice hold set", file=sys.stderr)
    else:
        state.update({"beat_just_advanced": False, "turning_point_beat": False})
    # 転換点injectionフラグをリセット（次の転換点で再発火できるよう）
    state.update({"turning_point_injected": False})


AUTO_GM_ERROR_LIMIT = 3  # 自動プレイでGM応答エラーがこの回数続いたら終了する


def _build_user_msg(action: str, dice_result: dict | None) -> str:
    """userメッセージを構築する。ダイス結果を冒頭に置き、行動テキストをその後に。"""
    if not dice_result:
        return action

    outcome = "成功" if dice_result["success"] else "失敗"
    intensity = dice_result.get("intensity", "normal")
    reason = dice_result.get("reason", "判定")

    if dice_result["success"] and intensity == "decisive":
        inst = (
            "成功として、この行動の目的を十分に達成した具体的な結果を描写すること。"
            "成功を無効化・矮小化しない。"
        )
    elif dice_result["success"]:
        inst = (
            "成功として状況が一歩前進したとして描写すること。"
            "成功を無効化・矮小化しない。"
        )
    elif intensity == "severe":
        inst = (
            "明確な失敗として描写すること。目的は達成できない。"
            "次の行動で対処可能な小規模な障害を最大1つ発生させる。"
            "失敗を成功に近い描写にしてはならない。"
        )
    else:
        inst = (
            "失敗として行動が不成立に終わったとして描写すること。"
            "失敗した事実を明確にした上で、場面内に存在する別の対象・別のアプローチ・別の人物・音・光など、"
            "プレイヤーが次に取れる具体的な行動起点を少なくとも一つ描写に含めること。"
            "失敗を成功に近い描写にしてはならない。"
        )

    tag = (
        f"（判定結果: {reason} → {outcome}。"
        f"{inst}"
        f"判定結果を受けてから、その結果に整合する物語を構築すること。"
        f"判定結果を地の文に出力しないこと。）"
    )
    return f"{action}\n{tag}"


def _record_dice(h: list, dice_result: dict | None) -> None:
    """判定の記録を state.dice_log に残す（GMには出目・難易度を渡さないため、ログ確認用）。
    turn は gm_char_log と同じく user メッセージの通し番号（開始指示が1）。LLMには送らない。"""
    if not dice_result:
        return
    turn = sum(1 for m in h if m["role"] == "user")
    log = [e for e in state.get().get("dice_log", []) if e.get("turn") != turn]
    log.append({
        "turn": turn,
        "reason": dice_result.get("reason", ""),
        "difficulty": dice_result.get("difficulty"),
        "dice": dice_result.get("dice"),
        "success": dice_result.get("success"),
        "intensity": dice_result.get("intensity", "normal"),
    })
    state.update({"dice_log": log})




def check_ending(reply: str) -> bool:
    return ENDING_MARKER in _normalize_ending_marker(reply)

PLOT_MODE_LABELS_EN = {"strong": "Plot-guided, strong", "adaptive": "Plot-guided, adaptive", "off": "Plot-guided, free", "improv": "No plot, improv"}

PLOT_MODE_LABELS = {
    "1": ("strong", "プロット参照・強拘束"),
    "2": ("adaptive", "プロット参照・適応（逸脱を検出して現在地で物語を再構成）"),
    "3": ("off", "プロット参照・自由"),
    "4": ("improv", "プロットなし・即興"),
}

def ask_plot_mode() -> str:
    print()
    print(_lang.t("物語の軸:", "Story mode:"))
    print(_lang.t("  1. プロット参照・強拘束（プロット強制回収）★初めてならこれを推奨", "  1. Plot-guided, strong (the plot is always resolved) ★ Recommended for first-timers"))
    print(_lang.t("  2. プロット参照・適応（逸脱を検出して現在地で物語を再構成）", "  2. Plot-guided, adaptive (detects deviation and rebuilds the story from where you are)"))
    print(_lang.t("  3. プロット参照・自由（プロットに沿うよう誘導するが逸脱自由）", "  3. Plot-guided, free (nudges toward the plot, but you may deviate)"))
    print(_lang.t("  4. プロットなし・即興（GMが即興で物語を作る）", "  4. No plot, improv (the GM improvises the story)"))
    while True:
        choice = ask(_lang.t("選択 [1/2/3/4]: ", "Choose [1/2/3/4]: "))
        if choice in PLOT_MODE_LABELS:
            mode, label = PLOT_MODE_LABELS[choice]
            label = _lang.t(label, PLOT_MODE_LABELS_EN[mode])
            system_print(_lang.t(f"物語の軸: {label}", f"Story mode: {label}"))
            return mode
        system_print(_lang.t("1〜4のいずれかを入力してください。", "Please enter a number from 1 to 4."))

def ask_use_dice() -> bool:
    print()
    ans = ask(_lang.t("ダイス判定を使いますか？ [Y/n]: ", "Use dice checks? [Y/n]: "))
    use_dice = ans.lower() != "n"
    system_print(_lang.t(f"ダイス判定: {'使う' if use_dice else '使わない'}", f"Dice checks: {'on' if use_dice else 'off'}"))
    return use_dice

DIFFICULTY_LABELS_EN = {"easy": "Easy", "normal": "Normal", "hard": "Hard"}

DIFFICULTY_LABELS = {
    "1": ("easy", "易しい"),
    "2": ("normal", "標準"),
    "3": ("hard", "厳しい"),
}

def ask_difficulty() -> str:
    print()
    print(_lang.t("難易度:", "Difficulty:"))
    print(_lang.t("  1. 易しい", "  1. Easy"))
    print(_lang.t("  2. 標準（おすすめ）", "  2. Normal (recommended)"))
    print(_lang.t("  3. 厳しい", "  3. Hard"))
    while True:
        choice = ask(_lang.t("選択 [1/2/3]: ", "Choose [1/2/3]: "))
        if choice in DIFFICULTY_LABELS:
            preset, label = DIFFICULTY_LABELS[choice]
            label = _lang.t(label, DIFFICULTY_LABELS_EN[preset])
            system_print(_lang.t(f"難易度: {label}", f"Difficulty: {label}"))
            return preset
        system_print(_lang.t("1〜3のいずれかを入力してください。", "Please enter a number from 1 to 3."))

def ask_gm_character() -> str:
    """GMの一言コメントのあり/なしを番号入力で選択する。"""
    print()
    print(_lang.t("GMの一言コメント:", "GM one-line comments:"))
    print(_lang.t("  1. あり（シニカル）", "  1. On (cynical)"))
    print(_lang.t("  2. なし", "  2. Off"))
    while True:
        choice = ask(_lang.t("選択 [1-2]: ", "Choose [1-2]: "))
        if choice == "1":
            system_print(_lang.t("GMの一言: あり（シニカル）", "GM comments: on (cynical)"))
            return "cynical"
        elif choice == "2":
            system_print(_lang.t("GMの一言: なし", "GM comments: off"))
            return "none"
        system_print(_lang.t("1か2を入力してください。", "Please enter 1 or 2."))


def _is_off() -> bool:
    return state.get_plot_mode() == "off"


def _handle_gm_char_and_turning_point(action: str, h: list) -> None:
    """GMキャラクターのコメントと転換点による描写強化を処理する。
    - GMキャラクターが設定されており転換点と判定された場合：コメントを表示
    - 転換点かつturning_point_triggeredがFalseの場合：描写強化injectionをstateに記録
    この関数はcall_gm()の前に呼ぶ。
    """
    s = state.get()
    gm_character = s.get("gm_character", "none")

    # beatモード（strong/adaptive再生成後）での転換点検出: コード側で判定
    is_beat_mode = _is_strong() or (_is_adaptive() and s.get("adaptive_replotted", False))
    # off / improv / adaptive再生成前はLLMで判定
    # （offはビートをGMに注入しないため、ビート進行を転換点の根拠にできない）
    is_llm_judge = _is_off() or state.get_plot_mode() == "improv" or (_is_adaptive() and not s.get("adaptive_replotted", False))

    is_turning_point = False

    if is_beat_mode:
        # strong: 節目のビート（反転・中盤の失敗・クライマックス直前の選択）が進んだターンのみ
        # adaptive再生成後: 「中盤」のビートが進んだターンのみ
        is_turning_point = s.get("turning_point_beat", False)
    elif is_llm_judge:
        # off / improv / adaptive再生成前: 毎ターンLLMで判定
        is_turning_point = check_turning_point(h, action)
        if DEBUG_MODE and is_turning_point:
            print("[TURNING] turning point detected (llm judge)", file=sys.stderr)

    # GMキャラクターコメント（turning_pointの場合のみ）
    # 同じターンのやり直し（GM応答エラー後の再試行等）では一言を作り直さない
    _turn = sum(1 for m in h if m["role"] == "user")
    _already = any(e.get("turn") == _turn for e in s.get("gm_char_log", []))
    if is_turning_point and gm_character != "none" and not _already:
        comment = generate_gm_char_comment(action, h, gm_character, gm_char_log=s.get("gm_char_log", []), genre=s.get("genre", ""))
        if comment:
            gm_char_print(comment)
            if DEBUG_MODE:
                label = _lang.t(GM_CHAR_LABELS.get(gm_character, gm_character), gm_character)
                print(f"[GM_CHAR] {label}: {comment}", file=sys.stderr)
            # コメントをstateに蓄積（JSONログに残す）
            s = state.get()
            log = list(s.get("gm_char_log", []))
            log.append({
                "turn": sum(1 for m in h if m["role"] == "user"),
                "character": gm_character,
                "comment": comment,
            })
            state.update({"gm_char_log": log})

    # 転換点描写強化フラグをstateに記録
    if is_turning_point:
        state.update({"turning_point_triggered": True})
        if DEBUG_MODE:
            print("[TURNING] turning_point_triggered = True", file=sys.stderr)


def start_new_game() -> tuple[list, str, str, str]:
    _reset_session_log()
    while not (genre := ask(_lang.t("ジャンル: ", "Genre: ")).strip()):
        system_print(_lang.t("ジャンルを入力してください。", "Please enter a genre."))
    while not (title := ask(_lang.t("タイトル: ", "Title: ")).strip()):
        system_print(_lang.t("タイトルを入力してください。", "Please enter a title."))
    plot_mode = ask_plot_mode()
    use_dice = ask_use_dice()
    if use_dice:
        difficulty_preset = ask_difficulty()
        dice_mod.set_difficulty_preset(difficulty_preset)
    else:
        difficulty_preset = "normal"

    gm_character = ask_gm_character()

    if plot_mode == "improv":
        system_print(_lang.t("プロット生成なし", "No plot generated"))
        plot = {}
    else:
        plot = plot_mod.generate(genre, title)
        if not plot:
            # プロットなしでは strong/adaptive/off の仕組み（ビート・逸脱判定・終了誘導）が働かないため即興で続行する
            system_print(_lang.t("プロット生成に失敗したため、即興モードに切り替えます。", "Plot generation failed. Switching to improv mode."))
            plot_mode = "improv"

    state.init(genre, title, plot, plot_mode)
    state.update({"plot_gen": dict(plot_mod.LAST_GEN) if plot_mode != "improv" else {}})
    state.update({"use_dice": use_dice, "difficulty_preset": difficulty_preset,
                  "auto_play_mode": AUTO_PLAY_MODE or "manual",
                  "gm_character": gm_character})
    state.update({"model_id": get_loaded_model_id()})

    if plot_mode == "strong" and plot:
        queue = beat_mod.build_queue(plot)
        state.update({"beat_queue": queue, "beat_ptr": 0, "ending_suppressed": False, "ending_prompted": False})
        if DEBUG_MODE:
            print(f"[BEAT] queue built: {len(queue)} beats", file=sys.stderr)

    h = hist.new_history(plot, plot_mode, genre)
    start_msg = build_start_message(genre, title, plot)
    h = hist.add_user(h, start_msg)

    print()
    print(_lang.t(f"── 「{title}」 開始 ──", f"── \"{title}\" begins ──"))
    system_print(_lang.t("行き詰まったら /hint で行動候補を表示できます。", "If you get stuck, type /hint to see suggested actions."))
    print()

    _take_retry_snapshot(h)
    reply = call_gm(_build_api_messages(h))
    if reply == "[CONTEXT_LIMIT]":
        error_print(_lang.t("コンテキスト上限を超えました。LM Studio側のコンテキスト長の設定を見直してください。", "The context limit was exceeded. Check the context length setting in LM Studio."))
        reply = "[ERROR: context limit]"
    # 主人公名を表示（improvは開始シーンから抽出、他モードはプロットから取得）
    if not reply.startswith("[ERROR"):
        if plot_mode == "improv":
            improv_name = extract_protagonist_name(reply)
            if improv_name:
                print(_lang.t(f"あなたは{improv_name}として、この物語を紡ぎます。", f"You will tell this story as {improv_name}."))
                print()
        else:
            protagonist = plot.get("protagonist", {}) if plot else {}
            if protagonist.get("name"):
                print(_lang.t(f"あなたは{protagonist['name']}として、この物語を紡ぎます。", f"You will tell this story as {protagonist['name']}."))
                print()
    if reply.startswith("[ERROR"):
        error_print(_lang.t("応答生成に失敗しました。/retryで再試行できます。", "Response generation failed. You can try again with /retry."))
        # 自動プレイ時: エラー文字列がプレイヤーLLMに渡らないよう空文字にする
        initial_reply_for_player = ""
    else:
        h = hist.add_assistant(h, reply)
        _after_reply(reply)
        initial_reply_for_player = reply

    return h, genre, title, initial_reply_for_player

def _print_history(h: list) -> None:
    """履歴を順番に表示する。systemメッセージとダイス結果タグは除外。"""
    for m in h:
        if m["role"] == "system":
            continue
        content = m["content"]
        if m["role"] == "assistant":
            gm_print(content)
        elif m["role"] == "user":
            # ダイス結果タグ（判定結果: ...）を除いてプレイヤー行動のみ表示
            # タグ付きの場合、最初の行がプレイヤー入力
            action_line = content.split("\n")[0]
            # （ ...） で始まるシステム挿入メッセージは表示しない
            if not action_line.startswith("（"):
                print(_lang.t(f"\nあなたの行動: {action_line}", f"\nYour action: {action_line}"))

def _model_mismatch_message(saved_model: str | None, current_model: str | None) -> str | None:
    """セーブ作成時のモデルとロード中のモデルが違う場合の警告文。どちらか分からなければ警告しない。"""
    if saved_model and current_model and saved_model != current_model:
        return _lang.t(
            f"このセーブは {saved_model} で作成されました。現在ロード中のモデルは {current_model} です。そのまま再開します。",
            f"This save was created with {saved_model}. The currently loaded model is {current_model}. Resuming as-is.",
        )
    return None


def resume_game() -> tuple[list, str, str] | None:
    _reset_session_log()
    s, h = save_mod.load()
    if not s or not h:
        system_print(_lang.t("セーブデータが見つかりません。", "No save data found."))
        return None
    state.load_from(s)
    saved_model = s.get("model_id")
    current_model = get_loaded_model_id()
    state.update({"model_id": current_model})
    if s.get("lang") in ("ja", "en"):
        _lang.LANG = s["lang"]  # セーブした時の言語で続ける
    mismatch = _model_mismatch_message(saved_model, current_model)
    if mismatch:
        system_print(mismatch)
    plot = s.get("plot", {})
    plot_mode = s.get("plot_mode", "off")
    dice_mod.set_difficulty_preset(s.get("difficulty_preset", "normal"))

    # 旧セーブにbeat_queueがない場合は再構築
    if plot_mode == "strong" and plot and not s.get("beat_queue"):
        queue = beat_mod.build_queue(plot)
        state.update({"beat_queue": queue, "beat_ptr": 0, "ending_suppressed": False, "ending_prompted": False})
        if DEBUG_MODE:
            print(f"[BEAT] queue rebuilt on load: {len(queue)} beats", file=sys.stderr)
    title = s.get("title", "")
    genre = s.get("genre", "")
    h = hist.rebuild_system(h, plot, plot_mode, genre)
    # adaptive再生成後のセーブは、再生成後のシステムプロンプトで組み直す
    new_plot = s.get("adaptive_new_plot")
    if plot_mode == "adaptive" and s.get("adaptive_replotted", False) and new_plot:
        new_sys_prompt = build_adaptive_replot_system_prompt(new_plot, s.get("adaptive_new_genre", genre))
        h = [{"role": "system", "content": new_sys_prompt}] + [m for m in h if m["role"] != "system"]
    system_print(_lang.t(f"ロード完了: 「{title}」　履歴を表示します...", f"Loaded: \"{title}\". Showing the history..."))
    print()

    _print_history(h)

    return h, genre, title

# セッションログ（JSON）の保存先。1セッション中は同じファイルに上書きする
_session_log_path: str | None = None


def _reset_session_log() -> None:
    """新しいセッション（新規開始・ロード・バッチの各回）で保存先をリセットする。"""
    global _session_log_path
    _session_log_path = None


def _autosave_debug_log(h: list, title: str) -> None:
    """--debug の手動プレイ時: 1行動ごとにセッションログを上書き保存する。"""
    if DEBUG_MODE and not AUTO_PLAY_MODE:
        save_session_json(h, title, quiet=True)


def _session_log_filename(title: str, play_mode: str, timestamp: str, commit_hash: str, model_id: str | None) -> str:
    """セッションログのファイル名を組み立てる。モデルIDが取れていればタイトルの直後に入れる
    （ログを選ぶ時にファイル名だけでモデルを判別できるように）。使えない文字はタイトルと同じ規則で置換する。"""
    import re as _re
    safe_title = _re.sub(r'[\\/:*?"<>|\s]', "_", title).strip("_") or "session"
    if model_id:
        safe_model = _re.sub(r'[\\/:*?"<>|\s]', "_", model_id).strip("_")[:60].strip("_")
        if safe_model:
            return f"{safe_title}_{safe_model}_{play_mode}_{timestamp}_{commit_hash}.json"
    return f"{safe_title}_{play_mode}_{timestamp}_{commit_hash}.json"


def save_session_json(h: list, title: str, quiet: bool = False) -> None:
    """セッション全体をJSONで保存する。同一セッション中は同じファイルに上書きする。
    quiet=True のときは、保存先が決まった後の保存メッセージを出さない。"""
    global _session_log_path
    import subprocess as _sp
    import os as _os
    play_mode = state.get().get("auto_play_mode", "manual")
    try:
        commit_hash = _sp.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_os.path.dirname(_os.path.abspath(__file__)),
            stderr=_sp.DEVNULL, text=True
        ).strip()
    except Exception:
        try:
            _ver_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "VERSION")
            with open(_ver_path, encoding="utf-8") as _vf:
                commit_hash = _vf.read().strip()
        except Exception:
            commit_hash = "unknown"
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    first_save = _session_log_path is None
    if first_save:
        _logs_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "logs")
        _os.makedirs(_logs_dir, exist_ok=True)
        _session_log_path = _os.path.join(_logs_dir, _session_log_filename(title, play_mode, timestamp, commit_hash, state.get().get("model_id")))
    filename = _session_log_path
    data = {
        "state": state.get(),
        "history": h,
    }
    save_mod.atomic_write_json(filename, data)
    if quiet and not first_save:
        return
    if quiet:
        system_print(_lang.t(f"セッションログを1行動ごとに上書き保存します: {filename}", f"The session log will be overwritten after every action: {filename}"))
    else:
        system_print(_lang.t(f"セッションを保存しました: {filename}", f"Session saved: {filename}"))

def handle_ending(h: list) -> tuple[list, bool]:
    """エンディング後の選択を処理する。戻り値は (履歴, 終了するか)。"""
    system_print(_lang.t("エンディングを迎えました。お疲れさまでした。", "The story has reached its ending. Thank you for playing."))
    if AUTO_PLAY_MODE:
        end_reason = "ending"
        state.update({"end_reason": end_reason})
        # 自動プレイ時はエピローグを自動生成して終了
        h = hist.add_user(h, _build_epilogue_prompt())
        reply = call_gm(_epilogue_api_messages(h))
        if reply.startswith("[ERROR") or reply == "[CONTEXT_LIMIT]":
            error_print(_lang.t("エピローグの生成に失敗しました。", "Failed to generate the epilogue."))
            h.pop()
        else:
            h = hist.add_assistant(h, reply)
        return h, True
    print(_lang.t("  1. 終了する", "  1. Quit"))
    print(_lang.t("  2. エピローグを生成する", "  2. Generate an epilogue"))
    while True:
        ans = ask(_lang.t("選択 [1/2]: ", "Choose [1/2]: "))
        if ans == "1":
            return h, True
        if ans == "2":
            h = hist.add_user(h, _build_epilogue_prompt())
            reply = call_gm(_epilogue_api_messages(h))
            if reply.startswith("[ERROR") or reply == "[CONTEXT_LIMIT]":
                error_print(_lang.t("エピローグの生成に失敗しました。", "Failed to generate the epilogue."))
                h.pop()
            else:
                h = hist.add_assistant(h, reply)
            return h, True
        system_print(_lang.t("1か2を入力してください。", "Please enter 1 or 2."))

# /retry 用: GMへのメッセージ組み立て直前の状態（state + システムプロンプト）
# _build_api_messages() / _after_reply() は状態を書き換えるため、/retry ではこの時点に戻してから組み立て直す
_retry_snapshot: dict | None = None

def _take_retry_snapshot(h: list) -> None:
    global _retry_snapshot
    sys_msg = next((m["content"] for m in h if m["role"] == "system"), None)
    _retry_snapshot = {"state": copy.deepcopy(state.get()), "system": sys_msg}

def _restore_retry_snapshot(h: list) -> bool:
    """スナップショットがあれば state とシステムプロンプトを復元して True を返す。"""
    if _retry_snapshot is None:
        return False
    state.load_from(copy.deepcopy(_retry_snapshot["state"]))
    if _retry_snapshot["system"] is not None:
        for i, m in enumerate(h):
            if m["role"] == "system":
                h[i] = {"role": "system", "content": _retry_snapshot["system"]}
                break
    return True

def _clear_retry_snapshot() -> None:
    global _retry_snapshot
    _retry_snapshot = None

def push_user(h: list, content: str, replace_pending: bool) -> list:
    """userメッセージを追加する。replace_pending=Trueなら、エラーで未応答のまま
    残っている直前のuserメッセージを置き換える（放棄された行動として扱う）。
    ただし物語の開始指示（最初のuserメッセージ）は置き換えずに残す。"""
    if replace_pending and h and h[-1]["role"] == "user":
        first_user_idx = next(i for i, m in enumerate(h) if m["role"] == "user")
        if len(h) - 1 != first_user_idx:
            h.pop()
    return hist.add_user(h, content)

def _recent_titles(limit: int = 10) -> list[str]:
    """logs/ の新しい順に、今の言語のセッションのタイトルを最大 limit 件返す（バッチのタイトルの偏り対策）"""
    import os as _os
    import glob as _glob
    d = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "logs")
    titles: list[str] = []
    for p in sorted(_glob.glob(_os.path.join(d, "*.json")), key=_os.path.getmtime, reverse=True):
        try:
            with open(p, encoding="utf-8") as f:
                st = json.load(f).get("state") or {}
        except Exception:
            continue
        t = (st.get("title") or "").strip()
        if t and st.get("lang", "ja") == _lang.LANG and t not in titles:
            titles.append(t)
            if len(titles) >= limit:
                break
    return titles


def _pick_batch_genre() -> str:
    """バッチ用ジャンルキューから次のジャンルを取り出す。空になったら再シャッフル。"""
    global _batch_genre_queue
    if not _batch_genre_queue:
        _genres = BATCH_GENRES_EN if _lang.is_en() else BATCH_GENRES
        _batch_genre_queue = random.sample(_genres, len(_genres))
    return _batch_genre_queue.pop(0)


def run_single_session(plot_mode: str) -> None:
    """バッチモード用: 1セッションを実行してセーブして終了する。
    plot_mode: あらかじめ選択済みの物語の軸。
    """
    global AUTO_PLAY_MODE, DEBUG_MODE

    _reset_session_log()
    # ジャンルをリストから選択し、タイトルのみLLMに生成させる
    genre = _pick_batch_genre()
    result = generate_genre_title(genre, avoid=_recent_titles())
    if "error" in result:
        error_print(_lang.t(f"タイトル生成に失敗しました: {result['error']}", f"Title generation failed: {result['error']}"))
        return
    title = result.get("title", "").strip()
    if not title:
        error_print(_lang.t(f"タイトルが空です: {result}", f"The title is empty: {result}"))
        return

    system_print(_lang.t(f"ジャンル: {genre} / タイトル: 「{title}」", f"Genre: {genre} / Title: \"{title}\""))

    # バッチ用ダイス設定を適用
    dice_mod.set_difficulty_preset(BATCH_DIFFICULTY)
    difficulty_preset = BATCH_DIFFICULTY

    if plot_mode == "improv":
        system_print(_lang.t("プロット生成なし", "No plot generated"))
        plot = {}
    else:
        plot = plot_mod.generate(genre, title)
        if not plot:
            # プロットなしでは strong/adaptive/off の仕組み（ビート・逸脱判定・終了誘導）が働かないため即興で続行する
            system_print(_lang.t("プロット生成に失敗したため、即興モードに切り替えます。", "Plot generation failed. Switching to improv mode."))
            plot_mode = "improv"

    state.init(genre, title, plot, plot_mode)
    state.update({"plot_gen": dict(plot_mod.LAST_GEN) if plot_mode != "improv" else {}})
    state.update({"use_dice": BATCH_USE_DICE, "difficulty_preset": difficulty_preset,
                  "auto_play_mode": AUTO_PLAY_MODE or "manual",
                  "gm_character": BATCH_GM_CHARACTER})
    state.update({"model_id": get_loaded_model_id()})

    if plot_mode == "strong" and plot:
        queue = beat_mod.build_queue(plot)
        state.update({"beat_queue": queue, "beat_ptr": 0, "ending_suppressed": False, "ending_prompted": False})
        if DEBUG_MODE:
            print(f"[BEAT] queue built: {len(queue)} beats", file=sys.stderr)

    h = hist.new_history(plot, plot_mode, genre)
    start_msg = build_start_message(genre, title, plot)
    h = hist.add_user(h, start_msg)

    print()
    print(_lang.t(f"── 「{title}」 開始 ──", f"── \"{title}\" begins ──"))
    protagonist = plot.get("protagonist", {}) if plot else {}
    if protagonist.get("name"):
        name = protagonist["name"]
        print(_lang.t(f"あなたは{name}として、この物語を紡ぎます。", f"You will tell this story as {name}."))
        print()

    reply = call_gm(_build_api_messages(h))
    if reply == "[CONTEXT_LIMIT]" or reply.startswith("[ERROR"):
        error_print(_lang.t("初回応答生成に失敗しました。このセッションをスキップします。", "The first response failed. Skipping this session."))
        return
    h = hist.add_assistant(h, reply)
    _after_reply(reply)
    last_gm_reply = reply

    auto_play_turn = 0
    AUTO_PLAY_MAX_TURNS = 40
    gm_error_streak = 0  # GM応答エラーの連続回数（上限で打ち切り、ターン上限を無駄に消費しない）

    while True:
        auto_play_turn += 1
        if auto_play_turn > AUTO_PLAY_MAX_TURNS:
            state.update({"end_reason": "turn_limit"})
            system_print(_lang.t(f"自動プレイのターン上限（{AUTO_PLAY_MAX_TURNS}ターン）に達しました。終了します。", f"Reached the auto-play turn limit ({AUTO_PLAY_MAX_TURNS} turns). Ending."))
            save_session_json(h, title)
            break

        if not last_gm_reply:
            action = ""
        else:
            if _is_strong() and state.get().get("ending_prompted", False) and \
                    state.get().get("post_prompt_count", 0) >= 3:
                action = "（物語を終わらせてください）"
                print(_lang.t(f"\nあなたの行動: {action} [システム強制]", f"\nYour action: {action} [forced by system]"))
            else:
                sys_prompt = PLAYER_SYSTEM_NORMAL if AUTO_PLAY_MODE == "normal" else PLAYER_SYSTEM_DEVIATE
                _plot = state.get().get("plot", {})
                _protagonist = _plot.get("protagonist", {}) if _plot else {}
                _pname = _protagonist.get("name", "") if _protagonist else ""
                if _pname:
                    sys_prompt = f"あなたが操作する主人公の名前は「{_pname}」です。他のキャラクターを操作しないこと。\n" + sys_prompt
                recent_actions = _get_recent_player_actions(h, n=5)
                # DEVIATEモードでは「繰り返し禁止の参考」を渡さない（行動抑制を避けるため）
                _ra = None if AUTO_PLAY_MODE == "deviate" else recent_actions
                action = chat_player(last_gm_reply, sys_prompt, _ra)
                if action.startswith("[ERROR"):
                    error_print(_lang.t(f"プレイヤーLLMエラー: {action}", f"Player LLM error: {action}"))
                    state.update({"end_reason": "player_error"})
                    save_session_json(h, title)
                    break
                print(_lang.t(f"\nあなたの行動: {action}", f"\nYour action: {action}"))

        if not action:
            continue

        is_forced_ending = action.startswith("（物語を終わらせてください）")
        dice_result = dice_mod.judge(action, h) if (state.get().get("use_dice", True) and not is_forced_ending) else None
        if dice_result and dice_result.get("error"):
            error_print(_lang.t("ダイス判定に失敗しました。判定なしで続行します。", "The dice check failed. Continuing without a check."))
            dice_result = None
        elif dice_result:
            dice_mod.display_result(dice_result)
        user_msg = _build_user_msg(action, dice_result)
        h = hist.add_user(h, user_msg)
        _record_dice(h, dice_result)

        # GMキャラクターコメント + 転換点フラグ設定
        _handle_gm_char_and_turning_point(action, h)

        reply = call_gm(_build_api_messages(h))
        if reply == "[CONTEXT_LIMIT]":
            system_print(_lang.t("コンテキスト上限に達し続行不可能の為、物語をここで終了します。", "The context limit was reached and the story cannot continue. Ending the story here."))
            state.update({"end_reason": "context_limit"})
            save_session_json(h, title)
            break
        if reply.startswith("[ERROR"):
            error_print(_lang.t("応答生成に失敗しました。スキップして続行します。", "Response generation failed. Skipping and continuing."))
            h.pop()
            gm_error_streak += 1
            if gm_error_streak >= AUTO_GM_ERROR_LIMIT:
                system_print(_lang.t(f"GMの応答生成が{AUTO_GM_ERROR_LIMIT}回続けて失敗したため終了します。", f"GM response generation failed {AUTO_GM_ERROR_LIMIT} times in a row. Ending."))
                state.update({"end_reason": "api_error"})
                save_session_json(h, title)
                break
            continue

        gm_error_streak = 0
        h = hist.add_assistant(h, reply)
        last_gm_reply = reply
        _after_reply(reply)

        if check_ending(reply):
            _use_beat_suppression = _is_strong() or (_is_adaptive() and state.get().get("adaptive_replotted", False))
            if _use_beat_suppression and not state.get().get("ending_suppressed", False):
                s = state.get()
                queue = s.get("beat_queue", [])
                ptr = s.get("beat_ptr", 0)
                queue, ptr, suppressed = beat_mod.handle_ending_suppression(queue, ptr)
                if suppressed:
                    state.update({"beat_queue": queue, "beat_ptr": ptr, "ending_suppressed": True})
                    cleaned_reply = h[-1]["content"].replace(ENDING_MARKER, "").strip()
                    h[-1] = {"role": "assistant", "content": cleaned_reply}
                    last_gm_reply = cleaned_reply
                    continue

            h, _ = handle_ending(h)
            save_session_json(h, title)
            break


def main():
    global AUTO_PLAY_MODE, DEBUG_MODE, BATCH_COUNT
    # 表示・出力の言語: --lang ja|en（指定がなければ起動直後に選ぶ。--help より先に解釈する）
    if "--lang" in sys.argv:
        _i = sys.argv.index("--lang")
        if _i + 1 < len(sys.argv) and sys.argv[_i + 1] in ("ja", "en"):
            _lang.LANG = sys.argv[_i + 1]
    if "--help" in sys.argv or "-h" in sys.argv:
        print(_lang.t("使い方: python main.py [オプション]", "Usage: python main.py [options]"))
        print()
        print(_lang.t("オプション:", "Options:"))
        print(_lang.t("  --normal         自動プレイ（通常）", "  --normal         Auto-play (normal)"))
        print(_lang.t("  --deviate        自動プレイ（逸脱）", "  --deviate        Auto-play (deviating)"))
        print(_lang.t("  --batch N        N回バッチ実行（--normal または --deviate と併用）", "  --batch N        Run N sessions in a batch (use with --normal or --deviate)"))
        print(_lang.t("  --lang ja|en     表示と出力の言語を指定（起動時の言語選択を飛ばす）", "  --lang ja|en     Set the language (skips the language prompt at startup)"))
        print(_lang.t("  --debug          デバッグ出力を有効化（stderrに出力）", "  --debug          Enable debug output (to stderr)"))
        print(_lang.t("  --help, -h       このヘルプを表示", "  --help, -h       Show this help"))
        sys.exit(0)

    if "--normal" in sys.argv:
        AUTO_PLAY_MODE = "normal"
    elif "--deviate" in sys.argv:
        AUTO_PLAY_MODE = "deviate"

    # --batch N の解析
    if "--batch" in sys.argv:
        idx = sys.argv.index("--batch")
        if idx + 1 < len(sys.argv):
            try:
                BATCH_COUNT = int(sys.argv[idx + 1])
            except ValueError:
                print(_lang.t("--batch の引数は整数で指定してください。", "The argument to --batch must be an integer."))
                sys.exit(1)
        else:
            print(_lang.t("--batch の後に回数を指定してください。例: --batch 5", "Specify a count after --batch. Example: --batch 5"))
            sys.exit(1)

    # 自動プレイ時は常にデバッグ有効
    if AUTO_PLAY_MODE or "--debug" in sys.argv:
        DEBUG_MODE = True
        beat_mod.DEBUG_MODE = True
        plot_mod.DEBUG_MODE = True

    # 表示言語：--lang の指定がなければ起動直後に選ぶ
    if "--lang" not in sys.argv:
        _lang.ask_language()

    print()
    print("╔══════════════════════════════════════════╗")
    print(_lang.t("║  ナラティブインタラクト (LM Studio版)    ║", "║  Narrative Interact (LM Studio edition)  ║"))
    print("╚══════════════════════════════════════════╝")
    if AUTO_PLAY_MODE:
        print(_lang.t(f"[自動プレイモード: {'通常' if AUTO_PLAY_MODE == 'normal' else '逸脱'}]", f"[Auto-play mode: {'normal' if AUTO_PLAY_MODE == 'normal' else 'deviating'}]"))
    if BATCH_COUNT > 0:
        print(_lang.t(f"[バッチモード: {BATCH_COUNT}回実行]", f"[Batch mode: {BATCH_COUNT} runs]"))
    print()
    print(_lang.t("コマンド一覧は /help または /h", "Type /help or /h for a list of commands"))
    print()

    # バッチモード
    if BATCH_COUNT > 0:
        if not AUTO_PLAY_MODE:
            print(_lang.t("--batch は --normal または --deviate と併用してください。", "Use --batch together with --normal or --deviate."))
            sys.exit(1)
        plot_mode = ask_plot_mode()
        print()
        # ダイス設定を1回だけ手入力
        global BATCH_USE_DICE, BATCH_DIFFICULTY, BATCH_GM_CHARACTER
        BATCH_USE_DICE = ask_use_dice()
        if BATCH_USE_DICE:
            BATCH_DIFFICULTY = ask_difficulty()
            dice_mod.set_difficulty_preset(BATCH_DIFFICULTY)
        BATCH_GM_CHARACTER = ask_gm_character()
        print()
        for i in range(BATCH_COUNT):
            print(_lang.t(f"═══ バッチ {i+1}/{BATCH_COUNT} ═══", f"═══ Batch {i+1}/{BATCH_COUNT} ═══"))
            run_single_session(plot_mode)
            print()
        system_print(_lang.t(f"バッチ実行完了: {BATCH_COUNT}回", f"Batch complete: {BATCH_COUNT} runs"))
        return

    h, genre, title = None, "", ""

    if save_mod.exists():
        if AUTO_PLAY_MODE:
            save_mod.delete()
            system_print(_lang.t("自動プレイモード：セーブデータを削除して新規開始します。", "Auto-play mode: deleting the save data and starting a new game."))
        else:
            s, _ = save_mod.load()
            saved_title = s.get("title", "") if s else ""
            system_print(_lang.t(f"セーブデータが見つかりました:「{saved_title}」", f"Save data found: \"{saved_title}\""))
            print(_lang.t("  1. 続きから始める", "  1. Continue"))
            print(_lang.t("  2. 削除して新しく始める", "  2. Delete it and start a new game"))
            while True:
                ans = ask(_lang.t("選択 [1/2]: ", "Choose [1/2]: "))
                if ans == "1":
                    result = resume_game()
                    if result:
                        h, genre, title = result
                        initial_reply = ""
                    break
                elif ans == "2":
                    save_mod.delete()
                    system_print(_lang.t("セーブデータを削除しました。", "Save data deleted."))
                    break
                system_print(_lang.t("1か2を入力してください。", "Please enter 1 or 2."))

    if h is None:
        h, genre, title, initial_reply = start_new_game()
        # 自動プレイでは /retry できないため、初回生成に失敗したら即終了する（バッチと同じ扱い）
        if AUTO_PLAY_MODE and initial_reply == "":
            state.update({"end_reason": "initial_error"})
            error_print(_lang.t("初回応答生成に失敗しました。終了します。", "The first response failed. Exiting."))
            return
        # 初回生成が失敗した場合（空文字）はpending_failedをTrueに
        pending_failed = (initial_reply == "")
        _autosave_debug_log(h, title)
    else:
        initial_reply = ""
        # 末尾がuser（応答失敗のままセーブ）なら保留中として扱う
        pending_failed = bool(h) and h[-1]["role"] == "user"

    last_gm_reply = initial_reply  # 自動プレイ用: 最後のGM応答（初回含む）
    auto_play_turn = 0  # 自動プレイのターンカウンタ
    AUTO_PLAY_MAX_TURNS = 40  # 自動プレイの最大ターン数
    gm_error_streak = 0  # 自動プレイ時のGM応答エラーの連続回数

    while True:
        if AUTO_PLAY_MODE:
            # ターン上限チェック
            auto_play_turn += 1
            if auto_play_turn > AUTO_PLAY_MAX_TURNS:
                state.update({"end_reason": "turn_limit"})
                system_print(_lang.t(f"自動プレイのターン上限（{AUTO_PLAY_MAX_TURNS}ターン）に達しました。終了します。", f"Reached the auto-play turn limit ({AUTO_PLAY_MAX_TURNS} turns). Ending."))
                if DEBUG_MODE:
                    save_session_json(h, title)
                break
            if not last_gm_reply:
                action = ""
            else:
                # ending_prompted後、一定ターンでプレイヤー入力を強制終了に切り替え
                if _is_strong() and state.get().get("ending_prompted", False) and \
                        state.get().get("post_prompt_count", 0) >= 3:
                    action = "（物語を終わらせてください）"
                    print(_lang.t(f"\nあなたの行動: {action} [システム強制]", f"\nYour action: {action} [forced by system]"))
                else:
                    sys_prompt = PLAYER_SYSTEM_NORMAL if AUTO_PLAY_MODE == "normal" else PLAYER_SYSTEM_DEVIATE
                    # 主人公名をsys_promptに付加（キャラ誤操作防止）
                    _plot = state.get().get("plot", {})
                    _protagonist = _plot.get("protagonist", {}) if _plot else {}
                    _pname = _protagonist.get("name", "") if _protagonist else ""
                    if _pname:
                        sys_prompt = f"あなたが操作する主人公の名前は「{_pname}」です。他のキャラクターを操作しないこと。\n" + sys_prompt
                    recent_actions = _get_recent_player_actions(h, n=5)
                    # DEVIATEモードでは「繰り返し禁止の参考」を渡さない（行動抑制を避けるため）
                    _ra = None if AUTO_PLAY_MODE == "deviate" else recent_actions
                    action = chat_player(last_gm_reply, sys_prompt, _ra)
                    if action.startswith("[ERROR"):
                        error_print(_lang.t(f"プレイヤーLLMエラー: {action}", f"Player LLM error: {action}"))
                        state.update({"end_reason": "player_error"})
                        save_session_json(h, title)
                        break
                    print(_lang.t(f"\nあなたの行動: {action}", f"\nYour action: {action}"))
        else:
            action = ask(_lang.t("\nあなたの行動: ", "\nYour action: "))

        if not action:
            continue

        if action in ("/help", "/h"):
            show_help()
            continue

        if action == "/quit":
            print(_lang.t("終了します。", "Exiting."))
            break

        if action == "/save":
            save_mod.save(state.get(), h)
            continue

        if action == "/load":
            result = resume_game()
            if result:
                h, genre, title = result
                # 末尾がuser（応答失敗のままセーブ）なら保留中として扱う
                pending_failed = bool(h) and h[-1]["role"] == "user"
                _clear_retry_snapshot()
                _autosave_debug_log(h, title)
            continue

        if action in ("/retry", "/r"):
            # 直前がassistantなら削除して再生成。直前がuser（エラーで未応答）なら
            # そのuserメッセージをそのまま再利用する。
            retrying_assistant = h and h[-1]["role"] == "assistant"
            if retrying_assistant:
                h.pop()
            # 直前ターンの組み立て前の状態に戻す（エンディング促進カウント・逸脱カウント・
            # ビート進行・転換点フラグ・adaptive再生成を含む）。元のターンと同じ条件で再生成する。
            restored = _restore_retry_snapshot(h)
            if retrying_assistant and not restored:
                # スナップショットがない場合（ロード直後など）のフォールバック
                # strong / adaptive再生成後: 直前の_after_reply()でptrが進んでいた場合のみ1つ戻す
                # （キャラクター未登場でptrが進まなかったターンを戻すと、前のビートを誤って未完了に戻してしまう）
                s = state.get()
                _beat_ctrl = _is_strong() or (_is_adaptive() and s.get("adaptive_replotted", False))
                if _beat_ctrl and s.get("beat_just_advanced", False):
                    ptr = s.get("beat_ptr", 0)
                    if ptr > 0:
                        new_ptr = ptr - 1
                        # 戻した位置のdoneをFalseに戻す
                        queue = s.get("beat_queue", [])
                        if new_ptr < len(queue) and queue[new_ptr]["done"]:
                            queue[new_ptr] = dict(queue[new_ptr])
                            queue[new_ptr]["done"] = False
                        state.update({"beat_ptr": new_ptr, "beat_queue": queue})
            reply = call_gm(_build_api_messages(h), display=False)
            _tp = state.get().get("turning_point_injected", False)
            if reply == "[CONTEXT_LIMIT]":
                system_print(_lang.t("コンテキスト上限に達し続行不可能の為、物語をここで終了します。", "The context limit was reached and the story cannot continue. Ending the story here."))
                state.update({"end_reason": "context_limit"})
                save_mod.save(state.get(), h)
                break
            if reply.startswith("[ERROR"):
                error_print(_lang.t("応答生成に失敗しました。/retryで再試行できます。", "Response generation failed. You can try again with /retry."))
                pending_failed = True
                continue
            pending_failed = False
            h = hist.add_assistant(h, reply)
            _after_reply(reply)
            suppressed = False
            if check_ending(reply):
                _use_beat_suppression = _is_strong() or (_is_adaptive() and state.get().get("adaptive_replotted", False))
                if _use_beat_suppression and not state.get().get("ending_suppressed", False):
                    s = state.get()
                    queue = s.get("beat_queue", [])
                    ptr = s.get("beat_ptr", 0)
                    queue, ptr, suppressed = beat_mod.handle_ending_suppression(queue, ptr)
                    if suppressed:
                        state.update({"beat_queue": queue, "beat_ptr": ptr, "ending_suppressed": True})
                        cleaned_reply = h[-1]["content"].replace(ENDING_MARKER, "").strip()
                        h[-1] = {"role": "assistant", "content": cleaned_reply}
                        last_gm_reply = cleaned_reply
            # 早出し抑止の判定後に表示する（抑止した場合はマーカーを除いた本文を表示）
            _show_gm_reply(h[-1]["content"] if suppressed else reply, _tp)
            _autosave_debug_log(h, title)
            if suppressed:
                continue
            if check_ending(reply):
                h, quit_ = handle_ending(h)
                if AUTO_PLAY_MODE or DEBUG_MODE:
                    save_session_json(h, title)
                if quit_:
                    break
            continue

        if action.startswith("/") and action not in COMMANDS:
            system_print(_lang.t(f"コマンドにありません: {action}　/help で一覧を確認できます。", f"Unknown command: {action}. Type /help for the list."))
            continue


        if action == "/hint":
            hint_base = hist.build_for_api(h)
            # 最後がuserメッセージ（エラーで未応答）の場合は重複を避けるため削除してから追加
            if hint_base and hint_base[-1]["role"] == "user":
                hint_base = hint_base[:-1]
            # 最後がassistantでない場合（空履歴等）はhintが出せないのでスキップ
            if not hint_base or hint_base[-1]["role"] != "assistant":
                system_print(_lang.t("ヒントを表示するには最初のGM描写が必要です。", "A hint needs the first GM description first."))
                continue
            hint_msg = hint_base + [{
                "role": "user",
                "content": "今の状況でプレイヤーが取れる行動を3〜4つ提案してください。形式：各行を「・」で始め、行動を10〜20字で簡潔に記述する。説明や補足は不要。"
            }]
            hint_reply = call_gm(hint_msg)
            if hint_reply == "[CONTEXT_LIMIT]":
                system_print(_lang.t("コンテキスト上限に達したため、ヒントを生成できません。", "The context limit was reached, so a hint cannot be generated."))
            elif hint_reply.startswith("[ERROR"):
                error_print(_lang.t("ヒントの生成に失敗しました。もう一度 /hint を試してください。", "Hint generation failed. Please try /hint again."))
            continue

        # ダイス判定（use_diceがTrueの場合のみ。システム強制終了アクションは除外）
        is_forced_ending = action.startswith("（物語を終わらせてください）")
        dice_result = dice_mod.judge(action, h) if (state.get().get("use_dice", True) and not is_forced_ending) else None
        if dice_result and dice_result.get("error"):
            error_print(_lang.t("ダイス判定に失敗しました（APIエラーまたはJSON解析失敗）。判定なしで続行します。", "The dice check failed (API error or JSON parse failure). Continuing without a check."))
            dice_result = None
        elif dice_result:
            dice_mod.display_result(dice_result)
        user_msg = _build_user_msg(action, dice_result)
        h = push_user(h, user_msg, pending_failed)
        _record_dice(h, dice_result)

        # GMキャラクターコメント + 転換点フラグ設定
        _handle_gm_char_and_turning_point(action, h)

        _take_retry_snapshot(h)
        reply = call_gm(_build_api_messages(h), display=False)
        _tp = state.get().get("turning_point_injected", False)

        if reply == "[CONTEXT_LIMIT]":
            system_print(_lang.t("コンテキスト上限に達し続行不可能の為、物語をここで終了します。", "The context limit was reached and the story cannot continue. Ending the story here."))
            state.update({"end_reason": "context_limit"})
            save_mod.save(state.get(), h)
            if AUTO_PLAY_MODE or DEBUG_MODE:
                save_session_json(h, title)
            break

        if reply.startswith("[ERROR"):
            error_print(_lang.t("応答生成に失敗しました。/retryで再試行できます。", "Response generation failed. You can try again with /retry."))
            # userメッセージ（ダイス結果込み）は保持したまま続行。
            # /retryで再利用でき、別の行動を入力した場合は置き換えられる。
            pending_failed = True
            if AUTO_PLAY_MODE:
                gm_error_streak += 1
                if gm_error_streak >= AUTO_GM_ERROR_LIMIT:
                    system_print(_lang.t(f"GMの応答生成が{AUTO_GM_ERROR_LIMIT}回続けて失敗したため終了します。", f"GM response generation failed {AUTO_GM_ERROR_LIMIT} times in a row. Ending."))
                    state.update({"end_reason": "api_error"})
                    save_mod.save(state.get(), h)
                    save_session_json(h, title)
                    break
            continue

        gm_error_streak = 0
        pending_failed = False
        h = hist.add_assistant(h, reply)
        last_gm_reply = reply
        _after_reply(reply)

        suppressed = False
        if check_ending(reply):
            # strong / adaptive再生成後のエンディング早出し抑止
            _use_beat_suppression = _is_strong() or (_is_adaptive() and state.get().get("adaptive_replotted", False))
            if _use_beat_suppression and not state.get().get("ending_suppressed", False):
                s = state.get()
                queue = s.get("beat_queue", [])
                ptr = s.get("beat_ptr", 0)
                queue, ptr, suppressed = beat_mod.handle_ending_suppression(queue, ptr)
                if suppressed:
                    state.update({"beat_queue": queue, "beat_ptr": ptr, "ending_suppressed": True})
                    # エンディングマーカーを除いて続行
                    cleaned_reply = h[-1]["content"].replace(ENDING_MARKER, "").strip()
                    h[-1] = {"role": "assistant", "content": cleaned_reply}
                    last_gm_reply = cleaned_reply  # プレイヤーLLMにマーカーが渡らないよう更新

        # 早出し抑止の判定後に表示する（抑止した場合はマーカーを除いた本文を表示）
        _show_gm_reply(h[-1]["content"] if suppressed else reply, _tp)
        _autosave_debug_log(h, title)
        if suppressed:
            continue

        if check_ending(reply):
            h, quit_ = handle_ending(h)
            if AUTO_PLAY_MODE or DEBUG_MODE:
                save_session_json(h, title)
            if quit_:
                break

if __name__ == "__main__":
    main()
