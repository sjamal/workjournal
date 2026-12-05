#!/usr/bin/env python3

"""Fetch your own Azure DevOps work-item comments for a month as journal entries.

Purpose:
- Build cache/ado_comments_cache.json consumed by compile_dashboard.py.
- Find work items you changed since the month started (WIQL: EVER ChangedBy = @me),
  read their comments, and keep only comments you wrote within the month (Eastern time).
- Use each comment's bold dated first line (house style: "**Patch window: done, 2026-12-05**")
  as the entry title; the rest of the comment is the entry body.

Read-only: it makes a WIQL query, a work-item batch read and comment GETs. It never writes to AzDO.

PAT: macOS Keychain (service "azdo-pat"), or the ADO_PAT environment variable for automation.
See get_ado_pat() in fetch_tickets.py.

How to run:
- ./venv/bin/python scripts/fetch_ado_comments.py --month 2026-11
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import requests

from fetch_tickets import ADO_ORG, ADO_PROJECT, get_ado_pat

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
CACHE_FILE = os.path.join(CACHE_DIR, "ado_comments_cache.json")

EASTERN = ZoneInfo("America/Toronto")
COMMENTS_API_VERSION = "7.1-preview.4"
BATCH_SIZE = 200  # workitemsbatch limit
TIMEOUT = 30

BOLD_LEAD_RE = re.compile(r"^\s*(?:\*\*|__)(.+?)(?:\*\*|__)(.*)$")
ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


class _HtmlToText(HTMLParser):
    """Rough HTML-to-Markdown-ish text: keeps bold as ** and block breaks as newlines."""

    BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("strong", "b"):
            self.parts.append("**")
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("strong", "b"):
            self.parts.append("**")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts).replace("\xa0", " ")
        # One line per paragraph/row; table rows become "a | b | c".
        lines = [re.sub(r"^\|\s*", "", line.strip()) for line in raw.split("\n")]
        return "\n".join(line for line in lines if line)


def _comment_text(comment: dict) -> str:
    text = str(comment.get("text") or "")
    if str(comment.get("format", "")).lower() == "markdown":
        return unescape(text).strip()
    parser = _HtmlToText()
    parser.feed(text)
    parser.close()
    return parser.text()


def split_title(text: str) -> tuple[str, str, str, bool]:
    """Return (title, title_date, body, has_bold_title) from a comment's text."""
    lines = text.split("\n")
    idx = next((i for i, line in enumerate(lines) if line.strip()), None)
    if idx is None:
        return "", "", "", False
    first = lines[idx].strip()
    body = "\n".join(lines[idx + 1 :]).strip()
    match = BOLD_LEAD_RE.match(first)
    if match:
        # Bold run at the start of the first line is the title; any text after it on
        # that line (for example "(applied ~12:13, PR 4760)") leads the body.
        title = match.group(1).strip().rstrip(":")
        rest = match.group(2).strip().lstrip(":-–— ").strip()
        body = f"{rest}\n{body}".strip() if rest else body
        date_match = ISO_DATE_RE.search(title)
        return title, date_match.group(1) if date_match else "", body, True
    # No bold heading: use a shortened first line as the title, keep the full text as body.
    title = first if len(first) <= 100 else first[:97].rstrip() + "..."
    return title, "", text.strip(), False


def _month_window(month: str) -> tuple[datetime, datetime]:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=EASTERN)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


def _parse_ado_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _session(pat: str) -> requests.Session:
    session = requests.Session()
    token = base64.b64encode(f":{pat}".encode("utf-8")).decode("utf-8")
    session.headers.update({"Authorization": f"Basic {token}", "Accept": "application/json"})
    return session


def _my_id(session: requests.Session) -> str | None:
    url = f"https://dev.azure.com/{ADO_ORG}/_apis/connectionData"
    resp = session.get(url, timeout=TIMEOUT)
    if resp.status_code != 200:
        print(f"[X] Could not read your AzDO identity ({resp.status_code})")
        return None
    return (resp.json().get("authenticatedUser") or {}).get("id")


def _changed_item_ids(session: requests.Session, start: datetime) -> list[int]:
    url = f"https://dev.azure.com/{ADO_ORG}/{ADO_PROJECT}/_apis/wit/wiql?api-version=7.1"
    # No upper bound: an item you commented on in the month may have changed again since.
    query = f"""
        SELECT [System.Id] FROM WorkItems
        WHERE [System.TeamProject] = @project
          AND EVER [System.ChangedBy] = @me
          AND [System.ChangedDate] >= '{start.strftime("%Y-%m-%d")}'
        ORDER BY [System.ChangedDate] DESC
    """
    resp = session.post(url, json={"query": query}, timeout=TIMEOUT)
    if resp.status_code != 200:
        print(f"[X] WIQL query failed ({resp.status_code})")
        return []
    return [int(ref["id"]) for ref in resp.json().get("workItems", [])]


def _item_details(session: requests.Session, ids: list[int]) -> dict[int, dict]:
    url = f"https://dev.azure.com/{ADO_ORG}/_apis/wit/workitemsbatch?api-version=7.1"
    details: dict[int, dict] = {}
    for i in range(0, len(ids), BATCH_SIZE):
        chunk = ids[i : i + BATCH_SIZE]
        resp = session.post(
            url,
            json={"ids": chunk, "fields": ["System.Id", "System.Title", "System.WorkItemType"], "errorPolicy": "omit"},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            print(f"[!] Work-item batch read failed ({resp.status_code}); titles will be blank for {len(chunk)} items")
            continue
        for item in resp.json().get("value", []) or []:
            if item:
                details[int(item["id"])] = item.get("fields", {})
    return details


def _comments(session: requests.Session, item_id: int) -> list[dict]:
    url = f"https://dev.azure.com/{ADO_ORG}/{ADO_PROJECT}/_apis/wit/workItems/{item_id}/comments"
    params = {"api-version": COMMENTS_API_VERSION, "$top": 200}
    out: list[dict] = []
    while True:
        resp = session.get(url, params=params, timeout=TIMEOUT)
        if resp.status_code != 200:
            print(f"[!] Skipping comments on {item_id} ({resp.status_code})")
            return out
        data = resp.json()
        out.extend(data.get("comments", []) or [])
        token = data.get("continuationToken")
        if not token:
            return out
        params["continuationToken"] = token


def fetch_comments(month: str) -> list[dict]:
    if not all([ADO_ORG, ADO_PROJECT]):
        print("[!] Skipping AzDO comments: missing ADO_ORG/ADO_PROJECT in .env")
        return []
    pat = get_ado_pat()
    if not pat:
        print("[!] Skipping AzDO comments: no PAT in Keychain service 'azdo-pat' and ADO_PAT is not set")
        return []

    start, end = _month_window(month)
    session = _session(pat)
    me = _my_id(session)
    if not me:
        return []

    ids = _changed_item_ids(session, start)
    print(f"[+] Work items you changed since {start:%Y-%m-%d}: {len(ids)}")
    if not ids:
        return []
    details = _item_details(session, ids)

    entries: list[dict] = []
    untitled = 0
    for item_id in ids:
        fields = details.get(item_id, {})
        for comment in _comments(session, item_id):
            if (comment.get("createdBy") or {}).get("id") != me or comment.get("isDeleted"):
                continue
            created = _parse_ado_time(str(comment.get("createdDate", "")))
            if not created:
                continue
            created_local = created.astimezone(EASTERN)
            if not (start <= created_local < end):
                continue
            title, title_date, body, has_bold = split_title(_comment_text(comment))
            if not title:
                continue
            untitled += 0 if has_bold else 1
            entries.append(
                {
                    "source": "Azure DevOps comment",
                    "work_item_id": str(item_id),
                    "work_item_title": str(fields.get("System.Title", "")),
                    "work_item_type": str(fields.get("System.WorkItemType", "")),
                    "comment_id": str(comment.get("id", "")),
                    "created": created_local.isoformat(timespec="minutes"),
                    "date": created_local.strftime("%Y-%m-%d"),
                    "title": title,
                    "title_date": title_date,
                    "has_bold_title": has_bold,
                    "body": body,
                    "url": f"https://dev.azure.com/{ADO_ORG}/{ADO_PROJECT}/_workitems/edit/{item_id}",
                }
            )

    entries.sort(key=lambda e: e["created"])
    print(f"[✓] Your AzDO comments in {month}: {len(entries)}" + (f" ({untitled} without a bold first line)" if untitled else ""))
    return entries


def save_to_cache(data: list[dict]) -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"[✓] AzDO comment cache written: {CACHE_FILE}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch your AzDO work-item comments for a month into cache")
    parser.add_argument("--month", required=True, help="Month scope in YYYY-MM (Eastern time)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    try:
        datetime.strptime(args.month, "%Y-%m")
    except ValueError as exc:
        raise SystemExit("--month must use YYYY-MM") from exc
    try:
        entries = fetch_comments(args.month)
    except requests.RequestException as exc:
        print(f"[X] AzDO request failed: {type(exc).__name__}")
        return
    save_to_cache(entries)


if __name__ == "__main__":
    main()
