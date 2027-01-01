"""Automated Frontier AI Labs news generator with RSS/Atom pre-check and 429 fallback."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import urlparse

import requests
from pydantic import BaseModel, Field, ValidationError, field_validator

ROOT_DIR = Path(__file__).resolve().parent.parent
REPORTED_PATH = ROOT_DIR / "data" / "reported_ai_news.json"
INDEX_DATA_PATH = ROOT_DIR / "data" / "news_index.json"
TOPIC_TAGS_PATH = ROOT_DIR / "data" / "topic_tags.json"

DEFAULT_TRIAGE_MODEL = "gemini-3.5-flash-lite"
LEGACY_DRAFT_MODEL_CHAIN: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-3.8-flash",
)
DEFAULT_GEMINI_MODEL = "gemma-4-31b-it"
DEFAULT_DRAFT_MODEL_CHAIN: tuple[str, ...] = (
    "gemma-4-31b-it",
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-3.8-flash",
)
TRIAGE_CHUNK_SIZE = 80
DRAFT_MEGA_BATCH_SIZE = 35
DRAFT_GEMMA_BATCH_SIZE = 3
MIN_CALL_INTERVAL_SECONDS = 13.0
GEMMA_BACKFILL_CALL_INTERVAL_SECONDS = 65.0
RETENTION_DAYS = 14
MAX_RUN_SECONDS = 780

_LAST_MODEL_CALL_AT: dict[str, float] = {}

ATOM_NS = "{http://www.w3.org/2005/Atom}"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SentryRadarBot/1.0; +https://sentryradar.github.io/)",
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}
BROWSER_RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
}


def _fetch_rss_with_retry(url: str, timeout: int = 10) -> requests.Response:
    """Fetch an RSS/Atom feed, retrying 403/429/503 with a standard browser User-Agent."""
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
    for wait_sec in (2.0, 5.0):
        if resp.status_code not in (403, 429, 503):
            break
        time.sleep(wait_sec)
        resp = requests.get(url, headers=BROWSER_RSS_HEADERS, timeout=timeout)
    return resp

AllowedLab = Literal[
    "OpenAI",
    "Anthropic",
    "Google DeepMind",
    "NVIDIA",
    "DeepSeek",
    "Moonshot AI",
    "Meta AI",
    "Perplexity",
    "SpaceXSI",
    "Microsoft AI",
    "Apple",
    "Amazon",
    "Mistral AI",
    "Alibaba",
]

TIER1_OFFICIAL_DOMAINS: tuple[str, ...] = (
    "openai.com",
    "anthropic.com",
    "claude.com",
    "deepmind.google",
    "blog.google",
    "ai.google.dev",
    "nvidia.com",
    "nvidianews.nvidia.com",
    "blogs.nvidia.com",
    "developer.nvidia.com",
    "deepseek.com",
    "api-docs.deepseek.com",
    "moonshot.cn",
    "platform.moonshot.ai",
    "kimi.com",
    "ai.meta.com",
    "about.fb.com",
    "engineering.fb.com",
    "perplexity.ai",
    "x.ai",
    "microsoft.com",
    "blogs.microsoft.com",
    "apple.com",
    "machinelearning.apple.com",
    "aboutamazon.com",
    "aws.amazon.com",
    "mistral.ai",
    "qwenlm.github.io",
    "alibabacloud.com",
    "github.blog",
    "aisi.gov.uk",
)

TIER2_WIRE_DOMAINS: tuple[str, ...] = (
    "reuters.com",
    "bloomberg.com",
    "wsj.com",
    "ft.com",
    "apnews.com",
    "afp.com",
    "yna.co.kr",
    "nikkei.com",
)

TIER3_MEDIA_DOMAINS: tuple[str, ...] = (
    "theguardian.com",
    "theinformation.com",
    "semafor.com",
    "aitimes.com",
    "techcrunch.com",
    "theverge.com",
    "cnbc.com",
    "venturebeat.com",
    "arstechnica.com",
    "wired.com",
    "technologyreview.com",
    "nhk.or.jp",
    "lemonde.fr",
    "36kr.com",
    "jiqizhixin.com",
    "qbitai.com",
    "zdnet.co.kr",
    "etnews.com",
    "hankyung.com",
    "mk.co.kr",
    "bbc.com",
    "bbc.co.uk",
    "feeds.bbci.co.uk",
    "cnn.com",
    "edition.cnn.com",
    "npr.org",
    "pbs.org",
    "news.kbs.co.kr",
    "kbs.co.kr",
    "dw.com",
    "france24.com",
    "tagesschau.de",
    "cbc.ca",
    "abc.net.au",
    "scmp.com",
    "news.rthk.hk",
    "rthk.hk",
    "caixin.com",
    "caixinglobal.com",
    "economictimes.indiatimes.com",
    "livemint.com",
)

ALLOWED_SOURCE_DOMAINS: tuple[str, ...] = (
    TIER1_OFFICIAL_DOMAINS + TIER2_WIRE_DOMAINS + TIER3_MEDIA_DOMAINS
)

TIER1_OFFICIAL_MARKERS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "claude",
    "deepmind",
    "google ai",
    "nvidia",
    "deepseek",
    "moonshot",
    "meta newsroom",
    "meta ai",
    "perplexity",
    "xai",
    "microsoft ai",
    "apple ml",
    "aws ai",
    "mistral",
    "qwen",
    "alibaba cloud",
    "github blog",
    "aisi",
)

TIER2_WIRE_MARKERS: tuple[str, ...] = (
    "reuters",
    "bloomberg",
    "wall street journal",
    "wsj",
    "financial times",
    "ap news",
    "associated press",
    "afp",
    "agence france-presse",
    "연합뉴스",
    "yonhap",
    "nikkei",
)

TIER3_MEDIA_MARKERS: tuple[str, ...] = (
    "the information",
    "semafor",
    "ai타임스",
    "aitimes",
    "techcrunch",
    "the verge",
    "wired",
    "mit technology review",
    "ars technica",
    "cnbc",
    "venturebeat",
    "the guardian",
    "nhk",
    "le monde",
    "36kr",
    "机器之心",
    "jiqizhixin",
    "量子位",
    "qbitai",
    "zdnet",
    "전자신문",
    "etnews",
    "한국경제",
    "hankyung",
    "매일경제",
    "maeil business",
    "bbc",
    "cnn",
    "npr",
    "pbs",
    "kbs",
    "dw.com",
    "deutsche welle",
    "france 24",
    "france24",
    "tagesschau",
    "cbc",
    "abc news",
    "scmp",
    "south china morning post",
    "rthk",
    "caixin",
    "财新",
    "economic times",
    "economictimes.indiatimes.com",
    "livemint",
    "livemint.com",
)

FOREIGN_EDITION_SUBDOMAIN_PREFIXES: tuple[str, ...] = (
    "cn.",
    "jp.",
    "kr.",
    "zh.",
    "ar.",
    "es.",
    "ru.",
    "tw.",
    "hk.",
    "fr.",
    "sp.",
)

FOREIGN_EDITION_PATH_MARKERS: tuple[str, ...] = (
    "/zhongwen",
    "/korean",
    "/japanese",
    "/mundo",
    "/arabic",
    "/chinese",
    "/persian",
    "/hindi",
    "/russian",
)

FOREIGN_TRANSLATED_OUTLET_ALIASES: tuple[str, ...] = (
    "韓聯社",
    "韩联社",
    "路透社",
    "ロイター",
    "彭博",
    "ブルームバーグ",
    "华尔街日报",
    "金融时报",
    "ft中文网",
    "ftchinese",
)

WESTERN_GLOBAL_DOMAINS: tuple[str, ...] = (
    "reuters.com",
    "bloomberg.com",
    "wsj.com",
    "ft.com",
    "cnbc.com",
    "bbc.com",
    "bbc.co.uk",
    "cnn.com",
    "npr.org",
    "pbs.org",
    "dw.com",
    "france24.com",
    "theguardian.com",
    "techcrunch.com",
    "theverge.com",
    "wired.com",
)


def is_foreign_edition_source(url: str, source_name: str, publisher_url: str = "") -> bool:
    """Reject translated foreign-edition subdomains, paths, domains, and outlet aliases."""
    raw_name = str(source_name or "")
    lowered_name = raw_name.lower()
    if any(alias.lower() in lowered_name for alias in FOREIGN_TRANSLATED_OUTLET_ALIASES):
        return True
    if "yonhap" in lowered_name:
        return True
    for candidate_url in (publisher_url, url):
        if not candidate_url:
            continue
        parsed = urlparse(str(candidate_url))
        host = parsed.netloc.lower()
        path = parsed.path.lower()
        if "ftchinese.com" in host:
            return True
        if host.endswith("yna.co.kr") and host not in ("www.yna.co.kr", "yna.co.kr"):
            return True
        if any(host == dom or host.endswith(f".{dom}") for dom in WESTERN_GLOBAL_DOMAINS):
            if any(host.startswith(prefix) for prefix in FOREIGN_EDITION_SUBDOMAIN_PREFIXES):
                return True
            if any(marker in path for marker in FOREIGN_EDITION_PATH_MARKERS):
                return True
    return False


OFFICIAL_COMPANY_NAME_RULES: tuple[tuple[str, str], ...] = (
    (r"(?<![A-Za-z])(?:Nvidia|nVidia)(?![A-Za-z])", "NVIDIA"),
    (r"(?<![A-Za-z])ARM\s+Holdings(?![A-Za-z])", "Arm"),
    (r"(?<![A-Za-z])ARM(?![A-Za-z])", "Arm"),
    (r"(?<![A-Za-z])Open\s+AI(?![A-Za-z])", "OpenAI"),
    (r"(?<![A-Za-z])Deepseek(?![A-Za-z])", "DeepSeek"),
    (r"씨어스테크놀로지", "씨어스"),
    (r"현대차그룹", "현대자동차그룹"),
    (r"(?<![A-Za-z])Lunit(?![A-Za-z])", "루닛"),
    (r"(?<![A-Za-z])(?:VUNO|Vuno)(?![A-Za-z])", "뷰노"),
    (r"(?<![A-Za-z])AITRICS(?![A-Za-z])", "에이아이트릭스"),
    (r"(?<![A-Za-z])Sky\s*Labs(?![A-Za-z])", "스카이랩스"),
    (r"(?<![A-Za-z])Fanuc(?![A-Za-z])", "FANUC"),
    (r"(?<![A-Za-z])Kuka(?![A-Za-z])", "KUKA"),
    (r"(?<![A-Za-z])(?:Ubtech|UBTech)(?![A-Za-z])", "UBTECH"),
    (r"(?<![A-Za-z])Dji(?![A-Za-z])", "DJI"),
    (r"(?<![A-Za-z])Viz\s+AI(?![A-Za-z])", "Viz.ai"),
    (r"(?<![A-Za-z])Qure\s+AI(?![A-Za-z])", "Qure.ai"),
    (r"(?<![A-Za-z])Pony\s+AI(?![A-Za-z])", "Pony.ai"),
    (r"(?<![A-Za-z])Path\s+AI(?![A-Za-z])", "PathAI"),
    (r"(?<![A-Za-z])Concert\s+AI(?![A-Za-z])", "ConcertAI"),
    (r"(?<![A-Za-z])Heartflow(?![A-Za-z])", "HeartFlow"),
    (r"(?<![A-Za-z])Schrodinger(?![A-Za-z])", "Schrödinger"),
    (r"(?<![A-Za-z])Generate\s+Biomedicines(?![A-Za-z])", "Generate:Biomedicines"),
    (r"(?<![A-Za-z])InSilico\s+Medicine(?![A-Za-z])", "Insilico Medicine"),
)


def normalize_official_company_names(text: str) -> str:
    """Enforce official canonical company names across generated Korean copy."""
    out = str(text or "")
    if not out:
        return out
    for pattern, replacement in OFFICIAL_COMPANY_NAME_RULES:
        out = re.sub(pattern, replacement, out)
    return out


def is_korean_news_source(source_name: str, source_url: str = "") -> bool:
    """Return True if the article publisher or domain belongs to South Korea."""
    host = urlparse(str(source_url or "")).netloc.lower()
    if host.endswith(".kr"):
        return True
    name = str(source_name or "").strip()
    if re.search(r"[가-힣]", name):
        return True
    low = name.lower()
    return any(
        k in low
        for k in (
            "yonhap", "zdnet korea", "etnews", "hankyung", "mk.co.kr", "chosun",
            "joongang", "donga", "kbs", "mbc", "sbs", "bank of korea", "kosis", "mfds",
        )
    )


def strip_publisher_suffix(title: str, source_name: str = "", source_url: str = "") -> str:
    """Remove trailing Google News RSS suffixes and suppress Korean subtitles."""
    cleaned = str(title or "").strip()
    if not cleaned:
        return cleaned
    if is_korean_news_source(source_name, source_url) or re.search(r"[가-힣]", cleaned):
        return ""
    for sep in (" - ", " | ", " — ", " – "):
        if sep in cleaned:
            head, tail = cleaned.rsplit(sep, 1)
            tail_s = tail.strip()
            if not head.strip() or not tail_s:
                continue
            low_tail = tail_s.lower()
            src_low = str(source_name or "").strip().lower()
            is_known = (
                (src_low and (low_tail == src_low or src_low in low_tail or low_tail in src_low))
                or any(
                    k in low_tail
                    for k in (
                        "reuters", "bloomberg", "financial times", "wsj", "wall street journal",
                        "techcrunch", "the verge", "cnbc", "bbc", "cnn", "npr", "pbs", "dw",
                        "france 24", "scmp", "south china morning post", "caixin", "xinhua",
                        "cgtn", "nikkei", "nhk", "wired", "ars technica", "guardian", "verge",
                        "tom's hardware", "ee times", "stat news", "fierce", "nature", "nejm",
                        "연합뉴스", "전자신문", "zdnet", "kbs", ".com", ".co.kr", ".org", ".net",
                    )
                )
            )
            if is_known or (len(tail_s) <= 32 and len(tail_s.split()) <= 4 and sep == " - "):
                cleaned = head.strip()
                break
    return cleaned


def normalize_publisher_name(source_name: str, source_url: str = "") -> str:
    """Normalize foreign-script, regional, or misattributed official publisher names."""
    cleaned = str(source_name or "").strip()
    parsed = urlparse(str(source_url or ""))
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    lowered = cleaned.lower()
    if host.endswith("azure.microsoft.com"):
        return "Azure Blog"
    if host.endswith("microsoft.com") and path.startswith("/en-us/research"):
        return "Microsoft Research Blog"
    if host.endswith("devblogs.microsoft.com") and path.startswith("/foundry"):
        return "Microsoft Foundry Blog"
    if host.endswith("blogs.microsoft.com"):
        return "Official Microsoft Blog"
    if host.endswith("aws.amazon.com"):
        return "AWS AI Blog"
    if host.endswith("yna.co.kr") or any(k in cleaned for k in ("韓聯社", "韩联社")) or "yonhap" in lowered:
        return "연합뉴스"
    if host.endswith("reuters.com") or any(k in cleaned for k in ("路透社", "ロイター", "로이터")):
        return "Reuters"
    if host.endswith("bloomberg.com") or any(k in cleaned for k in ("彭博", "ブルームバーグ", "블룸버그")):
        return "Bloomberg"
    if host.endswith("ft.com") or any(k in cleaned for k in ("金融时报", "フィナンシャル・タイムズ")):
        return "Financial Times"
    if host.endswith("wsj.com") or any(k in cleaned for k in ("华尔街日报", "ウォール・ストリート・ジャーナル")):
        return "WSJ"
    if host.endswith("nikkei.com") or any(k in cleaned for k in ("日经", "日本経済新聞")):
        return "Nikkei"
    if host.endswith("nhk.or.jp"):
        return "NHK"
    if host.endswith("zdnet.co.kr"):
        return "ZDNet Korea"
    if host.endswith("etnews.com"):
        return "전자신문"
    return cleaned


def classify_ai_source_tier(
    url: str,
    source_name: str,
    title: str = "",
    publisher_url: str = "",
) -> str | None:
    """Classify candidate source into tier1_official, tier2_wire, tier3_media, or None (< tier3 / foreign edition)."""
    if is_foreign_edition_source(url, source_name, publisher_url=publisher_url):
        return None
    host = urlparse(url).netloc.lower()
    if any(host == dom or host.endswith(f".{dom}") for dom in TIER1_OFFICIAL_DOMAINS):
        return "tier1_official"
    if any(host == dom or host.endswith(f".{dom}") for dom in TIER2_WIRE_DOMAINS):
        return "tier2_wire"
    if any(host == dom or host.endswith(f".{dom}") for dom in TIER3_MEDIA_DOMAINS):
        return "tier3_media"
    if host == "news.google.com" or host.endswith(".news.google.com"):
        if publisher_url:
            pub_host = urlparse(publisher_url).netloc.lower()
            if any(pub_host == dom or pub_host.endswith(f".{dom}") for dom in TIER1_OFFICIAL_DOMAINS):
                return "tier1_official"
            if any(pub_host == dom or pub_host.endswith(f".{dom}") for dom in TIER2_WIRE_DOMAINS):
                return "tier2_wire"
            if any(pub_host == dom or pub_host.endswith(f".{dom}") for dom in TIER3_MEDIA_DOMAINS):
                return "tier3_media"
            return None
        publisher_hint = (
            title.rsplit(" - ", 1)[-1].strip().lower()
            if " - " in title
            else ""
        )
        source_lower = source_name.lower()
        effective_pub = publisher_hint or ("" if "google news" in source_lower else source_lower)
        if effective_pub and any(m in effective_pub for m in TIER1_OFFICIAL_MARKERS):
            return "tier1_official"
        hint = f"{effective_pub} {title}".lower()
        if any(m in hint for m in TIER2_WIRE_MARKERS):
            return "tier2_wire"
        if any(m in hint for m in TIER3_MEDIA_MARKERS):
            return "tier3_media"
        return None
    return None


def enforce_formal_korean_style(text: str) -> str:
    """Normalize plain-form Korean sentence endings into consistent '~습니다/~입니다' style."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned

    # 1. Convert any Korean past-tense '~ㅆ다.' (jongseong index 20 == ㅆ) into '~ㅆ습니다.'
    def _replace_past_ss(match: re.Match[str]) -> str:
        syl = match.group(1)
        punct = match.group(2)
        code = ord(syl)
        if 0xAC00 <= code <= 0xD7A3 and (code - 0xAC00) % 28 == 20:
            return f"{syl}습니다{punct}"
        return match.group(0)

    cleaned = re.sub(r"([가-힣])다([.?!])", _replace_past_ss, cleaned)

    replacements: tuple[tuple[str, str], ...] = (
        (r"([가-힣])하고 있다([.?!])", r"\1하고 있습니다\2"),
        (r"([가-힣])되고 있다([.?!])", r"\1되고 있습니다\2"),
        (r"([가-힣])고 있다([.?!])", r"\1고 있습니다\2"),
        (r"수 있다([.?!])", r"수 있습니다\1"),
        (r"수 없다([.?!])", r"수 없습니다\1"),
        (r"([가-힣])된다([.?!])", r"\1됩니다\2"),
        (r"([가-힣])한다([.?!])", r"\1합니다\2"),
        (r"([가-힣])인다([.?!])", r"\1입니다\2"),
        (r"([가-힣])보인다([.?!])", r"\1보입니다\2"),
        (r"([가-힣])나타난다([.?!])", r"\1나타납니다\2"),
        (r"([가-힣])커진다([.?!])", r"\1커집니다\2"),
        (r"([가-힣])높아진다([.?!])", r"\1높아집니다\2"),
        (r"([가-힣])낮아진다([.?!])", r"\1낮아집니다\2"),
        (r"([가-힣])있다([.?!])", r"\1있습니다\2"),
        (r"([가-힣])없다([.?!])", r"\1없습니다\2"),
        (r"([가-힣])이다([.?!])", r"\1입니다\2"),
    )
    for pattern, repl in replacements:
        cleaned = re.sub(pattern, repl, cleaned)
    return cleaned

NVIDIA_CHIP_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "blackwell",
    "rubin",
    "h200",
    "b200",
    "gb200",
    "h100",
    "wafer",
    "tsmc",
    "foundry",
    "hbm",
    "semiconductor",
    "반도체",
    "웨이퍼",
    "파운드리",
    "칩셋",
    "하드웨어 칩",
)

FRONTIER_LAB_KEYWORDS: tuple[str, ...] = (
    "openai",
    "chatgpt",
    "gpt-",
    "anthropic",
    "claude",
    "deepmind",
    "gemini",
    "nvidia",
    "blackwell",
    "rubin",
    "h200",
    "b200",
    "gb200",
    "cuda",
    "deepseek",
    "kimi",
    "moonshot",
    "meta ai",
    "llama",
    "perplexity",
    "spacexsi",
    "xai",
    "grok",
    "grok 3",
    "grok 4",
    "microsoft ai",
    "copilot",
    "apple intelligence",
    "apple ai",
    "apple ml",
    "apple foundation",
    "core ml",
    "siri ai",
    "mlx",
    "bedrock",
    "amazon nova",
    "amazon q",
    "sagemaker",
    "trainium",
    "aws ai",
    "azure ai",
    "azure openai",
    "microsoft copilot",
    "microsoft research",
    "microsoft foundry",
    "copilot studio",
    "microsoft ignite",
    "mai-",
    "phi-4",
    "mistral",
    "qwen",
    "alibaba",
    "foundation model",
    "reasoning model",
    "datacenter",
    "data center",
    "ai ethics",
    "ai 윤리",
    "저작권",
    "편향성",
    "딥페이크",
    "人工智能",
    "大模型",
    "生成式ai",
    "人工知能",
    "生成ai",
    "intelligence artificielle",
)

EXCLUDED_DOMAIN_KEYWORDS: tuple[str, ...] = (
    "휴머노이드",
    "로보틱스",
    "피지컬 ai",
    "physical ai",
    "humanoid",
    "robotics",
    "이족보행",
    "자율주행 로보택시",
    "임상시험",
    "병원 ai",
    "환자 진단",
    "의료기기",
    "임상 ai",
    "hospital ai",
    "clinical trial",
    "웨트랩",
    "wet lab",
    "wet-lab",
    "신약 개발",
    "유전체",
    "단백질 구조 예측",
    "genomics",
    "drug discovery",
    "affair",
    "scandal",
    "gossip",
    "찌라시",
    "미확인 루머",
    "열애설",
    "사생활",
)

BANNED_SLOP_PHRASES: tuple[str, ...] = (
    "혁명적",
    "게임 체인저",
    "충격적",
    "압도적",
    "기적",
    "반드시 주목해야",
    "세상을 바꿀",
)


def load_topic_tags() -> list[str]:
    """Load managed single-label topic dictionary."""
    if not TOPIC_TAGS_PATH.exists():
        return ["모델 출시", "추론", "에이전트", "멀티모달", "AI 규제", "안전성", "인프라", "검색", "개발 도구", "기업 도입", "오픈소스", "투자·파트너십"]
    try:
        data = json.loads(TOPIC_TAGS_PATH.read_text(encoding="utf-8"))
        tags = data.get("tags", [])
        return [str(t).strip() for t in tags if str(t).strip()]
    except (OSError, json.JSONDecodeError):
        return []


def normalize_single_topic(raw_topic: str, known_tags: list[str]) -> str:
    """Normalize slash-combined or verbose topics into a clean single tag."""
    cleaned = str(raw_topic or "").strip()
    if "/" in cleaned:
        cleaned = cleaned.split("/", 1)[0].strip()
    lowered = cleaned.lower()
    mapping = (
        (("윤리", "저작권", "편향", "딥페이크", "ethics", "copyright", "bias"), "AI 윤리"),
        (("규제", "정책", "법안", "안전"), "AI 규제" if "규제" in lowered or "법" in lowered else "안전성"),
        (("에이전트", "어시스턴트", "agent"), "에이전트"),
        (("추론", "reasoning"), "추론"),
        (("멀티모달", "음성", "비디오", "이미지", "voice"), "멀티모달"),
        (("검색", "search"), "검색"),
        (("코딩", "개발", "api", "copilot", "sdk"), "개발 도구"),
        (("인프라", "데이터센터", "클라우드", "gpu", "hbm"), "인프라"),
        (("오픈소스", "오픈웨이트", "open"), "오픈소스"),
        (("투자", "파트너십", "리셀러", "계약"), "투자·파트너십"),
        (("기업", "엔터프라이즈"), "기업 도입"),
        (("모델", "출시", "파운데이션"), "모델 출시"),
    )
    if cleaned in known_tags:
        return cleaned
    for keywords, target in mapping:
        if any(k in lowered for k in keywords):
            return target
    if cleaned and len(cleaned) <= 24:
        if cleaned not in known_tags:
            known_tags.append(cleaned)
        return cleaned
    return "모델 출시"


class AiNewsItem(BaseModel):
    """Validated compressed card-first frontier AI lab item emitted by Gemini."""

    item_id: str = Field(..., pattern=r"^[A-Z0-9-]{6,64}$")
    story_key: str = Field(..., pattern=r"^[A-Z0-9-]{4,48}$")
    lab: AllowedLab
    source_type: Literal["공식", "뉴스"] = "공식"
    topic: str = Field(..., min_length=2, max_length=32)
    title: str = Field(..., min_length=8, max_length=140)
    original_title: str = Field(default="", max_length=180)
    published_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    summary: str = Field(..., min_length=160, max_length=560)
    takeaway: str = Field(..., min_length=12, max_length=220)
    source_name: str = Field(..., min_length=2, max_length=60)
    candidate_index: int | None = None
    source_url: str = Field(default="", max_length=1000)
    is_material_followup: bool = False
    followup_type: Literal["출시", "가격 변경", "규제", "해당 없음"] = "해당 없음"
    is_frontier_infra_scope: bool = True

    @field_validator("item_id", mode="before")
    @classmethod
    def normalize_item_id(cls, value: Any) -> str:
        """Normalize item_id to uppercase alphanumeric hyphen slug."""
        cleaned = re.sub(r"[^A-Z0-9-]+", "-", str(value).strip().upper()).strip("-")
        return cleaned[:64].strip("-")

    @field_validator("story_key", mode="before")
    @classmethod
    def normalize_story_key(cls, value: Any) -> str:
        """Normalize story_key to uppercase alphanumeric hyphen slug."""
        cleaned = re.sub(r"[^A-Z0-9-]+", "-", str(value).strip().upper()).strip("-")
        return cleaned[:48].strip("-")

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str) -> str:
        """Validate source URL is HTTP(S) without whitespace or control characters."""
        cleaned = str(value or "").strip()
        if not cleaned.startswith(("https://", "http://")):
            raise ValueError("source_url must start with https:// or http://")
        if re.search(r"[\s\x00-\x1f\x7f]", cleaned):
            raise ValueError("source_url must not contain whitespace or control characters")
        host = urlparse(cleaned).netloc.lower()
        if not host:
            raise ValueError("source_url must include a valid host")
        return cleaned


class TriageSelectionResponse(BaseModel):
    """Strict minimal JSON schema returned by Stage 1 Flash-Lite triage."""

    selected_indices: list[int] = Field(default_factory=list)


class AiNewsBatchResponse(BaseModel):
    """Top-level JSON container returned by Stage 2 Gemini drafting."""

    items: list[AiNewsItem] = Field(default_factory=list, max_length=40)


class QuotaExhaustedError(RuntimeError):
    """Raised when every configured Gemini model in the chain hit rate/quota limits."""


def strip_schema_constraints(node: Any) -> Any:
    """Recursively remove regex and length constraints to keep Gemini schemas compact."""
    if isinstance(node, dict):
        excluded = {"pattern", "minLength", "maxLength", "minItems", "maxItems"}
        return {
            key: strip_schema_constraints(value)
            for key, value in node.items()
            if key not in excluded
        }
    if isinstance(node, list):
        return [strip_schema_constraints(item) for item in node]
    return node


def resolve_triage_model() -> str:
    """Resolve Stage 1 triage model (default: gemini-3.5-flash-lite)."""
    return os.getenv("GEMINI_TRIAGE_MODEL", DEFAULT_TRIAGE_MODEL).strip() or DEFAULT_TRIAGE_MODEL


def resolve_model_chain() -> list[str]:
    """Resolve ordered Stage 2 fallback model chain from GEMINI_MODEL_CHAIN or GEMINI_MODEL."""
    chain_env = os.getenv("GEMINI_MODEL_CHAIN", "").strip()
    if chain_env:
        models = [m.strip() for m in chain_env.split(",") if m.strip()]
        if models:
            return models
    single_env = os.getenv("GEMINI_MODEL", "").strip()
    if single_env:
        return [single_env]
    return list(DEFAULT_DRAFT_MODEL_CHAIN)


def parse_rss_pubdate(raw_date: str | None) -> datetime | None:
    """Parse RFC 2822 or ISO RSS/Atom timestamp into UTC datetime."""
    if not raw_date:
        return None
    cleaned = raw_date.strip()
    try:
        dt = parsedate_to_datetime(cleaned)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_frontier_candidate_text(text: str) -> bool:
    """Verify RSS/Atom candidate matches frontier labs/infra and excludes banned fields."""
    lowered = text.lower()
    if any(banned in lowered for banned in EXCLUDED_DOMAIN_KEYWORDS):
        return False
    return any(keyword in lowered for keyword in FRONTIER_LAB_KEYWORDS)


def _extract_feed_entries(
    root: ET.Element,
) -> list[tuple[str, str, str | None, str, str, str]]:
    """Extract normalized (title, link, raw_date, desc, source_pub, source_url) tuples from RSS or Atom XML."""
    records: list[tuple[str, str, str | None, str, str, str]] = []
    rss_items = root.findall(".//item")
    if rss_items:
        for item_el in rss_items[:60]:
            title_el = item_el.find("title")
            link_el = item_el.find("link")
            pub_el = item_el.find("pubDate")
            desc_el = item_el.find("description")
            src_el = item_el.find("source")
            title = title_el.text.strip() if title_el is not None and title_el.text else ""
            link = link_el.text.strip() if link_el is not None and link_el.text else ""
            raw_date = pub_el.text if pub_el is not None else None
            desc = desc_el.text.strip() if desc_el is not None and desc_el.text else ""
            src_pub = src_el.text.strip() if src_el is not None and src_el.text else ""
            src_url = (src_el.get("url") or "").strip() if src_el is not None else ""
            records.append((title, link, raw_date, desc, src_pub, src_url))
        return records

    for entry_el in root.findall(f".//{ATOM_NS}entry")[:60]:
        title_el = entry_el.find(f"{ATOM_NS}title")
        pub_el = entry_el.find(f"{ATOM_NS}published")
        if pub_el is None:
            pub_el = entry_el.find(f"{ATOM_NS}updated")
        summary_el = entry_el.find(f"{ATOM_NS}summary")
        if summary_el is None:
            summary_el = entry_el.find(f"{ATOM_NS}content")
        link = ""
        for link_el in entry_el.findall(f"{ATOM_NS}link"):
            rel = (link_el.get("rel") or "alternate").lower()
            href = (link_el.get("href") or "").strip()
            if href and rel == "alternate":
                link = href
                break
            if href and not link:
                link = href
        title = title_el.text.strip() if title_el is not None and title_el.text else ""
        raw_date = pub_el.text if pub_el is not None else None
        desc = summary_el.text.strip() if summary_el is not None and summary_el.text else ""
        records.append((title, link, raw_date, desc, "", ""))
    return records


def _month_bounds(target_month: str) -> tuple[str, str]:
    """Return inclusive start YYYY-MM-DD and exclusive next-month YYYY-MM-DD."""
    year, month = map(int, target_month.split("-"))
    start = f"{year:04d}-{month:02d}-01"
    if month == 12:
        end = f"{year + 1:04d}-01-01"
    else:
        end = f"{year:04d}-{month + 1:02d}-01"
    return start, end


def _month_5day_windows(target_month: str) -> list[tuple[str, str]]:
    """Split YYYY-MM into 6 five-day windows to avoid Google News RSS 100-item cap."""
    start, next_month = _month_bounds(target_month)
    ym = start[:7]
def _date_range_5day_windows(start_date: str, end_date: str) -> list[tuple[str, str]]:
    """Split inclusive YYYY-MM-DD range into 5-day [cur, nxt) windows for Google News RSS."""
    start_d = date.fromisoformat(start_date)
    end_excl = date.fromisoformat(end_date) + timedelta(days=1)
    windows: list[tuple[str, str]] = []
    cur = start_d
    while cur < end_excl:
        nxt = min(cur + timedelta(days=5), end_excl)
        windows.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt
    return windows


def _month_5day_windows(target_month: str) -> list[tuple[str, str]]:
    """Split YYYY-MM into 6 five-day windows to avoid Google News RSS 100-item cap."""
    start_s, next_month_s = _month_bounds(target_month)
    end_s = (date.fromisoformat(next_month_s) - timedelta(days=1)).isoformat()
    return _date_range_5day_windows(start_s, end_s)


def _validate_and_normalize_range(
    start_date: str,
    end_date: str,
    target_month: str,
    today_utc: date,
) -> tuple[str, str]:
    """Validate and normalize inclusive backfill date range."""
    s_raw = start_date.strip()
    e_raw = end_date.strip()
    if s_raw or e_raw:
        if not s_raw or not e_raw:
            raise ValueError("Both --start-date and --end-date must be provided together.")
        start_d = date.fromisoformat(s_raw)
        end_d = date.fromisoformat(e_raw)
        if start_d > end_d:
            raise ValueError(f"start_date ({s_raw}) must be <= end_date ({e_raw}).")
        if end_d > today_utc:
            print(f"[Range] Clamping end_date {end_d.isoformat()} -> {today_utc.isoformat()}", flush=True)
            end_d = today_utc
        span_days = (end_d - start_d).days + 1
        if span_days > 60:
            print(
                f"[Range Warning] {span_days} days requested (>60d); run may stop at budget_sec and resume on re-run.",
                flush=True,
            )
        return start_d.isoformat(), end_d.isoformat()
    if target_month:
        s_str, next_m_str = _month_bounds(target_month)
        end_d = min(date.fromisoformat(next_m_str) - timedelta(days=1), today_utc)
        return s_str, end_d.isoformat()
    return "", ""


def collect_ai_news_candidates(
    lookback_days: int,
    reported_map: dict[str, Any],
    seen_urls: dict[str, Any],
    target_month: str = "",
    start_date: str = "",
    end_date: str = "",
    ignore_seen_cache: bool = False,
    lab_filters: tuple[str, ...] = (),
) -> list[dict[str, str]]:
    """Pre-check public RSS and Atom feeds for unseen frontier AI candidates."""
    is_range_mode = bool((start_date and end_date) or target_month)
    if is_range_mode:
        import urllib.parse
        windows = (
            _date_range_5day_windows(start_date, end_date)
            if (start_date and end_date)
            else _month_5day_windows(target_month)
        )
        if lab_filters:
            feeds = []
            lab_filter_set = {lab.strip() for lab in lab_filters if lab.strip()}
            lab_direct_feeds: dict[str, list[tuple[str, str]]] = {
                "Amazon": [
                    ("AWS AI Blog", "https://aws.amazon.com/blogs/machine-learning/feed/"),
                ],
                "Apple": [
                    ("Apple ML Research", "https://machinelearning.apple.com/rss.xml"),
                ],
                "Microsoft AI": [
                    ("Official Microsoft Blog", "https://blogs.microsoft.com/feed/"),
                    ("Microsoft Research Blog", "https://www.microsoft.com/en-us/research/feed/"),
                    ("Azure Blog", "https://azure.microsoft.com/en-us/blog/feed/"),
                    ("Microsoft Foundry Blog", "https://devblogs.microsoft.com/foundry/feed/"),
                ],
            }
            lab_backfill_queries: dict[str, list[tuple[str, str, str]]] = {
                "Amazon": [
                    ("Google News Amazon AI Backfill", '("Amazon Bedrock" OR "Amazon Nova" OR "Amazon Q" OR "AWS AI" OR "AWS Trainium")', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Amazon Official Backfill", '(site:aws.amazon.com/blogs/machine-learning OR site:aboutamazon.com) (AI OR Bedrock OR Nova OR Agent)', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Amazon AI KR Backfill", '(아마존 AI OR AWS 베드록 OR "Amazon Bedrock" OR "AWS AI") (site:www.yna.co.kr OR site:zdnet.co.kr OR site:etnews.com)', "hl=ko&gl=KR&ceid=KR:ko"),
                ],
                "Apple": [
                    ("Google News Apple AI Backfill", '("Apple Intelligence" OR "Apple AI" OR "Apple ML" OR "Apple Foundation Models")', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Apple Official Backfill", '(site:machinelearning.apple.com OR site:apple.com/newsroom) (AI OR Intelligence OR ML OR Siri)', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Apple AI KR Backfill", '(애플 인텔리전스 OR 애플 AI OR "Apple Intelligence" OR 시리 AI) (site:www.yna.co.kr OR site:zdnet.co.kr OR site:etnews.com)', "hl=ko&gl=KR&ceid=KR:ko"),
                ],
                "Microsoft AI": [
                    ("Google News Microsoft AI Backfill", '("Microsoft AI" OR "Microsoft Foundry" OR "Azure AI" OR "Microsoft Copilot" OR "Copilot Studio")', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Microsoft Official Backfill", '(site:blogs.microsoft.com OR site:microsoft.com/en-us/research OR site:azure.microsoft.com) (AI OR Copilot OR Foundry OR Agent)', "hl=en-US&gl=US&ceid=US:en"),
                    ("Google News Microsoft AI KR Backfill", '(마이크로소프트 AI OR 코파일럿 OR "Microsoft Foundry" OR "Azure AI") (site:www.yna.co.kr OR site:zdnet.co.kr OR site:etnews.com)', "hl=ko&gl=KR&ceid=KR:ko"),
                ],
            }
            for lab_name in lab_filters:
                if lab_name not in lab_filter_set:
                    continue
                feeds.extend(lab_direct_feeds.get(lab_name, []))
                for lbl, q, loc in lab_backfill_queries.get(lab_name, []):
                    for w_start, w_end in windows:
                        feeds.append(
                            (
                                f"{lbl} ({w_start[5:]}~{w_end[5:]})",
                                f"https://news.google.com/rss/search?q={urllib.parse.quote(f'{q} after:{w_start} before:{w_end}')}&{loc}",
                            )
                        )
        else:
            base_queries = [
                ("Google News Labs Backfill A", "(OpenAI OR Anthropic OR DeepMind OR Gemini OR Claude OR GPT)", "hl=en-US&gl=US&ceid=US:en"),
                ("Google News Labs Backfill B", "(DeepSeek OR Kimi OR Grok OR Mistral OR Qwen OR Perplexity)", "hl=en-US&gl=US&ceid=US:en"),
                ("Google News Labs Backfill C", '(\"Amazon Bedrock\" OR \"AWS AI\" OR \"Apple Intelligence\" OR \"Microsoft AI\" OR \"Microsoft Foundry\" OR \"Meta AI\")', "hl=en-US&gl=US&ceid=US:en"),
                ("Google News AI KR Backfill", "(OpenAI OR 앤트로픽 OR 딥마인드 OR 제미나이 OR 클로드 OR 딥시크 OR AI 윤리 OR AI 규제) (site:www.yna.co.kr OR site:zdnet.co.kr OR site:etnews.com)", "hl=ko&gl=KR&ceid=KR:ko"),
                ("Google News AI CN Backfill", "(DeepSeek OR Kimi OR Qwen OR 通义千问) (site:jiqizhixin.com OR site:qbitai.com OR site:36kr.com)", "hl=zh-CN&gl=CN&ceid=CN:zh-Hans"),
            ]
            feeds = [
                (f"{lbl} ({w_start[5:]}~{w_end[5:]})", f"https://news.google.com/rss/search?q={urllib.parse.quote(f'{q} after:{w_start} before:{w_end}')}&{loc}")
                for lbl, q, loc in base_queries
                for w_start, w_end in windows
            ]
    else:
        gn_days = max(lookback_days, 3)
        gn_official_days = max(lookback_days, 7)
        feeds = [
        ("OpenAI Blog", "https://openai.com/news/rss.xml"),
        ("Google News OpenAI", f"https://news.google.com/rss/search?q=(OpenAI+OR+ChatGPT+OR+%22GPT-6%22+OR+%22GPT-5%22)+when:{gn_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Google DeepMind/Gemini", f"https://news.google.com/rss/search?q=(%22Google+DeepMind%22+OR+%22Google+Gemini%22+OR+%22Gemini+AI%22+OR+%22Google+AI%22)+when:{gn_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News DeepSeek", f"https://news.google.com/rss/search?q=DeepSeek+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Mistral AI", f"https://news.google.com/rss/search?q=%22Mistral+AI%22+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Meta AI", f"https://news.google.com/rss/search?q=(%22Meta+AI%22+OR+%22Llama+4%22+OR+%22Llama+5%22)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Amazon/AWS AI", f"https://news.google.com/rss/search?q=(%22Amazon+Bedrock%22+OR+%22AWS+AI%22+OR+%22Amazon+Nova%22+OR+%22Amazon+Q%22)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Anthropic Official", f"https://news.google.com/rss/search?q=(site:anthropic.com+OR+site:claude.com)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Anthropic/Claude", f"https://news.google.com/rss/search?q=(Anthropic+OR+Claude)+when:{gn_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Moonshot/Kimi", f"https://news.google.com/rss/search?q=(Moonshot+OR+Kimi)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Alibaba/Qwen", f"https://news.google.com/rss/search?q=(Qwen+OR+%22Alibaba+AI%22+OR+%22Alibaba+Cloud%22)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Apple AI", f"https://news.google.com/rss/search?q=(%22Apple+Intelligence%22+OR+%22Apple+AI%22+OR+%22Apple+ML%22)+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Microsoft AI", f"https://news.google.com/rss/search?q=(%22Microsoft+AI%22+OR+%22Azure+AI%22+OR+Copilot)+when:{gn_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google News Perplexity", f"https://news.google.com/rss/search?q=Perplexity+when:{gn_official_days}d&hl=en-US&gl=US&ceid=US:en"),
        ("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
        ("Google AI Blog", "https://blog.google/technology/ai/rss/"),
        ("Nvidia Blog", "https://blogs.nvidia.com/feed/"),
        ("Nvidia Newsroom", "https://nvidianews.nvidia.com/releases.xml"),
        ("Meta Newsroom", "https://about.fb.com/news/feed/"),
        ("Apple ML Research", "https://machinelearning.apple.com/rss.xml"),
        ("AWS AI Blog", "https://aws.amazon.com/blogs/machine-learning/feed/"),
        ("Official Microsoft Blog", "https://blogs.microsoft.com/feed/"),
        ("Microsoft Research Blog", "https://www.microsoft.com/en-us/research/feed/"),
        ("Azure Blog", "https://azure.microsoft.com/en-us/blog/feed/"),
        ("Microsoft Foundry Blog", "https://devblogs.microsoft.com/foundry/feed/"),
        ("GitHub Blog", "https://github.blog/feed/"),
        ("TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/"),
        ("Google News Grok/SpaceXSI", "https://news.google.com/rss/search?q=Grok+AI+OR+SpaceXSI+when:7d&hl=en-US&gl=US&ceid=US:en"),
        ("The Verge", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
        ("Wired AI", "https://www.wired.com/feed/tag/ai/latest/rss"),
        ("MIT Technology Review", "https://www.technologyreview.com/feed/"),
        ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/technology-lab"),
        ("CNBC Tech", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910"),
        ("BBC Technology", "https://feeds.bbci.co.uk/news/technology/rss.xml"),
        ("Google News 연합뉴스 AI", f"https://news.google.com/rss/search?q=(OpenAI+OR+%EC%95%A4%ED%8A%B8%EB%A1%9C%ED%94%BD+OR+%ED%81%B4%EB%A1%9C%EB%93%9C+OR+%EC%A0%9C%EB%AF%B8%EB%82%98%EC%9D%B4+OR+%EB%94%A5%EC%8B%9C%ED%81%AC+OR+%EC%97%94%EB%B9%84%EB%94%94%EC%95%84+OR+AI)+site:www.yna.co.kr+when:{gn_days}d&hl=ko&gl=KR&ceid=KR:ko"),
        ("NHK 과학·IT", "https://www3.nhk.or.jp/rss/news/cat3.xml"),
        ("Le Monde Tech", "https://www.lemonde.fr/technologies/rss_full.xml"),
        ("Google News China AI (zh-CN)", "https://news.google.com/rss/search?q=(DeepSeek+OR+Kimi+OR+%E9%80%9A%E4%B9%89%E5%8D%83%E9%97%AE+OR+Qwen+OR+Moonshot)+(site:jiqizhixin.com+OR+site:qbitai.com+OR+site:36kr.com+OR+site:reuters.com)&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"),
        ]
    reported_source_urls = {
        str(entry.get("source_url", "")).strip()
        for entry in reported_map.values()
        if isinstance(entry, dict)
    }
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    candidates: list[dict[str, str]] = []
    batch_urls: set[str] = set()

    for source_label, feed_url in feeds:
        added_from_feed = 0
        try:
            if "news.google.com" in feed_url:
                time.sleep(1.2 if is_range_mode else 0.8)
            resp = _fetch_rss_with_retry(feed_url, timeout=10)
            if not resp.ok:
                print(f"[Feed] {source_label}: HTTP {resp.status_code}", flush=True)
                continue
            root = ET.fromstring(resp.text)
            for title, link, raw_date, desc, src_pub, src_url in _extract_feed_entries(root):
                if not title or not link or link in batch_urls:
                    continue
                if link in reported_source_urls:
                    continue
                if not ignore_seen_cache and link in seen_urls:
                    continue
                pub_dt = parse_rss_pubdate(raw_date)
                if start_date and end_date:
                    if pub_dt is not None:
                        pub_iso_check = pub_dt.strftime("%Y-%m-%d")
                        if pub_iso_check < start_date or pub_iso_check > end_date:
                            continue
                elif target_month:
                    if pub_dt is not None and not pub_dt.strftime("%Y-%m-%d").startswith(target_month):
                        continue
                elif pub_dt is not None and pub_dt < cutoff_dt:
                    continue
                clean_desc = re.sub(r"<[^>]+>", " ", desc)[:320].strip()
                if not is_frontier_candidate_text(f"{title} {clean_desc}"):
                    continue
                raw_source = src_pub if src_pub else source_label
                source_tier = classify_ai_source_tier(link, raw_source, title, publisher_url=src_url)
                if source_tier is None:
                    continue
                effective_source = normalize_publisher_name(raw_source, src_url if src_url else link)
                batch_urls.add(link)
                pub_iso = (
                    pub_dt.strftime("%Y-%m-%d")
                    if pub_dt is not None
                    else datetime.now(timezone.utc).strftime("%Y-%m-%d")
                )
                candidates.append(
                    {
                        "source_name": effective_source,
                        "source_tier": source_tier,
                        "title": title,
                        "url": link,
                        "published_date": pub_iso,
                        "snippet": clean_desc,
                    }
                )
                added_from_feed += 1
            print(f"[Feed] {source_label}: {added_from_feed} unseen candidate(s)", flush=True)
        except (requests.RequestException, ET.ParseError) as exc:
            print(f"[Feed] {source_label}: skipped ({exc})", flush=True)
            continue

    candidates.sort(key=lambda item: item.get("published_date", ""), reverse=True)
    print(f"[Candidates] total={len(candidates)}", flush=True)
    return candidates


def _format_lab_filter_labels(lab_filters: tuple[str, ...]) -> str:
    """Expand lab filter labels where product/division branding spans broader official names."""
    expanded: list[str] = []
    for lab in lab_filters:
        if lab == "Microsoft AI":
            expanded.append(
                "Microsoft AI (Microsoft의 AI 제품·모델·클라우드·연구 전반: "
                "Copilot, Copilot Studio, Microsoft Foundry, Azure AI, Microsoft Research, "
                "MAI, Phi, AI 안전·규제 발표 모두 포함)"
            )
        else:
            expanded.append(lab)
    return ", ".join(expanded)


def build_triage_prompt(
    active_story_keys: list[str],
    candidates: list[dict[str, str]],
    lab_filters: tuple[str, ...] = (),
) -> str:
    """Build ultra-compact Stage 1 triage prompt for Gemini 3.5 Flash Lite."""
    compact_candidates = [
        {
            "idx": idx,
            "date": item.get("published_date", ""),
            "source": item.get("source_name", ""),
            "source_tier": item.get("source_tier", "tier3_media"),
            "title": item.get("title", ""),
            "snippet": str(item.get("snippet", ""))[:200],
        }
        for idx, item in enumerate(candidates)
    ]
    active_keys_json = json.dumps(active_story_keys, ensure_ascii=False)
    candidates_json = json.dumps(compact_candidates, ensure_ascii=False, indent=2)
    lab_scope_rule = (
        f"- [랩 필터 제한] 이번 실행은 반드시 다음 기업·연구소 관련 발표만 선택하십시오: {_format_lab_filter_labels(lab_filters)}\n"
        if lab_filters
        else ""
    )
    return (
        '아래 RSS/Atom 신규 후보 목록에서 카드 브리핑으로 작성할 가치가 있는 후보의 idx만 선별하여 '
        '{"selected_indices": [...]} 형식으로 반환하십시오.\n\n'
        "[1. 포함 기준 (Include)]\n"
        "- 대상 14개 연구소·기업: OpenAI, Anthropic, Google DeepMind, NVIDIA(AI 모델·프레임워크·인프라 SW 한정), "
        "DeepSeek, Moonshot AI(Kimi), Meta AI, Perplexity, SpaceXSI(xAI), Microsoft AI, Apple, Amazon(AWS), Mistral AI, Alibaba(Qwen)\n"
        "- 주제: 신규 모델 출시, API·가격 정책 변경, 추론·에이전트·멀티모달 기술 발표, AI 규제·안전·윤리, AI 사이버 보안 사고·해킹·모델 코드/가중치 유출·개인정보 침해, AI 데이터센터·클라우드 인프라, 주요 투자·파트너십\n"
        "- 단독 공식 발표나 단일 매체 기사라도 위 기준에 부합하는 실질적 뉴스라면 반드시 선택하십시오. 화제성(중복 보도 수)은 선택 기준이 아닙니다.\n"
        "- [공식 1차 출처 신규 출시 보호] source_tier가 'tier1_official'인 공식 블로그·뉴스룸에서 신규 모델·서비스·기능·플랫폼 출시"
        "(예: 'Introducing', 'Launching', 'preview', 'GA' 등)를 발표한 경우, 아래 [최근 14일 기보도 스토리 키]에 동일 플랫폼의 다른 모델·기능 기사가 있더라도 "
        "대상 모델·파트너·서비스가 다르면 별도의 신규 사건으로 반드시 선택하십시오"
        "(예: Bedrock Claude Managed Agents와 Bedrock Managed Agents for OpenAI는 서로 다른 별도 사건).\n"
        + lab_scope_rule
        + "\n[2. 제외 기준 (Exclude)]\n"
        "- 휴머노이드·로보틱스·피지컬 AI·자율주행 로보택시\n"
        "- 임상시험·병원 AI·의료기기·웨트랩·신약 개발·유전체 등 바이오/의료 AI\n"
        "- NVIDIA의 반도체 칩·웨이퍼·파운드리·HBM·TSMC 등 순수 하드웨어 칩셋 기사\n"
        "- 미확인 루머, 찌라시, 사생활, 단순 칼럼·의견 기사, 출시 전 예고/추측성 기사\n"
        "- 아래 [최근 14일 기보도 스토리 키]와 완전히 동일한 발표·사건의 단순 재보도 "
        "(단, 동일 플랫폼이라도 대상 모델·서비스·파트너가 다른 신규 출시이거나 '출시·가격 변경·규제'에 해당하는 실질적 후속 사실이 추가된 경우는 반드시 포함)\n\n"
        "[3. 동일 사건 중복 제거 및 출처 신뢰도 우선순위]\n"
        "- 여러 후보가 동일한 사건·발표를 다루는 경우, 반드시 가장 권위 있는 출처 딱 1건만 선택하십시오.\n"
        "- 출처 신뢰도 우선순위: tier1_official(공식 연구소·정부 기관) > tier2_wire(Reuters·Bloomberg·WSJ·FT·연합뉴스·Nikkei 등 1차 통신사/경제지) > tier3_media(TechCrunch·The Verge·CNBC·Ars Technica·Wired 등 IT/경제 전문지)\n"
        "- tier3_media 미만의 출처(비공식 블로그·커뮤니티·미검증 매체 등)는 반드시 제외하십시오.\n"
        "- 같은 등급 내에서는 공식 발표 수치·사실이 가장 구체적인 1건을 선택하십시오.\n\n"
        "[4. 출력 규칙]\n"
        '- 기준에 맞는 신규 뉴스가 없으면 {"selected_indices": []}를 반환하십시오.\n'
        "- 입력 목록에 존재하는 idx 정수만 중복 없이 오름차순으로 반환하십시오.\n\n"
        f"[최근 14일 기보도 스토리 키]\n{active_keys_json}\n\n"
        f"[신규 후보 목록]\n{candidates_json}\n"
    )


def _is_google_news_host(url: str) -> bool:
    host = urlparse(str(url or "").strip()).netloc.lower()
    return host == "news.google.com" or host.endswith(".news.google.com")


def _is_bad_redirect_host(url: str) -> bool:
    host = urlparse(str(url or "").strip()).netloc.lower()
    return any(
        host == bh or host.endswith(f".{bh}")
        for bh in ("news.google.com", "consent.google.com", "accounts.google.com")
    )


def resolve_google_news_url(url: str) -> tuple[str, str]:
    """Decode a Google News RSS URL into the canonical publisher URL.

    Returns (resolved_url, status) where status is 'ok', 'broken', or 'fallback'.
    """
    cleaned = str(url or "").strip()
    if not _is_google_news_host(cleaned):
        return cleaned, "ok"
    if re.search(r"[\s\x00-\x1f\x7f]", cleaned):
        return "", "broken"
    browser_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(cleaned, headers=browser_headers, timeout=10, allow_redirects=True)
        if resp.status_code in (400, 404, 410):
            return "", "broken"
        if resp.status_code == 429 or resp.status_code >= 500 or not resp.ok:
            return cleaned, "fallback"
        final_host = urlparse(resp.url).netloc.lower()
        if any(
            final_host == bh or final_host.endswith(f".{bh}")
            for bh in ("consent.google.com", "accounts.google.com")
        ):
            return cleaned, "fallback"
        html_text = resp.text
        m_sig = re.search(r'data-n-a-sg="([^"]+)"', html_text)
        m_ts = re.search(r'data-n-a-ts="([^"]+)"', html_text)
        m_id = re.search(r'data-n-a-id="([^"]+)"', html_text)
        if not (m_sig and m_ts and m_id):
            return cleaned, "fallback"
        payload = [
            [
                [
                    "Fbv4je",
                    json.dumps(
                        [
                            "garturlreq",
                            [
                                ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                                "X",
                                "X",
                                1,
                                [1, 1, 1],
                                1,
                                1,
                                None,
                                0,
                                0,
                                None,
                                0,
                            ],
                            m_id.group(1),
                            int(m_ts.group(1)),
                            m_sig.group(1),
                        ]
                    ),
                    None,
                    "generic",
                ]
            ]
        ]
        batch_resp = requests.post(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            data={"f.req": json.dumps(payload)},
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "User-Agent": browser_headers["User-Agent"],
            },
            timeout=10,
        )
        if batch_resp.status_code == 429 or batch_resp.status_code >= 500 or not batch_resp.ok:
            return cleaned, "fallback"
        for line in batch_resp.text.splitlines():
            s = line.strip()
            if s.startswith("[") and "garturlres" in s:
                outer = json.loads(s)
                inner = json.loads(outer[0][2])
                if isinstance(inner, list) and len(inner) >= 2 and isinstance(inner[1], str):
                    candidate = inner[1].strip()
                    if (
                        candidate.startswith(("https://", "http://"))
                        and not re.search(r"[\s\x00-\x1f\x7f]", candidate)
                        and not _is_bad_redirect_host(candidate)
                    ):
                        return candidate, "ok"
        if '["wrb.fr","Fbv4je",null,null,null,[5]' in batch_resp.text:
            return "", "broken"
        return cleaned, "fallback"
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
        return cleaned, "fallback"


def bind_grounded_source_url(raw_item: Any, chunk: list[dict[str, str]]) -> bool:
    """Deterministically bind source_url from the input candidate chunk before Pydantic validation."""
    if not isinstance(raw_item, dict):
        return False
    chunk_urls = {str(c.get("url", "")).strip() for c in chunk if str(c.get("url", "")).strip()}
    chunk_rss_to_url = {
        str(c.get("rss_url", "")).strip(): str(c.get("url", "")).strip()
        for c in chunk
        if str(c.get("rss_url", "")).strip() and str(c.get("url", "")).strip()
    }
    cand_idx = raw_item.get("candidate_index")
    if isinstance(cand_idx, int) and not isinstance(cand_idx, bool) and 0 <= cand_idx < len(chunk):
        bound_url = str(chunk[cand_idx].get("url", "")).strip()
        if bound_url:
            raw_item["source_url"] = bound_url
            return True
    raw_url = str(raw_item.get("source_url", "")).strip()
    if raw_url in chunk_urls:
        return True
    if raw_url in chunk_rss_to_url:
        raw_item["source_url"] = chunk_rss_to_url[raw_url]
        return True
    print(f"[SKIP ungrounded source_url] {raw_url}", flush=True)
    return False


def enrich_selected_candidates_with_body(
    candidates: list[dict[str, str]],
    max_chars: int = 2500,
) -> list[dict[str, str]]:
    """Resolve Google News URLs and fetch public article body excerpts for Stage 1-selected candidates."""
    import html as html_lib

    enriched_list: list[dict[str, str]] = []
    browser_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    for cand in candidates:
        enriched = dict(cand)
        rss_url = str(cand.get("rss_url") or cand.get("url") or "").strip()
        if not rss_url:
            continue
        enriched["rss_url"] = rss_url
        resolved_url, status = resolve_google_news_url(str(cand.get("url", "")).strip())
        if status == "broken":
            print(f"[SKIP broken Google News URL] {rss_url}", flush=True)
            continue
        if resolved_url != rss_url and _is_google_news_host(rss_url):
            print(f"[ResolveGNews] {rss_url[:60]} -> {resolved_url[:80]}", flush=True)
        enriched["url"] = resolved_url
        url = resolved_url
        host = urlparse(url).netloc.lower()
        if not url or _is_google_news_host(url):
            enriched_list.append(enriched)
            continue
        try:
            resp = requests.get(url, headers=browser_headers, timeout=6)
            if not resp.ok or "text/html" not in resp.headers.get("Content-Type", "").lower():
                enriched_list.append(enriched)
                continue
            article_match = re.search(r"(?is)<article\b.*?</article>", resp.text)
            raw_html = article_match.group(0) if article_match else resp.text
            cleaned_html = re.sub(
                r"(?is)<(script|style|noscript|header|footer|nav|aside|svg)\b.*?</\1>",
                " ",
                raw_html,
            )
            text = html_lib.unescape(re.sub(r"<[^>]+>", " ", cleaned_html))
            text = re.sub(r"\s+", " ", text).strip()
            current_snippet = str(cand.get("snippet", ""))
            if len(text) >= 300 and len(text) > len(current_snippet):
                enriched["snippet"] = text[:max_chars]
                print(
                    f"[BodyFetch] Enriched {host} ({len(current_snippet)} -> {len(enriched['snippet'])} chars)",
                    flush=True,
                )
        except requests.RequestException:
            pass
        enriched_list.append(enriched)
    return enriched_list


def build_prompt(
    lookback_days: int,
    active_story_keys: list[str],
    candidates: list[dict[str, str]],
    target_month: str = "",
    start_date: str = "",
    end_date: str = "",
    lab_filters: tuple[str, ...] = (),
) -> str:
    """Build deterministic Stage 2 drafting prompt grounded solely on triaged candidates."""
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if start_date and end_date:
        period_line = (
            f"오늘 날짜(UTC): {today_utc}. 일회성 기간 백필 대상 기간: {start_date} ~ {end_date} "
            "(일회성 기간 백필 모드이므로 오늘 날짜가 아닌 해당 기간의 후보를 모두 정상 평가하십시오.).\n\n"
        )
    elif target_month:
        start_str, next_month_str = _month_bounds(target_month)
        end_dt = datetime.strptime(next_month_str, "%Y-%m-%d") - timedelta(days=1)
        end_str = end_dt.strftime("%Y-%m-%d")
        period_line = (
            f"오늘 날짜(UTC): {today_utc}. 과거 월 백필 대상 기간: {start_str} ~ {end_str} "
            "(역사적 백필 모드이므로 오늘 날짜가 아닌 해당 월 기간의 후보를 모두 정상 평가하십시오.).\n\n"
        )
    else:
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime(
            "%Y-%m-%d"
        )
        period_line = f"오늘 날짜(UTC): {today_utc}. 탐색 대상 기간: {cutoff_date} ~ {today_utc}.\n\n"
    active_keys_text = ", ".join(active_story_keys) if active_story_keys else "없음"
    indexed_candidates = [dict(cand, candidate_index=idx) for idx, cand in enumerate(candidates)]
    candidates_json = json.dumps(indexed_candidates, ensure_ascii=False, indent=2)
    lab_scope_line = (
        f"- [랩 필터 제한] 이번 실행에서는 lab 필드가 {', '.join(lab_filters)}에 해당하는 카드만 생성하십시오 "
        f"(적용 범위: {_format_lab_filter_labels(lab_filters)}).\n"
        if lab_filters
        else ""
    )
    return (
        period_line
        + "포함 범위 (오직 아래 프론티어 랩 및 컴퓨트 인프라 주제만 수집):\n"
        + lab_scope_line
        + "- 대상 조직: OpenAI, Anthropic, Google DeepMind, NVIDIA(AI 모델·소프트웨어·AI 플랫폼만), "
        "DeepSeek, Moonshot AI, Meta AI, Perplexity, xAI, Microsoft AI, Apple, Amazon, Mistral AI, Alibaba\n"
        "- 대상 주제: 파운데이션 모델, 추론 모델, 에이전트 프레임워크/API, 모델 가격 및 컨텍스트 변경, AI 검색·개발도구, AI 규제, AI 윤리(저작권·편향성·딥페이크·거버넌스), AI 사이버 보안 사고·해킹·모델 코드/가중치 유출·개인정보 침해(topic은 '안전성' 또는 'AI 윤리')\n\n"
        "엄격한 제외 범위 (하나라도 해당하면 절대 포함하지 말 것):\n"
        "- NVIDIA 반도체·GPU 칩·HBM·파운드리 등 하드웨어 칩 뉴스 (NVIDIA는 오직 AI 모델·소프트웨어·AI 플랫폼 소식만 수록)\n"
        "- 피지컬 AI / 로보틱스 / 휴머노이드 / 자율주행 하드웨어\n"
        "- 임상·병원 헬스케어 AI / 의료 진단 / 환자 치료\n"
        "- 웨트랩(바이오·신약·유전체·단백질 연구)\n\n"
        "문체·어조 강제 통일 규칙 (어느 모델로 실행되든 반드시 준수):\n"
        "- 기업·연구소명은 반드시 공식 사명 표기(NVIDIA, OpenAI, Anthropic, Google DeepMind, DeepSeek, Moonshot AI, Meta AI, Perplexity, SpaceXSI, Microsoft AI, Apple, Amazon, Mistral AI, Alibaba)를 따르십시오.\n"
        "- summary와 takeaway의 모든 문장은 예외 없이 정중한 격식체('~습니다.', '~입니다.')로만 종결하십시오.\n"
        "- 평서체('~다.', '~했다.', '~된다.', '~있다.'), 개조식('~함', '~임'), 해요체('~요.'), 감정적 과장 수식어는 절대 사용하지 마십시오.\n"
        "- 단정적·과장된 평가 금지: 특히 독립 검증이 끝나지 않은 연구 주장이나 단일 기업 발표에 대해 '인간의 한계를 넘어섰다', '완전히 해결했다', '시장을 장악했다' 같은 단정 표현을 쓰지 마십시오. '~라고 주장했습니다', '~로 보고되었습니다', '공식 검증이 남아 있습니다'처럼 출처 귀속과 검증 상태를 객관적으로 서술하십시오.\n"
        "- 사실·수치·기능·영향 중심의 건조하고 객관적인 리서치 에디터 어조를 일관되게 유지하십시오.\n\n"
        "출처 및 카드 압축 작성 원칙 (Google Search 그라운딩 미사용):\n"
        "1. 아래 1차 선별을 통과한 후보 목록의 사실만 바탕으로 작성하고, 반드시 해당 후보의 정수 `candidate_index`를 그대로 반환하십시오. 후보에 없는 수치나 URL을 지어내지 마십시오.\n"
        "2. 공신력 검증, source_type 및 원문 제목 병기: tier1_official(연구소 공식 블로그·뉴스룸)은 source_type='공식', tier2_wire/tier3_media(신뢰 통신사·국영/공영 방송·전문 매체)는 source_type='뉴스'로 표기하십시오. tier3_media 미만 출처는 절대 포함하지 마십시오. 특히 tier2_wire 및 tier3_media의 외국어 기사는 반드시 original_title에 원문 제목을 그대로 병기하되, ' - Reuters', ' - Bloomberg.com' 같은 언론사 접미사는 절대 포함하지 마십시오(한국어 원문 기사 또는 공식 발표는 original_title=\"\").\n"
        "3. 태그 규칙: topic에는 '/'로 여러 주제를 묶지 말고 반드시 단일 태그(예: '모델 출시', '추론', '에이전트', '멀티모달', 'AI 규제', 'AI 윤리', '안전성', '인프라', '검색', '개발 도구', '기업 도입', '오픈소스', '투자·파트너십') 1개만 작성하십시오.\n"
        "4. 요약 길이(최소 3줄~최대 5줄) 및 핵심 키워드 보존: summary는 PC 기준 최소 3줄~최대 5줄(180~520자, 최소 3문장, 모든 문장 '~습니다/~입니다' 체)로 작성하십시오. 기사에 등장하는 핵심 고유명사(구체적 문제명·모델명·버전·기술/도구명·검증 기관명)와 핵심 수치(가격·분량·성능·일정)를 절대 빠뜨리지 말고 구체적으로 반영하십시오. takeaway에는 과장 없이 1줄 테크 시사점('~습니다/~입니다' 체)을 작성하십시오.\n"
        f"5. 최근 14일 내 이미 다룬 story_key 목록: [{active_keys_text}]. "
        "단순 재보도는 제외하고, 출시·가격 변경·규제 등 실질적 신규 사실이 있을 때만 "
        "is_material_followup=true, followup_type=('출시'|'가격 변경'|'규제')로 작성하십시오.\n"
        "6. 기준에 부합하는 신규 소식이 없으면 items를 빈 배열 []로 반환하십시오.\n\n"
        f"1차 선별 통과 후보 목록:\n{candidates_json}\n"
    )


def extract_json_text(interaction: Any) -> str:
    """Extract JSON response text safely from Gemini Interactions API response."""
    direct = getattr(interaction, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        raw = direct.strip()
    else:
        chunks: list[str] = []
        for output in getattr(interaction, "outputs", []) or []:
            text = getattr(output, "text", None)
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
        raw = "\n".join(chunks).strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
    return raw


def is_retryable_api_error(exc: Exception) -> bool:
    """Detect HTTP 429, 503 service unavailable, timeouts, or transient overload errors."""
    msg = str(exc).lower()
    markers = (
        "429",
        "503",
        "resource_exhausted",
        "rate limit",
        "quota",
        "service_unavailable",
        "high demand",
        "unavailable",
        "overloaded",
        "timeout",
        "timed out",
    )
    return any(marker in msg for marker in markers)


def is_rate_limit_error(exc: Exception) -> bool:
    """Detect HTTP 429 / quota limit specifically to allow short same-model retry."""
    msg = str(exc).lower()
    return any(m in msg for m in ("429", "resource_exhausted", "rate limit", "quota"))


@contextmanager
def _wall_clock_timeout(seconds: int) -> Iterator[None]:
    """Enforce a hard POSIX wall-clock cap around SDK calls with internal retries."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def _raise_timeout(_signum: int, _frame: Any) -> None:
        raise TimeoutError(f"Gemini call exceeded {seconds}s wall-clock timeout")

    prev_handler = signal.signal(signal.SIGALRM, _raise_timeout)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)


def is_daily_quota_error(exc: Exception) -> bool:
    """Detect daily RPD quota exhaustion so we switch fallback model immediately."""
    msg = str(exc).lower()
    return any(
        m in msg
        for m in (
            "perday",
            "per day",
            "per_day",
            "requestsperday",
            "daily",
            "rpd",
        )
    )


def is_model_unavailable_error(exc: Exception) -> bool:
    """Detect 404 / unsupported model errors so fallback chain skips gracefully."""
    msg = str(exc).lower()
    return any(
        m in msg
        for m in (
            "404",
            "not found",
            "not_found",
            "unsupported model",
            "invalid model",
            "does not exist",
            "is not supported",
        )
    )


def is_bad_request_error(exc: Exception) -> bool:
    """Detect HTTP 400 / invalid_request client errors so fallback chain and batch-skip can recover."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(
        m in text
        for m in ("400", "invalid_request", "invalid argument", "badrequesterror", "createinteractionclienterror")
    )


def _create_genai_client(api_key: str) -> Any:
    """Create google-genai Client with SDK-internal retries disabled to prevent 429 storms."""
    from google import genai  # pylint: disable=import-outside-toplevel

    try:
        return genai.Client(
            api_key=api_key,
            http_options={"retry_options": {"attempts": 1}},
        )
    except Exception:  # noqa: BLE001
        return genai.Client(api_key=api_key)


def _pace_model_call(model_name: str, min_interval: float = MIN_CALL_INTERVAL_SECONDS) -> None:
    """Enforce minimum spacing between consecutive calls to the same model to avoid RPM 429."""
    last_ts = _LAST_MODEL_CALL_AT.get(model_name)
    if last_ts is not None:
        elapsed = time.monotonic() - last_ts
        if elapsed < min_interval:
            wait_sec = min_interval - elapsed
            print(f"[Pace] Waiting {wait_sec:.1f}s before next {model_name} call...", flush=True)
            time.sleep(wait_sec)
    _LAST_MODEL_CALL_AT[model_name] = time.monotonic()


def call_gemini_with_retry_and_fallback(
    client: Any,
    system_instruction: str,
    prompt: str,
    schema: dict[str, Any],
    models: list[str] | None = None,
    max_output_tokens: int = 8192,
    gemma_min_interval: float | None = None,
) -> tuple[str, str]:
    """Call Gemini across ordered fallback models with RPD circuit-breaking and RPM pacing."""
    model_chain = models if models is not None else resolve_model_chain()
    http_timeout = float(os.getenv("GEMINI_HTTP_TIMEOUT", "45") or "45")
    wall_timeout = int(os.getenv("GEMINI_WALL_TIMEOUT", "75") or "75")
    last_error: Exception | None = None
    saw_quota_error = False

    for model_name in model_chain:
        max_attempts = 3
        rpm_retried = False
        pace_interval = (
            gemma_min_interval
            if (gemma_min_interval is not None and model_name.startswith("gemma"))
            else MIN_CALL_INTERVAL_SECONDS
        )
        for attempt in range(1, max_attempts + 1):
            _pace_model_call(model_name, min_interval=pace_interval)
            print(
                f"[Gemini] Requesting {model_name} (attempt {attempt}/{max_attempts})...",
                flush=True,
            )
            try:
                with _wall_clock_timeout(wall_timeout):
                    gen_config: dict[str, Any] = {
                        "max_output_tokens": max_output_tokens,
                    }
                    if not model_name.startswith("gemma"):
                        gen_config["thinking_level"] = "low"
                    interaction = client.interactions.create(
                        model=model_name,
                        system_instruction=system_instruction,
                        input=prompt,
                        generation_config=gen_config,
                        response_format={
                            "type": "text",
                            "mime_type": "application/json",
                            "schema": schema,
                        },
                        store=False,
                        timeout=http_timeout,
                    )
                return extract_json_text(interaction), model_name
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                err_snippet = str(exc).replace("\n", " ")[:200]
                if is_model_unavailable_error(exc):
                    print(
                        f"[Fallback] {model_name} unavailable ({err_snippet}); switching model immediately.",
                        flush=True,
                    )
                    break
                if is_rate_limit_error(exc):
                    saw_quota_error = True
                    if is_daily_quota_error(exc):
                        print(
                            f"[CircuitBreaker] {model_name} daily RPD quota exhausted ({err_snippet}); switching model immediately.",
                            flush=True,
                        )
                        break
                    if not rpm_retried and attempt < max_attempts:
                        rpm_retried = True
                        wait_sec = 18.0 + random.uniform(0.0, 2.0)
                        print(
                            f"[RPM-Wait] {model_name} hit 429 RPM limit ({err_snippet}); waiting {wait_sec:.1f}s once...",
                            flush=True,
                        )
                        time.sleep(wait_sec)
                        continue
                    print(
                        f"[Fallback] {model_name} still rate-limited ({err_snippet}); switching to next fallback model.",
                        flush=True,
                    )
                    break
                if is_retryable_api_error(exc):
                    if attempt < max_attempts:
                        wait_sec = (10.0 * attempt) + random.uniform(0.0, 2.0)
                        print(
                            f"[Retry] {model_name} transient error ({type(exc).__name__}: {err_snippet}); waiting {wait_sec:.1f}s...",
                            flush=True,
                        )
                        time.sleep(wait_sec)
                        continue
                    print(
                        f"[Fallback] {model_name} failed after {max_attempts} attempts ({type(exc).__name__}: {err_snippet}); switching to next fallback model.",
                        flush=True,
                    )
                    break
                if is_bad_request_error(exc):
                    print(
                        f"[Fallback] {model_name} rejected request with 400 ({err_snippet}); switching to next fallback model.",
                        flush=True,
                    )
                    break
                raise

    if saw_quota_error:
        raise QuotaExhaustedError(f"All models exhausted quota/rate limits: {last_error}")
    if last_error is not None:
        raise last_error
    return "", ""


def parse_iso_date(date_text: str) -> datetime | None:
    """Parse YYYY-MM-DD or ISO-8601 timestamp cleanly into UTC datetime."""
    if not date_text:
        return None
    try:
        cleaned = date_text.strip()
        if len(cleaned) == 10:
            return datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def prune_expired_reports(
    reported_map: dict[str, Any],
    now_utc: datetime,
    ttl_days: int = RETENTION_DAYS,
) -> dict[str, Any]:
    """Automatically remove tracking entries older than ttl_days (14-day window)."""
    cutoff = now_utc - timedelta(days=ttl_days)
    kept: dict[str, Any] = {}
    for key, entry in reported_map.items():
        if isinstance(entry, dict):
            dt = parse_iso_date(str(entry.get("recorded_at") or entry.get("published_date") or ""))
        else:
            dt = parse_iso_date(str(entry))
        if dt is None or dt >= cutoff:
            kept[key] = entry
    return kept


def verify_live_source_url(url: str) -> bool:
    """Verify source_url is not malformed, 400/404/410, or a generic index/changelog redirect."""
    cleaned = str(url or "").strip()
    if not cleaned.startswith(("https://", "http://")) or re.search(r"[\s\x00-\x1f\x7f]", cleaned):
        return False
    browser_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(
            cleaned,
            headers=browser_headers,
            timeout=6,
            allow_redirects=True,
            stream=True,
        )
        if resp.status_code in (400, 404, 410):
            return False
        final_path = urlparse(resp.url).path.rstrip("/").lower()
        if final_path in ("", "/changelog", "/news", "/blog", "/articles", "/press"):
            return False
        return True
    except requests.RequestException:
        return True


def is_clean_ai_news_item(item: AiNewsItem) -> bool:
    """Enforce frontier lab scope, exclude robotics/clinical/wet-lab, and reject hype slop."""
    if not item.is_frontier_infra_scope:
        return False
    combined = " ".join([item.title, item.topic, item.summary, item.takeaway])
    lowered = combined.lower()
    if any(banned in lowered for banned in EXCLUDED_DOMAIN_KEYWORDS):
        return False
    if item.lab == "NVIDIA" and any(chip in lowered for chip in NVIDIA_CHIP_EXCLUSION_KEYWORDS):
        return False
    if any(slop in combined for slop in BANNED_SLOP_PHRASES):
        return False
    if not verify_live_source_url(item.source_url):
        print(f"[SKIP dead/generic URL] {item.source_url}", flush=True)
        return False
    return True


def load_reported() -> dict[str, Any]:
    """Load 14-day rolling duplicate tracking registry."""
    if not REPORTED_PATH.exists():
        return {"reported": {}, "seen_urls": {}}
    data = json.loads(REPORTED_PATH.read_text(encoding="utf-8"))
    data.setdefault("reported", {})
    data.setdefault("seen_urls", {})
    return data


def load_news_index() -> dict[str, Any]:
    """Load structured AI news archive index JSON."""
    if not INDEX_DATA_PATH.exists():
        return {"items": []}
    return json.loads(INDEX_DATA_PATH.read_text(encoding="utf-8"))


def triage_ai_news_candidates(
    client: Any,
    active_story_keys: list[str],
    candidates: list[dict[str, str]],
    lab_filters: tuple[str, ...] = (),
) -> tuple[list[dict[str, str]], list[dict[str, str]], str, bool]:
    """Stage 1: Use Gemini 3.5 Flash Lite to select worthy candidate indices in 80-item batches."""
    triage_model = resolve_triage_model()
    system_instruction = (
        "당신은 프론티어 AI 연구소 및 AI 인프라 뉴스의 1차 선별(Triage)만 수행하는 엄격한 분류기입니다. "
        "기사를 요약하거나 문장을 작성하지 말고, 규칙에 따라 카드화할 가치가 있는 후보의 idx 정수 목록만 JSON으로 반환하십시오."
    )
    schema = strip_schema_constraints(TriageSelectionResponse.model_json_schema())
    schema["additionalProperties"] = False
    selected: list[dict[str, str]] = []
    triaged_ok: list[dict[str, str]] = []
    quota_exhausted = False

    total_chunks = (len(candidates) + TRIAGE_CHUNK_SIZE - 1) // TRIAGE_CHUNK_SIZE
    for chunk_idx in range(total_chunks):
        chunk = candidates[chunk_idx * TRIAGE_CHUNK_SIZE : (chunk_idx + 1) * TRIAGE_CHUNK_SIZE]
        print(
            f"[Triage] Stage 1 chunk {chunk_idx + 1}/{total_chunks} ({len(chunk)} candidates -> {triage_model})",
            flush=True,
        )
        try:
            raw_json, used_model = call_gemini_with_retry_and_fallback(
                client=client,
                system_instruction=system_instruction,
                prompt=build_triage_prompt(active_story_keys, chunk, lab_filters=lab_filters),
                schema=schema,
                models=[triage_model],
                max_output_tokens=1024,
            )
            triage_model = used_model or triage_model
        except QuotaExhaustedError as exc:
            print(f"[Triage] Stage 1 quota exhausted ({exc}); halting triage cleanly.", flush=True)
            quota_exhausted = True
            break
        except Exception as exc:  # noqa: BLE001
            if is_retryable_api_error(exc):
                print(
                    f"[Triage] Stage 1 chunk {chunk_idx + 1}/{total_chunks} failed ({type(exc).__name__}); "
                    "leaving chunk unrecorded for retry.",
                    flush=True,
                )
                continue
            raise

        triaged_ok.extend(chunk)
        if not raw_json:
            continue
        try:
            parsed = TriageSelectionResponse.model_validate_json(raw_json)
        except ValidationError as exc:
            print(f"[Triage] Invalid JSON schema response ({exc}); treating chunk as 0 selected.", flush=True)
            continue

        seen_idx: set[int] = set()
        for idx in sorted(parsed.selected_indices):
            if 0 <= idx < len(chunk) and idx not in seen_idx:
                seen_idx.add(idx)
                selected.append(chunk[idx])

    print(
        f"[Triage] Completed: triaged={len(triaged_ok)}/{len(candidates)}, selected={len(selected)}",
        flush=True,
    )
    return selected, triaged_ok, triage_model, quota_exhausted


def request_gemini_ai_news(
    client: Any,
    lookback_days: int,
    active_story_keys: list[str],
    candidates: list[dict[str, str]],
    backfill_mode: bool = False,
    target_month: str = "",
    start_date: str = "",
    end_date: str = "",
    lab_filters: tuple[str, ...] = (),
) -> tuple[list[AiNewsItem], str, bool, set[str], set[str], int]:
    """Stage 2: Call Gemini fallback chain in mega-batches (up to 35 triaged items per call)."""
    system_instruction = (
        "당신은 프론티어 AI 연구소와 컴퓨트 인프라 소식만 엄선해 카드 한 장으로 압축하는 중립적 리서치 에디터입니다. "
        "어느 모델로 실행되든 summary와 takeaway의 모든 문장은 예외 없이 정중한 격식체('~습니다.', '~입니다.')로만 작성하고, "
        "평서체('~다.', '~했다.', '~된다.')나 개조식('~함', '~임')은 절대 사용하지 마십시오. 1카드 1뉴스 원칙을 반드시 지키십시오."
    )
    schema = strip_schema_constraints(AiNewsBatchResponse.model_json_schema())
    validated_items: list[AiNewsItem] = []
    used_model = "none"
    quota_exhausted = False
    succeeded_urls: set[str] = set()
    failed_urls: set[str] = set()
    failed_batches = 0
    consecutive_failures = 0

    is_range_bf = bool(backfill_mode or target_month or (start_date and end_date))
    is_gemma_backfill = bool(is_range_bf and resolve_model_chain()[0].startswith("gemma"))
    batch_size = DRAFT_GEMMA_BATCH_SIZE if is_gemma_backfill else DRAFT_MEGA_BATCH_SIZE
    gemma_interval = GEMMA_BACKFILL_CALL_INTERVAL_SECONDS if is_gemma_backfill else None

    total_chunks = (len(candidates) + batch_size - 1) // batch_size
    run_start = time.monotonic()
    budget_sec = 2100 if is_gemma_backfill else (1320 if is_range_bf else MAX_RUN_SECONDS)

    for chunk_idx in range(total_chunks):
        chunk = candidates[
            chunk_idx * batch_size : (chunk_idx + 1) * batch_size
        ]
        chunk_urls = {
            u
            for c in chunk
            for u in (str(c.get("url", "")).strip(), str(c.get("rss_url", "")).strip())
            if u
        }
        if time.monotonic() - run_start > budget_sec:
            print(
                f"[TimeGuard] Budget {budget_sec}s exceeded at batch {chunk_idx + 1}/{total_chunks}; keeping remaining URLs unseen.",
                flush=True,
            )
            for rem_cand in candidates[chunk_idx * batch_size :]:
                for u in (str(rem_cand.get("url", "")).strip(), str(rem_cand.get("rss_url", "")).strip()):
                    if u:
                        failed_urls.add(u)
            break
        print(
            f"[Draft] Stage 2 batch {chunk_idx + 1}/{total_chunks} ({len(chunk)} selected candidates, gemma_safe={is_gemma_backfill})",
            flush=True,
        )
        try:
            raw_json, used_model = call_gemini_with_retry_and_fallback(
                client=client,
                system_instruction=system_instruction,
                prompt=build_prompt(
                    lookback_days,
                    active_story_keys,
                    chunk,
                    target_month=target_month,
                    start_date=start_date,
                    end_date=end_date,
                    lab_filters=lab_filters,
                ),
                schema=schema,
                max_output_tokens=8192,
                gemma_min_interval=gemma_interval,
            )
        except Exception as exc:  # noqa: BLE001
            if not (isinstance(exc, QuotaExhaustedError) or is_retryable_api_error(exc) or is_bad_request_error(exc)):
                raise
            failed_batches += 1
            consecutive_failures += 1
            failed_urls.update(chunk_urls)
            print(
                f"[BatchSkip] Stage 2 batch {chunk_idx + 1}/{total_chunks} failed "
                f"(consecutive={consecutive_failures}/3, {type(exc).__name__}): {str(exc)[:180]}",
                flush=True,
            )
            if consecutive_failures >= 3:
                quota_exhausted = True
                for rem_cand in candidates[(chunk_idx + 1) * batch_size :]:
                    for u in (str(rem_cand.get("url", "")).strip(), str(rem_cand.get("rss_url", "")).strip()):
                        if u:
                            failed_urls.add(u)
                print("[CircuitBreaker] 3 consecutive batch failures; stopping early to preserve remaining URLs.", flush=True)
                break
            continue
        succeeded_urls.update(chunk_urls)
        consecutive_failures = 0
        if not raw_json:
            continue
        payload = json.loads(raw_json)
        raw_items = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(raw_items, list):
            continue
        for raw_item in raw_items:
            if not bind_grounded_source_url(raw_item, chunk):
                continue
            try:
                validated_items.append(AiNewsItem.model_validate(raw_item))
            except ValidationError as exc:
                print(f"[SKIP invalid schema item] {exc}", flush=True)
    return validated_items, used_model, quota_exhausted, succeeded_urls, failed_urls, failed_batches


def fixture_ai_news_items() -> list[AiNewsItem]:
    """Provide deterministic fixture data for offline --dry-run-fixture tests."""
    return [
        AiNewsItem(
            item_id="ANTHROPIC-20261217-API-PROMPT-CACHE",
            story_key="ANTHROPIC-CLAUDE-API-PRICING",
            lab="Anthropic",
            topic="추론 · API 가격",
            title="Anthropic, 장기 컨텍스트 프롬프트 캐싱 비용 구조 개편 발표",
            published_date="2026-12-17",
            summary=(
                "Anthropic은 대규모 에이전트 워크플로우를 대상으로 프롬프트 캐시 읽기 단가를 "
                "기존 대비 최대 50% 인하하고 기본 캐시 유지 시간을 확장했습니다. "
                "신규 요금제는 API v1 워크스페이스 전역에 순차 적용됩니다."
            ),
            takeaway="다단계 코딩·리서치 에이전트의 반복 토큰 비용 부담을 완화하는 인프라 가격 조정입니다.",
            source_name="Anthropic 공식 블로그",
            source_url="https://www.anthropic.com/news",
            is_material_followup=False,
            followup_type="해당 없음",
            is_frontier_infra_scope=True,
        )
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the AI news draft generator."""
    parser = argparse.ArgumentParser(description="Generate SentryRadar card-first frontier AI news.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=2,
        help="Number of recent days to search for frontier AI releases.",
    )
    parser.add_argument(
        "--month",
        default="",
        help="Optional target YYYY-MM month for historical backfill.",
    )
    parser.add_argument(
        "--start-date",
        default="",
        help="Optional inclusive backfill start date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--end-date",
        default="",
        help="Optional inclusive backfill end date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--ignore-seen-cache",
        action="store_true",
        help="Ignore seen_urls cache during backfill (still blocks reported URLs).",
    )
    parser.add_argument(
        "--backfill-mode",
        action="store_true",
        help="Enable extended 22m time budget and non-fatal partial-save retries.",
    )
    parser.add_argument(
        "--lab-filter",
        default="",
        help="Optional comma-separated lab names to restrict range backfill (e.g. 'Amazon' or 'Microsoft AI').",
    )
    parser.add_argument(
        "--dry-run-fixture",
        action="store_true",
        help="Run offline verification with deterministic fixture data.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Prune stale records, pre-check feeds, call Gemini only if needed, update news_index.json."""
    args = parse_args(argv)
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()

    reported_payload = load_reported()
    raw_reported: dict[str, Any] = reported_payload.get("reported", {})
    raw_seen_urls: dict[str, Any] = reported_payload.get("seen_urls", {})

    reported_map = prune_expired_reports(raw_reported, now_utc, ttl_days=RETENTION_DAYS)
    seen_urls = prune_expired_reports(raw_seen_urls, now_utc, ttl_days=RETENTION_DAYS)
    pruned_changed = (len(reported_map) != len(raw_reported)) or (
        len(seen_urls) != len(raw_seen_urls)
    )
    reported_payload["reported"] = reported_map
    reported_payload["seen_urls"] = seen_urls

    active_story_keys = sorted(
        {
            str(entry.get("story_key", ""))
            for entry in reported_map.values()
            if isinstance(entry, dict) and entry.get("story_key")
        }
    )

    triage_model = "none"
    draft_model = "none"
    triaged_candidates: list[dict[str, str]] = []
    selected_candidates: list[dict[str, str]] = []
    quota_exhausted = False
    succeeded_urls: set[str] = set()
    failed_urls: set[str] = set()
    failed_batches = 0
    target_month = args.month.strip()
    start_date, end_date = _validate_and_normalize_range(
        args.start_date, args.end_date, target_month, now_utc.date()
    )
    is_range_bf = bool(args.backfill_mode or target_month or (start_date and end_date))
    lab_filters = tuple(x.strip() for x in args.lab_filter.split(",") if x.strip())
    candidate_source_by_url: dict[str, str] = {}

    if args.dry_run_fixture:
        candidates = fixture_ai_news_items()
    else:
        rss_candidates = collect_ai_news_candidates(
            args.lookback_days,
            reported_map,
            seen_urls,
            target_month=target_month,
            start_date=start_date,
            end_date=end_date,
            ignore_seen_cache=bool(args.ignore_seen_cache),
            lab_filters=lab_filters,
        )
        candidate_source_by_url = {
            str(cand.get("url", "")).strip(): str(cand.get("source_name", "")).strip()
            for cand in rss_candidates
            if cand.get("url") and cand.get("source_name")
        }
        if not rss_candidates:
            print("No new frontier AI news candidates detected; skipping Gemini API call.")
            print(
                "[Summary] triage_model=none draft_model=none triaged=0 selected=0 created=0 quota_exhausted=false",
                flush=True,
            )
            return 0

        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY environment variable is not set.")
        client = _create_genai_client(api_key)

        selected_candidates, triaged_candidates, triage_model, triage_quota_hit = (
            triage_ai_news_candidates(
                client=client,
                active_story_keys=active_story_keys,
                candidates=rss_candidates,
                lab_filters=lab_filters,
            )
        )
        quota_exhausted = triage_quota_hit
        if selected_candidates:
            is_gemma_bf = bool(is_range_bf and resolve_model_chain()[0].startswith("gemma"))
            enriched_selected = enrich_selected_candidates_with_body(
                selected_candidates, max_chars=1200 if is_gemma_bf else 2500
            )
            for cand in enriched_selected:
                src_name = str(cand.get("source_name", "")).strip()
                if src_name:
                    for u in (str(cand.get("url", "")).strip(), str(cand.get("rss_url", "")).strip()):
                        if u:
                            candidate_source_by_url[u] = src_name
            (
                candidates,
                draft_model,
                draft_quota_hit,
                succeeded_urls,
                failed_urls,
                failed_batches,
            ) = request_gemini_ai_news(
                client=client,
                lookback_days=args.lookback_days,
                active_story_keys=active_story_keys,
                candidates=enriched_selected,
                backfill_mode=is_range_bf,
                target_month=target_month,
                start_date=start_date,
                end_date=end_date,
                lab_filters=lab_filters,
            )
            quota_exhausted = quota_exhausted or draft_quota_hit
        else:
            candidates = []

    index_payload = load_news_index()
    index_items: list[dict[str, Any]] = index_payload.setdefault("items", [])
    existing_ids = {str(entry.get("id", "")) for entry in index_items}
    existing_source_urls = {str(entry.get("source_url", "")) for entry in index_items}

    known_tags = load_topic_tags()
    tags_before = list(known_tags)
    created_count = 0
    for item in candidates:
        item.title = normalize_official_company_names(item.title)
        item.summary = normalize_official_company_names(enforce_formal_korean_style(item.summary))
        item.takeaway = normalize_official_company_names(enforce_formal_korean_style(item.takeaway))
        if lab_filters and item.lab not in lab_filters:
            print(f"[SKIP lab_filter mismatch] {item.item_id} ({item.lab})")
            continue
        if item.item_id in reported_map or item.item_id in existing_ids:
            print(f"[SKIP duplicate item_id] {item.item_id}")
            continue
        if item.source_url in existing_source_urls:
            print(f"[SKIP duplicate source_url] {item.source_url}")
            continue
        if not is_clean_ai_news_item(item):
            print(f"[SKIP excluded/filtered] {item.item_id}")
            continue

        story_exists = item.story_key in active_story_keys
        is_followup = False
        if story_exists:
            if not item.is_material_followup or item.followup_type not in (
                "출시",
                "가격 변경",
                "규제",
            ):
                print(f"[SKIP re-report without material update] {item.story_key}")
                continue
            is_followup = True

        display_title = item.title
        if is_followup and not display_title.startswith("[후속]"):
            display_title = f"[후속] {display_title}"

        clean_topic = normalize_single_topic(item.topic, known_tags)

        reported_map[item.item_id] = {
            "story_key": item.story_key,
            "lab": item.lab,
            "title": display_title,
            "published_date": item.published_date,
            "source_url": item.source_url,
            "recorded_at": now_iso,
        }
        active_story_keys.append(item.story_key)
        index_items.insert(
            0,
            {
                "id": item.item_id,
                "title": display_title,
                "original_title": strip_publisher_suffix(item.original_title, item.source_name, item.source_url),
                "date": item.published_date,
                "lab": item.lab,
                "source_type": item.source_type,
                "topic": clean_topic,
                "summary": item.summary,
                "takeaway": item.takeaway,
                "source_name": normalize_publisher_name(
                    candidate_source_by_url.get(item.source_url, item.source_name),
                    item.source_url,
                ),
                "source_url": item.source_url,
                "is_followup": is_followup,
            },
        )
        existing_ids.add(item.item_id)
        existing_source_urls.add(item.source_url)
        seen_urls[item.source_url] = now_iso
        created_count += 1
        print(f"[CREATED] {item.item_id} ({item.lab})")

    # Persist all successfully triaged URLs (including rejected items) only when Stage 2 did not fail on quota.
    # In backfill mode, if selected > 0 produced 0 cards, keep selected URLs unrecorded to avoid cache poisoning.
    seen_added = 0
    if not args.dry_run_fixture:
        selected_url_set = {
            str(cand.get("url", "")).strip()
            for cand in selected_candidates
            if cand.get("url")
        }
        rejected_urls = {
            str(cand.get("url", "")).strip()
            for cand in triaged_candidates
            if str(cand.get("url", "")).strip() and str(cand.get("url", "")).strip() not in selected_url_set
        }
        urls_to_mark: set[str] = set()
        urls_to_mark.update(succeeded_urls)
        if succeeded_urls or (triaged_candidates and not selected_candidates):
            urls_to_mark.update(rejected_urls)
        urls_to_mark.difference_update(failed_urls)
        for cand_url in urls_to_mark:
            if cand_url and cand_url not in seen_urls:
                seen_urls[cand_url] = now_iso
                seen_added += 1

    if known_tags != tags_before:
        TOPIC_TAGS_PATH.write_text(
            json.dumps({"tags": known_tags}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if created_count > 0:
        REPORTED_PATH.write_text(
            json.dumps(reported_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        INDEX_DATA_PATH.write_text(
            json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    elif seen_added > 0 or pruned_changed:
        REPORTED_PATH.write_text(
            json.dumps(reported_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Updated seen_urls (+{seen_added}) / pruned entries; no new frontier AI news cards created.")
    else:
        print("No new frontier AI news cards created.")

    print(
        f"[Summary] triage_model={triage_model} draft_model={draft_model} "
        f"triaged={len(triaged_candidates)} selected={len(selected_candidates)} "
        f"created={created_count} seen_added={seen_added} "
        f"failed_batches={failed_batches} failed_urls={len(failed_urls)} "
        f"quota_exhausted={'true' if quota_exhausted else 'false'}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
