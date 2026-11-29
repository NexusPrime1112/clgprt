#!/usr/bin/env python3
"""Parallel discovery worker using Playwright Chromium (Bing/Google) + GitHub API."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

from git_sync import REPO_ROOT, commit_and_push, trigger_next_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("discover")

EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")


def github_student_search(college_name: str, city: str) -> list[dict]:
    """Use authenticated GitHub API (zero blocks) to find technical students & campus orgs."""
    token = os.environ.get("GH_PAT", "").strip()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "NexusClgPrt/1.0"}
    if token:
        headers["Authorization"] = f"token {token}"

    # Shorten very long college names for better GitHub bio matching
    short_name = re.sub(r"\(.*?\)", "", college_name).strip()
    if len(short_name) > 45:
        short_name = " ".join(short_name.split()[:5])

    q = urllib.parse.quote_plus(f'"{short_name}"')
    url = f"https://api.github.com/search/users?q={q}&per_page=5"
    leads: list[dict] = []
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            items = json.loads(r.read().decode()).get("items", [])
        for u in items[:4]:
            u_req = urllib.request.Request(u["url"], headers=headers)
            with urllib.request.urlopen(u_req, timeout=15) as ur:
                prof = json.loads(ur.read().decode())
            blog = (prof.get("blog") or "").strip()
            li_url = blog if "linkedin.com" in blog else ""
            leads.append({
                "name": prof.get("name") or prof.get("login") or "",
                "position": (prof.get("bio") or "GitHub Student/Org")[:120],
                "college": college_name,
                "city": city,
                "platform": "github",
                "linkedin_url": li_url,
                "instagram_url": "",
                "email": prof.get("email") or "",
                "github_url": prof.get("html_url") or "",
                "twitter_url": f"https://x.com/{prof['twitter_username']}" if prof.get("twitter_username") else "",
                "connections": None,
                "followers": str(prof.get("followers", 0)),
                "reach_summary": f"GH Fol: {prof.get('followers', 0)}",
                "status": "DISCOVERED",
            })
    except Exception as exc:
        log.debug("GitHub search skipped/err: %s", exc)
    return leads


def _safe_reset_page(context, page):
    try:
        page.goto("about:blank", timeout=5000)
        return page
    except Exception:
        try:
            page.close()
        except Exception:
            pass
        return context.new_page()


def browser_search(context, page, query: str, max_results: int = 6) -> tuple[bool, list[dict[str, str]], object]:
    """Search Yahoo -> Bing -> Google using Chromium with clean page resets."""
    # 1. Try Yahoo (very reliable on Ubuntu/Azure)
    try:
        y_url = f"https://search.yahoo.com/search?p={urllib.parse.quote_plus(query)}"
        page.goto(y_url, wait_until="domcontentloaded", timeout=20000)
        time.sleep(random.uniform(1.5, 2.8))
        items = page.query_selector_all("div.dd.algo, li div.algo")
        if items:
            results = []
            for item in items[:max_results]:
                a_el = item.query_selector("h3 a, a[href]")
                if not a_el:
                    continue
                href = a_el.get_attribute("href") or ""
                if "r.search.yahoo.com" in href and "/RU=" in href:
                    try:
                        href = urllib.parse.unquote(href.split("/RU=")[1].split("/RK=")[0])
                    except Exception:
                        pass
                title = (a_el.inner_text() or "").strip()
                snippet = (item.inner_text() or "").strip()
                if href.startswith("http") and "yahoo.com" not in href:
                    results.append({"title": title, "url": href, "snippet": snippet[:400]})
            return True, results, page
    except Exception as exc:
        log.warning("Yahoo search err: %s", str(exc)[:120])
        page = _safe_reset_page(context, page)

    # 2. Try Bing
    try:
        bing_url = f"https://www.bing.com/search?q={urllib.parse.quote_plus(query)}&count=10"
        page.goto(bing_url, wait_until="domcontentloaded", timeout=20000)
        time.sleep(random.uniform(1.5, 2.8))
        items = page.query_selector_all("li.b_algo")
        if items:
            results = []
            for item in items[:max_results]:
                a_el = item.query_selector("h2 a")
                if not a_el:
                    continue
                href = a_el.get_attribute("href") or ""
                title = (a_el.inner_text() or "").strip()
                snippet = (item.inner_text() or "").strip()
                if href.startswith("http"):
                    results.append({"title": title, "url": href, "snippet": snippet[:400]})
            return True, results, page
    except Exception as exc:
        log.warning("Bing search err: %s", str(exc)[:120])
        page = _safe_reset_page(context, page)

    # 3. Fallback to Google
    try:
        g_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query)}&num=10"
        page.goto(g_url, wait_until="domcontentloaded", timeout=20000)
        time.sleep(random.uniform(2.0, 3.0))
        if "sorry/index" not in page.url:
            items = page.query_selector_all("div.g")
            results = []
            for item in items[:max_results]:
                a_el = item.query_selector("a[href]")
                h3_el = item.query_selector("h3")
                if not a_el or not h3_el:
                    continue
                href = a_el.get_attribute("href") or ""
                if href.startswith("http") and "google.com" not in href:
                    results.append({
                        "title": h3_el.inner_text().strip(),
                        "url": href,
                        "snippet": item.inner_text().strip()[:400],
                    })
            return True, results, page
    except Exception as exc:
        log.warning("Google fallback err: %s", str(exc)[:120])
        page = _safe_reset_page(context, page)

    return False, [], page


def discover_college(context, page, college_name: str, city: str, state: str) -> tuple[dict | None, object]:
    clubs: list[dict] = []
    leads: list[dict] = []
    seen: set[str] = set()
    any_ok = False

    club_queries = [
        f'"{college_name}" (E-Cell OR GDG OR IEEE OR ACM OR "tech club" OR "coding club" OR "student council")',
        f'site:instagram.com "{college_name}" (ecell OR tech OR council OR club OR fest)',
    ]
    leader_queries = [
        f'site:linkedin.com/in "{college_name}" ("Campus Ambassador" OR "President" OR "Lead" OR "Community" OR "Marketing" OR "Coordinator")',
    ]

    for q in club_queries:
        ok, hits, page = browser_search(context, page, q, max_results=5)
        any_ok = any_ok or ok
        for h in hits:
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

    for q in leader_queries:
        ok, hits, page = browser_search(context, page, q, max_results=6)
        any_ok = any_ok or ok
        for h in hits:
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

    # Add GitHub student/org leads (authenticated API, never blocked)
    gh_leads = github_student_search(college_name, city)
    for gl in gh_leads:
        gl["state"] = state
        leads.append(gl)
    if gh_leads:
        any_ok = True

    if not any_ok:
        return None, page  # Do NOT save empty file if all search engines failed

    return {
        "college": college_name,
        "state": state,
        "city": city,
        "tier": "Tier 2/3",
        "discovery_done": True,
        "reach_enriched": False,
        "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "clubs": clubs[:10],
        "leads": leads[:8],
    }, page


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--states", required=True)
    parser.add_argument("--workflow-file", required=True)
    parser.add_argument("--run-hours", type=float, default=4.5)
    args = parser.parse_args()

    states = [s.strip() for s in args.states.split(",") if s.strip()]
    deadline = time.time() + (args.run_hours * 3600) - 900

    pending_paths: list[Path] = []
    for st_name in states:
        st_dir = REPO_ROOT / st_name
        if not st_dir.is_dir():
            continue
        for city_dir in sorted(p for p in st_dir.iterdir() if p.is_dir()):
            for clg_dir in sorted(p for p in city_dir.iterdir() if p.is_dir()):
                cf = clg_dir / "contacts.json"
                if cf.exists():
                    try:
                        ex = json.loads(cf.read_text(encoding="utf-8"))
                        if ex.get("discovery_done") and (ex.get("clubs") or ex.get("leads")):
                            continue
                    except Exception:
                        pass
                pending_paths.append(clg_dir)

    log.info("Worker %s: %s pending colleges across %s states.", args.worker_id, len(pending_paths), len(states))
    if not pending_paths:
        return 0

    changed_files: list[Path] = []
    processed = 0

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-http2", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 768},
        )
        page = context.new_page()

        for clg_dir in pending_paths:
            if time.time() >= deadline:
                log.info("Time budget reached; flushing and chaining next cycle.")
                if changed_files:
                    commit_and_push(f"[W{args.worker_id}] Discovery batch (+{len(changed_files)})", changed_files)
                trigger_next_cycle(args.workflow_file)
                browser.close()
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
            data, page = discover_college(context, page, clg_name, city_name, state_name)
            if data is None:
                log.warning("[W%s] Search unavailable for %s; backing off 15s.", args.worker_id, clg_name)
                time.sleep(15)
                continue

            cf = clg_dir / "contacts.json"
            cf.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            changed_files.append(cf)
            processed += 1

            if len(changed_files) >= 5:
                commit_and_push(f"[W{args.worker_id}] Discovery: {city_name}, {state_name} (+{len(changed_files)})", changed_files)
                changed_files.clear()

        browser.close()

    if changed_files:
        commit_and_push(f"[W{args.worker_id}] Final discovery batch (+{len(changed_files)})", changed_files)

    log.info("Worker %s finished! Processed this run: %s", args.worker_id, processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
