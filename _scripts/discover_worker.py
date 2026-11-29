#!/usr/bin/env python3
"""No-login parallel discovery worker: finds clubs, LinkedIn/IG links, and emails State -> City -> College."""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from html import unescape
from pathlib import Path

from git_sync import REPO_ROOT, commit_and_push, trigger_next_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("discover")

EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
DDG_LINK_RE = re.compile(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
DDG_SNIP_RE = re.compile(r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', re.S)
TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(html_str: str) -> str:
    return re.sub(r"\s+", " ", unescape(TAG_RE.sub(" ", html_str or ""))).strip()


def _decode_ddg_url(href: str) -> str:
    if "uddg=" in href:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        if "uddg" in qs:
            return qs["uddg"][0]
    return href


def ddg_search(query: str, max_results: int = 8) -> list[dict[str, str]]:
    url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            html_body = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        log.warning("DDG search error (%s): %s", query[:40], exc)
        return []

    links = DDG_LINK_RE.findall(html_body)
    snips = DDG_SNIP_RE.findall(html_body)
    results = []
    for i, (href, raw_title) in enumerate(links[:max_results]):
        real_url = _decode_ddg_url(href)
        title = _strip_tags(raw_title)
        snippet = _strip_tags(snips[i]) if i < len(snips) else ""
        if real_url.startswith("http"):
            results.append({"title": title, "url": real_url, "snippet": snippet[:400]})
    return results


def discover_college(college_name: str, city: str, state: str) -> dict:
    clubs: list[dict] = []
    leads: list[dict] = []
    seen: set[str] = set()

    club_queries = [
        f'"{college_name}" (E-Cell OR GDG OR IEEE OR ACM OR "tech club" OR "coding club" OR "student council")',
        f'site:instagram.com "{college_name}" (ecell OR "tech" OR council OR club OR fest)',
    ]
    leader_queries = [
        f'site:linkedin.com/in "{college_name}" ("Campus Ambassador" OR "President" OR "Lead" OR "Community" OR "Marketing" OR "Coordinator")',
        f'site:linkedin.com/in "{college_name}" ("E-Cell" OR "GDG" OR "IEEE" OR "ACM" OR "Tech")',
    ]

    for q in club_queries:
        for h in ddg_search(q, max_results=6):
            u = h["url"].split("?")[0]
            if u in seen:
                continue
            seen.add(u)
            plat = "instagram" if "instagram.com" in u else ("linkedin" if "linkedin.com" in u else "web")
            emails = [e for e in EMAIL_RE.findall(h["snippet"]) if not e.lower().endswith((".png", ".jpg"))]
            clubs.append({
                "name": h["title"][:120],
                "platform": plat,
                "url": u,
                "email": emails[0] if emails else "",
                "followers": None,
                "snippet": h["snippet"],
            })
        time.sleep(random.uniform(1.2, 2.5))

    for q in leader_queries:
        for h in ddg_search(q, max_results=6):
            u = h["url"].split("?")[0]
            if u in seen or "linkedin.com/in/" not in u:
                continue
            seen.add(u)
            title = h["title"]
            name = title.split(" - ")[0].split(" | ")[0].strip()
            pos = title.split(" - ")[1].split(" | ")[0].strip() if " - " in title else "Student Leader"
            emails = [e for e in EMAIL_RE.findall(h["snippet"]) if not e.lower().endswith((".png", ".jpg"))]
            leads.append({
                "name": name,
                "position": pos[:120],
                "college": college_name,
                "city": city,
                "state": state,
                "platform": "linkedin",
                "linkedin_url": u,
                "instagram_url": "",
                "email": emails[0] if emails else "",
                "github_url": "",
                "connections": None,
                "followers": None,
                "reach_summary": "",
                "status": "DISCOVERED",
            })
            if len(leads) >= 5:
                break
        time.sleep(random.uniform(1.2, 2.5))

    return {
        "college": college_name,
        "state": state,
        "city": city,
        "tier": "Tier 2/3",
        "discovery_done": True,
        "reach_enriched": False,
        "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "clubs": clubs[:10],
        "leads": leads[:5],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--states", required=True, help="Comma-separated state folder names")
    parser.add_argument("--workflow-file", required=True)
    parser.add_argument("--run-hours", type=float, default=4.5)
    args = parser.parse_args()

    states = [s.strip() for s in args.states.split(",") if s.strip()]
    deadline = time.time() + (args.run_hours * 3600) - 900  # 15m margin

    pending_paths: list[Path] = []
    changed_files: list[Path] = []
    processed = 0

    for st_name in states:
        st_dir = REPO_ROOT / st_name
        if not st_dir.is_dir():
            continue
        for city_dir in sorted(p for p in st_dir.iterdir() if p.is_dir()):
            for clg_dir in sorted(p for p in city_dir.iterdir() if p.is_dir()):
                contacts_file = clg_dir / "contacts.json"
                if contacts_file.exists():
                    try:
                        existing = json.loads(contacts_file.read_text(encoding="utf-8"))
                        if existing.get("discovery_done"):
                            continue
                    except Exception:
                        pass
                pending_paths.append(clg_dir)

    log.info("Worker %s: %s pending colleges across %s states.", args.worker_id, len(pending_paths), len(states))

    for clg_dir in pending_paths:
        if time.time() >= deadline:
            log.info("Time budget reached; flushing and chaining next cycle.")
            if changed_files:
                commit_and_push(f"[W{args.worker_id}] Discovery batch ({len(changed_files)} colleges)", changed_files)
            trigger_next_cycle(args.workflow_file)
            return 0

        rel = clg_dir.relative_to(REPO_ROOT)
        state_name, city_name, clg_name = rel.parts[0], rel.parts[1], rel.parts[2]
        info_file = clg_dir / "college_info.json"
        if info_file.exists():
            try:
                clg_name = json.loads(info_file.read_text(encoding="utf-8")).get("name", clg_name)
            except Exception:
                pass

        log.info("[W%s] Discovering: %s (%s, %s)", args.worker_id, clg_name, city_name, state_name)
        data = discover_college(clg_name, city_name, state_name)
        contacts_file = clg_dir / "contacts.json"
        contacts_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        changed_files.append(contacts_file)
        processed += 1

        if len(changed_files) >= 5:
            commit_and_push(f"[W{args.worker_id}] Discovery: {city_name}, {state_name} (+{len(changed_files)})", changed_files)
            changed_files.clear()

    if changed_files:
        commit_and_push(f"[W{args.worker_id}] Final discovery batch (+{len(changed_files)})", changed_files)

    log.info("Worker %s finished ALL assigned states! Total processed this run: %s", args.worker_id, processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
