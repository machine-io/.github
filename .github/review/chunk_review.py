#!/usr/bin/env python3
"""Chunked advisory AI PR reviewer for machine-io repositories.

Pure Python standard library (3.9+). Splits a unified diff by file (including
git-quoted paths with spaces/escapes), skips lockfiles/generated artifacts/docs,
enforces a hard chunk budget, strictly requires SECTION_MARK to prevent
chain-of-thought leaks, and separates reviewed vs failed/unreviewed files.
"""

from __future__ import annotations

import codecs
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- machine-io-ai-review -->"
SECTION_MARK = "===最终结论==="

DEFAULT_EXCLUDE = re.compile(
    r"(?i)("
    r"(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|Cargo\.lock|uv\.lock|poetry\.lock|Pipfile\.lock|go\.sum|composer\.lock|Gemfile\.lock)$"
    r"|(?:^|/)(?:dist|build|out|\.next|coverage|node_modules|vendor|__pycache__)/"
    r"|\.(?:min\.js|min\.css|map|snap|md|mdx|txt|rst|css|scss|less|svg|png|jpe?g|gif|webp|ico|woff2?|ttf|eot|pdf|xlsx?|docx?|pptx?|mp4|mov|zip|tar|gz)$"
    r"|\.generated\.[^/]+$"
    r"|\.pb\.go$"
    r")"
)

REASONING_BLOCKS = re.compile(
    r"<\s*(?:think|thinking|reasoning)\b[^>]*>.*?</\s*(?:think|thinking|reasoning)\s*>",
    re.DOTALL | re.IGNORECASE,
)
UNCLOSED_REASONING = re.compile(
    r"<\s*(?:think|thinking|reasoning)\b[^>]*>.*",
    re.DOTALL | re.IGNORECASE,
)
STANDALONE_SECTION_MARK = re.compile(r"(?m)^[ \t]*" + re.escape(SECTION_MARK) + r"[ \t]*$")

VALID_VERDICT_PREFIXES = (
    "可以合并",
    "需要作者确认",
    "有阻塞问题",
    "本块未发现问题",
    "未发现问题",
    "未发现实质问题",
)
BULLET_SEVERITY_RE = re.compile(r"^-\s*\[(?:阻塞|重要|小问题)\]\s*(.+)$")
TRUNCATED_BULLET_RE = re.compile(r"^-\s*\[(?:阻塞|重要|小问题)\]\s*$")
CONCLUSION_LINE_RE = re.compile(r"^结论[:：]\s*(可以合并|需要作者确认|有阻塞问题)\s*(.*)$")
LEGACY_VERDICT_LINE_RE = re.compile(r"^(可以合并|需要作者确认|有阻塞问题)\s*[—–-]+\s*(.+)$")
VERDICT_BADGES = {"可以合并": "✅", "需要作者确认": "⚠️", "有阻塞问题": "🚫"}
OUTPUT_SPEC = (
    "输出格式（严格遵守，否则输出作废）："
    "先单独输出一行 ===最终结论===，随后——"
    "①第一行写「结论：」加三选一（可以合并 / 需要作者确认 / 有阻塞问题），"
    "后面可括注问题计数，如「结论：需要作者确认（1 个重要问题，2 个小问题）」；"
    "②第二行写「理由：」一两句判断依据，无问题时说明重点检查了什么；"
    "③发现问题才逐条列出，按 阻塞>重要>小问题 排序，每条固定两行——"
    "「- [阻塞|重要|小问题] `文件路径` 位置 — 问题」"
    "换行缩进两格写「后果：可能后果」，再换行缩进两格写「建议：具体改法」；"
    "无问题就不列条目，禁止编造行号。"
)


def parse_diff_path(header_line: str) -> str | None:
    """Parse target path from a `diff --git ...` header, supporting spaces and git C-quoting."""
    if not header_line.startswith("diff --git "):
        return None
    rest = header_line[len("diff --git ") :].strip()
    tokens: list[str] = []
    idx = 0
    n = len(rest)
    while idx < n and len(tokens) < 2:
        while idx < n and rest[idx] == " ":
            idx += 1
        if idx >= n:
            break
        if rest[idx] == '"':
            idx += 1
            buf: list[str] = []
            while idx < n:
                ch = rest[idx]
                if ch == "\\" and idx + 1 < n:
                    buf.append(rest[idx : idx + 2])
                    idx += 2
                elif ch == '"':
                    idx += 1
                    break
                else:
                    buf.append(ch)
                    idx += 1
            raw = "".join(buf)
            try:
                decoded = codecs.escape_decode(raw.encode("utf-8"))[0].decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                decoded = raw
            tokens.append(decoded)
        else:
            # Handle unquoted paths (including spaces) when right side is `b/...` or `"b/...`
            if len(tokens) == 0:
                split_quoted = rest.find(' "b/', idx)
                split_plain = rest.find(" b/", idx)
                candidates = [p for p in (split_quoted, split_plain) if p != -1]
                if candidates:
                    split_pos = min(candidates)
                    tokens.append(rest[idx:split_pos])
                    idx = split_pos + 1
                    continue
            end = rest.find(" ", idx)
            if end == -1 or len(tokens) == 1:
                tokens.append(rest[idx:])
                idx = n
            else:
                tokens.append(rest[idx:end])
                idx = end
    if len(tokens) != 2:
        return None
    left, right = tokens
    path = right if right != "/dev/null" else left
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path or None


def sanitize_response(raw_text: str, *, finish_reason: str | None = None) -> tuple[str, bool]:
    """Strip reasoning tags and strictly extract structured Chinese verdict after standalone SECTION_MARK.

    Returns (cleaned_text, had_usable_content). Rejects length-truncated responses,
    inline SECTION_MARK occurrences inside draft prose, invalid first lines, and
    dangling empty severity bullets.
    """
    if finish_reason == "length":
        return "", False
    text = REASONING_BLOCKS.sub("", raw_text or "")
    text = UNCLOSED_REASONING.sub("", text).strip()
    matches = list(STANDALONE_SECTION_MARK.finditer(text))
    if not matches:
        return "", False
    text = text[matches[-1].end() :].strip()
    if not text:
        return "", False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "", False
    first_line = lines[0]
    if re.match(
        r"^(?:Okay|So I'm given|Let me|Thinking Process|First, let's|Wait,|让我先|我需要先思考|思考过程)",
        first_line,
        re.IGNORECASE,
    ):
        return "", False
    # Reject dangling/truncated severity bullets like `- [重要]` with no content
    if any(TRUNCATED_BULLET_RE.match(ln) for ln in lines):
        return "", False
    has_valid_first = (
        bool(CONCLUSION_LINE_RE.match(first_line))
        or any(first_line.startswith(prefix) for prefix in VALID_VERDICT_PREFIXES)
        or bool(BULLET_SEVERITY_RE.match(first_line))
    )
    if not has_valid_first:
        return "", False
    return text, True


def normalize_final_body(body: str) -> str:
    """Render the leading conclusion line as a scannable `### badge 结论：…` section header.

    Accepts both the standardized 「结论：三选一」 first line and the legacy
    one-liner (「可以合并 — …」). Bodies without a recognizable conclusion line
    are returned unchanged.
    """
    lines = body.splitlines()
    if not lines:
        return body
    first = lines[0].strip()
    m = CONCLUSION_LINE_RE.match(first)
    legacy_rest: str | None = None
    if m:
        verdict, rest = m.group(1), m.group(2).strip()
        header = f"### {VERDICT_BADGES[verdict]} 结论：{verdict}"
        if rest:
            header += rest if rest.startswith(("（", "(")) else f"（{rest}）"
    else:
        m = LEGACY_VERDICT_LINE_RE.match(first)
        if not m:
            return body
        verdict, legacy_rest = m.group(1), m.group(2).strip()
        header = f"### {VERDICT_BADGES[verdict]} 结论：{verdict}"
    remainder = [ln for ln in lines[1:] if ln.strip()]
    if legacy_rest:
        remainder.insert(0, legacy_rest)
    if not remainder:
        return header
    return "\n".join([header, "", *remainder]).strip()


def should_include(
    path: str,
    include_re: re.Pattern[str] | None,
    extra_exclude_re: re.Pattern[str] | None,
) -> bool:
    if DEFAULT_EXCLUDE.search(path):
        return False
    if extra_exclude_re and extra_exclude_re.search(path):
        return False
    if include_re and not include_re.search(path):
        return False
    return True


def split_and_chunk(
    diff_text: str,
    *,
    include_re: re.Pattern[str] | None = None,
    extra_exclude_re: re.Pattern[str] | None = None,
    max_lines: int = 1200,
    max_chunks: int = 6,
) -> tuple[list[list[tuple[str, str]]], list[str], list[str], list[str], list[str]]:
    """Split unified diff into chunks.

    Returns (chunks, candidate_files, skipped_files, capped_files, truncated_files).
    """
    sections = re.split(r"(?=^diff --git )", diff_text, flags=re.M)
    kept: list[tuple[str, str]] = []
    skipped: list[str] = []
    for block in sections:
        if not block.startswith("diff --git "):
            continue
        header = block.splitlines()[0]
        path = parse_diff_path(header)
        if not path:
            continue
        if should_include(path, include_re, extra_exclude_re):
            kept.append((path, block))
        else:
            skipped.append(path)

    all_chunks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    line_count = 0
    max_chars = max_lines * 140
    truncated: list[str] = []
    for path, block in kept:
        lines = block.count("\n")
        if current and line_count + lines > max_lines:
            all_chunks.append(current)
            current, line_count = [], 0
        if len(block) > max_chars:
            truncated.append(path)
            block = block[:max_chars] + "\n... [diff truncated]\n"
        current.append((path, block))
        line_count += lines
    if current:
        all_chunks.append(current)

    if len(all_chunks) > max_chunks:
        selected = all_chunks[:max_chunks]
        capped = [path for chunk in all_chunks[max_chunks:] for path, _ in chunk]
        selected_set = {path for chunk in selected for path, _ in chunk}
        truncated = [p for p in truncated if p in selected_set]
    else:
        selected = all_chunks
        capped = []
    candidates = [path for chunk in selected for path, _ in chunk]
    return selected, candidates, skipped, capped, truncated


def call_llm(
    messages: list[dict[str, str]],
    *,
    api_base: str,
    api_key: str,
    model: str,
    max_tokens: int = 32768,
    max_attempts: int = 2,
) -> tuple[str, str]:
    """Call OpenAI-compatible chat completions.

    Returns (status, text) where status is 'ok' | 'filtered' | 'error'.
    """
    url = api_base.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "machine-io-ai-review/1.0",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_err: Exception | None = None
    for _attempt in range(max_attempts):
        try:
            with opener.open(req, timeout=600) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                choice = body["choices"][0]
                msg = choice["message"]
                # Never fall back to raw reasoning_content to prevent CoT leakage in PR comments.
                content = msg.get("content") or ""
                cleaned, ok = sanitize_response(content, finish_reason=choice.get("finish_reason"))
                if ok:
                    return "ok", cleaned
                print(
                    f"LLM empty/filtered content: model={body.get('model')} finish={choice.get('finish_reason')} "
                    f"content_len={len(content)} reasoning_len={len(msg.get('reasoning_content') or '')}",
                    file=sys.stderr,
                )
                return "filtered", "（模型未返回带合法结论标记的有效审查正文，已略过以避免输出原始推理草稿。）"
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(
                f"LLM call error on attempt {_attempt + 1}/{max_attempts}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            if _attempt < max_attempts - 1:
                time.sleep(2)
    return "error", f"（模型调用失败：{type(last_err).__name__}）"


def render_report(
    *,
    model: str,
    sha: str,
    parts: list[tuple[int, list[str], str, str]],
    merged_final: tuple[str, str] | None,
    skipped: list[str],
    capped: list[str],
    truncated: list[str],
    max_chunks: int,
) -> str:
    head = f"{MARKER}\n**AI 审查（{model} · `{sha or 'HEAD'}`）**"
    ok_parts = [p for p in parts if p[2] == "ok"]
    failed_parts = [p for p in parts if p[2] != "ok"]
    reviewed_files = [f for _, names, _, _ in ok_parts for f in names]
    unreviewed_files = [f for _, names, _, _ in failed_parts for f in names]
    total_target = len(reviewed_files) + len(unreviewed_files)

    extras: list[str] = []
    if skipped:
        extras.append(f"跳过 {len(skipped)} 个非代码/锁文件")
    if truncated:
        extras.append(f"截断 {len(truncated)} 个超大文件")
    if capped:
        extras.append(f"超出上限 `max_chunks={max_chunks}` 省略 {len(capped)} 个文件")
    extra_note = ("；" + "，".join(extras)) if extras else ""

    if not ok_parts:
        reasons = "; ".join(f"块 {idx + 1}: {body}" for idx, _, _, body in failed_parts)
        file_list = "、".join(f"`{f}`" for f in unreviewed_files)
        return (
            f"{head} — **审查未完成（0/{len(parts)} 块成功，{total_target} 个目标代码文件未完成审查{extra_note}）**。"
            f"仅供参考，不阻塞合并。\n\n"
            f"- 未审文件：{file_list}\n"
            f"- 原因：{reasons}\n"
        )

    joined_ok = "\n\n".join(
        f"### 块 {idx + 1}（{', '.join(names)}）\n{normalize_final_body(body)}"
        for idx, names, _, body in ok_parts
    )
    if len(ok_parts) == 1:
        final_body = normalize_final_body(ok_parts[0][3])
        merge_note = ""
    elif merged_final and merged_final[0] == "ok":
        final_body = normalize_final_body(merged_final[1])
        merge_note = ""
    else:
        final_body = joined_ok
        merge_note = "\n\n> 注：汇总合并阶段未返回有效结构化结论，以下直接展示已通过校验的分块审查结果。\n"

    if failed_parts:
        unrev = "、".join(f"`{f}`" for f in unreviewed_files)
        status_summary = (
            f"**部分完成**（已审 {len(reviewed_files)}/{total_target} 个代码文件，"
            f"{len(ok_parts)}/{len(parts)} 块成功，{len(failed_parts)} 块未完成{extra_note}）"
        )
        failed_section = f"\n\n**未完成审查的文件**：{unrev}\n"
    else:
        status_summary = f"已审 {len(reviewed_files)} 个代码文件（分 {len(parts)} 块）{extra_note}"
        failed_section = ""

    details = (
        f"\n\n<details><summary>分块原始发现（{len(ok_parts)} 块有效）</summary>\n\n{joined_ok}\n</details>\n"
        if len(ok_parts) > 1 and merged_final and merged_final[0] == "ok"
        else "\n"
    )
    return f"{head} — {status_summary}。仅供参考，不阻塞合并。{merge_note}\n\n{final_body}{failed_section}{details}"


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(f"Usage: {argv[0]} <diff_path> <prompt_path> <output_path>", file=sys.stderr)
        return 2

    diff_path, prompt_path, out_path = Path(argv[1]), Path(argv[2]), Path(argv[3])
    api_key = os.environ.get("AI_REVIEW_API_KEY", "").strip()
    if not api_key:
        print("AI_REVIEW_API_KEY missing; skipping.", file=sys.stderr)
        return 0
    api_base = os.environ.get("AI_REVIEW_API_BASE", "").strip()
    model = os.environ.get("AI_REVIEW_MODEL", "").strip()
    if not api_base or not model:
        print("AI_REVIEW_API_BASE or AI_REVIEW_MODEL missing; skipping.", file=sys.stderr)
        return 0
    sha = os.environ.get("REVIEW_SHA", "")[:7]
    include_raw = os.environ.get("AI_REVIEW_INCLUDE_REGEX", "").strip()
    exclude_raw = os.environ.get("AI_REVIEW_EXCLUDE_REGEX", "").strip()
    max_chunks = max(1, int(os.environ.get("AI_REVIEW_MAX_CHUNKS", "6") or "6"))
    max_lines = max(200, int(os.environ.get("AI_REVIEW_MAX_LINES", "1200") or "1200"))

    include_re = re.compile(include_raw) if include_raw else None
    extra_exclude_re = re.compile(exclude_raw) if exclude_raw else None

    diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
    chunks, candidates, skipped, capped, truncated = split_and_chunk(
        diff_text,
        include_re=include_re,
        extra_exclude_re=extra_exclude_re,
        max_lines=max_lines,
        max_chunks=max_chunks,
    )

    head = f"{MARKER}\n**AI 审查（{model} · `{sha or 'HEAD'}`）**"
    if not chunks:
        out_path.write_text(
            f"{head} — 本次改动无须审查的代码文件（已跳过 {len(skipped)} 个文档/锁文件/样式或静态资源）。仅供参考，不阻塞合并。\n",
            encoding="utf-8",
        )
        print(f"files=0 ok_chunks=0 failed_chunks=0 skipped={len(skipped)} capped=0 truncated=0")
        return 0

    rules = prompt_path.read_text(encoding="utf-8").strip()
    sys_msg = (
        "你是代码审查员。只输出最终中文结论与问题列表，禁止输出思考过程或重复指令。"
        "只依据提供的 diff 片段，拿不准请标「待确认」，不要编造行号。"
        f"{OUTPUT_SPEC}"
    )

    def review_one(idx: int, chunk: list[tuple[str, str]]) -> tuple[int, list[str], str, str]:
        names = [name for name, _ in chunk]
        user_msg = (
            f"{rules}\n\n"
            f"这是第 {idx + 1}/{len(chunks)} 块，包含文件：{', '.join(names)}\n"
            f"本块最多输出 6 条发现（格式同系统指令）；未发现问题就不列条目，理由里说明检查了哪些文件。\n"
            f"请先单独输出一行 `{SECTION_MARK}`，再按系统指令的格式输出结论：\n\n"
            + "".join(body for _, body in chunk)
        )
        status, reply = call_llm(
            [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
            api_base=api_base,
            api_key=api_key,
            model=model,
            max_tokens=32768,
        )
        return idx, names, status, reply

    workers = min(4, len(chunks))
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        parts = sorted(pool.map(lambda item: review_one(*item), enumerate(chunks)))

    ok_parts = [p for p in parts if p[2] == "ok"]
    merged_final: tuple[str, str] | None = None
    if len(ok_parts) > 1:
        joined = "\n\n".join(
            f"### 块 {idx + 1}（{', '.join(names)}）\n{body}" for idx, names, _, body in ok_parts
        )
        merge_msg = (
            f"{rules}\n\n"
            "以下是分块审查的初步发现，请去重合并并按严重度排序（最多保留 10 条）。"
            "只保留有明确文件与实质问题的条目，删去空泛建议与思考过程。"
            f"请先单独输出一行 `{SECTION_MARK}`，再按系统指令的格式输出结论：\n\n{joined}"
        )
        merged_final = call_llm(
            [{"role": "system", "content": sys_msg}, {"role": "user", "content": merge_msg}],
            api_base=api_base,
            api_key=api_key,
            model=model,
            max_tokens=32768,
        )

    report = render_report(
        model=model,
        sha=sha,
        parts=parts,
        merged_final=merged_final,
        skipped=skipped,
        capped=capped,
        truncated=truncated,
        max_chunks=max_chunks,
    )
    out_path.write_text(report, encoding="utf-8")
    print(
        f"files={len(candidates)} ok_chunks={len(ok_parts)} failed_chunks={len(parts) - len(ok_parts)} "
        f"skipped={len(skipped)} capped={len(capped)} truncated={len(truncated)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
