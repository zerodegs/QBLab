#!/usr/bin/env python3
"""Self-contained QBLab daily post validators (position, freshness, public URL)."""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date

VALID_TAGS = {"관망", "롱 매수", "롱 보유", "롱 매도", "숏 매수", "숏 보유", "숏 매도"}

CURRENT_PRICE_WORDS = (
    "지지선 사수",
    "지지선 재시험",
    "돌파",
    "안착",
    "회복",
    "터치",
    "하회",
    "이탈",
)
CONTEXT_OK_WORDS = (
    "목표가",
    "전망",
    "상향",
    "하향",
    "행사가",
    "옵션",
    "과거",
    "이전",
    "장기",
    "2차",
    "하단 리스크",
)


@dataclass(frozen=True)
class PriceRef:
    raw: str
    value: float
    start: int
    end: int


def expected_dashboard_kr(tag: str) -> str:
    if tag.startswith("롱") and tag != "롱 매도":
        return "롱"
    if tag.startswith("숏") and tag != "숏 매도":
        return "숏"
    return "없음"


def expected_dashboard_cli_arg(tag: str) -> str:
    kr = expected_dashboard_kr(tag)
    if kr == "롱":
        return "LONG"
    if kr == "숏":
        return "SHORT"
    return "NONE"


def validate_position(
    post_text: str,
    *,
    expected_tag: str,
    expected_date: date,
    svg_text: str | None = None,
) -> list[str]:
    errors: list[str] = []
    date_m = re.search(r"^date:\s*(\d{4}-\d{2}-\d{2})\s*$", post_text, re.MULTILINE)
    tag_m = re.search(r'^tags:\s*\["([^"]+)"', post_text, re.MULTILINE)
    body_m = re.search(r">\s*포지션:\s*\*\*([^*]+)\*\*", post_text)
    cover_m = re.search(r'^cover:\s*"([^"]+)"\s*$', post_text, re.MULTILINE)

    if not (date_m and tag_m and body_m and cover_m):
        errors.append("missing frontmatter date/tags/cover or body '> 포지션: **...**' field")
        return errors

    actual_date = date_m.group(1).strip()
    if actual_date != expected_date.isoformat():
        errors.append(f"post date {actual_date} != expected {expected_date.isoformat()}")

    tag = tag_m.group(1).strip()
    body_pos = body_m.group(1).strip()
    if tag not in VALID_TAGS:
        errors.append(f"unknown frontmatter tag: {tag}")
    if tag != body_pos:
        errors.append(f"tag/body mismatch: {tag} != {body_pos}")
    if tag != expected_tag:
        errors.append(f"expected tag '{expected_tag}', got '{tag}'")

    if svg_text is not None:
        dash = ""
        for label in re.findall(r"<text[^>]*>\s*([^<]+?)\s*</text>", svg_text, re.DOTALL):
            cleaned = " ".join(label.split())
            if cleaned.startswith("포지션"):
                dash = cleaned.replace("포지션 — ", "").strip()
                break
        dash_expected = expected_dashboard_kr(expected_tag)
        if (dash or "UNKNOWN") != dash_expected:
            errors.append(f"dashboard expected '{dash_expected}', got '{dash or 'UNKNOWN'}'")

    return errors


def _parse_price(raw: str) -> float:
    cleaned = raw.replace("$", "").replace(",", "").strip().upper()
    if cleaned.endswith("K"):
        return float(cleaned[:-1]) * 1000
    return float(cleaned)


def _price_refs(text: str) -> list[PriceRef]:
    refs: list[PriceRef] = []
    for m in re.finditer(r"\$(\d[\d,]*(?:\.\d+)?[Kk]?)", text):
        try:
            value = _parse_price(m.group(0))
        except ValueError:
            continue
        if value >= 10000:
            refs.append(PriceRef(m.group(0), value, m.start(), m.end()))
    return refs


def validate_market_freshness(
    post_text: str,
    *,
    confirmed_close: float,
    change_pct: float,
    expected_date: date,
) -> list[str]:
    errors: list[str] = []
    title_m = re.search(r'^title:\s*"(.*)"\s*$', post_text, re.MULTILINE)
    date_m = re.search(r"^date:\s*(\d{4}-\d{2}-\d{2})\s*$", post_text, re.MULTILINE)
    title = title_m.group(1) if title_m else ""
    front_date = date_m.group(1) if date_m else ""

    yymmdd_slash = expected_date.strftime("%y/%m/%d")
    if title and f"[{yymmdd_slash}]" not in title:
        errors.append(f"title missing [{yymmdd_slash}]: {title}")
    if front_date and front_date != expected_date.isoformat():
        errors.append(f"frontmatter date {front_date} != {expected_date.isoformat()}")

    for ref in _price_refs(title):
        gap = abs(ref.value - confirmed_close) / confirmed_close * 100
        if gap <= 3.0:
            continue
        window = title[max(0, ref.start - 20) : min(len(title), ref.end + 20)]
        if any(w in window for w in CONTEXT_OK_WORDS) and not any(
            w in window for w in CURRENT_PRICE_WORDS
        ):
            continue
        errors.append(
            f"title price {ref.raw} is {gap:.1f}% away from confirmed close ${confirmed_close:,.0f}"
        )

    table_m = re.search(r"^\|\s*BTC\s*가격\s*\|\s*(\$[0-9,]+(?:\.\d+)?)\s*\|", post_text, re.MULTILINE)
    if not table_m:
        errors.append("missing BTC 가격 row in market status table")
    else:
        table_price = _parse_price(table_m.group(1))
        if abs(table_price - confirmed_close) > 500:
            errors.append(
                f"BTC table price ${table_price:,.0f} differs from confirmed close ${confirmed_close:,.0f} by >$500"
            )

    expected_sign = "+" if change_pct >= 0 else "-"
    start = post_text.find("## 시장 현황")
    end = post_text.find("## 글로벌 시장 동향")
    market_section = post_text[start:end] if start != -1 and end != -1 else ""
    if market_section and expected_sign == "+" and re.search(
        r"BTC 가격\s*\|[^|]+\|\s*[-▼]", market_section
    ):
        errors.append("BTC table change sign is negative but confirmed change is positive")
    if market_section and expected_sign == "-" and re.search(
        r"BTC 가격\s*\|[^|]+\|\s*[+▲]", market_section
    ):
        errors.append("BTC table change sign is positive but confirmed change is negative")

    return errors


def verify_public_post_url(
    site_url: str,
    slug: str,
    title: str,
    *,
    retries: int = 12,
    sleep_seconds: int = 15,
) -> tuple[bool, str]:
    url = f"{site_url.rstrip('/')}/posts/{slug}/"
    keywords = [tok for tok in re.findall(r"[0-9A-Za-z가-힣]{2,}", title) if tok not in {"데일리", "레포트"}]
    last_err = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                status = getattr(resp, "status", 200)
                body = resp.read().decode("utf-8", errors="replace")
            has_keyword = not keywords or any(k in body for k in keywords[:3])
            if status == 200 and has_keyword:
                return True, f"public URL verified on attempt {attempt}: {url}"
            last_err = f"status={status}, has_keyword={has_keyword}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if attempt < retries and sleep_seconds > 0:
            time.sleep(sleep_seconds)
    return False, f"public URL verification failed for {url}: {last_err}"
