#!/usr/bin/env python3
"""
dealer_lead.py - submit a test inquiry on a car dealership website.

Given only a dealership homepage URL, the tool:
  1. opens the homepage and waits for any automatic bot check to clear,
  2. finds and opens the NEW-vehicle inventory page,
  3. picks a vehicle and opens its details page (VDP),
  4. finds the lead form on that page (inline, in a modal, or in an iframe),
     fills it with the test contact details and submits it,
  5. reports whether the site confirmed receipt.

Rule-based only (Playwright + heuristics). No LLM calls at runtime.

Usage:
  python dealer_lead.py https://www.somedealer.com [more urls...] [--dry-run] [--headless]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.async_api import async_playwright, Page, Frame, ElementHandle, Error as PWError

# ---------------------------------------------------------------- test identity
LEAD = {
    "first": "Test",
    "last": "Lead",
    "phone": "847-654-3210",
    "email": "test@gmail.com",
    "message": "Is this vehicle still available? (Test inquiry - please disregard.)",
}

# ---------------------------------------------------------------- patterns
CHALLENGE_TITLE = re.compile(r"just a moment|attention required|access denied|pardon our interruption|"
                             r"request unsuccessful|security check|are you a robot|verify you are human", re.I)
CHALLENGE_BODY = re.compile(r"verifying you are human|verify you are human|performing security verification|"
                            r"checking your browser|enable javascript and cookies to continue|"
                            r"incapsula incident|you don't have permission to access|press (and|&) hold", re.I)

NEW_INV_TEXT = re.compile(r"^\s*(view |shop |search |browse |see |all )?(all )?new (inventory|vehicles|cars|"
                          r"trucks|cars (&|and) trucks|vehicle inventory|car inventory)\s*$|^\s*new\s*$|"
                          r"^\s*(shop|search|browse) new\s*$", re.I)
NEW_INV_HREF = re.compile(r"/new-inventory/(index\.htm)?/?$|/new-vehicles/?$|/searchnew\.aspx|/inventory/new/?$|"
                          r"/new-inventory/?$|/new-cars/?$|/new/?$|/new-cars-for-sale|/new-vehicles-for-sale|"
                          r"/inventory/?\?.*(type|condition|status)=new|/vehicles/new|/new-inventory\.htm|"
                          r"/new-trucks|/inventory/new-", re.I)
NOT_NEW = re.compile(r"used|pre-?owned|certified|\bcpo\b|special|lease|financ|research|compare|-vs-|parts|"
                     r"service|in-transit|commercial-fleet|incentive|offers|showroom|model-info|reviews?\b|"
                     r"trade|value|credit|blog|career", re.I)

VIN_RE = re.compile(r"(?<![A-Za-z0-9])([A-HJ-NPR-Z0-9]{17})(?![A-Za-z0-9])", re.I)
VDP_HREF = re.compile(r"/new/[^/]+/(19|20)\d\d-[^/]+\.htm|/inventory/new-(19|20)\d\d-|/vehicle-details/|"
                      r"/viewdetails/|/new-(19|20)\d\d-|/(19|20)\d\d-[a-z0-9-]+-[A-HJ-NPR-Z0-9]{17}|"
                      r"/vehicle/(19|20)\d\d|/detail/|/vdp/|/auto/new-", re.I)

# CTAs that usually open a lead form for the vehicle, best first.
CTA_PATTERNS = [
    r"confirm availability", r"check availability", r"is (it|this( vehicle)?) (still )?available",
    r"request (more )?info(rmation)?", r"get more info", r"more info",
    r"ask (a|us a)? ?question", r"i'?m interested", r"request (a )?quote", r"get (a )?quote",
    r"e-?price", r"get (today'?s|our best|best|internet|instant|your) price", r"unlock (price|savings|this price)",
    r"request price", r"price alert", r"contact (us|dealer|seller)", r"text us", r"schedule (a )?test drive",
    r"make (an )?offer",
]
CTA_RE = [re.compile(p, re.I) for p in CTA_PATTERNS]

SUCCESS_RE = re.compile(
    r"thank(s| you)( so much)?( for| for your|!|\.|,| we)|we('ve| have) (received|got) your|"
    r"(has|have) been (sent|submitted|received)|successfully (submitted|sent)|submission (was )?successful|"
    r"we('ll| will) (be in touch|contact you|get back|reach out|respond)|(someone|a representative|"
    r"our team|a member of our team|a specialist) will (contact|be in touch|reach out|get back)|"
    r"(request|message|inquiry|lead) (has been |was )?(sent|received|submitted)|your (request|inquiry|message) is on its way|"
    r"we received your|availability requested|"
    r"will (contact|reach out to|get back to|be in touch with|follow up with) you|"
    r"(representative|manager|specialist|consultant|someone)[^.]{0,40} will (contact|reach out|be in touch|get back)", re.I)
ERROR_RE = re.compile(r"(is|are) required|required field|please (enter|provide|complete|fill)|invalid|"
                      r"not a valid|error occurred|something went wrong|try again", re.I)


@dataclass
class Result:
    input_url: str
    status: str = "FAILED"          # CONFIRMED | NOT_CONFIRMED | BLOCKED | FAILED | DRY_RUN
    step: str = ""                  # last step reached
    reason: str = ""
    dealer_zip: str | None = None
    inventory_url: str | None = None
    vehicle_url: str | None = None
    form_trigger: str | None = None
    fields_filled: dict = field(default_factory=dict)
    confirmation_text: str | None = None
    post_requests: list = field(default_factory=list)
    screenshots: list = field(default_factory=list)
    seconds: float = 0.0


class Blocked(Exception):
    pass


# ================================================================ helpers
def host(u: str) -> str:
    return urlparse(u).netloc.lower().removeprefix("www.")


def same_site(u: str, base: str) -> bool:
    h, b = host(u), host(base)
    return bool(h) and (h == b or h.endswith("." + b) and not h.startswith("express."))


async def safe_title(page: Page) -> str:
    try:
        return await page.title()
    except PWError:
        return ""


async def body_text(frame) -> str:
    try:
        return await frame.evaluate("() => document.body ? document.body.innerText : ''")
    except PWError:
        return ""


VISIBLE_TEXT_JS = r"""
() => {
  // text the user can actually see: skips display:none, visibility:hidden, opacity 0, zero-size and clipped nodes
  const out = [];
  if (!document.body) return '';
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  let n;
  while ((n = w.nextNode())) {
    const t = n.textContent.trim();
    if (!t) continue;
    const el = n.parentElement;
    if (!el || seen.has(el)) continue;
    if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    seen.add(el);
    out.push((el.innerText || t).trim());
  }
  return out.join('\n');
}
"""


async def visible_text(frame) -> str:
    try:
        return await frame.evaluate(VISIBLE_TEXT_JS)
    except PWError:
        return ""


async def is_challenged(page: Page) -> str | None:
    t = await safe_title(page)
    if CHALLENGE_TITLE.search(t):
        return f"title '{t}'"
    txt = (await body_text(page))[:3000]
    m = CHALLENGE_BODY.search(txt)
    if m and len(txt) < 2500:     # real dealer pages are long; challenge pages are short
        return f"page says '{m.group(0)}'"
    return None


async def settle(page: Page, max_wait: float = 30) -> None:
    """Wait for load + any *automatic* bot check to finish. Never interacts with a challenge."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20000)
    except PWError:
        pass
    end = time.time() + max_wait
    reason = await is_challenged(page)
    while reason and time.time() < end:
        await page.wait_for_timeout(1500)
        reason = await is_challenged(page)
    if reason:
        raise Blocked(f"bot protection did not clear ({reason})")
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except PWError:
        pass
    await page.wait_for_timeout(1500)


async def goto(page: Page, url: str) -> None:
    try:
        resp = await page.goto(url, timeout=45000, wait_until="domcontentloaded")
    except PWError as e:
        raise RuntimeError(f"could not load {url}: {str(e).splitlines()[0]}")
    await settle(page)
    if resp and resp.status >= 400 and not await is_challenged(page):
        txt = await body_text(page)
        if len(txt) < 400:
            if resp.status in (403, 429, 503):
                raise Blocked(f"site refused the browser with HTTP {resp.status} (bot protection)")
            raise RuntimeError(f"HTTP {resp.status} at {url}")


CLOSE_POPUPS_JS = r"""
() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const overlay = e => { let top = null; for (let x = e; x && x !== document.body; x = x.parentElement) {
      const p = getComputedStyle(x).position; if (p === 'fixed') top = x; } return top; };   // outermost fixed box
  let n = 0;
  for (const el of document.querySelectorAll('button, [role=button], a, span, div, i, svg')) {
    const t = (el.innerText || '').trim();
    const a = ((el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title'))) || '') + ' ' + (el.className && el.className.baseVal === undefined ? el.className : '');
    const isClose = /^(×|✕|✖|x|close|close modal|no thanks)$/i.test(t) || (/(^|\W)(close|dismiss)(\W|$)/i.test(a) && t.length < 12);
    if (!isClose || !vis(el)) continue;
    const ov = overlay(el);
    if (!ov) continue;
    const r = ov.getBoundingClientRect();
    if (r.width < 200 || r.height < 120) continue;     // ignore tiny fixed widgets
    if (/chat/i.test(ov.className + ' ' + ov.id)) continue;
    if (ov.querySelector('[data-dlb-chosen]') || ov.closest('[data-dlb-chosen]')) continue;   // never close our own form
    if (document.querySelector('[data-dlb-chosen]') && ov.contains(document.querySelector('[data-dlb-chosen]'))) continue;
    el.click(); n++;
    if (n >= 3) break;
  }
  if (n === 0) {
    // unlabeled close icon in the top-right corner of a popup box that lives inside a fixed overlay
    for (const c of document.querySelectorAll('button, [role=button], a, svg, img, span, div, i')) {
      const b = c.getBoundingClientRect();
      if (b.width < 12 || b.width > 64 || b.height < 12 || b.height > 64 || !vis(c)) continue;
      if ((c.innerText || '').trim().length > 2) continue;
      const ov = overlay(c);
      if (!ov || /chat/i.test(ov.className + ' ' + ov.id) || ov.querySelector('[data-dlb-chosen]')) continue;
      let box = c.parentElement, hit = false;
      for (let k = 0; k < 6 && box && !hit; k++, box = box.parentElement) {
        const r = box.getBoundingClientRect();
        if (r.width >= 300 && r.height >= 200 && b.top - r.top < 90 && r.right - b.right < 90 && b.top >= r.top - 40) hit = true;
      }
      if (!hit) continue;
      if (c.tagName === 'svg' || c.tagName === 'path') { (c.closest('button, a, [role=button], div') || c).click(); }
      else c.click();
      n++; break;
    }
  }
  return n;
}
"""


async def dismiss_overlays(page: Page, close_popups: bool = True, escape: bool = True) -> None:
    """Close cookie banners and promo popups that block clicks. Prefers 'deny/decline' for cookies."""
    pats = [r"^(deny|decline|reject)( all| marketing| non-essential| optional)?( cookies)?$|^(necessary|essential) only$|^only necessary$",
            r"^(ok|okay|got it|i understand|accept|i accept|accept all|allow all cookies|no,? thanks|no thank you|maybe later|not now|dismiss)$"]
    for pat in pats:
        loc = page.locator("button, a, [role=button]").filter(has_text=re.compile(pat, re.I))
        try:
            for i in range(min(await loc.count(), 4)):
                b = loc.nth(i)
                if await b.is_visible():
                    txt = (await b.inner_text(timeout=1000)).strip()
                    if re.search(pat, txt, re.I):
                        await b.click(timeout=2000)
                        await page.wait_for_timeout(400)
        except PWError:
            pass
    if close_popups:
        # promo modals ("Bonus offer", "Value your trade" ...) that pop up on their own:
        # click the close control of any fixed-position overlay
        try:
            n = await page.evaluate(CLOSE_POPUPS_JS)
            if n:
                await page.wait_for_timeout(600)
        except PWError:
            pass
        await close_overlay_iframes(page)
    if escape:
        try:
            await page.keyboard.press("Escape")
        except PWError:
            pass


FRAME_CORNER_CLOSE_JS = r"""
() => {
  for (const c of document.querySelectorAll('button, [role=button], a, svg, img, span, div, i')) {
    const b = c.getBoundingClientRect();
    if (b.width < 10 || b.width > 70 || b.height < 10 || b.height > 70) continue;
    if ((c.innerText || '').trim().length > 2) continue;
    if (b.top > 140 || innerWidth - b.right > 140) continue;          // top-right of the iframe
    (c.closest('button, a, [role=button]') || c).click(); return true;
  }
  return false;
}
"""


async def close_overlay_iframes(page: Page) -> None:
    """Third-party promo popups are often an iframe floating over the page (close button inside it)."""
    chosen = []
    for fr in page.frames[1:]:
        try:
            el = await fr.frame_element()
            if await el.get_attribute("data-dlb-chosen"):
                chosen.append(fr)
        except PWError:
            pass
    for fr in page.frames[1:]:
        anc, skip = fr, False
        while anc:
            if anc in chosen:
                skip = True
            anc = anc.parent_frame
        if skip:
            continue                       # our form's frame (or something inside it)
        try:
            el = await fr.frame_element()
            info = await el.evaluate("""e => { const r = e.getBoundingClientRect(); let fx = false;
                for (let x = e; x && x !== document.body; x = x.parentElement) if (getComputedStyle(x).position === 'fixed') fx = true;
                return {w: r.width, h: r.height, fixed: fx, chosen: !!document.querySelector('[data-dlb-chosen]') && false}; }""")
            if not (info["fixed"] and info["w"] >= 300 and info["h"] >= 200):
                continue
            if await el.get_attribute("data-dlb-chosen") or await fr.evaluate("() => !!document.querySelector('[data-dlb-chosen]')"):
                continue
            if not await fr.evaluate(FRAME_CORNER_CLOSE_JS):
                # no close control we can find: hide the promo overlay so it stops covering the form
                await el.evaluate("""e => { let t = e; for (let x = e; x && x !== document.body; x = x.parentElement)
                                        if (getComputedStyle(x).position === 'fixed') t = x; t.style.display = 'none'; }""")
            await page.wait_for_timeout(500)
        except PWError:
            continue


async def scroll(page: Page, times: int = 4) -> None:
    for _ in range(times):
        try:
            await page.mouse.wheel(0, 1800)
        except PWError:
            pass
        await page.wait_for_timeout(600)


async def links(page: Page) -> list[dict]:
    try:
        return await page.evaluate("""() => [...document.querySelectorAll('a[href]')].map(a => ({
            href: a.href, text: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().slice(0, 80)}))""")
    except PWError:
        return []


async def shot(page: Page, res: Result, outdir: Path, name: str) -> None:
    p = outdir / f"{len(res.screenshots):02d}_{name}.png"
    try:
        await page.screenshot(path=str(p), full_page=False)
        res.screenshots.append(str(p))
    except PWError:
        pass


# ================================================================ step: dealer ZIP
async def find_zip(page: Page) -> str | None:
    js = """() => {
      const out = [];
      for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
        try { out.push(s.textContent); } catch(e) {}
      }
      return out; }"""
    try:
        blobs = await page.evaluate(js)
    except PWError:
        blobs = []
    for b in blobs:
        m = re.search(r'"postalCode"\s*:\s*"(\d{5})', b)
        if m:
            return m.group(1)
    try:
        meta = await page.evaluate("""() => [...document.querySelectorAll('[itemprop=postalCode], .postal-code, .zip')]
                                        .map(e => e.textContent).join(' ')""")
        m = re.search(r"\b(\d{5})\b", meta or "")
        if m:
            return m.group(1)
    except PWError:
        pass
    txt = await body_text(page)
    # US address: "Miami, FL 33169" - take the last match (footer)
    hits = re.findall(r"\b[A-Z][a-zA-Z .]+,?\s+(?:A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|"
                      r"O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\s+(\d{5})(?:-\d{4})?\b", txt)
    return hits[-1] if hits else None


# ================================================================ step: new inventory
COMMON_NEW_PATHS = ["/new-inventory/index.htm", "/new-vehicles/", "/searchnew.aspx", "/inventory/new",
                    "/new-inventory/", "/new-cars/", "/new/", "/inventory?type=new", "/new-cars-for-sale"]


def score_inventory_link(l: dict, base: str) -> int:
    href, text = l["href"], l["text"]
    if not href.startswith("http") or not same_site(href, base):
        return -99
    path = urlparse(href).path + ("?" + urlparse(href).query if urlparse(href).query else "")
    s = 0
    if NEW_INV_TEXT.search(text):
        s += 10
    elif re.search(r"\bnew\b", text, re.I) and re.search(r"inventory|vehicles|cars", text, re.I):
        s += 5
    if NEW_INV_HREF.search(path):
        s += 8
    elif re.search(r"\bnew\b", path, re.I) and re.search(r"inventor|vehicle|car", path, re.I):
        s += 3
    if NOT_NEW.search(path) or NOT_NEW.search(text):
        s -= 12
    if re.search(r"(model|make|year|body|gvBodyStyle|trim)=", path, re.I):
        s -= 3          # a filtered list is fine but prefer the full one
    if s > 0 and urlparse(href).fragment:
        s -= 1
    return s


async def vdp_links(page: Page, base: str) -> list[str]:
    out, seen = [], set()
    for l in await links(page):
        href = l["href"].split("#")[0]
        if not href.startswith("http") or href in seen:
            continue
        path = urlparse(href).path
        q = urlparse(href).query
        if q and VIN_RE.search(q) and re.search(r"vin|vehicle|stock|id=", q, re.I):
            path = path + "/" + VIN_RE.search(q).group(1)      # some platforms carry the VIN in ?vehicleId=
        offsite = not same_site(href, base)
        if offsite and not (VIN_RE.search(path) and re.search(r"new", path, re.I)):
            continue                # dealer groups link to sister-store VDPs; allow only clear new-vehicle VIN pages
        if re.search(r"used|pre-?owned|certified", path, re.I):
            continue
        if re.search(r"deal_type|/express/|compare|print|window-sticker|carfax|finance|credit", href, re.I):
            continue
        vin = VIN_RE.search(path)
        has_vin = bool(vin and re.search(r"\d", vin.group(1)) and re.search(r"[A-Z]", vin.group(1), re.I))
        if has_vin or (VDP_HREF.search(path) and not re.search(r"inventory|search|index", path, re.I)):
            seen.add(href)
            out.append(((0 if has_vin else 1) + (2 if offsite else 0), href))
    return [h for _, h in sorted(out, key=lambda x: x[0])]


VEHICLE_TITLE_JS = r"""
() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const out = [];
  for (const e of document.querySelectorAll('h2, h3, h4, a, button, [onclick], [role=link], span, div')) {
    if (e.children.length > 3) continue;
    const t = (e.innerText || '').trim().replace(/\s+/g, ' ');
    if (/^(new )?(19|20)\d\d [A-Z][A-Za-z-]+ [A-Z0-9]/.test(t) && t.length < 90 && vis(e)) {
      e.setAttribute('data-dlb-veh', String(out.length)); out.push(t);
      if (out.length >= 6) break;
    }
  }
  return out;
}
"""


async def vehicle_titles(page: Page) -> list[str]:
    try:
        return await page.evaluate(VEHICLE_TITLE_JS)
    except PWError:
        return []


async def open_vehicle_by_click(page: Page, base: str) -> bool:
    """For inventory pages whose cards are JS click handlers instead of links."""
    titles = await vehicle_titles(page)
    for i, _ in enumerate(titles[:3]):
        before = page.url
        try:
            await page.locator(f'[data-dlb-veh="{i}"]').first.click(timeout=5000)
            await page.wait_for_timeout(4000)
        except PWError:
            continue
        if page.url != before and (same_site(page.url, base) or VIN_RE.search(urlparse(page.url).path)):
            await settle(page)
            txt = await body_text(page)
            if VIN_RE.search(urlparse(page.url).path) or re.search(r"\bVIN\b\W{0,5}[A-HJ-NPR-Z0-9]{17}", txt):
                return True
            await page.go_back()
            await settle(page)
    return False


async def open_new_inventory(page: Page, res: Result, base: str) -> None:
    res.step = "find_inventory"
    cands = sorted(((score_inventory_link(l, base), l["href"]) for l in await links(page)), reverse=True)
    tried = set()
    order = [h for s, h in cands if s >= 8][:4]
    order += [urljoin(base, p) for p in COMMON_NEW_PATHS]
    for href in order:
        key = href.rstrip("/").lower()
        if key in tried:
            continue
        tried.add(key)
        try:
            await goto(page, href)
        except RuntimeError:
            continue
        await dismiss_overlays(page)
        await scroll(page, 3)
        if await vdp_links(page, base):
            res.inventory_url = page.url
            return
        # model-grid pages (e.g. /inventory/new -> /inventory/new/honda/cr-v): drill one level down
        here = urlparse(page.url).path.rstrip("/")
        deeper = []
        for l in await links(page):
            u = urlparse(l["href"])
            if same_site(l["href"], base) and u.path.rstrip("/").startswith(here + "/") and u.path.rstrip("/") != here \
                    and not NOT_NEW.search(u.path) and l["href"].split("#")[0] not in deeper:
                deeper.append(l["href"].split("#")[0])
        for sub in deeper[:2]:
            try:
                await goto(page, sub)
            except RuntimeError:
                continue
            await scroll(page, 3)
            if await vdp_links(page, base):
                res.inventory_url = page.url
                return
        if deeper:
            await goto(page, href)
        if len(await vehicle_titles(page)) >= 2:    # cards without links: click-through handled later
            res.inventory_url = page.url
            return
    raise RuntimeError("could not find a new-vehicle inventory page with vehicle links")


# ================================================================ step: form detection
FORM_SCAN_JS = r"""
() => {
  const vis = e => { if (!e) return false; const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
      return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity||'1') > 0.05; };
  const roots = new Set();
  for (const inp of document.querySelectorAll('input[type=email], input[name*=mail i], input[id*=mail i], input[autocomplete=email], input[placeholder*=mail i]')) {
    if (!vis(inp)) continue;
    let root = inp.closest('form');
    if (!root) {             // formless widgets: climb until the container also holds a button
      root = inp.parentElement;
      for (let i = 0; i < 8 && root && !root.querySelector('button, input[type=submit], [role=button]'); i++) root = root.parentElement;
    }
    if (root) roots.add(root);
  }
  const out = [];
  let idx = 0;
  for (const r of roots) {
    const fields = [...r.querySelectorAll('input, textarea, select')].filter(i => i.type !== 'hidden' && vis(i));
    const txt = (r.innerText || '').slice(0, 400);
    const sig = fields.map(f => (f.name||'') + ' ' + (f.id||'') + ' ' + (f.placeholder||'') + ' ' + (f.getAttribute('aria-label')||'')).join(' | ');
    let ctx = '', a = r.parentElement;
    for (let k = 0; k < 3 && a; k++, a = a.parentElement) ctx = (a.innerText || '').slice(0, 600);
    r.setAttribute('data-dlb-form', String(idx));
    out.push({idx: idx++, n: fields.length, sig, txt, ctx, tag: r.tagName, id: r.id || '', cls: (r.className||'').toString().slice(0, 80)});
  }
  return out;
}
"""


def score_form(f: dict) -> int:
    sig = (f["sig"] + " " + f["txt"]).lower()
    s = 0
    if re.search(r"first|fname|given", sig): s += 3
    if re.search(r"last|lname|surname|family", sig): s += 3
    if re.search(r"phone|tel|mobile", sig): s += 3
    if re.search(r"comment|message|question", sig): s += 1
    if re.search(r"newsletter|subscribe|sign up for|search", sig) and f["n"] <= 2: s -= 8
    if re.search(r"chat", f["id"] + f["cls"], re.I): s -= 4
    if re.search(r"password|login|sign in", sig): s -= 10
    if f["n"] < 2: s -= 5
    ctx = f.get("ctx", "")[:600]
    if re.search(r"get it shipped|ship(ping)? (cost|quote|it|your)|cost to ship|home delivery quote|destination", ctx + " " + f["sig"], re.I):
        s -= 10         # vehicle-shipping calculators ask for name/email too but are not an inquiry
    if re.search(r"bonus|claim (this|your)|sweepstake|spin|\bwin\b|value your trade|trade.?in value|subscribe|newsletter|"
                 r"apply for (credit|financing)|credit application|service appointment|schedule service|ship(ping)? (cost|quote|your)|"
                 r"cost to ship|delivery quote|reward|gift card|visa", f["txt"], re.I):
        s -= 10          # promo / trade-in / finance popups are not the vehicle inquiry
    if re.search(r"availab|this vehicle|more info|request info|question|interested|e-?price|quote|vin|stock", f["txt"], re.I):
        s += 2
    return s


async def scan_forms(page: Page) -> list[tuple[int, Frame, dict]]:
    found = []
    for fr in page.frames:
        try:
            forms = await fr.evaluate(FORM_SCAN_JS)
        except PWError:
            continue
        for f in forms:
            sc = score_form(f)
            if sc >= 3:
                found.append((sc, fr, f))
    found.sort(key=lambda x: -x[0])
    return found


async def has_blocking_captcha(page: Page) -> str | None:
    """Interactive CAPTCHA in or near the form. The tool never solves these; it reports BLOCKED."""
    for fr in page.frames:
        u = fr.url
        if ("recaptcha/api2/anchor" in u or "recaptcha/enterprise/anchor" in u) and "size=invisible" not in u:
            try:
                el = await fr.frame_element()
                if await el.is_visible():
                    return "reCAPTCHA checkbox"
            except PWError:
                pass
        if "hcaptcha.com" in u and "checkbox" in u:
            return "hCaptcha"
        if "challenges.cloudflare.com" in u:
            try:
                el = await fr.frame_element()
                if await el.is_visible():
                    return "Cloudflare Turnstile"
            except PWError:
                pass
    return None


async def cta_candidates(page: Page, base: str) -> list[tuple[int, str]]:
    """Return (priority, text) of visible buttons/links that look like they open a lead form."""
    try:
        items = await page.evaluate(r"""() => {
          const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                             return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
          return [...document.querySelectorAll('a, button, [role=button], input[type=button]')].filter(vis).map(e => ({
             text: (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().replace(/\s+/g,' ').slice(0, 60),
             href: e.tagName === 'A' ? (e.getAttribute('href') || '') : ''}));
        }""")
    except PWError:
        return []
    out, seen = [], set()
    for it in items:
        t = it["text"].replace("\u2019", "'").replace("\u2018", "'")
        if not t or len(t) > 45 or t.lower() in seen:
            continue
        href = it["href"]
        if href and not href.startswith(("#", "javascript")):
            full = urljoin(page.url, href)
            if not same_site(full, base):     # don't leave the dealer site (e.g. 3rd-party "express" checkout)
                continue
        for pri, rx in enumerate(CTA_RE):
            if rx.search(t):
                out.append((pri, it["text"]))
                seen.add(t.lower())
                break
    out.sort()
    return out


async def advance_wizard(page: Page) -> bool:
    """Some CTAs open a step-1 questionnaire ('What can we help with?') before the contact fields.
    Pick the availability option (or the first option) and press Continue/Next. Looks in every frame."""
    for fr in page.frames:
        nxt = fr.get_by_role("button", name=re.compile(r"^\s*(continue|next)\b", re.I))
        try:
            if not await nxt.count() or not await nxt.first.is_visible():
                continue
            opt = fr.get_by_text(re.compile(r"still available|availability|is (it|this).{0,20}available", re.I))
            picked = False
            for i in range(min(await opt.count(), 5)):
                if await opt.nth(i).is_visible():
                    await opt.nth(i).click(timeout=3000)
                    picked = True
                    break
            if not picked:
                boxes = fr.locator("input[type=checkbox], input[type=radio], [role=checkbox], [role=radio]")
                for i in range(min(await boxes.count(), 10)):
                    if await boxes.nth(i).is_visible():
                        await boxes.nth(i).click(timeout=3000, force=True)
                        break
            await page.wait_for_timeout(500)
            await nxt.first.click(timeout=5000)
            await page.wait_for_timeout(2500)
            return True
        except PWError:
            continue
    return False


async def click_text(page: Page, text: str) -> bool:
    rx = re.compile(r"^\s*" + re.escape(text).replace("\\ ", r"\s+") + r"\s*$", re.I)
    loc = page.get_by_role("button", name=rx).or_(page.get_by_role("link", name=rx))
    try:
        n = await loc.count()
        for i in range(n):
            el = loc.nth(i)
            if await el.is_visible():
                await el.scroll_into_view_if_needed(timeout=3000)
                await el.click(timeout=5000)
                return True
    except PWError:
        pass
    try:
        el = page.get_by_text(rx).first
        await el.click(timeout=5000)
        return True
    except PWError:
        return False


# ================================================================ step: fill
FIELD_INFO_JS = r"""
(root) => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const labelFor = el => {
    let t = '';
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t += l.innerText; }
    const pl = el.closest('label'); if (pl) t += ' ' + pl.innerText;
    const lb = el.getAttribute('aria-labelledby');
    if (lb) for (const id of lb.split(' ')) { const x = document.getElementById(id); if (x) t += ' ' + x.innerText; }
    if (!t.trim()) { const p = el.parentElement; if (p) { const l = p.querySelector('label, span, div'); if (l && l !== el) t += ' ' + (l.innerText||'').slice(0, 60);} }
    return t.trim().slice(0, 120);
  };
  const els = [...root.querySelectorAll('input, textarea, select')].filter(e => e.type !== 'hidden' && !e.disabled);
  return els.map((e, i) => {
    e.setAttribute('data-dlb-field', String(i));
    return {i, tag: e.tagName.toLowerCase(), type: (e.type||'').toLowerCase(), name: e.name || '', id: e.id || '',
      ph: e.placeholder || '', ac: e.autocomplete || '', aria: e.getAttribute('aria-label') || '', label: labelFor(e),
      required: e.required || e.getAttribute('aria-required') === 'true' || /\*/.test(labelFor(e)),
      visible: vis(e), checked: !!e.checked, value: e.value || '',
      options: e.tagName === 'SELECT' ? [...e.options].map(o => [o.value, o.text.trim()]) : []};
  });
}
"""


def classify(f: dict) -> str | None:
    if f["type"] in ("submit", "button", "image", "reset", "file", "password", "search"):
        return None
    sig = " ".join([f["name"], f["id"], f["ph"], f["ac"], f["aria"], f["label"]]).lower()
    sig_nolabel = " ".join([f["name"], f["id"], f["ph"], f["ac"], f["aria"]]).lower()
    if f["type"] == "checkbox":
        return "checkbox"
    if f["type"] == "radio":
        return "radio"
    if f["tag"] == "select":
        return "select"
    if f["type"] == "email" or re.search(r"e-?mail", sig):
        return "email"
    if f["type"] == "tel" or re.search(r"phone|tel\b|mobile|cell", sig):
        return "phone"
    if re.search(r"zip|postal", sig):
        return "zip"
    if re.search(r"first|fname|given|f_name|firstname", sig_nolabel) or re.search(r"first name", sig):
        return "first"
    if re.search(r"last|lname|surname|family|l_name|lastname", sig_nolabel) or re.search(r"last name", sig):
        return "last"
    if f["tag"] == "textarea" or re.search(r"comment|message|question|inquiry|notes", sig):
        return "message"
    if re.search(r"\bname\b|full.?name|your name|contact.?name", sig):
        return "fullname"
    if re.search(r"captcha|search|keyword|coupon|promo", sig):
        return None
    return "unknown"


async def fill_field(frame: Frame, idx: int, value: str, kind: str) -> None:
    loc = frame.locator(f'[data-dlb-field="{idx}"]').first
    try:
        await loc.scroll_into_view_if_needed(timeout=3000)
        await loc.click(timeout=2000)
    except PWError:
        pass                                   # floating labels / overlays may intercept the click; fill anyway
    await loc.fill("", timeout=3000, force=True)
    if kind == "phone":
        # masked inputs often reject fill(); type digits like a user
        try:
            await loc.focus()
            await loc.press_sequentially(re.sub(r"\D", "", value), delay=40, timeout=8000)
        except PWError:
            pass
        got = re.sub(r"\D", "", await loc.input_value())
        if got[-10:] != re.sub(r"\D", "", value):
            await loc.fill(value, force=True)
    else:
        await loc.fill(value, timeout=3000, force=True)
        if await loc.input_value() != value:
            await loc.fill("", force=True)
            await loc.focus()
            await loc.press_sequentially(value, delay=25)
    try:
        await loc.dispatch_event("input")
        await loc.dispatch_event("change")
        await loc.dispatch_event("blur")
    except PWError:
        pass


async def fill_form(frame: Frame, form_idx: int, res: Result) -> list[str]:
    """Fill known fields in the form; return list of required fields left unfilled."""
    root = frame.locator(f'[data-dlb-form="{form_idx}"]').first
    fields = await root.evaluate(FIELD_INFO_JS)
    values = {"first": LEAD["first"], "last": LEAD["last"], "email": LEAD["email"], "phone": LEAD["phone"],
              "fullname": f'{LEAD["first"]} {LEAD["last"]}', "zip": res.dealer_zip or "", "message": LEAD["message"]}
    missing, radios_done = [], set()
    for f in fields:
        if not f["visible"]:
            continue
        kind = classify(f)
        label = f["label"] or f["name"] or f["id"] or f["ph"]
        try:
            if kind in values:
                if kind == "zip" and not values["zip"]:
                    missing.append("zip (dealer ZIP unknown)")
                    continue
                if kind == "message" and f["value"].strip() and not f["required"]:
                    continue        # keep the site's pre-filled vehicle message
                await fill_field(frame, f["i"], values[kind], kind)
                res.fields_filled[f"{kind}:{label[:40]}"] = values[kind]
            elif kind == "checkbox":
                terms = re.search(r"terms|privacy|acknowledge|i understand", label, re.I)
                marketing = re.search(r"receive|text|sms|marketing|offers|newsletter|promotion|subscribe|call me", label, re.I)
                if (f["required"] or (terms and not marketing)) and not f["checked"]:
                    await frame.locator(f'[data-dlb-field="{f["i"]}"]').first.check(timeout=3000, force=True)
                    res.fields_filled[f"checkbox:{label[:40]}"] = "checked"
            elif kind == "select":
                if f["value"] and not re.match(r"^(|0|-1|select.*|choose.*)$", f["value"], re.I):
                    continue
                opts = [o for o in f["options"] if o[0] and not re.search(r"select|choose|^-+$|please", o[1], re.I)]
                if not opts:
                    continue
                pick = next((o for o in opts if re.search(r"e-?mail", o[1], re.I)), opts[0])
                if f["required"] or re.search(r"contact|prefer|method|state", label, re.I):
                    await frame.locator(f'[data-dlb-field="{f["i"]}"]').first.select_option(value=pick[0], timeout=3000)
                    res.fields_filled[f"select:{label[:40]}"] = pick[1]
            elif kind == "radio":
                group = f["name"] or f["id"]
                if group in radios_done or not f["required"]:
                    continue
                same = [x for x in fields if x["type"] == "radio" and x["name"] == f["name"]]
                if any(x["checked"] for x in same):
                    radios_done.add(group)
                    continue
                pick = next((x for x in same if re.search(r"e-?mail", x["label"] + x["id"], re.I)), f)
                await frame.locator(f'[data-dlb-field="{pick["i"]}"]').first.check(timeout=3000, force=True)
                radios_done.add(group)
                res.fields_filled[f"radio:{group[:40]}"] = pick["label"][:30]
            elif kind == "unknown" and f["required"] and not f["value"]:
                missing.append(label[:40])
        except PWError as e:
            if f["required"]:
                missing.append(f"{label[:40]} ({str(e).splitlines()[0][:60]})")
    return missing


# ================================================================ step: submit + confirm
SUBMIT_RE = re.compile(r"^\s*(submit|send|send (message|request|inquiry)|get (my |today'?s |e-?|the )?(price|quote|info)|"
                       r"request|request (info|information|quote|price)|confirm( availability)?|check availability|"
                       r"continue|next|get started|unlock|contact|ask|send now|submit (request|inquiry|form))\b", re.I)


async def find_submit(frame: Frame, form_idx: int):
    root = frame.locator(f'[data-dlb-form="{form_idx}"]').first
    cands = root.locator("button[type=submit], input[type=submit], button, [role=button], input[type=button], a.btn, a.button")
    n = await cands.count()
    best = None
    for i in range(n):
        el = cands.nth(i)
        try:
            if not await el.is_visible():
                continue
            txt = (await el.inner_text(timeout=1000) if await el.evaluate("e => e.tagName") != "INPUT"
                   else await el.get_attribute("value") or "").strip()
            typ = (await el.get_attribute("type") or "").lower()
        except PWError:
            continue
        if re.search(r"close|cancel|back|privacy|terms|chat|clear", txt, re.I):
            continue
        score = (5 if typ == "submit" else 0) + (4 if SUBMIT_RE.search(txt) else 0)
        if score and (best is None or score > best[0]):
            best = (score, el, txt)
    return best


async def snapshot_texts(page: Page) -> set[str]:
    out = set()
    for fr in page.frames:
        for line in (await visible_text(fr)).splitlines():
            line = line.strip()
            if line:
                out.add(line)
    return out


FAILURE_RE = re.compile(r"unable to (process|submit|send)|could not be (sent|submitted|processed)|"
                        r"(error|problem) (occurred|submitting|sending|with the recaptcha|with your submission)|"
                        r"failed to (send|submit)|something went wrong|please try again|not (be )?submitted", re.I)


async def wait_for_confirmation(page: Page, before: set[str], form_frame: Frame, form_idx: int, url_before: str,
                                timeout: float = 25) -> tuple[str | None, str | None]:
    """Return (confirmation_text, error_text).
    Only NEW and VISIBLE text counts, so hidden 'thank you' templates or static page copy can't fool it.
    A failure message always wins over a success message; a 'thank-you' URL alone is not enough."""
    end = time.time() + timeout
    err, hit = None, None
    while time.time() < end:
        await page.wait_for_timeout(1000)
        for fr in page.frames:
            lines = [x.strip() for x in (await visible_text(fr)).splitlines() if x.strip()]
            for k, line in enumerate(lines):
                if line in before or len(line) > 400:
                    continue
                if FAILURE_RE.search(line):
                    return None, line[:200]
                if SUCCESS_RE.search(line) and not hit:
                    if len(line) < 25 and k + 1 < len(lines) and lines[k + 1] not in before:
                        line = f"{line} {lines[k + 1]}"     # e.g. "Thank You!" + the sentence after it
                    hit = line[:300]
                elif ERROR_RE.search(line) and len(line) < 160:
                    err = line
        if hit:
            # give a late failure message (e.g. a server error after a redirect) a moment to appear
            await page.wait_for_timeout(1500)
            for fr in page.frames:
                for line in (await visible_text(fr)).splitlines():
                    if line.strip() and line.strip() not in before and FAILURE_RE.search(line):
                        return None, line.strip()[:200]
            if page.url != url_before:
                hit += f" [page: {page.url[:120]}]"
            return hit, None
    return None, err


async def submit_and_confirm(page: Page, frame: Frame, form_idx: int, res: Result, outdir: Path) -> None:
    for step in range(3):                    # multi-step forms: Next -> Next -> Submit
        res.step = f"submit (page {step + 1})"
        btn = await find_submit(frame, form_idx)
        if not btn:
            raise RuntimeError("no submit button found in the form")
        captcha = await has_blocking_captcha(page)
        if captcha:
            raise Blocked(f"form is protected by an interactive {captcha}")
        before = await snapshot_texts(page)
        url_before = page.url
        posts: list = []

        def on_resp(r):
            if r.request.method == "POST" and not re.search(r"google|facebook|analytics|doubleclick|collect|pixel|"
                                                             r"tiktok|bing|clarity|hotjar|adsrvr|segment|nr-data|newrelic|stape|pixall|esm1|datadog|sentry|"
                                                             r"cdn-cgi|onetrust|ketch|carnow|liveperson|gubagoo|events", r.url, re.I):
                posts.append({"url": r.url[:150], "status": r.status})
        page.on("response", on_resp)
        try:
            await btn[1].scroll_into_view_if_needed(timeout=3000)
            await btn[1].click(timeout=8000)
        except PWError:                           # something (a promo popup) covers the button: clear it, retry once
            await page.wait_for_timeout(1500)
            await dismiss_overlays(page, escape=False)
            await btn[1].click(timeout=8000)      # a second failure is reported as FAILED
        conf, err = await wait_for_confirmation(page, before, frame, form_idx, url_before)
        page.remove_listener("response", on_resp)
        res.post_requests.extend(posts)
        await shot(page, res, outdir, f"after_submit_{step + 1}")
        if conf:
            res.status, res.confirmation_text = "CONFIRMED", conf
            res.step = "confirmed"
            return
        # did a new page of the same form appear (multi-step)?
        if re.search(r"next|continue", btn[2], re.I) and not err:
            try:
                missing = await fill_form(frame, form_idx, res)
            except PWError:
                missing = []
            if not missing:
                continue
        res.status = "NOT_CONFIRMED"
        res.reason = (f"site showed: '{err}'" if err else
                      "clicked submit but no confirmation message appeared"
                      + (f" (POST responses: {[p['status'] for p in posts]})" if posts else " (no form POST seen)"))
        return


# ================================================================ main flow per site
async def run_site(browser, url: str, args, outroot: Path) -> Result:
    t0 = time.time()
    if not re.match(r"https?://", url):
        url = "https://" + url
    res = Result(input_url=url)
    outdir = outroot / f"{host(url)}_{time.strftime('%Y%m%d-%H%M%S')}"
    outdir.mkdir(parents=True, exist_ok=True)
    ctx = await browser.new_context(viewport={"width": 1366, "height": 900}, locale="en-US")
    page = await ctx.new_page()
    page.set_default_timeout(15000)
    try:
        res.step = "homepage"
        await goto(page, url)
        base = page.url                          # follow redirects (http->https, www)
        if re.search(r"forsale|domain(market|s)?\b|sedo\.com|afternic|dan\.com|parked", host(base)) or \
                re.search(r"(this )?domain (name )?(is|may be) for sale|buy this domain", (await body_text(page))[:3000], re.I):
            raise RuntimeError(f"not a dealership website (domain is parked / for sale: {base[:80]})")
        if not same_site(base, url) and not re.search(r"car|auto|motor|dealer|ford|chevy|toyota|honda|nissan|kia|"
                                                     r"hyundai|subaru|audi|bmw|lexus|acura|mazda|jeep|dodge|ram|gmc|"
                                                     r"buick|cadillac|volvo|vw|volkswagen|mercedes|infiniti", host(base)):
            raise RuntimeError(f"homepage redirected to an unrelated site ({host(base)}), not a dealership")
        await dismiss_overlays(page)
        res.dealer_zip = await find_zip(page)
        await shot(page, res, outdir, "homepage")

        await open_new_inventory(page, res, base)
        await shot(page, res, outdir, "inventory")

        vdps = await vdp_links(page, base)
        if not vdps:                             # listings rendered by JS can arrive late
            await page.wait_for_timeout(4000)
            await scroll(page, 4)
            vdps = await vdp_links(page, base)
        res.step = "vehicle"
        last_err = "no vehicle had a usable lead form"
        if not vdps:
            if not await open_vehicle_by_click(page, base):
                raise RuntimeError("inventory page has no clickable vehicles")
            vdps = [page.url]
        for vdp in vdps[:3]:                     # some vehicles (e.g. in-transit) have no form; try a few
            if page.url != vdp:
                await goto(page, vdp)
            res.vehicle_url = page.url
            vbase = page.url
            if res.dealer_zip is None or not same_site(page.url, base):
                res.dealer_zip = await find_zip(page) or res.dealer_zip   # group sites: use the selling store's ZIP
            await dismiss_overlays(page)
            await shot(page, res, outdir, "vehicle")

            res.step = "find_form"
            await scroll(page, 3)
            await page.wait_for_timeout(1500)
            await dismiss_overlays(page)          # popups often appear after scrolling
            forms = await scan_forms(page)
            trigger = "inline form"
            tried_ctas = []
            if not forms:
                for _, text in (await cta_candidates(page, vbase))[:6]:
                    tried_ctas.append(text)
                    url_before = page.url
                    if not await click_text(page, text):
                        continue
                    await page.wait_for_timeout(3500)
                    if not same_site(page.url, vbase):    # CTA left the dealer site
                        await goto(page, url_before)
                        continue
                    forms = await scan_forms(page)
                    for _ in range(2):
                        if forms or not await advance_wizard(page):
                            break
                        forms = await scan_forms(page)
                    if forms:
                        trigger = f"clicked '{text}'"
                        break
                    await page.keyboard.press("Escape")
                    if page.url != url_before:
                        await goto(page, url_before)
            if not forms:
                last_err = ("no lead form found on vehicle page"
                            + (f" (buttons tried: {', '.join(tried_ctas)})" if tried_ctas else " (no inquiry buttons found)"))
                continue
            res.form_trigger = trigger
            _, frame, finfo = forms[0]
            await frame.evaluate("i => document.querySelector(`[data-dlb-form='${i}']`).setAttribute('data-dlb-chosen','1')",
                                 finfo["idx"])
            fr_ = frame
            while fr_.parent_frame:              # form inside iframe(s): tag the iframe elements too,
                try:                             # so popup cleanup never closes the panel holding our form
                    el = await fr_.frame_element()
                    await el.evaluate("e => e.setAttribute('data-dlb-chosen', '1')")
                except PWError:
                    break
                fr_ = fr_.parent_frame
            res.step = "fill_form"
            missing = await fill_form(frame, finfo["idx"], res)
            await shot(page, res, outdir, "form_filled")
            if missing:
                res.reason = f"required fields not understood: {missing}"
            if args.dry_run:
                res.status, res.step = "DRY_RUN", "filled (not submitted)"
                return res
            await submit_and_confirm(page, frame, finfo["idx"], res, outdir)
            return res
        raise RuntimeError(last_err)
    except Blocked as e:
        res.status, res.reason = "BLOCKED", str(e)
        await shot(page, res, outdir, "blocked")
    except Exception as e:  # noqa: BLE001 - report every failure instead of crashing the batch
        res.status = "FAILED"
        res.reason = res.reason or str(e).splitlines()[0][:300]
        await shot(page, res, outdir, "failed")
    finally:
        res.seconds = round(time.time() - t0, 1)
        (outdir / "result.json").write_text(json.dumps(asdict(res), indent=2))
        await ctx.close()
    return res


async def main_async(args) -> list[Result]:
    outroot = Path(args.out)
    outroot.mkdir(parents=True, exist_ok=True)
    results = []
    async with async_playwright() as p:
        launch = dict(headless=args.headless)
        if args.channel:
            launch["channel"] = args.channel
        browser = await p.chromium.launch(**launch)
        for u in args.urls:
            print(f"\n=== {u}", flush=True)
            r = await run_site(browser, u, args, outroot)
            print(f"    {r.status}  step={r.step}  {r.reason or ''}".rstrip())
            if r.vehicle_url:
                print(f"    vehicle: {r.vehicle_url}")
            if r.confirmation_text:
                print(f"    confirmation: {r.confirmation_text!r}")
            results.append(r)
        await browser.close()
    return results


def maybe_reexec_under_xvfb(args) -> None:
    """Headed Chrome needs a display. On a headless Linux server, re-run ourselves under xvfb-run."""
    if args.headless or sys.platform != "linux" or os.environ.get("DISPLAY") or os.environ.get("DLB_XVFB"):
        return
    if shutil.which("xvfb-run"):
        env = dict(os.environ, DLB_XVFB="1")
        sys.exit(subprocess.call(["xvfb-run", "-a", sys.executable] + sys.argv, env=env))
    print("No display found and xvfb-run is missing; falling back to --headless (more sites will block it).")
    args.headless = True


def main() -> None:
    ap = argparse.ArgumentParser(description="Submit a test lead on a dealership website from its homepage URL.")
    ap.add_argument("urls", nargs="+", help="dealership homepage URL(s)")
    ap.add_argument("--dry-run", action="store_true", help="fill the form but do not submit")
    ap.add_argument("--headless", action="store_true", help="run without a visible browser (more sites block this)")
    ap.add_argument("--channel", default=None, help="browser channel, e.g. 'chrome' to use installed Google Chrome")
    ap.add_argument("--out", default="runs", help="folder for screenshots and result.json files")
    args = ap.parse_args()
    maybe_reexec_under_xvfb(args)
    results = asyncio.run(main_async(args))
    print("\n================ SUMMARY")
    for r in results:
        print(f"{r.status:14} {r.input_url}  {r.reason[:90] if r.status != 'CONFIRMED' else (r.confirmation_text or '')[:90]}")
    ok = sum(r.status == "CONFIRMED" for r in results)
    print(f"\nconfirmed {ok}/{len(results)}")
    Path(args.out, "summary.json").write_text(json.dumps([asdict(r) for r in results], indent=2))


if __name__ == "__main__":
    main()
