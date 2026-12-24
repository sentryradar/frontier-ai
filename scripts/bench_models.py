"""Temporary 1-time benchmark comparing 4 models on identical article body input."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
from typing import Any

import requests

from generate_ai_news_draft import (
    AiNewsBatchResponse,
    _create_genai_client,
    build_prompt,
    extract_json_text,
    strip_schema_constraints,
)

TARGET_URL = (
    "https://www.theverge.com/ai-artificial-intelligence/1059950/"
    "openai-solves-another-millennium-prize-mathematics-problem"
)
MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-3.8-flash",
    "gemma-4-31b-it",
)
SYSTEM_INSTRUCTION = (
    "당신은 프론티어 AI 연구소와 컴퓨트 인프라 소식만 엄선해 카드 한 장으로 압축하는 중립적 리서치 에디터입니다. "
    "어느 모델로 실행되든 summary와 takeaway의 모든 문장은 예외 없이 정중한 격식체('~습니다.', '~입니다.')로만 작성하고, "
    "평서체('~다.', '~했다.', '~된다.')나 개조식('~함', '~임')은 절대 사용하지 마십시오. 1카드 1뉴스 원칙을 반드시 지키십시오."
)


def fetch_article_excerpt(url: str, max_chars: int = 3000) -> str:
    """Fetch public article HTML and return a clean ~3,000-char body excerpt containing key terms."""
    resp = requests.get(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
        timeout=15,
    )
    print(f"[FETCH] HTTP {resp.status_code}, raw_len={len(resp.text)}", flush=True)
    resp.raise_for_status()

    article_match = re.search(r"(?is)<article\b.*?</article>", resp.text)
    raw_html = article_match.group(0) if article_match else resp.text
    cleaned_html = re.sub(
        r"(?is)<(script|style|noscript|header|footer|nav|aside|svg)\b.*?</\1>",
        " ",
        raw_html,
    )
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", cleaned_html))
    text = re.sub(r"\s+", " ", text).strip()

    lowered = text.lower()
    birch_idx = lowered.find("birch")
    if birch_idx != -1 and birch_idx > max_chars - 500:
        start = max(0, birch_idx - 1200)
        excerpt = text[start : start + max_chars].strip()
    else:
        excerpt = text[:max_chars].strip()

    if "birch" not in excerpt.lower():
        full_lower = re.sub(
            r"\s+",
            " ",
            html_lib.unescape(
                re.sub(
                    r"<[^>]+>",
                    " ",
                    re.sub(
                        r"(?is)<(script|style|noscript)\b.*?</\1>",
                        " ",
                        resp.text,
                    ),
                )
            ),
        ).strip()
        fallback_idx = full_lower.lower().find("birch")
        if fallback_idx != -1:
            start = max(0, fallback_idx - 1200)
            excerpt = full_lower[start : start + max_chars].strip()

    print(
        f"[EXCERPT] len={len(excerpt)} has_birch={'birch' in excerpt.lower()} "
        f"has_swinnerton={'swinnerton' in excerpt.lower()}",
        flush=True,
    )
    print(f"[EXCERPT_PREVIEW] {excerpt[:300]}", flush=True)
    return excerpt


def call_single_model(
    client: Any,
    model_name: str,
    prompt: str,
    schema: dict[str, Any],
) -> None:
    """Invoke a single model with identical prompt and log compatibility/result."""
    gen_config: dict[str, Any] = {
        "thinking_level": "low",
        "max_output_tokens": 4096,
    }
    response_format: dict[str, Any] | None = {
        "type": "text",
        "mime_type": "application/json",
        "schema": schema,
    }
    effective_prompt = prompt

    for step in range(1, 4):
        start = time.monotonic()
        mode_desc = (
            f"thinking_level={'yes' if 'thinking_level' in gen_config else 'no'}, "
            f"response_format={'schema' if response_format else 'plain'}"
        )
        try:
            kwargs: dict[str, Any] = {
                "model": model_name,
                "system_instruction": SYSTEM_INSTRUCTION,
                "input": effective_prompt,
                "generation_config": dict(gen_config),
                "store": False,
                "timeout": 90.0,
            }
            if response_format is not None:
                kwargs["response_format"] = response_format
            interaction = client.interactions.create(**kwargs)
            elapsed = time.monotonic() - start
            raw_text = extract_json_text(interaction)
            print(
                f"\n=== MODEL: {model_name} (elapsed={elapsed:.2f}s, {mode_desc}) ===",
                flush=True,
            )
            try:
                parsed = json.loads(raw_text)
                print(json.dumps(parsed, ensure_ascii=False, indent=2), flush=True)
            except json.JSONDecodeError:
                print(f"[RAW_TEXT]\n{raw_text}", flush=True)
            return
        except Exception as exc:  # noqa: BLE001
            elapsed = time.monotonic() - start
            err_msg = str(exc)
            err_lower = err_msg.lower()
            print(
                f"[MODEL_ERROR] {model_name} step={step} ({elapsed:.2f}s, {mode_desc}): "
                f"{type(exc).__name__}: {err_msg}",
                flush=True,
            )
            if (
                model_name.startswith("gemma")
                and "thinking_level" in gen_config
                and ("thinking" in err_lower or "invalid" in err_lower or "400" in err_lower)
            ):
                print(
                    f"[COMPAT_RETRY] {model_name}: retrying without thinking_level",
                    flush=True,
                )
                gen_config.pop("thinking_level", None)
                continue
            if (
                model_name.startswith("gemma")
                and response_format is not None
                and ("response_format" in err_lower or "schema" in err_lower or "json" in err_lower or "400" in err_lower)
            ):
                print(
                    f"[COMPAT_RETRY] {model_name}: retrying without response_format (plain JSON prompt)",
                    flush=True,
                )
                response_format = None
                effective_prompt = (
                    prompt
                    + "\n\n반드시 마크다운 코드펜스 없이 아래 JSON 스키마에 맞는 순수 JSON만 반환하십시오:\n"
                    + json.dumps(schema, ensure_ascii=False)
                )
                continue
            return


def main() -> int:
    """Run identical-input benchmark across all target models."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    excerpt = fetch_article_excerpt(TARGET_URL, max_chars=3000)
    candidate = {
        "source_name": "The Verge",
        "source_tier": "tier3_media",
        "title": "OpenAI claims it solved another Millennium Prize mathematics problem",
        "url": TARGET_URL,
        "published_date": "2026-12-20",
        "snippet": excerpt,
    }
    prompt = build_prompt(
        lookback_days=7,
        active_story_keys=[],
        candidates=[candidate],
    )
    schema = strip_schema_constraints(AiNewsBatchResponse.model_json_schema())
    client = _create_genai_client(api_key)

    print(f"[BENCH] prompt_chars={len(prompt)}, models={list(MODELS)}", flush=True)
    for idx, model_name in enumerate(MODELS):
        call_single_model(client, model_name, prompt, schema)
        if idx < len(MODELS) - 1:
            time.sleep(3.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
