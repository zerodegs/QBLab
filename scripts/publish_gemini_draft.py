#!/usr/bin/env python3
"""Fetch Gemini draft from Google Drive drafts/, validate, generate dashboard, and stage files."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.blog_validators import (
    expected_dashboard_cli_arg,
    validate_market_freshness,
    validate_position,
)
from scripts.gdrive_bridge import DriveClient, resolve_access_token

KST = ZoneInfo("Asia/Seoul")


def clean_markdown_draft(raw: str) -> str:
    text = raw.lstrip("\ufeff").replace("\r\n", "\n").strip()
    fence_m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```\s*$", text, re.DOTALL)
    if fence_m:
        text = fence_m.group(1).strip()

    # Unescape Google Docs text/markdown escapes outside fenced code blocks
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        unescaped = re.sub(r"\\([-\[\]$~_()>\\&#*+!])", r"\1", line).rstrip()
        bold_h1 = re.match(r"^#\s+\*\*(.+?)\*\*\s*$", unescaped)
        bold_h2 = re.match(r"^##\s+\*\*(.+?)\*\*\s*$", unescaped)
        bold_h3 = re.match(r"^###\s+\*\*(.+?)\*\*\s*$", unescaped)
        if bold_h1:
            unescaped = f"## {bold_h1.group(1).strip()}"
        elif bold_h2:
            unescaped = f"## {bold_h2.group(1).strip()}"
        elif bold_h3:
            unescaped = f"### {bold_h3.group(1).strip()}"
        cleaned_lines.append(unescaped)
    # Normalize Google Docs smart quotes only inside YAML frontmatter lines
    if cleaned_lines and cleaned_lines[0].strip() == "---":
        for idx in range(1, len(cleaned_lines)):
            if cleaned_lines[idx].strip() == "---":
                break
            cleaned_lines[idx] = (
                cleaned_lines[idx]
                .replace("“", '"')
                .replace("”", '"')
                .replace("‘", "'")
                .replace("’", "'")
            )
    return "\n".join(cleaned_lines) + "\n"


def normalize_frontmatter(
    text: str,
    *,
    expected_date: date,
    cover_path: str,
) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("draft missing YAML frontmatter opening '---'")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError("draft missing YAML frontmatter closing '---'")

    fm_lines = lines[1:end_idx]
    body_lines = lines[end_idx + 1 :]

    def _upsert(key: str, line_val: str) -> None:
        prefix = f"{key}:"
        for i, existing in enumerate(fm_lines):
            if existing.lstrip().startswith(prefix):
                fm_lines[i] = line_val
                return
        fm_lines.append(line_val)

    _upsert("date", f"date: {expected_date.isoformat()}")
    _upsert("author", 'author: "비트노마드"')
    _upsert("cover", f'cover: "{cover_path}"')
    _upsert("draft", "draft: false")

    return "\n".join(["---", *fm_lines, "---", *body_lines]).rstrip() + "\n"


def resolve_slug(drive_name: str, yymmdd: str) -> str:
    stem = Path(drive_name).stem.lower()
    cleaned = re.sub(r"[^a-z0-9-]+", "-", stem).strip("-")
    if cleaned.startswith(yymmdd) and len(cleaned) > len(yymmdd) + 2:
        return cleaned
    if cleaned and not cleaned.startswith(yymmdd):
        return f"{yymmdd}-{cleaned}"
    return f"{yymmdd}-btc-daily-report"


def pick_draft_file(files: list[dict[str, Any]], yymmdd: str) -> dict[str, Any] | None:
    for item in files:
        if str(item.get("name") or "").startswith(yymmdd):
            return item
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Target KST date YYYY-MM-DD (default today KST)")
    parser.add_argument("--context-file", type=Path)
    parser.add_argument("--draft-file", type=Path, help="Local draft override for testing")
    parser.add_argument("--inputs-folder-id", default=os.environ.get("GDRIVE_INPUTS_FOLDER_ID", ""))
    parser.add_argument("--drafts-folder-id", default=os.environ.get("GDRIVE_DRAFTS_FOLDER_ID", ""))
    parser.add_argument("--poll-attempts", type=int, default=1)
    parser.add_argument("--poll-interval", type=int, default=30)
    parser.add_argument("--hugo-dir", type=Path, default=ROOT)
    parser.add_argument("--meta-output", type=Path, help="Write slug/title/url metadata JSON")
    args = parser.parse_args(argv)

    target_date = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    yymmdd = target_date.strftime("%y%m%d")

    client: DriveClient | None = None
    if args.context_file is not None and args.context_file.is_file():
        context = json.loads(args.context_file.read_text(encoding="utf-8"))
    else:
        if not args.inputs_folder_id:
            raise RuntimeError("--inputs-folder-id or --context-file is required")
        client = client or DriveClient(resolve_access_token())
        ctx_files = client.list_files(args.inputs_folder_id, exact_name="context-latest.json")
        if not ctx_files:
            ctx_files = client.list_files(args.inputs_folder_id, exact_name=f"{yymmdd}-context.json")
        if not ctx_files:
            raise RuntimeError(f"context file not found in Drive inputs/: context-latest.json / {yymmdd}-context.json")
        context = json.loads(
            client.download_text(str(ctx_files[0]["id"]), str(ctx_files[0].get("mimeType") or ""))
        )
        ctx_date = str((context.get("date_anchor") or {}).get("date") or "")
        if ctx_date != target_date.isoformat():
            raise RuntimeError(
                f"stale Drive context date: {ctx_date or 'empty'} != {target_date.isoformat()}"
            )

    if args.draft_file is not None:
        draft_name = args.draft_file.name
        raw_draft = args.draft_file.read_text(encoding="utf-8")
    else:
        if not args.drafts_folder_id:
            raise RuntimeError("--drafts-folder-id or --draft-file is required")
        client = client or DriveClient(resolve_access_token())
        picked = None
        for attempt in range(1, max(1, args.poll_attempts) + 1):
            candidates = client.list_files(args.drafts_folder_id)
            picked = pick_draft_file(candidates, yymmdd)
            if picked is not None:
                break
            if attempt < args.poll_attempts:
                print(
                    f"Waiting for Drive draft starting with {yymmdd} (attempt {attempt}/{args.poll_attempts})..."
                )
                time.sleep(max(1, args.poll_interval))
        if picked is None:
            raise RuntimeError(f"no draft starting with '{yymmdd}' found in Drive drafts/")
        draft_name = str(picked["name"])
        raw_draft = client.download_text(str(picked["id"]), str(picked.get("mimeType") or ""))

    cover_rel = f"/images/posts/{yymmdd}-dashboard.svg"
    post_text = normalize_frontmatter(
        clean_markdown_draft(raw_draft),
        expected_date=target_date,
        cover_path=cover_rel,
    )
    slug = resolve_slug(draft_name, yymmdd)
    posts_dir = args.hugo_dir / "content" / "posts"
    posts_dir.mkdir(parents=True, exist_ok=True)
    post_path = posts_dir / f"{slug}.md"
    for existing_post in sorted(posts_dir.glob(f"{yymmdd}-*.md")):
        if existing_post != post_path:
            existing_post.unlink()
            print(f"Removed existing post for {yymmdd}: {existing_post}")
    post_path.write_text(post_text, encoding="utf-8")
    print(f"Wrote post: {post_path}")

    qb = context["four_bot_status"]["bots"]["qbter"]
    expected_tag = str(qb["expected_tag"])
    btc_anchor = context["price_anchor"]["btc_usdt"]
    confirmed_close = float(btc_anchor["close"])
    change_pct = float(btc_anchor["change_pct"])
    dash_price = str(context["price_anchor"]["dashboard_price"])
    dash_change = str(context["price_anchor"]["dashboard_change"])
    fng_val = int(context["fear_greed"]["value"])

    svg_out = args.hugo_dir / "static" / "images" / "posts" / f"{yymmdd}-dashboard.svg"
    subprocess.run(
        [
            sys.executable,
            str(args.hugo_dir / "scripts" / "generate_dashboard.py"),
            "--price",
            dash_price,
            "--change",
            dash_change,
            "--position",
            expected_dashboard_cli_arg(expected_tag),
            "--fear-greed",
            str(fng_val),
            "--output",
            str(svg_out),
        ],
        check=True,
    )

    svg_text = svg_out.read_text(encoding="utf-8")
    pos_errors = validate_position(
        post_text,
        expected_tag=expected_tag,
        expected_date=target_date,
        svg_text=svg_text,
    )
    fresh_errors = validate_market_freshness(
        post_text,
        confirmed_close=confirmed_close,
        change_pct=change_pct,
        expected_date=target_date,
    )
    all_errors = [*pos_errors, *fresh_errors]
    if all_errors:
        for err in all_errors:
            print(f"VALIDATION_ERROR: {err}", file=sys.stderr)
        return 1

    title_m = re.search(r'^title:\s*"(.*)"\s*$', post_text, re.MULTILINE)
    meta = {
        "date": target_date.isoformat(),
        "yymmdd": yymmdd,
        "slug": slug,
        "title": title_m.group(1) if title_m else slug,
        "post_path": str(post_path.relative_to(args.hugo_dir)),
        "svg_path": str(svg_out.relative_to(args.hugo_dir)),
        "png_path": str(svg_out.with_suffix(".png").relative_to(args.hugo_dir)),
        "expected_tag": expected_tag,
        "url": f"https://qblab.kr/posts/{slug}/",
    }
    if args.meta_output is not None:
        args.meta_output.parent.mkdir(parents=True, exist_ok=True)
        args.meta_output.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
