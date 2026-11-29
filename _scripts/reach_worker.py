#!/usr/bin/env python3
"""1-IP Multi-Window CPR Reach Worker: enriches contacts.json with live LinkedIn & Instagram reach."""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from git_sync import REPO_ROOT, commit_and_push, trigger_next_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("reach")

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


def enrich_linkedin(page, url: str) -> dict:
    out = {"connections": None, "followers": None, "headline": "", "email": ""}
    if not url or "linkedin.com/in/" not in url:
        return out
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        time.sleep(random.uniform(3.0, 5.5))
        body = page.inner_text("body")
        m_conn = CONN_RE.search(body)
        m_fol = FOL_RE.search(body)
        if m_conn:
            out["connections"] = m_conn.group(1)
        if m_fol:
            out["followers"] = m_fol.group(1)
        h2 = page.locator("div.text-body-medium").first
        if h2.count() > 0:
            out["headline"] = h2.inner_text().strip()[:160]
    except Exception as exc:
        log.warning("LinkedIn enrich error (%s): %s", url[:45], exc)
    return out


def enrich_instagram(page, url: str) -> dict:
    out = {"followers": None, "bio": "", "email": ""}
    if not url or "instagram.com/" not in url:
        return out
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        time.sleep(random.uniform(3.0, 5.5))
        body = page.inner_text("body")
        m_fol = FOL_RE.search(body)
        if m_fol:
            out["followers"] = m_fol.group(1)
        emails = [e for e in EMAIL_RE.findall(body) if "instagram.com" not in e.lower()]
        if emails:
            out["email"] = emails[0]
    except Exception as exc:
        log.warning("Instagram enrich error (%s): %s", url[:45], exc)
    return out


def ordered_state_dirs() -> list[Path]:
    all_dirs = {p.name: p for p in REPO_ROOT.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))}
    ordered: list[Path] = []
    for name in TECH_HUB_ORDER:
        if name in all_dirs:
            ordered.append(all_dirs.pop(name))
    for name in sorted(all_dirs):
        ordered.append(all_dirs[name])
    return ordered


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-path", default="cpr_profile")
    parser.add_argument("--workflow-file", default="reach_enrichment.yml")
    parser.add_argument("--run-hours", type=float, default=4.5)
    args = parser.parse_args()

    deadline = time.time() + (args.run_hours * 3600) - 900
    pending_contacts: list[Path] = []

    for st_dir in ordered_state_dirs():
        for city_dir in sorted(p for p in st_dir.iterdir() if p.is_dir()):
            for clg_dir in sorted(p for p in city_dir.iterdir() if p.is_dir()):
                cf = clg_dir / "contacts.json"
                if cf.exists():
                    try:
                        data = json.loads(cf.read_text(encoding="utf-8"))
                        if data.get("discovery_done") and not data.get("reach_enriched"):
                            pending_contacts.append(cf)
                    except Exception:
                        pass

    log.info("Reach Worker: %s colleges ready for live LinkedIn/IG reach enrichment.", len(pending_contacts))
    if not pending_contacts:
        return 0

    profile_dir = Path(args.profile_path).resolve()
    changed_files: list[Path] = []

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=True,
            viewport={"width": 1345, "height": 720},
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-http2", "--disable-blink-features=AutomationControlled"],
        )
        # 3 parallel windows/tabs on 1 IP & 1 CPR profile
        li_page = ctx.pages[0] if ctx.pages else ctx.new_page()
        ig_page = ctx.new_page()

        for cf in pending_contacts:
            if time.time() >= deadline:
                log.info("Time budget reached; pushing and chaining next reach cycle.")
                if changed_files:
                    commit_and_push(f"[Reach] Enriched {len(changed_files)} colleges", changed_files)
                trigger_next_cycle(args.workflow_file)
                ctx.close()
                return 0

            data = json.loads(cf.read_text(encoding="utf-8"))
            log.info("[Reach] Enriching: %s (%s, %s)", data.get("college"), data.get("city"), data.get("state"))

            for club in data.get("clubs", [])[:3]:
                if club.get("platform") == "instagram" and club.get("url"):
                    ig_res = enrich_instagram(ig_page, club["url"])
                    club["followers"] = ig_res["followers"]
                    if not club.get("email") and ig_res["email"]:
                        club["email"] = ig_res["email"]

            for lead in data.get("leads", [])[:5]:
                li_url = lead.get("linkedin_url") or ""
                if li_url:
                    li_res = enrich_linkedin(li_page, li_url)
                    lead["connections"] = li_res["connections"]
                    lead["followers"] = li_res["followers"]
                    if li_res["headline"]:
                        lead["position"] = li_res["headline"]
                    parts = []
                    if li_res["connections"]:
                        parts.append(f"LI Conn: {li_res['connections']}")
                    if li_res["followers"]:
                        parts.append(f"LI Fol: {li_res['followers']}")
                    lead["reach_summary"] = " | ".join(parts)

            data["reach_enriched"] = True
            data["enriched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            cf.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            changed_files.append(cf)

            if len(changed_files) >= 5:
                commit_and_push(f"[Reach] Enriched {data.get('city')}, {data.get('state')} (+{len(changed_files)})", changed_files)
                changed_files.clear()

        ctx.close()

    if changed_files:
        commit_and_push(f"[Reach] Final enrichment batch (+{len(changed_files)})", changed_files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
