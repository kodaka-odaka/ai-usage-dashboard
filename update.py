#!/usr/bin/env python3
"""AI使用量ダッシュボードの集計スクリプト。

- Claude Code のローカル記録（~/.claude/projects）を読む
- Codex のローカル記録（~/.codex/sessions）を読む
- ChatGPT / claude.ai のエクスポートzipを import_dirs から探して読む
- 日別の「数字だけ」をこのPCの分として docs/data/pcs/<PCのID>.json に書き出す
- 全PCの分を足して docs/data/usage.json（ページが読むファイル）を作り、変化があれば git push する

複数のPCで動かすときは、PCごとに自分のファイルだけを書き、push の前に他のPCの分を pull して足し直す。
会話の中身・タイトル・フォルダ名は state/（gitに上げない）にも docs/ にも保存しない。
"""
import datetime as dt
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import traceback
import zipfile
from collections import defaultdict
from pathlib import Path

try:
    from compression import zstd  # Python 3.14 以降
except ImportError:
    try:
        from backports import zstd
    except ImportError:
        zstd = None

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
DATA_DIR = ROOT / "docs" / "data"
OUT = DATA_DIR / "usage.json"
PCS_DIR = DATA_DIR / "pcs"
LOCAL_CFG = ROOT / "config.local.json"  # PCごとの設定（gitに上げない）
RESTORE = ROOT / "restore.json"  # 集計から消えてしまった分を、公開データの履歴から戻すための数字
LOG = STATE / "update.log"
GAP_MINUTES = 5  # やりとりの間がこれより空いたら「休憩」とみなす
STATE_VERSION = 2  # 発言ごとに持ち、引き継ぎでコピーされた発言を二重に数えない版
CODEX_STATE_VERSION = 1
CHAT_STATE_VERSION = 2  # 時間も数えるようにした版


# ---------- 小物 ----------
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def save_json(path, obj, indent=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def log(msg):
    STATE.mkdir(exist_ok=True)
    if LOG.exists() and LOG.stat().st_size > 1_000_000:
        LOG.replace(LOG.with_suffix(".old.log"))
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    if sys.stdout:
        try:
            print(line)
        except (OSError, UnicodeEncodeError):
            pass


def parse_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def local_date(t):
    return t.astimezone().date().isoformat()


def expand(p):
    p = Path(os.path.expanduser(p))
    return p if p.is_absolute() else ROOT / p


def load_config(argv):
    """config.json（全PC共通）に config.local.json（このPCだけ）を重ねる。

    config.local.json には PCのID と表示名を入れる。IDは最初の実行で決めて以後変えない。
    --pc-name 名前 で表示名を付け直せる（ページに出るので、個人名などは避ける）。
    """
    cfg = load_json(ROOT / "config.json", None)
    local = load_json(LOCAL_CFG, {})
    dirty = False
    if not local.get("pc_id"):
        seed = f"{socket.gethostname()}|{os.environ.get('USERNAME') or os.environ.get('USER') or ''}"
        local["pc_id"] = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
        dirty = True
    if "--pc-name" in argv:
        i = argv.index("--pc-name")
        if i + 1 < len(argv) and argv[i + 1].strip():
            local["pc_name"] = argv[i + 1].strip()
            dirty = True
    if not local.get("pc_name"):
        local["pc_name"] = "PC-" + local["pc_id"][:4]
        dirty = True
    if dirty:
        save_json(LOCAL_CFG, local, indent=2)
    for k, v in local.items():
        if k not in ("pc_id", "pc_name"):
            cfg[k] = v  # claude_code_dir や import_dirs をPCごとに変えたいとき
    return cfg, {"pc_id": local["pc_id"], "pc_name": local["pc_name"]}


# ---------- 料金 ----------
class Prices:
    def __init__(self, data):
        self.mult = data["default_multipliers"]
        self.fast = data.get("fast_multiplier", 2.0)
        self.models = data["models"]
        self._keys = sorted(self.models, key=len, reverse=True)

    def get(self, model):
        """モデル名に合う料金。日付つきID（claude-haiku-4-5-20251001 など）は先頭一致で探す。"""
        key = model if model in self.models else next((k for k in self._keys if model.startswith(k + "-")), None)
        if key is None:
            return None
        p = dict(self.models[key])
        p.setdefault("cache_write_5m", p["input"] * self.mult["cache_write_5m"])
        p.setdefault("cache_write_1h", p["input"] * self.mult["cache_write_1h"])
        p.setdefault("cache_read", p["input"] * self.mult["cache_read"])
        return p


def active_minutes(times):
    """時刻の列から、間が GAP_MINUTES 以内の時間だけを日ごとに足す（{日付: 分}）"""
    out = defaultdict(float)
    times = sorted(times)
    for a, b in zip(times, times[1:]):
        gap = (b - a).total_seconds()
        if gap <= GAP_MINUTES * 60:
            out[local_date(a)] += gap / 60
    return out


# ---------- Claude Code ----------
SKIP_PREFIXES = ("[Request interrupted", "<local-command", "<bash-stdout", "<bash-stderr")


def is_human_prompt(entry, msg):
    """自分が打った依頼か（ツール結果・自動挿入・サブエージェントへの指示を除く）"""
    if entry.get("isMeta") or entry.get("isSidechain"):
        return False
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    elif isinstance(content, str):
        text = content
    else:
        return False
    return not text.lstrip().startswith(SKIP_PREFIXES)


def ts_date(ts):
    return dt.datetime.fromtimestamp(ts).date().isoformat()


def read_cc_file(path):
    """Claude Code の記録1ファイル分を、発言ごとの最小限の数字にして返す（中身は残さない）。

    会話を引き継ぐと、それまでの発言が新しいファイルにそのままコピーされる（uuid も時刻も同じ）。
    ファイルごとに合計すると二重になるので、発言単位で返し、collect_claude_code で重複を除いて足す。
    """
    msgs = []   # [uuid, 時刻（秒）, 自分の依頼なら1]
    usage = {}  # 応答のキー: [時刻, モデル, 出力, 入力, キャッシュ読込, キャッシュ書込5分, 同1時間, fastなら1]
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            typ = d.get("type")
            if typ not in ("user", "assistant"):
                continue
            t = parse_ts(d.get("timestamp"))
            if t is None:
                continue
            ts = round(t.timestamp(), 3)
            uid = d.get("uuid") or f"{path.name}#{n}"
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            if typ == "assistant" and isinstance(msg.get("usage"), dict):
                # ストリーミングで同じ応答が複数行に分かれるので、id+requestId で1つにまとめる
                key = f"{msg.get('id') or uid}|{d.get('requestId')}"
                u = msg["usage"]
                out = u.get("output_tokens") or 0
                prev = usage.get(key)
                if prev is None or out >= prev[2]:
                    cc = u.get("cache_creation") or {}
                    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
                    if w5 is None and w1 is None:
                        w5, w1 = u.get("cache_creation_input_tokens") or 0, 0
                    usage[key] = [prev[0] if prev else ts, msg.get("model") or "", out,
                                  u.get("input_tokens") or 0, u.get("cache_read_input_tokens") or 0,
                                  w5 or 0, w1 or 0, 1 if u.get("speed") == "fast" else 0]
            prompt = 1 if typ == "user" and is_human_prompt(d, msg) else 0
            msgs.append([uid, ts, prompt])
    msgs.sort(key=lambda m: m[1])
    return {"msgs": msgs, "usage": usage}


def keep_counted(old, new):
    """記録が前に読んだときより短くなっていたら、なくなった発言を前の分から補う（一度数えた分を減らさない）。

    同じ会話の記録ファイルが短く書き直されることがあり、読み直した結果で置きかえると過去の日の時間が消える。
    同じ時刻の発言が残っていれば、番号だけが変わったとみなして補わない（二重に数えないため）。
    """
    uids = {m[0] for m in new["msgs"]}
    times = {m[1] for m in new["msgs"]}
    lost = [m for m in old["msgs"] if m[0] not in uids and m[1] not in times]
    usage = dict(old["usage"])
    for key, u in new["usage"].items():
        if key not in usage or u[2] >= usage[key][2]:
            usage[key] = u
    return {"msgs": sorted(lost + new["msgs"], key=lambda m: m[1]), "usage": usage}, len(lost)


def collect_claude_code(cfg, prices):
    base = expand(cfg["claude_code_dir"])
    state_path = STATE / "claude_code.json"
    state = load_json(state_path, {})
    # 版1はファイルごとの日別合計だけを持っていた。残っているファイルは読み直し、消えたファイルの分は合計のまま使う
    files = state.get("files", {}) if state.get("version") in (1, STATE_VERSION) else {}
    changed = shrunk = 0
    if base.exists():
        for f in base.glob("**/*.jsonl"):
            rel = f.relative_to(base).as_posix()
            st = f.stat()
            sig = f"{st.st_size}:{int(st.st_mtime)}"
            ent = files.get(rel)
            if ent and ent.get("sig") == sig and "msgs" in ent:
                continue
            new = read_cc_file(f)
            if ent and "msgs" in ent:
                new, lost = keep_counted(ent, new)
                if lost:
                    shrunk += 1
            files[rel] = {"sig": sig, **new}
            changed += 1
    # 消えたファイル（Claude Codeは古い記録を自動削除する）の分も残しておく
    save_json(state_path, {"version": STATE_VERSION, "files": files})

    daily = defaultdict(lambda: defaultdict(float))
    unpriced = set()
    seen_msgs, seen_pairs, usage = set(), set(), {}
    dup = 0

    def started(item):
        msgs = item[1].get("msgs") or [[None, 0, 0]]
        return (msgs[0][1], item[0])

    # 古い会話から順に足す。引き継ぎでコピーされた発言は、元の会話の分として1回だけ数える
    for rel, ent in sorted(files.items(), key=started):
        if "msgs" not in ent:  # 版1の合計だけが残っている、もう消えたファイル
            unpriced.update(ent.get("unpriced", []))
            for day, vals in ent.get("days", {}).items():
                for k, v in vals.items():
                    daily[day][k] += v
            continue
        sub = "/subagents/" in rel
        msgs = ent["msgs"]
        new_days = set()
        for uid, ts, prompt in msgs:
            if uid in seen_msgs:
                dup += 1
                continue
            seen_msgs.add(uid)
            new_days.add(ts_date(ts))
            if prompt and not sub:
                daily[ts_date(ts)]["cc_prompts"] += 1
        if not sub:
            # 稼働時間：間が GAP_MINUTES 以内のやりとりだけ足す（サブエージェントは並行なので数えない）
            for (ua, ta, _), (ub, tb, _) in zip(msgs, msgs[1:]):
                if tb - ta <= GAP_MINUTES * 60 and (ua, ub) not in seen_pairs:
                    seen_pairs.add((ua, ub))
                    daily[ts_date(ta)]["cc_minutes"] += (tb - ta) / 60
            for day in new_days:
                daily[day]["cc_sessions"] += 1
        for key, u in ent["usage"].items():
            if key not in usage or u[2] > usage[key][2]:
                usage[key] = u

    for ts, model, out, inp, rd, w5, w1, fast in usage.values():
        if not model or model.startswith("<"):  # <synthetic> など
            continue
        day = daily[ts_date(ts)]
        day["cc_input"] += inp
        day["cc_output"] += out
        day["cc_cache_write"] += w5 + w1
        day["cc_cache_read"] += rd
        day["cc_responses"] += 1
        p = prices.get(model)
        if p is None:
            unpriced.add(model)
            continue
        mult = prices.fast if fast else 1.0
        day["cc_cost_usd"] += mult * (
            inp * p["input"] + out * p["output"] + w5 * p["cache_write_5m"]
            + w1 * p["cache_write_1h"] + rd * p["cache_read"]
        ) / 1_000_000
    log(f"Claude Code: {len(files)}ファイル（更新 {changed}、二重になっていて数えなかった発言 {dup}）")
    if shrunk:
        log(f"Claude Code: 記録が前より短くなっていたファイル {shrunk}（前に数えた分は残した）")
    return daily, sorted(unpriced)


# ---------- Codex ----------
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
CODEX_READ_ERRORS = (OSError, EOFError) + ((zstd.ZstdError,) if zstd else ())


def summarize_codex_file(path):
    """Codex の記録1ファイル分（1ファイル＝1スレッド）。

    最初の session_meta の source が {"subagent": …}（自動レビューや分担用のエージェント）のファイルは、
    親のスレッドと並行して動くので、トークンだけ数えて時間と依頼回数は数えない。
    """
    days = defaultdict(lambda: defaultdict(float))
    source = None
    times, prompts, legacy_prompts = [], [], []
    usage_by_id = {}
    totals = []  # token_usage_record がない古い版の記録用：token_count の累計
    opener = zstd.open if path.suffix == ".zst" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = parse_ts(d.get("timestamp"))
            if t is None:
                continue
            typ = d.get("type")
            p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
            if typ == "session_meta":
                if source is None:
                    source = p.get("source") or ""
                continue
            times.append(t)
            if typ == "token_usage_record" and isinstance(p.get("usage"), dict):
                usage_by_id[p.get("response_id") or len(usage_by_id)] = (t, p["usage"])
            elif typ == "event_msg":
                kind = p.get("type")
                if kind == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
                    prompts.append(t)
                elif kind == "user_message":  # 古い版の記録
                    legacy_prompts.append(t)
                elif kind == "token_count":
                    total = (p.get("info") or {}).get("total_token_usage")
                    if isinstance(total, dict):
                        totals.append((t, total))

    usages = list(usage_by_id.values())
    if not usages:  # 古い版：累計が増えた分を、その時刻の日に入れる
        prev = {}
        for t, total in totals:
            delta = {k: (total.get(k) or 0) - (prev.get(k) or 0) for k in TOKEN_KEYS}
            if any(v < 0 for v in delta.values()):  # 累計が戻った（数え直し）
                usages.append((t, total))
            elif any(v > 0 for v in delta.values()):
                usages.append((t, delta))
            prev = total
    for t, u in usages:
        day = days[local_date(t)]
        inp = u.get("input_tokens") or 0
        cached = u.get("cached_input_tokens") or 0
        write = u.get("cache_write_input_tokens") or 0
        day["codex_input"] += max(0, inp - cached - write)  # input_tokens はキャッシュ分を含むので引く
        day["codex_cache_read"] += cached
        day["codex_cache_write"] += write
        day["codex_output"] += u.get("output_tokens") or 0
        day["codex_responses"] += 1

    if times and not (isinstance(source, dict) and "subagent" in source):
        for t in prompts or legacy_prompts:
            days[local_date(t)]["codex_prompts"] += 1
        for day, minutes in active_minutes(times).items():
            days[day]["codex_minutes"] += minutes
        for day in {local_date(t) for t in times}:
            days[day]["codex_sessions"] = 1

    return {"days": {k: dict(v) for k, v in days.items()}}


def collect_codex(cfg):
    base = expand(cfg.get("codex_dir", "~/.codex"))
    state_path = STATE / "codex.json"
    state = load_json(state_path, {})
    if state.get("version") != CODEX_STATE_VERSION:
        state = {"version": CODEX_STATE_VERSION, "files": {}}
    files = state["files"]
    changed = skipped = unreadable = 0
    # 移動・圧縮の前後で同じセッションを二重に数えない。両方あれば追記される非圧縮版を優先。
    paths = {}
    for sub in ("sessions", "archived_sessions"):
        folder = base / sub
        for f in folder.rglob("*.jsonl*"):
            if f.name.endswith(".jsonl"):
                paths[f.name] = f
            elif f.name.endswith(".jsonl.zst"):
                paths.setdefault(f.stem, f)
    for name, f in paths.items():
        if f.suffix == ".zst" and zstd is None:
            skipped += 1
            continue
        old = files.get(name, {})
        try:
            st = f.stat()
            sig = f"{f.suffix}:{st.st_size}:{st.st_mtime_ns}"
            if old.get("sig") == sig:
                continue
            new = summarize_codex_file(f)
        except CODEX_READ_ERRORS:  # 圧縮・移動の途中など。今回の数字は置き換えず、次回読み直す
            unreadable += 1
            continue
        # 記録が前より短くなった日も、前の数字を残す
        for day, vals in old.get("days", {}).items():
            cur = new["days"].setdefault(day, {})
            for k, v in vals.items():
                cur[k] = max(cur.get(k, 0), v)
        files[name] = {"sig": sig, **new}
        changed += 1
    if skipped:
        log(f"Codex: 圧縮記録 {skipped}件の読み取りをスキップ。python -m pip install backports.zstd で対応できます")
    if unreadable:
        log(f"Codex: 読めなかった記録 {unreadable}件は次回再試行")
    save_json(state_path, state)  # 消えたファイルの集計も残しておく

    daily = defaultdict(lambda: defaultdict(float))
    for ent in files.values():
        for day, vals in ent["days"].items():
            for k, v in vals.items():
                daily[day][k] += v
    log(f"Codex: {len(files)}ファイル（更新 {changed}）")
    return daily


# ---------- チャットのエクスポート ----------
CONV_FILE = re.compile(r"(^|/)conversations[^/]*\.json$")


def conv_days(prompt_times, all_times):
    """{日付: {"msgs": 自分のメッセージ数, "minutes": やりとりの時間}}"""
    days = defaultdict(lambda: {"msgs": 0, "minutes": 0.0})
    for t in prompt_times:
        days[local_date(t)]["msgs"] += 1
    for day, minutes in active_minutes(all_times).items():
        days[day]["minutes"] += minutes
    return {d: {"msgs": v["msgs"], "minutes": round(v["minutes"], 2)} for d, v in days.items()}


def parse_export(data):
    """conversations.json を読み、(種類, {会話ID: {日付: {msgs, minutes}}}) を返す"""
    if not isinstance(data, list) or not data:
        return None, {}
    sample = next((c for c in data if isinstance(c, dict)), {})
    convs = {}
    if "mapping" in sample:  # ChatGPT
        for conv in data:
            cid = conv.get("id") or conv.get("conversation_id")
            prompts, times = [], []
            for node in (conv.get("mapping") or {}).values():
                m = (node or {}).get("message") or {}
                role = (m.get("author") or {}).get("role")
                t = parse_ts(m.get("create_time"))
                if not t or role not in ("user", "assistant", "tool"):
                    continue
                times.append(t)
                end = parse_ts(m.get("update_time"))
                if end and end > t:
                    times.append(end)
                if (role == "user"
                        and not (m.get("metadata") or {}).get("is_visually_hidden_from_conversation")
                        and (m.get("content") or {}).get("content_type") != "user_editable_context"):
                    prompts.append(t)
            if cid and times:
                convs[cid] = conv_days(prompts, times)
        return "chatgpt", convs
    if "chat_messages" in sample:  # claude.ai
        for conv in data:
            cid = conv.get("uuid")
            prompts, times = [], []
            for m in conv.get("chat_messages") or []:
                t = parse_ts(m.get("created_at"))
                if not t:
                    continue
                times.append(t)
                end = parse_ts(m.get("updated_at"))
                if end and end > t:
                    times.append(end)  # 返答を書き終えた時刻
                if m.get("sender") == "human":
                    prompts.append(t)
            if cid and times:
                convs[cid] = conv_days(prompts, times)
        return "claude_chat", convs
    return None, {}


def collect_exports(cfg):
    state_path = STATE / "chat_exports.json"
    state = load_json(state_path, {})
    if state.get("version") != CHAT_STATE_VERSION:
        state = {"version": CHAT_STATE_VERSION, "seen": {}, "chatgpt": {}, "claude_chat": {}, "imported_at": {}}
    zips = []
    for d in cfg.get("import_dirs", []):
        base = expand(d)
        if base.exists():
            zips += [z for z in base.glob("*.zip") if z.is_file()]
    for z in sorted(zips, key=lambda p: p.stat().st_mtime):
        st = z.stat()
        sig = f"{z.resolve()}|{st.st_size}|{int(st.st_mtime)}"
        if sig in state["seen"]:
            continue
        found = None
        try:
            with zipfile.ZipFile(z) as zf:
                for name in (n for n in zf.namelist() if CONV_FILE.search(n)):
                    with zf.open(name) as fh:
                        kind, convs = parse_export(json.load(fh))
                    if not kind:
                        continue
                    found = kind
                    store = state[kind]
                    for cid, days in convs.items():  # 同じ会話は日ごとに大きい方を残す（古いzipが混ざっても減らない）
                        cur = store.setdefault(cid, {})
                        for day, v in days.items():
                            old = cur.get(day, {"msgs": 0, "minutes": 0})
                            cur[day] = {k: max(old[k], v[k]) for k in ("msgs", "minutes")}
            if found:
                state["imported_at"][found] = dt.datetime.now().astimezone().isoformat(timespec="minutes")
                log(f"取り込み: {z.name} → {found}")
        except (zipfile.BadZipFile, OSError, ValueError) as e:
            log(f"読めないzipをスキップ: {z.name} ({e.__class__.__name__})")
        state["seen"][sig] = found
    save_json(state_path, state)

    daily = defaultdict(lambda: defaultdict(float))
    info = {}
    for kind in ("chatgpt", "claude_chat"):
        dates = []
        for days in state[kind].values():
            for day, v in days.items():
                daily[day][f"{kind}_msgs"] += v["msgs"]
                daily[day][f"{kind}_minutes"] += v["minutes"]
                dates.append(day)
        info[kind] = {"until": max(dates) if dates else None, "imported_at": state["imported_at"].get(kind)}
    return daily, info


# ---------- 書き出し ----------
FIELDS = ["cc_prompts", "cc_sessions", "cc_minutes", "cc_responses", "cc_input", "cc_output",
          "cc_cache_write", "cc_cache_read", "cc_cost_usd",
          "codex_prompts", "codex_sessions", "codex_minutes", "codex_responses", "codex_input", "codex_output",
          "codex_cache_write", "codex_cache_read",
          "claude_chat_msgs", "claude_chat_minutes", "chatgpt_msgs", "chatgpt_minutes"]
MINUTE_FIELDS = {"cc_minutes", "codex_minutes", "claude_chat_minutes", "chatgpt_minutes"}
PC_PREFIXES = ("cc_", "codex_")  # PCごとに別の記録なので、全PCの分を足すもの
CHAT_KINDS = ("claude_chat", "chatgpt")


def round_field(f, v):
    return round(v, 4) if f == "cc_cost_usd" else round(v, 1) if f in MINUTE_FIELDS else int(round(v))


def build_pc_file(me, cc_daily, unpriced, codex_daily, chat_daily, chat_info):
    """このPCの分（0でない数字だけ、日付ごと）"""
    daily = {}
    for src in (cc_daily, codex_daily, chat_daily):
        for day, vals in src.items():
            for f in FIELDS:
                v = round_field(f, vals.get(f, 0))
                if v:
                    daily.setdefault(day, {})[f] = v
    cc_dates = [d for d, v in cc_daily.items() if v.get("cc_responses")]
    codex_dates = [d for d, v in codex_daily.items()
                   if v.get("codex_responses") or v.get("codex_prompts") or v.get("codex_minutes")]
    return {
        "pc_id": me["pc_id"],
        "pc_name": me["pc_name"],
        "claude_code": {"from": min(cc_dates) if cc_dates else None, "until": max(cc_dates) if cc_dates else None,
                        "unpriced_models": unpriced},
        "codex": {"from": min(codex_dates) if codex_dates else None,
                  "until": max(codex_dates) if codex_dates else None},
        **{k: chat_info.get(k) for k in CHAT_KINDS},
        "daily": dict(sorted(daily.items())),
    }


def restored_daily(pc):
    """PC1台分の日別の数字に、restore.json の分を戻したもの。

    at_least: 1日が終わったあとの数字が分かっている日。これより小さければこの数字にする
    add:      その日の途中で消えた分。そのまま足す
    """
    fix = load_json(RESTORE, {}).get(pc.get("pc_id")) or {}
    daily = {day: dict(vals) for day, vals in pc["daily"].items()}
    for day, vals in fix.get("at_least", {}).items():
        cur = daily.setdefault(day, {})
        for f, v in vals.items():
            cur[f] = max(cur.get(f, 0), v)
    for day, vals in fix.get("add", {}).items():
        cur = daily.setdefault(day, {})
        for f, v in vals.items():
            cur[f] = cur.get(f, 0) + v
    return daily


def merge_pcs(cfg, prices_data):
    """docs/data/pcs/ にある全PCの分を足して、ページが読む形にする。

    Claude Code・Codex はPCごとに別の記録なので足す。チャットのエクスポートはアカウント全体の写しなので、
    2台で同じzipを取り込んでも二重にならないよう、日ごとに大きい方を使う。
    """
    pcs = []
    for p in sorted(PCS_DIR.glob("*.json")):
        try:
            pcs.append(load_json(p, None))
        except ValueError:
            log(f"読めないPCファイルをスキップ: {p.name}")
    pcs = [pc for pc in pcs if isinstance(pc, dict) and isinstance(pc.get("daily"), dict)]

    merged = defaultdict(lambda: defaultdict(float))
    for pc in pcs:
        for day, vals in restored_daily(pc).items():
            for f, v in vals.items():
                if f not in FIELDS:
                    continue
                if f.startswith(PC_PREFIXES):
                    merged[day][f] += v
                else:
                    merged[day][f] = max(merged[day][f], v)

    today = dt.date.today()
    rows = []
    if merged:
        day = dt.date.fromisoformat(min(merged))
        while day <= today:
            vals = merged.get(day.isoformat(), {})
            rows.append({"date": day.isoformat(), **{f: round_field(f, vals.get(f, 0)) for f in FIELDS}})
            day += dt.timedelta(days=1)

    def pick(values, fn):
        values = [v for v in values if v]
        return fn(values) if values else None

    ccs = [pc.get("claude_code") or {} for pc in pcs]
    sources = {"claude_code": {
        "from": pick([c.get("from") for c in ccs], min),
        "until": pick([c.get("until") for c in ccs], max),
        "unpriced_models": sorted({m for c in ccs for m in c.get("unpriced_models") or []}),
    }}
    cxs = [pc.get("codex") or {} for pc in pcs]
    sources["codex"] = {"from": pick([c.get("from") for c in cxs], min),
                        "until": pick([c.get("until") for c in cxs], max)}
    for kind in CHAT_KINDS:
        infos = [pc.get(kind) or {} for pc in pcs]
        until = pick([i.get("until") for i in infos], max)
        sources[kind] = {"until": until, "imported_at": pick([i.get("imported_at") for i in infos], max)}

    def pc_info(pc):
        cc, cx = pc.get("claude_code") or {}, pc.get("codex") or {}
        last = pc["daily"].get(cx.get("until"), {})
        return {
            "name": pc.get("pc_name") or "PC",
            "cc_from": cc.get("from"), "cc_until": cc.get("until"),
            "codex_from": cx.get("from"), "codex_until": cx.get("until"),
            "codex_last_minutes": last.get("codex_minutes", 0),
            "updated_at": pc.get("updated_at"),
        }

    return {
        "plans": cfg["plans"],
        "usd_jpy": cfg["usd_jpy"],
        "prices_checked_at": prices_data.get("checked_at"),
        "gap_minutes": GAP_MINUTES,
        "sources": sources,
        "pcs": sorted(map(pc_info, pcs), key=lambda x: x["name"]),
        "daily": rows,
    }


def write_if_changed(path, obj):
    """updated_at 以外が変わったときだけ書き直す（10分ごとの空コミットを避ける）。変わったら True"""
    old = load_json(path, {}) if path.exists() else {}
    old_body = {k: v for k, v in old.items() if k != "updated_at"}
    if old_body == json.loads(json.dumps(obj)):
        return False
    obj = {**obj, "updated_at": dt.datetime.now().astimezone().isoformat(timespec="minutes")}
    save_json(path, obj, indent=None)
    return True


def regenerate(cfg, prices_data):
    out = merge_pcs(cfg, prices_data)
    changed = write_if_changed(OUT, out)
    if changed:
        log(f"usage.json を更新（{len(out['daily'])}日分・PC {len(out['pcs'])}台）")
    return changed


# ---------- GitHub への反映 ----------
def git(*args):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=flags)


class SyncError(RuntimeError):
    """同期の失敗をログとタスクの終了コードに反映する。"""


def checked_git(*args, ok=(0,)):
    r = git(*args)
    if r.returncode not in ok:
        detail = (r.stderr or r.stdout).strip()[:400]
        raise SyncError(f"git {args[0]} 失敗 ({r.returncode}): {detail}")
    return r


def other_changes(paths):
    """自動生成する2ファイル以外は、ステージ済みの変更も含めて触れない。"""
    status = checked_git("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=no")
    return any(line[3:] not in paths for line in status.stdout.split("\0") if line)


def commit_data(paths):
    # add が失敗したときに、空のステージを「変更なし」と取り違えない。
    checked_git("add", "--", *paths)
    diff = checked_git("diff", "--cached", "--quiet", "--", *paths, ok=(0, 1))
    if diff.returncode == 1:
        checked_git("commit", "-q", "-m", f"data: {dt.datetime.now():%Y-%m-%d %H:%M}", "--", *paths)


def publish(cfg, prices_data, mine):
    """自分の分をコミット → 他のPCの分を pull → 足し直して push。

    usage.json は全PCが書くので、pull でぶつかったら一旦どちらかを残し（.gitattributes の
    merge=keepours）、すぐ pcs/ から作り直す。自分の pcs/<ID>.json は自分しか書かないのでぶつからない。
    """
    if not (ROOT / ".git").exists() or not checked_git("remote").stdout.strip():
        return "GitHub未接続のためpushなし"
    git_dir = Path(checked_git("rev-parse", "--absolute-git-dir").stdout.strip())
    if any((git_dir / name).exists() for name in
           ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")):
        raise SyncError("Gitの操作が進行中のため同期を見送り")
    paths = [p.relative_to(ROOT).as_posix() for p in (mine, OUT)]
    if other_changes(paths):
        return "集計対象外のファイルに未コミットの変更があるため、同期は次回に見送り"
    commit_data(paths)
    for _ in range(3):
        r = git("-c", "merge.keepours.driver=true", "pull", "--rebase", "-q")
        if r.returncode != 0:
            if any((git_dir / name).exists() for name in ("rebase-merge", "rebase-apply")):
                checked_git("rebase", "--abort")
            raise SyncError("pull失敗: " + (r.stderr or r.stdout).strip()[:300])
        regenerate(cfg, prices_data)
        commit_data(paths)
        if checked_git("rev-list", "--count", "@{u}..HEAD").stdout.strip() == "0":
            return "変化なし"
        r = git("push", "-q")
        if r.returncode == 0:
            return "push済み"
        # 同じタイミングで他のPCが push していた → もう一度 pull から
    raise SyncError("push失敗: " + r.stderr.strip()[:300])


def main():
    cfg, me = load_config(sys.argv)
    prices_data = load_json(ROOT / "prices.json", None)
    prices = Prices(prices_data)
    cc_daily, unpriced = collect_claude_code(cfg, prices)
    codex_daily = collect_codex(cfg)
    chat_daily, chat_info = collect_exports(cfg)

    mine = PCS_DIR / f"{me['pc_id']}.json"
    if write_if_changed(mine, build_pc_file(me, cc_daily, unpriced, codex_daily, chat_daily, chat_info)):
        log(f"このPC（{me['pc_name']}）の分を更新")
    else:
        log(f"このPC（{me['pc_name']}）の分は変化なし")
    regenerate(cfg, prices_data)
    if unpriced:
        log(f"料金表にないモデル（API換算に含めていない）: {', '.join(unpriced)}")
    if cfg.get("git_push", True) and "--no-push" not in sys.argv:
        log(publish(cfg, prices_data, mine))


if __name__ == "__main__":
    try:
        main()
    except SyncError as e:
        log(f"同期エラー: {e}")
        sys.exit(1)
    except Exception:
        log("エラー:\n" + traceback.format_exc())
        sys.exit(1)
