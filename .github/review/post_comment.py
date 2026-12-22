#!/usr/bin/env python3
"""Create or update a single sticky PR comment anchored by <!-- machine-io-ai-review -->."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- machine-io-ai-review -->"
BOT_LOGINS = {"github-actions[bot]"}


def github_request(method: str, url: str, token: str, payload: dict | None = None) -> dict | list:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    last_err: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "machine-io-ai-review/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code >= 500 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def find_sticky_comment_id(comments: list[dict], *, allowed_logins: set[str] | None = None) -> int | None:
    """Find the existing sticky bot comment whose body starts with MARKER."""
    logins = BOT_LOGINS if allowed_logins is None else allowed_logins
    for item in comments:
        body = (item.get("body") or "").lstrip()
        if not body.startswith(MARKER):
            continue
        if logins:
            user = item.get("user")
            login = str(user.get("login") or "") if isinstance(user, dict) else ""
            if login not in logins:
                continue
        return int(item["id"])
    return None


def list_all_comments(api_root: str, repo: str, pr_number: str, token: str, max_pages: int = 10) -> list[dict]:
    all_items: list[dict] = []
    for page in range(1, max_pages + 1):
        url = f"{api_root}/repos/{repo}/issues/{pr_number}/comments?per_page=100&page={page}"
        batch = github_request("GET", url, token)
        if not isinstance(batch, list) or not batch:
            break
        all_items.extend(batch)
        if len(batch) < 100:
            break
    return all_items


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"Usage: {argv[0]} <review_markdown_path>", file=sys.stderr)
        return 2

    body = Path(argv[1]).read_text(encoding="utf-8").strip()
    if not body:
        print("Empty review output; skipping comment.")
        return 0
    if not body.startswith(MARKER):
        body = f"{MARKER}\n{body}"
    # GitHub issue comment limit is 65536 chars
    if len(body) > 60000:
        body = body[:59950] + "\n\n…（输出超长已截断）"

    token = os.environ["GH_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    api_root = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    comments = list_all_comments(api_root, repo, pr_number, token)
    existing_id = find_sticky_comment_id(comments)

    if existing_id is not None:
        update_url = f"{api_root}/repos/{repo}/issues/comments/{existing_id}"
        github_request("PATCH", update_url, token, {"body": body})
        print(f"Updated sticky AI review comment #{existing_id}")
    else:
        create_url = f"{api_root}/repos/{repo}/issues/{pr_number}/comments"
        created = github_request("POST", create_url, token, {"body": body})
        cid = created.get("id") if isinstance(created, dict) else "?"
        print(f"Created sticky AI review comment #{cid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
