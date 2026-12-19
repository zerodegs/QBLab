#!/usr/bin/env python3
"""Prepare daily blog input context JSON and upload it to Google Drive inputs/."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gdrive_bridge import DriveClient, resolve_access_token

KST = ZoneInfo("Asia/Seoul")
BINANCE_KLINE_ENDPOINTS = (
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
    "https://fapi.binance.com/fapi/v1/klines",
)
FORBIDDEN_KEYS = frozenset(
    {
        "api_key",
        "secret",
        "token",
        "equity",
        "equity_usdt",
        "wallet_equity",
        "balance",
        "pnl",
        "realized_pnl",
        "unrealized_pnl",
        "entry_price",
        "exit_price",
        "sl_price",
        "tp_price",
        "quantity",
        "qty",
        "position_amount",
        "virtual_qty",
        "exposure",
        "notional",
    }
)


def assert_sanitized(payload: Any, *, path: str = "") -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).lower() in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden sensitive key in blog context: {path}.{key}")
            assert_sanitized(value, path=f"{path}.{key}")
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            assert_sanitized(item, path=f"{path}[{idx}]")


def _http_get_json(url: str, *, headers: dict[str, str] | None = None, timeout: int = 15) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "qblab-blog-bridge/1.0", **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_binance_daily_summary(symbol: str) -> dict[str, Any]:
    last_exc: Exception | None = None
    rows = None
    for base in BINANCE_KLINE_ENDPOINTS:
        url = f"{base}?symbol={symbol}&interval=1d&limit=3"
        try:
            candidate = _http_get_json(url)
            if isinstance(candidate, list) and len(candidate) >= 3:
                rows = candidate
                break
        except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError) as exc:
            last_exc = exc
            continue
    if rows is None:
        raise RuntimeError(f"failed to fetch Binance 1d klines for {symbol}: {last_exc}")

    closed, prev = rows[-2], rows[-3]
    close_val = float(closed[4])
    prev_close = float(prev[4])
    chg = round((close_val - prev_close) / prev_close * 100.0, 1)
    close_dt = datetime.fromtimestamp(int(closed[6]) / 1000.0, tz=timezone.utc)
    return {
        "symbol": symbol,
        "open": round(float(closed[1]), 4 if close_val < 10 else 2),
        "high": round(float(closed[2]), 4 if close_val < 10 else 2),
        "low": round(float(closed[3]), 4 if close_val < 10 else 2),
        "close": round(close_val, 4 if close_val < 10 else 2),
        "prev_close": round(prev_close, 4 if prev_close < 10 else 2),
        "change_pct": chg,
        "close_time_utc": close_dt.isoformat(),
    }


def fetch_fear_greed() -> dict[str, Any]:
    data = _http_get_json("https://api.alternative.me/fng/?limit=2")
    items = data.get("data") or []
    if not items:
        raise RuntimeError("Alternative.me returned empty FNG list")
    cur = items[0]
    prev = items[1] if len(items) > 1 else {}
    return {
        "value": int(cur["value"]),
        "classification": str(cur["value_classification"]),
        "prev_value": int(prev["value"]) if "value" in prev else None,
        "timestamp": str(cur.get("timestamp") or ""),
    }


def collect_recent_posts(posts_dir: Path, *, limit: int = 3) -> list[dict[str, str]]:
    if not posts_dir.is_dir():
        return []
    entries: list[dict[str, str]] = []
    for path in sorted(posts_dir.glob("26*.md"), reverse=True):
        text = path.read_text(encoding="utf-8", errors="replace")
        title_m = re.search(r'^title:\s*"(.*)"\s*$', text, re.MULTILINE)
        date_m = re.search(r"^date:\s*(\d{4}-\d{2}-\d{2})\s*$", text, re.MULTILINE)
        entries.append(
            {
                "file": path.name,
                "date": date_m.group(1) if date_m else "",
                "title": title_m.group(1) if title_m else "",
            }
        )
        if len(entries) >= limit:
            break
    return entries


def load_four_bot_status(
    *,
    target_date: date,
    status_json_file: Path | None = None,
    status_json_raw: str | None = None,
    qbter_repo: str = "zerodegs/qbter",
    qbter_branch: str = "ops/runtime-status",
    qbter_token: str | None = None,
) -> dict[str, Any]:
    if status_json_raw and status_json_raw.strip():
        payload = json.loads(status_json_raw)
    elif status_json_file is not None:
        payload = json.loads(status_json_file.read_text(encoding="utf-8"))
    else:
        token = (qbter_token or os.environ.get("QBTER_READ_TOKEN") or "").strip()
        if not token:
            raise RuntimeError("QBTER_READ_TOKEN is required to fetch four-bot-blog-status.json")
        api_url = (
            f"https://api.github.com/repos/{qbter_repo}/contents/four-bot-blog-status.json"
            f"?ref={qbter_branch}"
        )
        obj = _http_get_json(
            api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )
        content_b64 = obj.get("content") or ""
        payload = json.loads(base64.b64decode(content_b64).decode("utf-8"))

    if not isinstance(payload, dict):
        raise TypeError("four-bot status payload must be a JSON object")
    assert_sanitized(payload)

    bots = payload.get("bots")
    if not isinstance(bots, dict) or not isinstance(bots.get("qbter"), dict):
        raise TypeError("four-bot status payload missing bots.qbter")

    qb = bots["qbter"]
    as_of = str(qb.get("as_of_date") or payload.get("as_of_date") or "").strip()
    if as_of != target_date.isoformat():
        raise ValueError(
            f"stale four-bot runtime status date: {as_of or 'empty'} != {target_date.isoformat()}"
        )
    if qb.get("status") != "active":
        raise ValueError(f"qbter runtime status is not active: {qb.get('status')}")
    return payload


def build_context(
    *,
    target_date: date,
    status_payload: dict[str, Any],
    posts_dir: Path,
) -> dict[str, Any]:
    btc = fetch_binance_daily_summary("BTCUSDT")
    alts = {
        sym: fetch_binance_daily_summary(sym)
        for sym in ("ETHUSDT", "SOLUSDT", "XRPUSDT")
    }
    fng = fetch_fear_greed()
    recent_posts = collect_recent_posts(posts_dir, limit=3)

    context = {
        "schema_version": 1,
        "generated_at_kst": datetime.now(KST).isoformat(),
        "date_anchor": {
            "date": target_date.isoformat(),
            "title_date": target_date.strftime("%y/%m/%d"),
            "yymmdd": target_date.strftime("%y%m%d"),
        },
        "price_anchor": {
            "btc_usdt": btc,
            "alts_usdt": alts,
            "dashboard_price": f"${btc['close']:,.0f}",
            "dashboard_change": f"{btc['change_pct']:+.1f}%",
        },
        "fear_greed": fng,
        "four_bot_status": status_payload,
        "recent_posts": recent_posts,
        "writing_rules": {
            "author": "비트노마드",
            "cover_path": f"/images/posts/{target_date.strftime('%y%m%d')}-dashboard.svg",
            "banned_title_words": ["공방", "줄다리기", "숨 고르기"],
            "exclude_krw_upbit": True,
            "hide_strategy_numbers_and_account_balances": True,
        },
    }
    assert_sanitized(context)
    return context


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Target KST date YYYY-MM-DD (default today KST)")
    parser.add_argument("--status-json-file", type=Path)
    parser.add_argument("--status-json-raw", help="Manual override JSON for workflow_dispatch test")
    parser.add_argument("--qbter-repo", default="zerodegs/qbter")
    parser.add_argument("--qbter-branch", default="ops/runtime-status")
    parser.add_argument("--posts-dir", type=Path, default=ROOT / "content" / "posts")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--upload-drive", action="store_true")
    parser.add_argument(
        "--inputs-folder-id",
        default=os.environ.get("GDRIVE_INPUTS_FOLDER_ID", ""),
    )
    args = parser.parse_args(argv)

    target_date = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    status_payload = load_four_bot_status(
        target_date=target_date,
        status_json_file=args.status_json_file,
        status_json_raw=args.status_json_raw,
        qbter_repo=args.qbter_repo,
        qbter_branch=args.qbter_branch,
    )
    context = build_context(
        target_date=target_date,
        status_payload=status_payload,
        posts_dir=args.posts_dir,
    )
    rendered = json.dumps(context, ensure_ascii=False, indent=2) + "\n"
    yymmdd = target_date.strftime("%y%m%d")
    out_path = args.output or (ROOT / ".tmp" / f"{yymmdd}-context.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Wrote context JSON: {out_path}")

    if args.upload_drive:
        if not args.inputs_folder_id:
            raise RuntimeError("--inputs-folder-id or GDRIVE_INPUTS_FOLDER_ID is required")
        client = DriveClient(resolve_access_token())
        uploaded = client.upsert_text_file(
            args.inputs_folder_id,
            f"{yymmdd}-context.json",
            rendered,
            content_type="application/json",
        )
        print(f"Uploaded to Drive inputs/: {yymmdd}-context.json (id={uploaded.get('id')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
