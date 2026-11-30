#!/usr/bin/env python3
"""LinkedIn-Only CPR Worker: auto-clicks 'Sign in as', searches LinkedIn directly State -> City -> College."""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path

from playwright.sync_api import sync_playwright

from git_sync import REPO_ROOT, commit_and_push, trigger_next_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("linkedin_only")

TECH_HUB_ORDER = [
    "Delhi",
    "Maharashtra",
    "Karnataka",
    "Tamil Nadu",
    "Telangana",
    "Uttar Pradesh",
    "Gujarat",
    "West Bengal",
    "Rajasthan",
    "Haryana",
    "Punjab",
    "Kerala",
    "Andhra Pradesh",
    "Madhya Pradesh",
]

CONN_RE = re.compile(r"(\d[\d,]*\+?)\s+connections?", re.I)
FOL_RE = re.compile(r"(\d[\d,\.]*[KMBkmb]?)\s+followers?", re.I)
EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")


def clean_college_query(name: str) -> str:
    s = re.sub(r"\(.*?\)", "", name or "").strip()
    s = re.sub(r",.*$", "", s).strip()
    return s


def ordered_state_dirs() -> list[Path]:
    all_dirs = {p.name: p for p in REPO_ROOT.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))}
    ordered: list[Path] = []
    for name in TECH_HUB_ORDER:
        if name in all_dirs:
            ordered.append(all_dirs.pop(name))
    for name in sorted(all_dirs):
        ordered.append(all_dirs[name])
    return ordered


def ensure_linkedin_signed_in(page) -> bool:
    """If LinkedIn shows 'Sign in as ...' saved profile card, click it and wait for feed/redirect."""
    url = page.url or ""
    if "/login" not in url and "/uas/login" not in url and "/authwall" not in url and url.rstrip("/") != "https://www.linkedin.com":
        return True

    log.info("Detected LinkedIn sign-in screen (%s); checking for 'Sign in as' button...", url[:80])
    try:
        # Look for the 'Sign in as ...' card/button
        selectors = [
            "button:has-text('Sign in as')",
            "div[role='button']:has-text('Sign in as')",
            "a:has-text('Sign in as')",
            "button.sign-in-form__submit-btn--full-width",
            "[data-test-id='sign-in-as-button']",
        ]
        clicked = False
        for sel in selectors:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                log.info("Clicking saved account button (%s)...", sel)
                loc.click()
                clicked = True
                break

        if not clicked:
            # Fallback: try Google one-click or 'Sign in' button if present
            g_btn = page.locator("button:has-text('Continue with Google'), div[role='button']:has-text('Continue with Google')").first
            if g_btn.count() > 0 and g_btn.is_visible():
                log.info("Clicking 'Continue with Google'...")
                g_btn.click()
                clicked = True

        if clicked:
            time.sleep(6.0)
            for _ in range(5):
                if "/feed" in page.url or "/search/" in page.url or "/in/" in page.url:
                    log.info("Signed in successfully -> %s", page.url[:60])
                    return True
                time.sleep(2.0)
    except Exception as exc:
        log.warning("Auto sign-in click error: %s", str(exc)[:120])

    if "/checkpoint" in page.url:
        log.error("LinkedIn hit security checkpoint: %s", page.url)
        return False

    return "/login" not in page.url and "/authwall" not in page.url


def recover_page(ctx, page):
    try:
        if not page.is_closed():
            page.close()
    except Exception:
        pass
    return ctx.new_page()


def search_linkedin_people(ctx, page, keywords: str, max_urls: int = 5) -> tuple[list[str], object]:
    url = f"https://www.linkedin.com/search/results/people/?keywords={urllib.parse.quote_plus(keywords)}"
    urls: list[str] = []
    seen: set[str] = set()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        time.sleep(random.uniform(3.0, 5.0))

        if "/login" in page.url or "/uas/login" in page.url or "/authwall" in page.url:
            if not ensure_linkedin_signed_in(page):
                raise RuntimeError("LINKEDIN_AUTH_WALL")
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            time.sleep(random.uniform(3.0, 5.0))

        if "/checkpoint" in page.url:
            raise RuntimeError("LINKEDIN_AUTH_WALL")

        # Only grab profile links inside <main> search results (not sidebar/header)
        anchors = page.query_selector_all("main a[href*='/in/']")
        for a in anchors:
            href = (a.get_attribute("href") or "").split("?")[0].rstrip("/")
            if "/in/" not in href or href.endswith("/in"):
                continue
            if not href.startswith("http"):
                href = "https://www.linkedin.com" + href
            if href not in seen:
                seen.add(href)
                urls.append(href)
            if len(urls) >= max_urls:
                break
    except RuntimeError:
        raise
    except Exception as exc:
        msg = str(exc)
        log.warning("LinkedIn search err (%s): %s", keywords[:40], msg[:120])
        if "crash" in msg.lower() or "closed" in msg.lower():
            page = recover_page(ctx, page)
    return urls, page


def extract_profile_details(ctx, page, profile_url: str, college: str, city: str, state: str) -> tuple[dict | None, object]:
    try:
        page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
        time.sleep(random.uniform(2.8, 4.5))
        if "/login" in page.url or "/uas/login" in page.url or "/authwall" in page.url:
            if not ensure_linkedin_signed_in(page):
                raise RuntimeError("LINKEDIN_AUTH_WALL")
            page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
            time.sleep(random.uniform(2.8, 4.5))

        if "/checkpoint" in page.url:
            raise RuntimeError("LINKEDIN_AUTH_WALL")

        body_text = page.inner_text("body")
        name = ""
        h1 = page.locator("h1").first
        if h1.count() > 0:
            name = h1.inner_text().strip()
        if not name:
            return None, page

        headline = ""
        hl = page.locator("div.text-body-medium").first
        if hl.count() > 0:
            headline = hl.inner_text().strip()[:180]

        location = ""
        loc = page.locator("span.text-body-small.inline.t-black--light.break-words").first
        if loc.count() > 0:
            location = loc.inner_text().strip()[:100]

        m_conn = CONN_RE.search(body_text)
        m_fol = FOL_RE.search(body_text)
        connections = m_conn.group(1) if m_conn else None
        followers = m_fol.group(1) if m_fol else None

        email = ""
        other_links: list[str] = []
        try:
            ci = page.locator("a#top-card-text-details-contact-info").first
            if ci.count() > 0 and ci.is_visible():
                ci.click()
                time.sleep(random.uniform(1.0, 1.8))
                modal = page.locator("div.artdeco-modal__content").first
                if modal.count() > 0:
                    m_text = modal.inner_text()
                    emails = EMAIL_RE.findall(m_text)
                    if emails:
                        email = emails[0]
                    for link_el in modal.query_selector_all("a[href]"):
                        lh = link_el.get_attribute("href") or ""
                        if lh.startswith("http") and "linkedin.com" not in lh:
                            other_links.append(lh)
                close_btn = page.locator("button[aria-label='Dismiss']").first
                if close_btn.count() > 0:
                    close_btn.click()
        except Exception:
            pass

        reach_parts = []
        if connections:
            reach_parts.append(f"Connections: {connections}")
        if followers:
            reach_parts.append(f"Followers: {followers}")

        return {
            "name": name,
            "position": headline or "Student / Campus Leader",
            "college": college,
            "city": city,
            "state": state,
            "location": location,
            "platform": "linkedin",
            "linkedin_url": profile_url,
            "email": email,
            "other_links": other_links[:5],
            "connections": connections,
            "followers": followers,
            "reach_summary": " | ".join(reach_parts),
            "status": "DISCOVERED",
            "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }, page
    except RuntimeError:
        raise
    except Exception as exc:
        msg = str(exc)
        log.warning("Profile extract err (%s): %s", profile_url[:45], msg[:120])
        if "crash" in msg.lower() or "closed" in msg.lower():
            page = recover_page(ctx, page)
        return None, page


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-path", default="cpr_profile")
    parser.add_argument("--workflow-file", default="linkedin_only.yml")
    parser.add_argument("--run-hours", type=float, default=4.5)
    args = parser.parse_args()

    deadline = time.time() + (args.run_hours * 3600) - 900
    pending_dirs: list[Path] = []

    for st_dir in ordered_state_dirs():
        for city_dir in sorted(p for p in st_dir.iterdir() if p.is_dir()):
            for clg_dir in sorted(p for p in city_dir.iterdir() if p.is_dir()):
                cf = clg_dir / "contacts.json"
                if cf.exists():
                    try:
                        ex = json.loads(cf.read_text(encoding="utf-8"))
                        if ex.get("linkedin_done") and ex.get("leads"):
                            continue
                    except Exception:
                        pass
                pending_dirs.append(clg_dir)

    log.info("LinkedIn-Only Worker: %s pending colleges.", len(pending_dirs))
    if not pending_dirs:
        return 0

    profile_dir = Path(args.profile_path).resolve()
    changed_files: list[Path] = []
    processed = 0

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=True,
            viewport={"width": 1366, "height": 768},
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # Boot check: visit LinkedIn feed and auto-click 'Sign in as' if needed
        try:
            page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=35000)
            time.sleep(3.0)
            if not ensure_linkedin_signed_in(page):
                log.error("Could not sign into LinkedIn on boot.")
                ctx.close()
                return 1
        except Exception as exc:
            log.warning("Boot check nav warning: %s", str(exc)[:120])

        try:
            for clg_dir in pending_dirs:
                if time.time() >= deadline:
                    log.info("Time budget reached; flushing and chaining next cycle.")
                    if changed_files:
                        commit_and_push(f"[LinkedIn] Batch (+{len(changed_files)} colleges)", changed_files)
                    trigger_next_cycle(args.workflow_file)
                    ctx.close()
                    return 0

                rel = clg_dir.relative_to(REPO_ROOT)
                state_name, city_name, clg_folder = rel.parts[0], rel.parts[1], rel.parts[2]
                clg_name = clg_folder
                info_file = clg_dir / "college_info.json"
                if info_file.exists():
                    try:
                        clg_name = json.loads(info_file.read_text(encoding="utf-8")).get("name", clg_folder)
                    except Exception:
                        pass

                q_name = clean_college_query(clg_name)
                log.info("[LinkedIn] Searching: %s (%s, %s)", clg_name, city_name, state_name)

                urls, page = search_linkedin_people(
                    ctx,
                    page,
                    f"{q_name} Campus Ambassador OR President OR Lead OR E-Cell OR Coordinator",
                    max_urls=5,
                )
                if len(urls) < 3:
                    extra, page = search_linkedin_people(ctx, page, f"{q_name} student", max_urls=5)
                    for u in extra:
                        if u not in urls:
                            urls.append(u)
                        if len(urls) >= 5:
                            break

                leads: list[dict] = []
                for u in urls[:5]:
                    det, page = extract_profile_details(ctx, page, u, clg_name, city_name, state_name)
                    if det:
                        leads.append(det)

                out = {
                    "college": clg_name,
                    "state": state_name,
                    "city": city_name,
                    "tier": "Tier 2/3",
                    "source": "linkedin_only",
                    "linkedin_done": bool(leads),
                    "discovered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "leads": leads,
                }
                cf = clg_dir / "contacts.json"
                cf.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
                changed_files.append(cf)
                processed += 1

                if len(changed_files) >= 5:
                    commit_and_push(f"[LinkedIn] {city_name}, {state_name} (+{len(changed_files)})", changed_files)
                    changed_files.clear()

        except RuntimeError as exc:
            if "LINKEDIN_AUTH_WALL" in str(exc):
                log.error("Stopping cleanly due to LinkedIn login/checkpoint wall.")
                if changed_files:
                    commit_and_push(f"[LinkedIn] Partial batch before auth wall (+{len(changed_files)})", changed_files)
                ctx.close()
                return 1
            raise

        ctx.close()

    if changed_files:
        commit_and_push(f"[LinkedIn] Final batch (+{len(changed_files)})", changed_files)

    log.info("LinkedIn-Only Worker completed! Processed: %s", processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
