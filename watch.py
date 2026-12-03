#!/usr/bin/env python3
"""Watch for long-dormant bitcoin being spent.

Runs every 30 minutes in GitHub Actions. Each run asks Blockchair for outputs
that were held at least MIN_AGE_YEARS, are worth at least MIN_BTC, and were
spent in blocks newer than the last block checked. New spends are appended to
data/moves.csv, README.md is rebuilt as a dashboard, and alert-worthy spends
are posted to a GitHub issue that @mentions the owner (GitHub then emails and
pushes the notification).

Standard library only, so the job needs no install step.
"""
from __future__ import annotations

import csv
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
LOG_PATH = os.path.join(DATA_DIR, "moves.csv")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
README_PATH = os.path.join(ROOT, "README.md")


def _num(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


MIN_AGE_YEARS = _num("MIN_AGE_YEARS", 5)      # log spends of coins held at least this long
MIN_BTC = _num("MIN_BTC", 1)                  # ...and at least this large
ALERT_AGE_YEARS = _num("ALERT_AGE_YEARS", 10)  # alert when held at least this long
ALERT_BTC = _num("ALERT_BTC", 100)            # ...or at least this large
FIRST_RUN_HOURS = _num("FIRST_RUN_HOURS", 12)  # backfill window on the very first run
MENTION = os.environ.get("ALERT_MENTION", "").strip().lstrip("@")

PAGE_SIZE = 50          # Blockchair cost per page: (10 base + 3 filters) x 1.4 = 18.2 points
MAX_PAGES = 4           # per run; free tier allows 1,440 points a day
FAIL_ALERT_AFTER = 12   # consecutive failed runs (about 6 hours) before opening an issue
YEAR_SECONDS = 365.25 * 86400
API_URL = "https://api.blockchair.com/bitcoin/outputs"

# Output types whose public key is on-chain before the coins are ever spent.
KEY_VISIBLE = {"pubkey": "P2PK", "multisig": "Bare multisig", "witness_v1_taproot": "Taproot"}
TYPE_LABELS = {
    "pubkey": "P2PK",
    "pubkeyhash": "P2PKH",
    "scripthash": "P2SH",
    "multisig": "Bare multisig",
    "witness_v0_keyhash": "P2WPKH",
    "witness_v0_scripthash": "P2WSH",
    "witness_v1_taproot": "Taproot",
    "witness_unknown": "Witness (other)",
    "nonstandard": "Nonstandard",
}
FIELDS = [
    "key", "spent_at", "spending_tx", "spending_block", "created_at", "created_block",
    "age_years", "btc", "usd_at_spend", "type", "key_visible", "coinbase", "address", "alert",
]


class FetchError(Exception):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- Blockchair

def blockchair(filters: list[str], offset: int = 0) -> dict:
    """One page from the Blockchair outputs table, sorted by spending block."""
    fixture = os.environ.get("BLOCKCHAIR_FIXTURE")
    if fixture:
        with open(fixture, encoding="utf-8") as fh:
            return json.load(fh)

    params = {"q": ",".join(filters), "s": "spending_block_id(asc)", "limit": str(PAGE_SIZE)}
    if offset:
        params["offset"] = str(offset)
    key = os.environ.get("BLOCKCHAIR_KEY", "").strip()
    if key:
        params["key"] = key
    url = API_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote, safe="(),.:")

    last_error = "unknown error"
    for wait in (0, 10, 30):
        if wait:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={
            "User-Agent": "btc-dormant-watch (personal monitor; GitHub Actions)",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = (json.load(exc).get("context") or {}).get("error") or ""
            except Exception:
                pass
            last_error = f"HTTP {exc.code} from Blockchair {detail}".strip()
            if exc.code in (400, 402, 430, 434, 435, 436):  # bad query, limit hit or blocked
                break
            continue
        except (OSError, ValueError, http.client.HTTPException) as exc:  # network, timeout, bad JSON
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        code = (body.get("context") or {}).get("code")
        if code not in (200, None):
            last_error = f"Blockchair code {code}: {(body.get('context') or {}).get('error')}"
            continue
        return body
    raise FetchError(last_error)


def fetch_new(state: dict, fetch=blockchair) -> tuple[list[dict], dict]:
    """Page forward from the saved cursor. Returns rows and the cursor update."""
    base = [
        f"lifespan({int(MIN_AGE_YEARS * YEAR_SECONDS)}..)",
        f"value({int(round(MIN_BTC * 1e8))}..)",
    ]
    resume = state.get("resume") or {}
    offset = int(resume.get("offset") or 0)
    if resume.get("block") is not None:
        lo = int(resume["block"])
        window = None
    elif state.get("last_block") is not None:
        lo = int(state["last_block"]) + 1
        window = None
    else:
        lo = None
        since = now_utc() - timedelta(hours=FIRST_RUN_HOURS)
        window = f"spending_time({since:%Y-%m-%d %H:%M:%S}..)"

    rows: list[dict] = []
    tip = None
    cost = 0.0
    pages = MAX_PAGES * (2 if window else 1)
    for _ in range(pages):
        rng = window if lo is None else f"spending_block_id({lo}..)"
        body = fetch(base + [rng], offset)
        ctx = body.get("context") or {}
        tip = ctx.get("state") or tip
        cost += float(ctx.get("request_cost") or 0)
        page = body.get("data") or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            done = tip if tip is not None else max(
                [r["spending_block_id"] for r in rows] or [state.get("last_block") or 0])
            return rows, {"last_block": done, "resume": None, "chain_tip": tip, "cost": cost}
        first_b, last_b = page[0]["spending_block_id"], page[-1]["spending_block_id"]
        if first_b == last_b and lo == last_b:
            offset += PAGE_SIZE            # a single block holds more than one page
        else:
            lo, offset = last_b, 0          # restart at the last block; duplicates are dropped
        window = None
    # Ran out of pages before catching up: blocks below lo are complete.
    return rows, {
        "last_block": (lo - 1) if lo is not None else state.get("last_block"),
        "resume": {"block": lo, "offset": offset} if offset else None,
        "chain_tip": tip,
        "cost": cost,
    }


def to_move(r: dict) -> dict:
    age = (r.get("lifespan") or 0) / YEAR_SECONDS
    btc = (r.get("value") or 0) / 1e8
    rtype = r.get("type") or ""
    move = {
        "key": f"{r['transaction_hash']}:{r['index']}",
        "spent_at": r.get("spending_time") or "",
        "spending_tx": r.get("spending_transaction_hash") or "",
        "spending_block": r.get("spending_block_id") or "",
        "created_at": r.get("time") or "",
        "created_block": r.get("block_id") or "",
        "age_years": f"{age:.2f}",
        "btc": f"{btc:.8f}",
        "usd_at_spend": f"{(r.get('spending_value_usd') or 0):.0f}",
        "type": rtype,
        "key_visible": "yes" if rtype in KEY_VISIBLE else "no",
        "coinbase": "yes" if r.get("is_from_coinbase") else "no",
        "address": r.get("recipient") or "",
    }
    move["alert"] = "yes" if alert_reasons(move) else "no"
    return move


def alert_reasons(m: dict) -> list[str]:
    reasons = []
    if float(m["age_years"]) >= ALERT_AGE_YEARS:
        reasons.append(f"held {ALERT_AGE_YEARS:g}+ yrs")
    if m["key_visible"] == "yes":
        reasons.append("key visible on-chain")
    if float(m["btc"]) >= ALERT_BTC:
        reasons.append(f"{ALERT_BTC:g}+ BTC")
    return reasons


# --------------------------------------------------------------------------- storage

def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")


def load_log() -> list[dict]:
    try:
        with open(LOG_PATH, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except FileNotFoundError:
        return []


def save_log(rows: list[dict]) -> None:
    rows = sorted(rows, key=lambda m: (m["spent_at"], m["key"]))
    with open(LOG_PATH, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for m in rows:
            writer.writerow({k: m.get(k, "") for k in FIELDS})


# --------------------------------------------------------------------------- GitHub

def github(method: str, path: str, payload: dict | None = None) -> dict:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if os.environ.get("DRY_RUN") or not token or not repo:
        print(f"[dry run] {method} {path}\n{(payload or {}).get('title', '')}\n{(payload or {}).get('body', '')}\n")
        return {"number": 1}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", data=data, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "btc-dormant-watch",
        })
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def fmt_btc(x: float) -> str:
    return f"{x:,.2f}" if x < 1000 else f"{x:,.0f}"


def tx_link(txid: str) -> str:
    return f"[{txid[:10]}…](https://mempool.space/tx/{txid})" if txid else ""


def alert_markdown(moves: list[dict]) -> str:
    total = sum(float(m["btc"]) for m in moves)
    usd = sum(float(m["usd_at_spend"] or 0) for m in moves)
    oldest = max(float(m["age_years"]) for m in moves)
    txs = {m["spending_tx"] for m in moves}
    head = (f"**{len(moves)} long-dormant output{'s' if len(moves) != 1 else ''} moved: "
            f"{fmt_btc(total)} BTC in {len(txs)} transaction{'s' if len(txs) != 1 else ''}, "
            f"oldest held {oldest:.1f} years.**")
    if usd:
        head += f" Worth about ${usd:,.0f} at the time of spending."
    lines = [head, "",
             "| Spent (UTC) | BTC | Held (yrs) | Created | Type | Why flagged | Transaction |",
             "|---|--:|--:|---|---|---|---|"]
    ordered = sorted(moves, key=lambda m: (-float(m["btc"]), m["spent_at"]))
    for m in ordered[:40]:
        lines.append(
            f"| {m['spent_at'][:16]} | {fmt_btc(float(m['btc']))} | {float(m['age_years']):.1f} | "
            f"{m['created_at'][:10]} | {TYPE_LABELS.get(m['type'], m['type'])} | "
            f"{', '.join(alert_reasons(m))} | {tx_link(m['spending_tx'])} |")
    if len(ordered) > 40:
        lines.append(f"\n…and {len(ordered) - 40} more in `data/moves.csv`.")
    lines.append("")
    lines.append("A move is not a theft: owners often shift old coins to new addresses. "
                 "Check where the coins went before drawing conclusions.")
    if MENTION:
        lines.append(f"\ncc @{MENTION}")
    return "\n".join(lines)


def post_alerts(state: dict, moves: list[dict]) -> None:
    today = now_utc().strftime("%Y-%m-%d")
    body = alert_markdown(moves)
    issue = state.get("alert_issue") or {}
    if issue.get("date") == today and issue.get("number"):
        github("POST", f"/issues/{issue['number']}/comments", {"body": body})
        return
    if issue.get("number"):
        try:
            github("PATCH", f"/issues/{issue['number']}", {"state": "closed"})
        except Exception as exc:  # closing yesterday's issue is housekeeping only
            print(f"warning: could not close issue #{issue['number']}: {exc}")
    created = github("POST", "/issues", {"title": f"Dormant BTC moved on {today}", "body": body})
    state["alert_issue"] = {"date": today, "number": created.get("number")}


def report_failure(state: dict, error: str) -> None:
    state["fail_count"] = int(state.get("fail_count") or 0) + 1
    state["last_error"] = error
    state["last_error_at"] = now_utc().strftime("%Y-%m-%d %H:%M:%S")
    if state["fail_count"] >= FAIL_ALERT_AFTER and not state.get("fail_issue"):
        body = (f"The last {state['fail_count']} checks failed, so dormant-coin moves are not being "
                f"logged.\n\nLatest error: `{error}`\n\nIf this says HTTP 402 or 430, Blockchair's free "
                "daily limit was hit or the shared GitHub runner address was blocked; adding a "
                "`BLOCKCHAIR_KEY` repository secret fixes it. The watcher keeps trying and will "
                "close this issue when it recovers.")
        if MENTION:
            body += f"\n\ncc @{MENTION}"
        try:
            created = github("POST", "/issues", {"title": "Dormant BTC watcher is failing", "body": body})
            state["fail_issue"] = created.get("number")
        except Exception as exc:
            print(f"warning: could not open failure issue: {exc}")


def report_recovery(state: dict) -> None:
    number = state.get("fail_issue")
    if number:
        try:
            github("POST", f"/issues/{number}/comments", {"body": "Recovered: checks are succeeding again."})
            github("PATCH", f"/issues/{number}", {"state": "closed"})
            state.pop("fail_issue", None)
        except Exception as exc:
            print(f"warning: could not close failure issue: {exc}")
    state["fail_count"] = 0
    state.pop("last_error", None)
    state.pop("last_error_at", None)


# --------------------------------------------------------------------------- README

def window_row(label: str, moves: list[dict]) -> str:
    if not moves:
        return f"| {label} | 0 | 0 | – | 0 | 0 |"
    btc = sum(float(m["btc"]) for m in moves)
    vis = sum(float(m["btc"]) for m in moves if m["key_visible"] == "yes")
    oldest = max(float(m["age_years"]) for m in moves)
    alerts = sum(1 for m in moves if m["alert"] == "yes")
    return f"| {label} | {len(moves):,} | {fmt_btc(btc)} | {oldest:.1f} yrs | {alerts:,} | {fmt_btc(vis)} |"


def build_readme(log: list[dict], state: dict) -> str:
    now = now_utc()
    ok = not state.get("fail_count")
    last_ok = f"{state['last_success_at']} UTC" if state.get("last_success_at") else "none yet"
    if ok:
        status = (f"**Status: watching.** Last successful check {last_ok}, "
                  f"through block {int(state.get('last_block') or 0):,}.")
    else:
        n = int(state["fail_count"])
        word = "check" if n == 1 else "checks"
        label = "failing" if n >= FAIL_ALERT_AFTER else "retrying"
        status = (f"**Status: {label}.** The last {n} {word} failed "
                  f"(`{state.get('last_error', '')}`). Last success: {last_ok}. Missed blocks "
                  "are caught up automatically when a check succeeds.")

    def since(hours: float) -> list[dict]:
        cut = now - timedelta(hours=hours)
        return [m for m in log if m["spent_at"] and parse_ts(m["spent_at"]) >= cut]

    recent = sorted(log, key=lambda m: (m["spent_at"], float(m["btc"])), reverse=True)[:30]
    oldest = sorted(log, key=lambda m: float(m["age_years"]), reverse=True)[:10]

    def table(rows: list[dict]) -> list[str]:
        out = ["| Spent (UTC) | BTC | Held (yrs) | Created | Type | Alert | Transaction |",
               "|---|--:|--:|---|---|---|---|"]
        for m in rows:
            out.append(
                f"| {m['spent_at'][:16]} | {fmt_btc(float(m['btc']))} | {float(m['age_years']):.1f} | "
                f"{m['created_at'][:10]} | {TYPE_LABELS.get(m['type'], m['type'])} | "
                f"{'yes' if m['alert'] == 'yes' else ''} | {tx_link(m['spending_tx'])} |")
        return out

    parts = [
        "# Dormant Bitcoin watch",
        "",
        status,
        "",
        f"Logs every spend of coins held at least **{MIN_AGE_YEARS:g} years** and worth at least "
        f"**{MIN_BTC:g} BTC**, checking every 30 minutes. Alerts go to an issue that mentions you "
        f"when coins held **{ALERT_AGE_YEARS:g}+ years**, coins whose **public key was already "
        f"visible on-chain** (P2PK, bare multisig, Taproot), or **{ALERT_BTC:g}+ BTC** move.",
        "",
        "| Window | Outputs | BTC moved | Oldest | Alerts | BTC with key visible |",
        "|---|--:|--:|--:|--:|--:|",
        window_row("Last 24 hours", since(24)),
        window_row("Last 7 days", since(24 * 7)),
        window_row("Last 30 days", since(24 * 30)),
        window_row("Everything logged", log),
        "",
        "## Latest moves",
        "",
    ]
    parts += table(recent) if recent else ["Nothing logged yet."]
    if oldest:
        parts += ["", "## Oldest coins moved since logging began", ""] + table(oldest)
    parts += [
        "",
        "## How it works",
        "",
        "- `.github/workflows/watch.yml` runs `watch.py` at :07 and :37 past each hour (GitHub can "
        "start runs a few minutes late). Run it now from the **Actions** tab with **Run workflow**.",
        "- Data comes from Blockchair's outputs table (`lifespan`, `value` and `spending_block_id` "
        "filters). The free tier allows 1,440 request points a day; each check costs about 18.",
        "- Full log: [`data/moves.csv`](data/moves.csv). Cursor and alert state: "
        "[`data/state.json`](data/state.json).",
        "- Change the thresholds in the `env:` block of the workflow file. To use a Blockchair API "
        "key, add it as a repository secret named `BLOCKCHAIR_KEY`.",
        "- A move is not a theft: owners often move old coins to new addresses. Follow the "
        "transaction link to see where the coins went.",
        "",
    ]
    return "\n".join(parts)


# --------------------------------------------------------------------------- main

def main() -> int:
    os.makedirs(DATA_DIR, exist_ok=True)
    state = load_state()
    log = load_log()
    known = {m["key"] for m in log}

    try:
        rows, cursor = fetch_new(state)
    except FetchError as exc:
        print(f"check failed: {exc}")
        report_failure(state, str(exc))
        save_state(state)
        with open(README_PATH, "w", encoding="utf-8") as fh:
            fh.write(build_readme(log, state))
        return 0  # a failed check is reported in the repo, not as a failed job

    new = []
    for r in rows:
        if r.get("lifespan") is None or not r.get("spending_transaction_hash"):
            continue
        m = to_move(r)
        if m["key"] not in known:
            known.add(m["key"])
            new.append(m)

    report_recovery(state)
    state["last_block"] = cursor["last_block"]
    state["resume"] = cursor["resume"]
    state["chain_tip"] = cursor["chain_tip"]
    state["last_success_at"] = now_utc().strftime("%Y-%m-%d %H:%M")
    state["last_cost"] = round(cursor["cost"], 1)

    log.extend(new)
    save_log(log)

    pending_keys = set(state.get("pending_alerts") or [])
    to_alert = [m for m in log if m["key"] in pending_keys] + [m for m in new if m["alert"] == "yes"]
    if to_alert:
        try:
            post_alerts(state, to_alert)
            state["pending_alerts"] = []
        except Exception as exc:
            print(f"warning: alert not posted, will retry next run: {exc}")
            state["pending_alerts"] = sorted({m["key"] for m in to_alert})

    save_state(state)
    with open(README_PATH, "w", encoding="utf-8") as fh:
        fh.write(build_readme(load_log(), state))

    print(f"rows returned {len(rows)}, new {len(new)}, alerts {len(to_alert)}, "
          f"through block {state['last_block']}, cost {state['last_cost']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
