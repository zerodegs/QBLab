"""Unit tests for QBLab Google Drive blog bridge and validators."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import blog_validators as bv
from scripts import prepare_blog_input as prep
from scripts import publish_gemini_draft as pub

SAMPLE_POST = """---
title: "[26/12/19] 데일리 레포트 — 테스트 시황 점검"
date: 2026-12-19
tags: ["관망", "비트코인"]
description: "테스트 요약"
author: "비트노마드"
cover: "/images/posts/261219-dashboard.svg"
draft: false
---

> 포지션: **관망**

## 시장 현황

| 지표 | 현재 | 전일 대비 |
|---|---:|---:|
| BTC 가격 | $45,742 | ▲ 2.0% |

## 글로벌 시장 동향
"""


class DriveBridgeTests(unittest.TestCase):
    def test_assert_sanitized_rejects_sensitive_keys(self) -> None:
        with self.assertRaises(ValueError):
            prep.assert_sanitized({"bots": {"qbter": {"equity_usdt": 1000.0}}})

    def test_load_four_bot_status_rejects_stale_date(self) -> None:
        stale = json.dumps(
            {
                "as_of_date": "2026-12-18",
                "bots": {"qbter": {"status": "active", "as_of_date": "2026-12-18", "expected_tag": "관망"}},
            }
        )
        with self.assertRaises(ValueError):
            prep.load_four_bot_status(target_date=date(2026, 12, 19), status_json_raw=stale)

    def test_clean_and_normalize_google_doc_draft(self) -> None:
        raw = "\ufeff```markdown\n---\ntitle: “테스트”\ndate: 2026-12-18\ntags: [\"관망\"]\ndraft: true\n---\n\n> 포지션: **관망**\n```\n"
        cleaned = pub.clean_markdown_draft(raw)
        normalized = pub.normalize_frontmatter(
            cleaned,
            expected_date=date(2026, 12, 19),
            cover_path="/images/posts/261219-dashboard.svg",
        )
        self.assertIn('title: "테스트"', normalized)
        self.assertIn("date: 2026-12-19", normalized)
        self.assertIn('cover: "/images/posts/261219-dashboard.svg"', normalized)
        self.assertIn("draft: false", normalized)

    def test_clean_and_normalize_google_doc_markdown_export(self) -> None:
        raw = (
            "\ufeff\\---  \n"
            'title: "\\[26/12/19\\] 데일리 레포트 — 증시 랠리 속 BTC \\$45.7K 반등"  \n'
            "date: 2026-12-19  \n"
            'tags: \\["관망", "BTC"\\]  \n'
            "draft: false  \n"
            "\\---\n\n"
            "\\> 포지션: **관망**\n\n"
            "# **시장 현황**\n\n"
            "| 지표 | 수치 | 전일 대비 |\n"
            "| :---- | :---- | :---- |\n"
            "| BTC 가격 | \\$45,742 | ▲ 2.0% |\n\n"
            "# **글로벌 시장 동향**\n"
        )
        cleaned = pub.clean_markdown_draft(raw)
        normalized = pub.normalize_frontmatter(
            cleaned,
            expected_date=date(2026, 12, 19),
            cover_path="/images/posts/261219-dashboard.svg",
        )
        self.assertEqual(
            bv.validate_position(
                normalized,
                expected_tag="관망",
                expected_date=date(2026, 12, 19),
                svg_text="<svg><text>포지션 — 없음</text></svg>",
            ),
            [],
        )
        self.assertEqual(
            bv.validate_market_freshness(
                normalized,
                confirmed_close=45741.63,
                change_pct=2.0,
                expected_date=date(2026, 12, 19),
            ),
            [],
        )

    def test_resolve_slug_handles_korean_and_ascii_titles(self) -> None:
        self.assertEqual(pub.resolve_slug("261219-btc-rebound.md", "261219"), "261219-btc-rebound")
        self.assertEqual(pub.resolve_slug("261219-오늘의-데일리-포스트", "261219"), "261219-btc-daily-report")

    def test_dashboard_cli_mapping_for_exit_tags(self) -> None:
        self.assertEqual(bv.expected_dashboard_cli_arg("롱 보유"), "LONG")
        self.assertEqual(bv.expected_dashboard_cli_arg("롱 매도"), "NONE")
        self.assertEqual(bv.expected_dashboard_cli_arg("숏 매수"), "SHORT")
        self.assertEqual(bv.expected_dashboard_cli_arg("숏 매도"), "NONE")
        self.assertEqual(bv.expected_dashboard_cli_arg("관망"), "NONE")

    def test_validators_pass_and_catch_drift(self) -> None:
        svg = '<svg><text>포지션 — 없음</text></svg>'
        self.assertEqual(
            bv.validate_position(
                SAMPLE_POST, expected_tag="관망", expected_date=date(2026, 12, 19), svg_text=svg
            ),
            [],
        )
        self.assertEqual(
            bv.validate_market_freshness(
                SAMPLE_POST,
                confirmed_close=45741.63,
                change_pct=2.0,
                expected_date=date(2026, 12, 19),
            ),
            [],
        )
        bad_errs = bv.validate_market_freshness(
            SAMPLE_POST,
            confirmed_close=45741.63,
            change_pct=-2.0,
            expected_date=date(2026, 12, 19),
        )
        self.assertTrue(any("sign is positive" in e for e in bad_errs))

    def test_end_to_end_local_publish_stage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hugo_dir = tmp / "hugo"
            (hugo_dir / "scripts").mkdir(parents=True)
            (hugo_dir / "scripts" / "generate_dashboard.py").write_text(
                (ROOT / "scripts" / "generate_dashboard.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            ctx_path = tmp / "ctx.json"
            ctx_path.write_text(
                json.dumps(
                    {
                        "price_anchor": {
                            "btc_usdt": {"close": 45741.63, "change_pct": 2.0},
                            "dashboard_price": "$45,742",
                            "dashboard_change": "+2.0%",
                        },
                        "fear_greed": {"value": 12},
                        "four_bot_status": {
                            "bots": {"qbter": {"status": "active", "expected_tag": "관망"}}
                        },
                    }
                ),
                encoding="utf-8",
            )
            (hugo_dir / "content" / "posts").mkdir(parents=True)
            stale_same_day = hugo_dir / "content" / "posts" / "261219-old-slug.md"
            stale_same_day.write_text("old", encoding="utf-8")
            draft_path = tmp / "261219-gemini-test-report"
            draft_path.write_text(SAMPLE_POST, encoding="utf-8")
            meta_path = tmp / "meta.json"
            # Note: skip cairosvg PNG test if local python lacks PIL Pretendard font;
            # only run generate_dashboard if Pretendard exists or cairosvg installed
            try:
                import cairosvg  # noqa: F401
                has_png = True
            except ImportError:
                has_png = Path("~/Library/Fonts/Pretendard-Bold.otf").expanduser().exists()
            if has_png:
                rc = pub.main(
                    [
                        "--date",
                        "2026-12-19",
                        "--context-file",
                        str(ctx_path),
                        "--draft-file",
                        str(draft_path),
                        "--hugo-dir",
                        str(hugo_dir),
                        "--meta-output",
                        str(meta_path),
                    ]
                )
                self.assertEqual(rc, 0)
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(meta["slug"], "261219-gemini-test-report")
                self.assertFalse(stale_same_day.exists())


if __name__ == "__main__":
    unittest.main()
