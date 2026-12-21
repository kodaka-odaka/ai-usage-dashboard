#!/usr/bin/env python3
"""AI使用量ダッシュボードの集計スクリプト。

- Claude Code のローカル記録（~/.claude/projects）を読む
- ChatGPT / claude.ai のエクスポートzipを import_dirs から探して読む
- 日別の「数字だけ」を docs/data/usage.json に書き出し、変化があれば git push する

会話の中身・タイトル・フォルダ名は state/（gitに上げない）にも docs/ にも保存しない。
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys
import traceback
import zipfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
OUT = ROOT / "docs" / "data" / "usage.json"
LOG = STATE / "update.log"
GAP_MINUTES = 5  # やりとりの間がこれより空いたら「休憩」とみなす
STATE_VERSION = 1
CHAT_STATE_VERSION = 2  # 時間も数えるようにした版


# ---------- 小物 ----------
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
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


def summarize_cc_file(path, is_subagent, prices):
    days = defaultdict(lambda: defaultdict(float))
    usage_by_key = {}
    times = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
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
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            if typ == "assistant" and isinstance(msg.get("usage"), dict):
                # ストリーミングで同じ応答が複数行に分かれるので、id+requestId で1つにまとめる
                key = (msg.get("id") or d.get("uuid"), d.get("requestId"))
                out = msg["usage"].get("output_tokens") or 0
                prev = usage_by_key.get(key)
                if prev is None or out >= prev[2]:
                    usage_by_key[key] = (prev[0] if prev else t, msg.get("model") or "", out, msg["usage"])
            elif typ == "user" and not is_subagent and is_human_prompt(d, msg):
                days[local_date(t)]["cc_prompts"] += 1
            times.append(t)

    unpriced = set()
    for t, model, out, u in usage_by_key.values():
        if not model or model.startswith("<"):  # <synthetic> など
            continue
        day = days[local_date(t)]
        cc = u.get("cache_creation") or {}
        w5 = cc.get("ephemeral_5m_input_tokens")
        w1 = cc.get("ephemeral_1h_input_tokens")
        if w5 is None and w1 is None:
            w5, w1 = u.get("cache_creation_input_tokens") or 0, 0
        w5, w1 = w5 or 0, w1 or 0
        inp = u.get("input_tokens") or 0
        rd = u.get("cache_read_input_tokens") or 0
        day["cc_input"] += inp
        day["cc_output"] += out
        day["cc_cache_write"] += w5 + w1
        day["cc_cache_read"] += rd
        day["cc_responses"] += 1
        p = prices.get(model)
        if p is None:
            unpriced.add(model)
            continue
        mult = prices.fast if u.get("speed") == "fast" else 1.0
        day["cc_cost_usd"] += mult * (
            inp * p["input"] + out * p["output"] + w5 * p["cache_write_5m"]
            + w1 * p["cache_write_1h"] + rd * p["cache_read"]
        ) / 1_000_000

    if not is_subagent and times:
        # 稼働時間：間が GAP_MINUTES 以内のやりとりだけ足す（サブエージェントは並行なので数えない）
        for day, minutes in active_minutes(times).items():
            days[day]["cc_minutes"] += minutes
        for day in {local_date(t) for t in times}:
            days[day]["cc_sessions"] = 1

    return {"days": {k: dict(v) for k, v in days.items()}, "unpriced": sorted(unpriced)}


def collect_claude_code(cfg, prices):
    base = expand(cfg["claude_code_dir"])
    state_path = STATE / "claude_code.json"
    state = load_json(state_path, {})
    if state.get("version") != STATE_VERSION:
        state = {"version": STATE_VERSION, "files": {}}
    files = state["files"]
    changed = 0
    if base.exists():
        for f in base.glob("**/*.jsonl"):
            rel = f.relative_to(base).as_posix()
            st = f.stat()
            sig = f"{st.st_size}:{int(st.st_mtime)}"
            if files.get(rel, {}).get("sig") == sig:
                continue
            files[rel] = {"sig": sig, **summarize_cc_file(f, "/subagents/" in rel, prices)}
            changed += 1
    # 消えたファイル（Claude Codeは古い記録を自動削除する）の集計は残しておく
    save_json(state_path, state)

    daily = defaultdict(lambda: defaultdict(float))
    unpriced = set()
    for ent in files.values():
        unpriced.update(ent.get("unpriced", []))
        for day, vals in ent["days"].items():
            for k, v in vals.items():
                daily[day][k] += v
    log(f"Claude Code: {len(files)}ファイル（更新 {changed}）")
    return daily, sorted(unpriced)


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
          "claude_chat_msgs", "claude_chat_minutes", "chatgpt_msgs", "chatgpt_minutes"]
MINUTE_FIELDS = {"cc_minutes", "claude_chat_minutes", "chatgpt_minutes"}


def build_output(cfg, cc_daily, unpriced, chat_daily, chat_info, prices_data):
    merged = defaultdict(dict)
    for src in (cc_daily, chat_daily):
        for day, vals in src.items():
            merged[day].update(vals)
    today = dt.date.today()
    rows = []
    if merged:
        day = dt.date.fromisoformat(min(merged))
        while day <= today:
            vals = merged.get(day.isoformat(), {})
            row = {"date": day.isoformat()}
            for f in FIELDS:
                v = vals.get(f, 0)
                row[f] = round(v, 4) if f == "cc_cost_usd" else round(v, 1) if f in MINUTE_FIELDS else int(round(v))
            rows.append(row)
            day += dt.timedelta(days=1)
    cc_dates = [d for d, v in cc_daily.items() if v.get("cc_responses")]
    return {
        "plans": cfg["plans"],
        "usd_jpy": cfg["usd_jpy"],
        "prices_checked_at": prices_data.get("checked_at"),
        "gap_minutes": GAP_MINUTES,
        "sources": {
            "claude_code": {"from": min(cc_dates) if cc_dates else None, "until": max(cc_dates) if cc_dates else None,
                            "unpriced_models": unpriced},
            "claude_chat": chat_info.get("claude_chat"),
            "chatgpt": chat_info.get("chatgpt"),
        },
        "daily": rows,
    }


def git(*args):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=flags)


def publish():
    if not (ROOT / ".git").exists() or not git("remote").stdout.strip():
        return "GitHub未接続のためpushなし"
    git("add", "docs/data/usage.json")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return "変化なし"
    r = git("commit", "-m", f"data: {dt.datetime.now():%Y-%m-%d %H:%M}")
    if r.returncode != 0:
        return "commit失敗: " + (r.stderr or r.stdout).strip()[:300]
    r = git("push")
    return "push済み" if r.returncode == 0 else "push失敗: " + r.stderr.strip()[:300]


def main():
    cfg = load_json(ROOT / "config.json", None)
    prices_data = load_json(ROOT / "prices.json", None)
    prices = Prices(prices_data)
    cc_daily, unpriced = collect_claude_code(cfg, prices)
    chat_daily, chat_info = collect_exports(cfg)
    out = build_output(cfg, cc_daily, unpriced, chat_daily, chat_info, prices_data)

    # 数字が変わったときだけ更新時刻を付けて書き直す（毎時の空コミットを避ける）
    old = load_json(OUT, {})
    old_body = {k: v for k, v in old.items() if k != "updated_at"}
    if old_body != json.loads(json.dumps(out)):
        out["updated_at"] = dt.datetime.now().astimezone().isoformat(timespec="minutes")
        save_json(OUT, out, indent=None)
        log(f"usage.json を更新（{len(out['daily'])}日分）")
    else:
        log("usage.json は変化なし")
    if unpriced:
        log(f"料金表にないモデル（API換算に含めていない）: {', '.join(unpriced)}")
    if cfg.get("git_push", True) and "--no-push" not in sys.argv:
        log(publish())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("エラー:\n" + traceback.format_exc())
        sys.exit(1)
