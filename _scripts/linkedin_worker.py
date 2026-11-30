#!/usr/bin/env python3
"""LinkedIn-Only CPR Worker using undetected-chromedriver + Xvfb (Nexus/Zara stack)."""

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

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By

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


def create_driver(profile_dir: Path) -> uc.Chrome:
    opts = uc.ChromeOptions()
    opts.add_argument(f"--user-data-dir={profile_dir}")
    opts.add_argument("--profile-directory=Default")
    opts.add_argument("--window-size=1366,768")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--lang=en-US,en")

    driver = uc.Chrome(
        options=opts,
        browser_executable_path="/usr/bin/chromium",
        driver_executable_path="/usr/bin/chromedriver",
        use_subprocess=True,
    )
    driver.set_page_load_timeout(35)
    return driver


def ensure_linkedin_signed_in(driver: uc.Chrome) -> bool:
    url = driver.current_url or ""
    if "/login" not in url and "/uas/login" not in url and "/authwall" not in url and url.rstrip("/") != "https://www.linkedin.com":
        return True

    log.info("Detected LinkedIn sign-in screen (%s); checking for 'Sign in as'...", url[:80])
    try:
        candidates = driver.find_elements(
            By.XPATH,
            "//button[contains(., 'Sign in as')] | //div[@role='button'][contains(., 'Sign in as')] | //a[contains(., 'Sign in as')] | //button[contains(., 'Continue with Google')]",
        )
        for el in candidates:
            if el.is_displayed():
                log.info("Clicking saved login button: %s", (el.text or "").strip()[:40])
                el.click()
                time.sleep(6.0)
                break

        for _ in range(5):
            cur = driver.current_url or ""
            if "/feed" in cur or "/search/" in cur or "/in/" in cur:
                log.info("Signed in successfully -> %s", cur[:60])
                return True
            time.sleep(2.0)
    except Exception as exc:
        log.warning("Auto sign-in click error: %s", str(exc)[:120])

    cur = driver.current_url or ""
    if "/checkpoint" in cur:
        log.error("LinkedIn hit checkpoint: %s", cur)
        return False
    return "/login" not in cur and "/authwall" not in cur


def search_linkedin_people(driver: uc.Chrome, keywords: str, max_urls: int = 5) -> list[str]:
    url = f"https://www.linkedin.com/search/results/people/?keywords={urllib.parse.quote_plus(keywords)}"
    urls: list[str] = []
    seen: set[str] = set()
    try:
        driver.get(url)
        time.sleep(random.uniform(3.2, 5.2))
        cur = driver.current_url or ""
        if "/login" in cur or "/uas/login" in cur or "/authwall" in cur:
            if not ensure_linkedin_signed_in(driver):
                raise RuntimeError("LINKEDIN_AUTH_WALL")
            driver.get(url)
            time.sleep(random.uniform(3.2, 5.2))

        if "/checkpoint" in (driver.current_url or ""):
            raise RuntimeError("LINKEDIN_AUTH_WALL")

        anchors = driver.find_elements(By.CSS_SELECTOR, "main a[href*='/in/']")
        for a in anchors:
            href = (a.get_attribute("href") or "").split("?")[0].rstrip("/")
            if "/in/" not in href or href.endswith("/in"):
                continue
            if href not in seen:
                seen.add(href)
                urls.append(href)
            if len(urls) >= max_urls:
                break
    except RuntimeError:
        raise
    except Exception as exc:
        log.warning("LinkedIn search err (%s): %s", keywords[:40], str(exc)[:120])
    return urls


def extract_profile_details(driver: uc.Chrome, profile_url: str, college: str, city: str, state: str) -> dict | None:
    try:
        driver.get(profile_url)
        time.sleep(random.uniform(2.8, 4.5))
        cur = driver.current_url or ""
        if "/login" in cur or "/uas/login" in cur or "/authwall" in cur:
            if not ensure_linkedin_signed_in(driver):
                raise RuntimeError("LINKEDIN_AUTH_WALL")
            driver.get(profile_url)
            time.sleep(random.uniform(2.8, 4.5))

        if "/checkpoint" in (driver.current_url or ""):
            raise RuntimeError("LINKEDIN_AUTH_WALL")

        body_text = driver.find_element(By.TAG_NAME, "body").text
        h1_els = driver.find_elements(By.TAG_NAME, "h1")
        name = h1_els[0].text.strip() if h1_els else ""
        if not name:
            return None

        hl_els = driver.find_elements(By.CSS_SELECTOR, "div.text-body-medium")
        headline = hl_els[0].text.strip()[:180] if hl_els else ""

        loc_els = driver.find_elements(By.CSS_SELECTOR, "span.text-body-small.inline.t-black--light.break-words")
        location = loc_els[0].text.strip()[:100] if loc_els else ""

        m_conn = CONN_RE.search(body_text)
        m_fol = FOL_RE.search(body_text)
        connections = m_conn.group(1) if m_conn else None
        followers = m_fol.group(1) if m_fol else None

        email = ""
        other_links: list[str] = []
        try:
            ci_els = driver.find_elements(By.CSS_SELECTOR, "a#top-card-text-details-contact-info")
            if ci_els and ci_els[0].is_displayed():
                ci_els[0].click()
                time.sleep(random.uniform(1.2, 2.0))
                modals = driver.find_elements(By.CSS_SELECTOR, "div.artdeco-modal__content")
                if modals:
                    m_text = modals[0].text
                    emails = EMAIL_RE.findall(m_text)
                    if emails:
                        email = emails[0]
                    for link_el in modals[0].find_elements(By.CSS_SELECTOR, "a[href]"):
                        lh = link_el.get_attribute("href") or ""
                        if lh.startswith("http") and "linkedin.com" not in lh:
                            other_links.append(lh)
                dismiss = driver.find_elements(By.CSS_SELECTOR, "button[aria-label='Dismiss']")
                if dismiss:
                    dismiss[0].click()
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
        }
    except RuntimeError:
        raise
    except Exception as exc:
        log.warning("Profile extract err (%s): %s", profile_url[:45], str(exc)[:120])
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-path", default="/app/cpr_profile")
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

    log.info("LinkedIn-Only UC Worker: %s pending colleges.", len(pending_dirs))
    if not pending_dirs:
        return 0

    driver = create_driver(Path(args.profile_path).resolve())
    changed_files: list[Path] = []
    processed = 0

    try:
        driver.get("https://www.linkedin.com/feed/")
        time.sleep(3.5)
        if not ensure_linkedin_signed_in(driver):
            log.error("Could not sign into LinkedIn on boot (URL: %s).", driver.current_url)
            driver.quit()
            return 1

        for clg_dir in pending_dirs:
            if time.time() >= deadline:
                log.info("Time budget reached; flushing and chaining next cycle.")
                if changed_files:
                    commit_and_push(f"[LinkedIn] Batch (+{len(changed_files)} colleges)", changed_files)
                trigger_next_cycle(args.workflow_file)
                driver.quit()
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

            urls = search_linkedin_people(
                driver,
                f"{q_name} Campus Ambassador OR President OR Lead OR E-Cell OR Coordinator",
                max_urls=5,
            )
            if len(urls) < 3:
                extra = search_linkedin_people(driver, f"{q_name} student", max_urls=5)
                for u in extra:
                    if u not in urls:
                        urls.append(u)
                    if len(urls) >= 5:
                        break

            leads: list[dict] = []
            for u in urls[:5]:
                det = extract_profile_details(driver, u, clg_name, city_name, state_name)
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
            driver.quit()
            return 1
        raise
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    if changed_files:
        commit_and_push(f"[LinkedIn] Final batch (+{len(changed_files)})", changed_files)

    log.info("LinkedIn-Only UC Worker completed! Processed: %s", processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
