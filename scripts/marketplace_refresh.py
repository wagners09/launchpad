#!/usr/bin/env python3
"""
marketplace_refresh.py

Reads the three shared marketplace mailboxes under the iCloud account in
Apple Mail:
    - Orders to Ship
    - Offers to Consider
    - Messages to Reply To

...classifies each message by platform, pulls out a deep link to the
relevant page on that platform (from the first recognizable action button
in the email), works out a countdown for offers where an expiration is
stated, and rewrites three sections of index.html the same way
bambu_refresh.py rewrites the print card/tile.

Run with --dry-run first (see bottom of file) to see what it finds without
touching index.html or git. Once that looks right, run for real.

Only looks at messages received in the last MAX_AGE_DAYS days (default 90,
override with --max-age-days) - both to keep this fast and so old/misfiled
mail never shows up as if it were currently pending.

Use --debug to dump the first message's raw HTML source per mailbox to
debug_orders.txt / debug_offers.txt / debug_messages.txt, for inspecting
why the link-extraction logic did or didn't find a URL in your real mail.

NOTE: this is a first pass. Mail's AppleScript dictionary can behave
slightly differently machine to machine / macOS version to macOS version,
so if fetch_mailbox_messages() errors out or returns nothing, that's the
first thing to paste back so we can adjust it live.
"""

import subprocess
import re
import sys
import argparse
import email
import json
import os
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta, timezone
from html import unescape

REPO_DIR = Path.home() / "launchpad"
INDEX_HTML = REPO_DIR / "index.html"
ACCOUNT_NAME = "iCloud"  # must match the account name exactly as Mail.app shows it

# Shopify orders are pulled directly from the Admin API instead of Mail -
# more reliable than depending on a notification email arriving and being
# filed correctly. All values come from environment variables set in
# com.launchpad.marketplace.plist (never committed to the public repo).
# Uses a Dev Dashboard app's Client ID + secret to fetch a short-lived
# access token each run (client credentials grant).
SHOPIFY_STORE_DOMAIN = os.environ.get("SHOPIFY_STORE_DOMAIN", "")    # e.g. "redboneforge.myshopify.com"
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
SHOPIFY_ACCESS_TOKEN = os.environ.get("SHOPIFY_ACCESS_TOKEN", "")    # optional: skip the token fetch
SHOPIFY_API_VERSION = "2026-07"

MAILBOXES = {
    "orders": "Orders to Ship",
    "offers": "Offers to Consider",
    "messages": "Messages to Reply To",
}

# Anything older than this is ignored entirely - both to keep runtime bounded
# and so old/misfiled mail (marketing emails, years-old test rows, etc.)
# never shows up as if it were currently pending. Adjust freely.
MAX_AGE_DAYS = 90

FS = "\x1c"  # field separator (ASCII File Separator) - won't appear in real mail
RS = "\x1e"  # record separator (ASCII Record Separator)


# ---------------------------------------------------------------------------
# Mail.app bridge
# ---------------------------------------------------------------------------

def fetch_mailbox_messages(mailbox_name, max_age_days=MAX_AGE_DAYS, timeout=300):
    """
    Returns a list of dicts: {id, sender, subject, date_str, source}
    for messages in the given mailbox under the iCloud account that were
    received within the last `max_age_days` days.
    """
    script = f'''
    set FS to (ASCII character 28)
    set RS to (ASCII character 30)
    set output to ""
    set cutoffDate to (current date) - ({max_age_days} * days)
    tell application "Mail"
        set theAccount to account "{ACCOUNT_NAME}"
        set theMailbox to mailbox "{mailbox_name}" of theAccount
        set theMessages to (messages of theMailbox whose date received > cutoffDate)
        repeat with msg in theMessages
            set msgId to (id of msg) as string
            set msgSender to (sender of msg) as string
            set msgSubject to (subject of msg) as string
            set msgDate to (date received of msg) as string
            set msgSource to (source of msg) as string
            set output to output & msgId & FS & msgSender & FS & msgSubject & FS & msgDate & FS & msgSource & RS
        end repeat
    end tell
    return output
    '''
    result = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True, text=True, timeout=timeout
    )
    if result.returncode != 0:
        print(f"AppleScript error reading '{mailbox_name}': {result.stderr}", file=sys.stderr)
        return []

    messages = []
    for chunk in result.stdout.split(RS):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        parts = chunk.split(FS)
        if len(parts) != 5:
            print(f"  (skipped one malformed record in '{mailbox_name}' - {len(parts)} fields)", file=sys.stderr)
            continue
        msg_id, sender, subject, date_str, source = parts
        messages.append({
            "id": msg_id,
            "sender": sender,
            "subject": subject,
            "date_str": date_str,
            "source": source,
        })
    return messages


# ---------------------------------------------------------------------------
# MIME decoding
# ---------------------------------------------------------------------------

def decode_email_body(raw_source):
    """
    Parses the raw MIME source of an email (exactly what Mail.app's
    `source of msg` hands back) and returns the best-available *decoded*
    body - preferring the HTML part, falling back to plain text - with
    any Content-Transfer-Encoding (quoted-printable, base64, etc.) already
    removed.

    This matters because `source of msg` is the message exactly as
    transmitted: a quoted-printable part encodes every literal '=' as
    '=3D' and soft-wraps long lines with a trailing '=', so something
    like href="https://..." shows up in the raw source as
    href=3D"https://..." and silently fails to match any regex looking
    for a real href attribute. All downstream scanning (link extraction,
    platform detection, offer-expiration parsing) should run against the
    decoded body this function returns, never against raw `source`.
    """
    try:
        msg = email.message_from_string(raw_source)
    except Exception:
        return raw_source

    html_part = None
    text_part = None

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            content_type = part.get_content_type()
            if content_type == "text/html" and html_part is None:
                html_part = part
            elif content_type == "text/plain" and text_part is None:
                text_part = part
    else:
        if msg.get_content_type() == "text/html":
            html_part = msg
        else:
            text_part = msg

    chosen = html_part or text_part
    if chosen is None:
        return raw_source

    try:
        payload = chosen.get_payload(decode=True)
    except Exception:
        payload = None

    if payload is None:
        # Nothing to decode (e.g. the payload was already a plain str) -
        # use it as-is if we can, otherwise give up and return raw source.
        fallback = chosen.get_payload()
        return fallback if isinstance(fallback, str) else raw_source

    charset = chosen.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------

PLATFORM_RULES = [
    ("Poshmark", re.compile(r"poshmark", re.I)),
    ("eBay", re.compile(r"ebay", re.I)),
    ("Depop", re.compile(r"depop", re.I)),
    ("Mercari", re.compile(r"mercari", re.I)),
    ("Etsy", re.compile(r"etsy", re.I)),
    ("Shopify", re.compile(r"redboneforge|shopify", re.I)),
]

def detect_platform(sender, subject, source):
    haystack = f"{sender} {subject} {source[:3000]}"
    for name, pattern in PLATFORM_RULES:
        if pattern.search(haystack):
            return name
    return "Unknown"


# ---------------------------------------------------------------------------
# Deep link extraction
# ---------------------------------------------------------------------------

HREF_RE = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)

ACTION_PHRASES = [
    "view order", "view message", "reply", "view your listing",
    "view listing", "accept offer", "counter", "decline offer",
    "purchase shipping label", "download shipping label", "accept or counter",
]

SKIP_PHRASES = [
    "unsubscribe", "privacy", "terms", "app store", "google play",
    "download the", "manage subscriptions", "learn more", "help center",
]

# A link that's just the site's homepage (logo at the top of almost every
# marketing/notification email) - never what we actually want as a deep link.
ROOT_LINK_RE = re.compile(r'^https?://(?:www\.)?[^/?#]+/?(?:[?#].*)?$')

# Bare "https://..." URL, used only as a last-resort fallback for emails
# with no HTML <a> tags at all (plain-text-only messages).
BARE_URL_RE = re.compile(r'https?://[^\s<>"\']+')

def extract_deep_link(source):
    candidates = []
    for match in HREF_RE.finditer(source):
        href, inner_html = match.group(1), match.group(2)
        if not href.startswith("http"):
            continue
        if ROOT_LINK_RE.match(href):
            continue
        text = unescape(re.sub(r"<[^>]+>", "", inner_html)).strip().lower()
        candidates.append((text, href))

    for text, href in candidates:
        if any(p in text for p in ACTION_PHRASES):
            return href

    for text, href in candidates:
        if not any(p in text for p in SKIP_PHRASES):
            return href

    # Last resort: no <a href> tags at all (e.g. a plain-text-only email) -
    # fall back to the first bare URL in the body that isn't a root/homepage
    # link.
    for bare in BARE_URL_RE.finditer(source):
        href = bare.group(0).rstrip(').,;>')
        if not ROOT_LINK_RE.match(href):
            return href

    return None


# ---------------------------------------------------------------------------
# Thread deduplication
# ---------------------------------------------------------------------------
#
# eBay (and to a lesser extent Etsy) sends a brand new notification email
# every time either side adds to an ongoing conversation, so one real
# back-and-forth about a single item can show up as ten or more separate
# "sent a message about ..." / "Re: ... sent a message about ..." emails,
# all landing in "Messages to Reply To". Left alone, that turns a handful
# of conversations that actually need a reply into a wall of near-duplicate
# rows. This groups messages by conversation thread and keeps only the most
# recent email per thread.

# eBay's per-buyer message links carry a stable "qid" query param that's the
# same across every notification for one conversation thread - the most
# reliable dedup key when we have it.
QID_RE = re.compile(r'[?&]qid=([^&]+)')

def compute_thread_key(platform, subject, link):
    """
    Returns a key that's the same across every notification email for one
    ongoing conversation, so only the latest needs to be kept.
    """
    if link:
        m = QID_RE.search(link)
        if m:
            return (platform, "qid", m.group(1))

    # Fallback when there's no qid to key off of: pull out the other
    # party's name from the subject line itself.
    s = re.sub(r'^(re:\s*)+', '', subject, flags=re.I).strip()
    m = re.match(r'etsy conversation with\s+(.+?)(?:\s+about\b|$)', s, re.I)
    if m:
        return (platform, "buyer", m.group(1).strip().lower())
    m = re.match(r'(.+?)\s+sent a message about\b', s, re.I)
    if m:
        return (platform, "buyer", m.group(1).strip().lower())

    # Last resort: no recognizable pattern - treat the normalized subject
    # itself as the thread key (better to risk an occasional missed
    # duplicate than to accidentally merge two unrelated conversations).
    return (platform, "subject", s.lower())


def dedupe_latest_per_thread(entries):
    """
    entries: list of (thread_key, received_dt, payload) tuples.
    Returns payloads, one per distinct thread_key, keeping whichever entry
    has the latest received_dt, sorted newest-first.
    """
    latest = {}
    for thread_key, received_dt, payload in entries:
        current = latest.get(thread_key)
        if current is None or received_dt > current[0]:
            latest[thread_key] = (received_dt, payload)
    ordered = sorted(latest.values(), key=lambda pair: pair[0], reverse=True)
    return [payload for _received_dt, payload in ordered]


# ---------------------------------------------------------------------------
# Offer expiration parsing
# ---------------------------------------------------------------------------

def parse_received_date(date_str):
    """
    Best-effort parse of Mail's 'date received as string' output.
    Mail.app's AppleScript date-to-string format varies by macOS locale/version,
    so this may need adjusting once we see real output.
    """
    for fmt in ("%A, %B %d, %Y at %I:%M:%S %p", "%B %d, %Y at %I:%M:%S %p"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return datetime.now()


def extract_expiration(source, received_dt):
    text = unescape(re.sub(r"<[^>]+>", " ", source))
    text = re.sub(r"\s+", " ", text)

    # Mercari: "Offer will expire by 08:50PM Jun 20, 2026 CDT"
    m = re.search(r"expire[s]? by\s+(\d{1,2}:\d{2}\s*[AP]M\s+\w+\s+\d{1,2},\s*\d{4})", text, re.I)
    if m:
        try:
            return datetime.strptime(m.group(1), "%I:%M%p %b %d, %Y")
        except ValueError:
            pass

    # eBay counteroffer: "Counter offer expires: Sep-26 20:53"
    m = re.search(r"expires:\s*([A-Za-z]{3}-\d{1,2}\s+\d{1,2}:\d{2})", text)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%b-%d %H:%M")
            return dt.replace(year=received_dt.year)
        except ValueError:
            pass

    # "expires in 18 hours" / "valid for 47 hours"
    m = re.search(r"(?:expires in|valid for)\s+(\d+)\s*hours?", text, re.I)
    if m:
        return received_dt + timedelta(hours=int(m.group(1)))

    # Fallback assumption when nothing explicit is stated
    return received_dt + timedelta(hours=24)


def format_time_left(expires_dt, now=None):
    now = now or datetime.now()
    total_minutes = int((expires_dt - now).total_seconds() // 60)
    if total_minutes <= 0:
        return "Expired"
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if days or hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts) + " left"


# ---------------------------------------------------------------------------
# HTML building
# ---------------------------------------------------------------------------

def esc(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))

# Emails that land in "Orders to Ship" but aren't something to ship -
# ratings, reviews, payout / earnings notices, delivery confirmations.
NOT_AN_ORDER_RE = re.compile(
    r"gave you a \d-star|star rating|left (you )?(a )?(review|feedback)|"
    r"your earnings|earnings from|payout|funds (are )?(now )?available|"
    r"has been delivered|was delivered|order delivered|"
    r"thank you for shipping|thanks for shipping|you shipped|has shipped|"
    r"marked as shipped",
    re.I)

# ---------------------------------------------------------------------------
# Buyer name + short item name for order rows
# ---------------------------------------------------------------------------
#
# Pulled from the sale email itself (subject first, then the body), so each
# order row can show "Buyer · Short item name" under the email subject.
# Everything here is best-effort: if a value can't be found it's just left
# off the row - it never stops the refresh.

# Creating ~/launchpad/.dump_orders makes the next run write each order
# email's decoded text to ~/launchpad/debug_orders/ (never committed), for
# tuning the patterns below against real mail. Delete the flag file after.
DUMP_ORDERS_FLAG = REPO_DIR / ".dump_orders"
DUMP_ORDERS_DIR = REPO_DIR / "debug_orders"

BLOCK_TAG_RE = re.compile(r"<\s*(br|/p|/div|/td|/tr|/li|/h\d|/table|p|div|tr|li|h\d)\b[^>]*>", re.I)

def html_to_lines(body):
    """Decoded email HTML -> list of non-empty, whitespace-collapsed text lines."""
    text = re.sub(r"<(style|script|head)\b.*?</\1\s*>", " ", body, flags=re.I | re.S)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = BLOCK_TAG_RE.sub("\n", text)
    text = unescape(re.sub(r"<[^>]+>", " ", text))
    text = text.replace("‎", "").replace("​", "").replace("\xa0", " ")
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return lines

def _clean(s):
    return re.sub(r"\s+", " ", (s or "").replace("‎", "")).strip(" \t-:|,")

# Labels in sale emails that are followed by the buyer's name (same line or next).
BUYER_LABEL_RE = re.compile(
    r"^(?:ship(?:ping)? to|shipping address|deliver(?:y)? (?:to|address)|"
    r"buyer(?:'s)? (?:name|username|user ?id)?|buyer|sold to|purchased by|recipient)"
    r"\s*[:\-]?\s*(.*)$", re.I)

NOT_A_NAME_RE = re.compile(
    r"\d{3,}|@\w+\.\w|https?://|address|order|shipping|details|view|contact|"
    r"message|information|label|united states|^usa?$|tax|total|payment|paid|\$", re.I)

def _looks_like_name(s):
    s = _clean(s)
    return 2 <= len(s) <= 40 and not NOT_A_NAME_RE.search(s) and re.search(r"[A-Za-z]", s)

def extract_buyer(platform, subject, lines):
    # Poshmark: "... just sold to @username on Poshmark!"
    m = re.search(r"sold to (@[\w.\-]+)", subject, re.I)
    if m:
        return m.group(1)
    # "<name> purchased ..." / "<name> bought ..." / "New order from <name>"
    m = re.search(r"(?:order from|purchase from)\s+([^\[\]\-#$]+?)(?:\s+[\[\-#$]|$)", subject, re.I)
    if m and _looks_like_name(m.group(1)):
        return _clean(m.group(1))

    for i, line in enumerate(lines):
        m = BUYER_LABEL_RE.match(line)
        if not m:
            continue
        same_line = _clean(m.group(1))
        if same_line and _looks_like_name(same_line):
            return _tidy_name(same_line)
        if not same_line:
            for nxt in lines[i + 1:i + 3]:
                if _looks_like_name(nxt):
                    return _tidy_name(nxt)
    return None

def _tidy_name(name):
    """'CHRIS ROCKWELL' -> 'Chris Rockwell' (usernames are left alone)."""
    name = _clean(name)
    if name.isupper() and " " in name:
        name = name.title()
    return name

# Links whose anchor text is the item title.
LISTING_LINK_RE = re.compile(
    r"etsy\.com/(?:[a-z\-]+/)?listing/|ebay\.com/itm/|poshmark\.com/listing/|"
    r"mercari\.com/(?:us/)?item/|depop\.com/products/|/products/", re.I)

ITEM_SUBJECT_RES = [
    re.compile(r"^(.+?)\s+just sold to\b", re.I),                       # Poshmark
    re.compile(r"you made the sale for\s+(.+)$", re.I),                 # eBay
    re.compile(r"your (?:ebay )?item sold!?\s*[:\-]?\s*(.+)$", re.I),   # eBay
    re.compile(r"congratulations on your (?:etsy )?sale of\s+(.+)$", re.I),
    re.compile(r"(?:you sold|sold)[:!]?\s+(.+?)(?:\s+for\s+\$[\d.,]+)?$", re.I),
]

ITEM_LABEL_RE = re.compile(r"^(?:item(?: name| title)?|product|title)\s*[:\-]\s*(.*)$", re.I)

def extract_item(platform, subject, body, lines):
    s = re.sub(r"^(?:re|fwd?):\s*", "", subject, flags=re.I).strip()
    for pattern in ITEM_SUBJECT_RES:
        m = pattern.search(s)
        if m and len(_clean(m.group(1))) >= 4:
            return _clean(m.group(1))

    # Anchor text of a link to the listing itself.
    for href, inner in HREF_RE.findall(body):
        if LISTING_LINK_RE.search(href):
            text = _clean(unescape(re.sub(r"<[^>]+>", " ", inner)))
            if len(text) >= 8 and not re.search(r"^(view|see|go to|shop)\b", text, re.I):
                return text

    # Etsy-style item blocks: the title sits just above "Quantity: 1" (or
    # "Transaction ID"), sometimes with variation lines like "Size: M" between.
    for i, line in enumerate(lines):
        if re.match(r"^(?:quantity|qty|transaction id)\b", line, re.I):
            for prev in reversed(lines[max(0, i - 4):i]):
                if re.match(r"^[\w ]{1,25}:\s", prev) or prev.startswith("$"):
                    continue  # variation / price line, keep looking up
                if len(prev) >= 8 and not re.search(r"order|shipping|^\$|^price", prev, re.I):
                    return _clean(prev)
                break

    for i, line in enumerate(lines):
        m = ITEM_LABEL_RE.match(line)
        if m:
            val = _clean(m.group(1)) or (lines[i + 1] if i + 1 < len(lines) else "")
            if len(_clean(val)) >= 4:
                return _clean(val)
    return None

# Filler that adds length but not meaning in a one-glance label.
ITEM_FILLER_RE = re.compile(
    r"\b(?:free shipping|brand new|new with tags|nwt|nwot|nib|euc|guc|vguc|"
    r"pre-?owned|used|authentic|rare|htf|l@@k|look|fast ship(?:ping)?)\b", re.I)

def abbreviate_item(title, max_len=34):
    """Short, readable version of a listing title for the order row."""
    if not title:
        return None
    t = re.sub(r"\s*[\[(][^\])]*[\])]\s*", " ", title)    # drop (..) and [..] asides
    t = ITEM_FILLER_RE.sub(" ", t)
    t = _clean(re.sub(r"\s+", " ", t)) or _clean(title)
    if len(t) <= max_len:
        return t
    cut = t[:max_len].rsplit(" ", 1)[0].rstrip(" ,-&/:;")
    return (cut or t[:max_len]) + "…"

def maybe_dump_order(msg_id, platform, subject, lines):
    if not DUMP_ORDERS_FLAG.exists():
        return
    try:
        DUMP_ORDERS_DIR.mkdir(exist_ok=True)
        safe = re.sub(r"[^\w\-]", "_", f"{platform}_{msg_id}")
        (DUMP_ORDERS_DIR / f"{safe}.txt").write_text(subject + "\n\n" + "\n".join(lines))
    except OSError:
        pass


def build_row(msg_id, platform, subject, link, extra_html="", shipped=False,
              buyer=None, item=None, item_full=None):
    """
    shipped=True is used for Orders to Ship rows: instead of the generic
    dismiss box they get a "Shipped" checkbox, handled by the
    MKT_SHIPPED_UI block (see build_shipped_ui()).

    buyer / item (order rows only) add a second line under the subject:
    "Buyer · Short item name", with the full item title as a hover tooltip.
    """
    href = esc(link) if link else "#"
    if shipped:
        checkbox = (f'<label class="mkt-checkbox mkt-ship-check" title="Mark as shipped">'
                    f'<input type="checkbox" class="mkt-shipped" data-id="{esc(msg_id)}">'
                    f'<span>Shipped</span></label>')
    else:
        checkbox = (f'<label class="mkt-checkbox"><input type="checkbox" class="mkt-dismiss" '
                    f'data-id="{esc(msg_id)}"></label>')
    subject_html = f'<a class="mkt-subject" href="{href}" target="_blank" rel="noopener">{esc(subject)}</a>'
    if buyer or item:
        parts = []
        if buyer:
            parts.append(f'<span class="mkt-buyer">{esc(buyer)}</span>')
        if item:
            parts.append(f'<span class="mkt-item" title="{esc(item_full or item)}">{esc(item)}</span>')
        meta = '<span class="mkt-sep"> · </span>'.join(parts)
        subject_html = (f'<div class="mkt-main">{subject_html}'
                        f'<div class="mkt-meta">{meta}</div></div>')
    return f'''<div class="mkt-row" data-mkt-id="{esc(msg_id)}">
  {checkbox}
  <span class="mkt-platform">{esc(platform)}</span>
  {subject_html}
  {extra_html}
</div>'''

def build_section(rows):
    if not rows:
        return '<div class="mkt-empty">Nothing here right now.</div>'
    return "\n".join(rows)

def build_tile(count, label, css_class):
    return (f'<div class="dash-tile {css_class}"><div class="num">{count}</div>'
            f'<div class="label">{esc(label)}</div></div>')


# ---------------------------------------------------------------------------
# "Shipped" checkbox UI for the Orders to Ship card
# ---------------------------------------------------------------------------
#
# Ticking an order's "Shipped" box hides that row, remembers the tick in
# this browser's localStorage, and lowers the "Marketplace orders" tile
# count. On each page load, saved ticks for orders that are no longer on
# the page (shipped for real and gone from the mailbox / Shopify) are
# pruned so the saved list doesn't grow forever. If the orders card is
# empty (e.g. Mail couldn't be read on that run), pruning is skipped so a
# bad refresh never wipes every saved tick.
#
# This block is written into index.html between the markers below on every
# run (inserted before </body> the first time), so the script owns it.

SHIPPED_UI_START = "<!--MKT_SHIPPED_UI_START-->"
SHIPPED_UI_END = "<!--MKT_SHIPPED_UI_END-->"

def build_shipped_ui():
    return """<style id="mkt-shipped-styles">
  .mkt-ship-check{gap:5px;font-size:11px;color:var(--muted);cursor:pointer;user-select:none;}
  .mkt-ship-check span{white-space:nowrap;}
  .mkt-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px;}
  .mkt-main .mkt-subject{flex:none;}
  .mkt-meta{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .mkt-meta .mkt-buyer{font-weight:600;}
</style>
<script>
(function() {
  var KEY = "launchpad_mkt_shipped";
  var OLD_KEY = "launchpad_mkt_dismissed"; // generic dismiss list, pre-"Shipped"
  function load(k) { try { return JSON.parse(localStorage.getItem(k) || "[]") || []; } catch(e) { return []; } }
  function save(a) { try { localStorage.setItem(KEY, JSON.stringify(a)); } catch(e) {} }

  function updateOrdersTile() {
    var visible = 0;
    document.querySelectorAll(".mkt-shipped").forEach(function(box) {
      var row = box.closest(".mkt-row");
      if (row && row.style.display !== "none") visible++;
    });
    document.querySelectorAll(".dash-tile").forEach(function(tile) {
      var label = tile.querySelector(".label");
      if (label && label.textContent.trim() === "Marketplace orders") {
        var num = tile.querySelector(".num");
        if (num) num.textContent = visible;
      }
    });
  }

  function init() {
    var boxes = Array.prototype.slice.call(document.querySelectorAll(".mkt-shipped"));
    var onPage = boxes.map(function(b) { return b.getAttribute("data-id"); });
    var saved = load(KEY);
    // Carry over orders ticked with the old generic dismiss box.
    load(OLD_KEY).forEach(function(id) {
      if (onPage.indexOf(id) !== -1 && saved.indexOf(id) === -1) saved.push(id);
    });
    // Prune ticks for orders no longer on the page (skip if the card is empty).
    if (onPage.length) {
      saved = saved.filter(function(id) { return onPage.indexOf(id) !== -1; });
    }
    save(saved);

    boxes.forEach(function(box) {
      var id = box.getAttribute("data-id");
      var row = box.closest(".mkt-row");
      if (saved.indexOf(id) !== -1) {
        box.checked = true;
        if (row) row.style.display = "none";
      }
      box.addEventListener("change", function() {
        var list = load(KEY);
        if (box.checked) {
          if (list.indexOf(id) === -1) list.push(id);
          if (row) row.style.display = "none";
        } else {
          list = list.filter(function(x) { return x !== id; });
          if (row) row.style.display = "";
        }
        save(list);
        updateOrdersTile();
      });
    });
    updateOrdersTile();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
</script>"""


def ensure_shipped_ui(html):
    """Writes/refreshes the Shipped-checkbox CSS+JS block in index.html."""
    if SHIPPED_UI_START in html and SHIPPED_UI_END in html:
        return replace_between(html, SHIPPED_UI_START, SHIPPED_UI_END, build_shipped_ui())
    block = f"{SHIPPED_UI_START}\n{build_shipped_ui()}\n{SHIPPED_UI_END}\n"
    idx = html.rfind("</body>")
    if idx == -1:
        return html + "\n" + block
    return html[:idx] + block + html[idx:]


def replace_between(html, start_marker, end_marker, new_inner):
    pattern = re.compile(re.escape(start_marker) + r".*?" + re.escape(end_marker), re.S)
    replacement = f"{start_marker}\n{new_inner}\n{end_marker}"
    if not pattern.search(html):
        raise RuntimeError(f"Markers {start_marker} / {end_marker} not found in index.html")
    return pattern.sub(replacement, html)


# ---------------------------------------------------------------------------
# Shopify (Admin API, not Mail)
# ---------------------------------------------------------------------------

def get_shopify_token():
    """Returns an Admin API access token, or "" if it can't get one."""
    if SHOPIFY_ACCESS_TOKEN:
        return SHOPIFY_ACCESS_TOKEN
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://{SHOPIFY_STORE_DOMAIN}/admin/oauth/access_token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8")).get("access_token", "")
    except urllib.error.HTTPError as e:
        print(f"  Shopify token error {e.code}: {e.read().decode('utf-8', 'replace')[:500]}",
              file=sys.stderr)
    except urllib.error.URLError as e:
        print(f"  Shopify token request failed: {e}", file=sys.stderr)
    return ""


# Orders synced into Shopify from another marketplace (eBay etc. via
# Marketplace Connect) are skipped - they already appear on the card from
# that marketplace's own sale email, so showing them here too would double up.
MARKETPLACE_CONNECT_APPS = {"marketplace connect"}
MARKETPLACE_SOURCES = {"ebay", "etsy", "walmart", "amazon", "target_plus"}

SHOPIFY_ORDERS_QUERY = """
{
  orders(first: 50, sortKey: CREATED_AT, reverse: true,
         query: "status:open AND fulfillment_status:unfulfilled AND financial_status:paid") {
    edges {
      node {
        legacyResourceId
        name
        sourceName
        app { name }
        totalPriceSet { shopMoney { amount currencyCode } }
        __BUYER_FIELDS__
        lineItems(first: 5) { edges { node { title quantity } } }
      }
    }
  }
}
"""


def fetch_shopify_unfulfilled_orders():
    """
    Returns build_row(...) HTML for every paid, unfulfilled, open order in
    Shopify, straight from the Admin GraphQL API - no dependency on an
    order email ever arriving or being filed into "Orders to Ship".

    If the env vars aren't set, or anything goes wrong talking to Shopify,
    prints a note and returns [] rather than crashing the whole refresh.
    """
    if not SHOPIFY_STORE_DOMAIN or not (SHOPIFY_ACCESS_TOKEN or
                                        (SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET)):
        print("  (Shopify orders skipped - SHOPIFY_STORE_DOMAIN / "
              "SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET not set)", file=sys.stderr)
        return None

    token = get_shopify_token()
    if not token:
        return None

    def run_query(buyer_fields):
        query = SHOPIFY_ORDERS_QUERY.replace("__BUYER_FIELDS__", buyer_fields)
        req = urllib.request.Request(
            f"https://{SHOPIFY_STORE_DOMAIN}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
            data=json.dumps({"query": query}).encode("utf-8"),
            headers={"X-Shopify-Access-Token": token,
                     "Content-Type": "application/json",
                     "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            print(f"  Shopify API error {e.code}: {e.read().decode('utf-8', 'replace')[:500]}",
                  file=sys.stderr)
        except urllib.error.URLError as e:
            print(f"  Shopify API request failed: {e}", file=sys.stderr)
        return None

    # Buyer name needs customer/address access on the app; if Shopify refuses
    # those fields, fall back to the query without them (rows just show the item).
    data = run_query("shippingAddress { name } customer { displayName }")
    if data is not None and data.get("errors"):
        print("  (Shopify buyer names unavailable - app lacks access; showing items only)",
              file=sys.stderr)
        data = run_query("")
    if data is None:
        return None

    if data.get("errors"):
        print(f"  Shopify GraphQL errors: {json.dumps(data['errors'])[:500]}", file=sys.stderr)
        return None

    rows = []
    skipped = 0
    shop_slug = SHOPIFY_STORE_DOMAIN.split(".")[0]
    edges = (((data.get("data") or {}).get("orders") or {}).get("edges") or [])
    for edge in edges:
        node = edge.get("node") or {}
        app_name = ((node.get("app") or {}).get("name") or "").strip().lower()
        source = (node.get("sourceName") or "").strip().lower()
        if app_name in MARKETPLACE_CONNECT_APPS or source in MARKETPLACE_SOURCES:
            skipped += 1
            continue
        order_id = node.get("legacyResourceId", "")
        items = []
        for li in ((node.get("lineItems") or {}).get("edges") or []):
            li = li.get("node") or {}
            title = li.get("title", "?")
            qty = li.get("quantity", 1)
            items.append(f"{title} \u00d7{qty}" if qty and qty > 1 else title)
        money = ((node.get("totalPriceSet") or {}).get("shopMoney") or {})
        amount = money.get("amount", "?")
        subject = f"{node.get('name', '?')} \u2014 {', '.join(items) or '(no items)'} \u2014 ${amount}"
        link = f"https://admin.shopify.com/store/{shop_slug}/orders/{order_id}"
        buyer = (((node.get("shippingAddress") or {}).get("name")) or
                 ((node.get("customer") or {}).get("displayName")) or None)
        first_title = items[0] if items else None
        short = abbreviate_item(first_title)
        if short and len(items) > 1:
            short += f" +{len(items) - 1}"
        rows.append(build_row(f"shopify-{order_id}", "Shopify", subject, link, shipped=True,
                              buyer=buyer, item=short, item_full=", ".join(items) or None))

    print(f"  Shopify: {len(rows)} paid/unfulfilled order(s)"
          + (f" (skipped {skipped} synced from eBay/other marketplaces)" if skipped else ""))
    return rows


# ---------------------------------------------------------------------------
# Mercari sales (via Nifty, not Mail)
# ---------------------------------------------------------------------------
#
# Mercari doesn't email sale notices, and Nifty has no API key a script can
# use - only a sign-in-based connector. So a scheduled Claude task (with the
# Nifty connector) writes recent Mercari sales into NIFTY_MERCARI_FILE every
# couple of hours, and this script just reads that file. Nifty can't tell
# whether an order has shipped yet, so each sale stays on the card until you
# tick "Shipped" or it ages past NIFTY_MERCARI_MAX_DAYS.
#
# File format:
#   {"updated_at": "2026-11-10T23:59:00Z",
#    "sales": [{"item_id": "...", "title": "...", "price": 28.0,
#               "sold_at": "2026-11-07T03:46:24.752Z"}, ...]}

NIFTY_MERCARI_FILE = REPO_DIR / "nifty_mercari_sales.json"
NIFTY_MERCARI_MAX_DAYS = 14
NIFTY_MERCARI_STALE_HOURS = 12
MERCARI_SELLER_URL = "https://www.mercari.com/mypage/"


def _parse_iso_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def load_nifty_mercari_rows(path=None, max_days=NIFTY_MERCARI_MAX_DAYS):
    """Order rows for recent Mercari sales from the Nifty snapshot file."""
    path = Path(path or NIFTY_MERCARI_FILE)
    if not path.exists():
        print(f"  (Mercari via Nifty skipped - {path.name} not found yet)", file=sys.stderr)
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        print(f"  (Mercari via Nifty skipped - couldn't read {path.name}: {e})", file=sys.stderr)
        return []

    now = datetime.now(timezone.utc)
    try:
        age_h = (now - _parse_iso_utc(data.get("updated_at", ""))).total_seconds() / 3600
        if age_h > NIFTY_MERCARI_STALE_HOURS:
            print(f"  WARNING: {path.name} is {age_h:.0f}h old - is the Nifty "
                  f"scheduled task still running?", file=sys.stderr)
    except ValueError:
        pass

    cutoff = now - timedelta(days=max_days)
    sales = []
    for sale in data.get("sales") or []:
        try:
            sold = _parse_iso_utc(sale["sold_at"])
        except (KeyError, ValueError, AttributeError):
            continue
        if sold >= cutoff and sale.get("item_id"):
            sales.append((sold, sale))
    sales.sort(key=lambda pair: pair[0], reverse=True)

    rows = []
    for sold, sale in sales:
        price = sale.get("price")
        price_txt = f" — ${float(price):.2f}" if isinstance(price, (int, float)) else ""
        subject = f"Mercari sale: {sale.get('title', '(untitled)')}{price_txt}"
        sold_local = sold.astimezone()
        extra = (f'<span class="mkt-countdown">Sold {sold_local.strftime("%b")} '
                 f'{sold_local.day}</span>')
        title = sale.get("title") or None
        rows.append(build_row(f"nifty-{sale['item_id']}", "Mercari", subject,
                              MERCARI_SELLER_URL, extra, shipped=True,
                              buyer=sale.get("buyer") or None,
                              item=abbreviate_item(title), item_full=title))
    print(f"  Mercari (Nifty): {len(rows)} sale(s) in the last {max_days} days")
    return rows


# ---------------------------------------------------------------------------
# Facebook Marketplace orders (hand-kept list, not Mail)
# ---------------------------------------------------------------------------
#
# Orders listed in facebook_orders.json go at the top of the orders card.
# Each one stays until it is removed from the file or is more than
# FACEBOOK_MAX_DAYS past its ship-by date (or sale date, if it has none).
# Dates are YYYY-MM-DD. The file is git-ignored, but whatever is shown on the
# page is public, so "buyer" is optional and best left out.
#
# Other hand-added orders, such as replacements, can go in the same file with
# "platform", "label" (replaces "Facebook sale"), "url" and "row_id" (a unique
# id, so a replacement doesn't share the original order's Shipped tick).

FACEBOOK_ORDERS_FILE = REPO_DIR / "facebook_orders.json"
FACEBOOK_MAX_DAYS = 14
FACEBOOK_SELLER_URL = "https://www.facebook.com/marketplace/you/selling"


def load_facebook_rows(path=None, today=None):
    """Order rows for the Facebook Marketplace sales in facebook_orders.json."""
    path = Path(path or FACEBOOK_ORDERS_FILE)
    if not path.exists():
        return []
    today = today or datetime.now().date()
    rows = []
    try:
        for order in json.loads(path.read_text(encoding="utf-8")).get("orders") or []:
            ship_by = order.get("ship_by")
            last = datetime.strptime(ship_by or order["sold_at"], "%Y-%m-%d").date()
            if today > last + timedelta(days=FACEBOOK_MAX_DAYS):
                continue
            title = order["title"]
            platform = order.get("platform") or "Facebook"
            label = order.get("label") or f"{platform} sale"
            subject = f"{label}: {title} \u2014 ${float(order['price']):.2f}"
            if ship_by:
                subject += f" \u2014 Ship by {last.strftime('%b')} {last.day}"
            row_id = order.get("row_id") or f"facebook-{order['order_id']}"
            rows.append(build_row(row_id, platform, subject,
                                  order.get("url") or FACEBOOK_SELLER_URL, shipped=True,
                                  buyer=order.get("buyer") or None,
                                  item=order.get("item") or abbreviate_item(title),
                                  item_full=title))
    except Exception as e:  # a typo in the file must never stop the refresh
        print(f"  (Facebook orders: problem in {path.name}: {e})", file=sys.stderr)
    print(f"  Facebook: {len(rows)} order(s)")
    return rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def git(*args):
    return subprocess.run(["git", "-C", str(REPO_DIR), *args],
                           capture_output=True, text=True)


def push_with_retry(max_attempts=5):
    """
    bambu_refresh.py commits and pushes to this same repo on its own
    15-minute launchd schedule, and this script will eventually run on a
    schedule too - so a push landing at the same moment as the other
    script's push gets rejected ("fetch first") purely from the race, not
    from any real conflict. Since both scripts touch different, non-
    overlapping sections of index.html, pulling with --rebase and trying
    again resolves this automatically almost every time.
    """
    for attempt in range(1, max_attempts + 1):
        push = git("push")
        print(push.stdout, push.stderr)
        if push.returncode == 0:
            return True

        print(f"  push rejected (attempt {attempt}/{max_attempts}) - "
              f"pulling and retrying...", file=sys.stderr)
        pull = git("pull", "--rebase")
        print(pull.stdout, pull.stderr)
        if pull.returncode != 0:
            print("ERROR: git pull --rebase failed - resolve manually "
                  "in the launchpad folder", file=sys.stderr)
            return False

    print(f"ERROR: push still rejected after {max_attempts} attempts - "
          f"resolve manually in the launchpad folder", file=sys.stderr)
    return False

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                         help="Print what was found, don't touch index.html or git")
    parser.add_argument("--debug", action="store_true",
                         help="Also dump the first message's raw source per mailbox to "
                              "debug_<mailbox>.txt in the current directory, for inspecting "
                              "why link extraction did or didn't find a URL")
    parser.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS,
                         help=f"Ignore messages older than this many days (default {MAX_AGE_DAYS})")
    args = parser.parse_args()

    order_rows, offer_rows, message_rows = [], [], []
    message_candidates = []  # (thread_key, received_dt, (id, platform, subject, link))
    offer_candidates = []    # (thread_key, received_dt, (id, platform, subject, link, countdown))

    for kind, mailbox_name in MAILBOXES.items():
        print(f"--- Reading '{mailbox_name}' ---")
        msgs = fetch_mailbox_messages(mailbox_name, max_age_days=args.max_age_days)
        print(f"  {len(msgs)} message(s) found (within last {args.max_age_days} days)")

        if args.debug and msgs:
            decoded_first = decode_email_body(msgs[0]["source"])
            debug_path = Path.cwd() / f"debug_{kind}.txt"
            debug_path.write_text(decoded_first)
            print(f"  (debug) wrote first message's decoded body to {debug_path}")

        for msg in msgs:
            body = decode_email_body(msg["source"])
            platform = detect_platform(msg["sender"], msg["subject"], body)
            link = extract_deep_link(body)
            received_dt = parse_received_date(msg["date_str"])
            print(f"  -> [{platform}] {msg['subject'][:70]!r} link={link}")

            if kind == "orders":
                if NOT_AN_ORDER_RE.search(msg["subject"]):
                    print("     (skipped - not an order to ship)")
                    continue
                lines = html_to_lines(body)
                maybe_dump_order(msg["id"], platform, msg["subject"], lines)
                try:
                    buyer = extract_buyer(platform, msg["subject"], lines)
                    item_full = extract_item(platform, msg["subject"], body, lines)
                except Exception as e:  # never let a parsing hiccup stop the refresh
                    print(f"     (buyer/item parse error: {e})", file=sys.stderr)
                    buyer, item_full = None, None
                print(f"     buyer={buyer!r} item={item_full!r}")
                order_rows.append(build_row(msg["id"], platform, msg["subject"], link, shipped=True,
                                            buyer=buyer, item=abbreviate_item(item_full),
                                            item_full=item_full))
            elif kind == "messages":
                thread_key = compute_thread_key(platform, msg["subject"], link)
                message_candidates.append(
                    (thread_key, received_dt, (msg["id"], platform, msg["subject"], link))
                )
            elif kind == "offers":
                expires_dt = extract_expiration(body, received_dt)
                countdown = format_time_left(expires_dt)
                print(f"     expires: {expires_dt}  ({countdown})")
                thread_key = compute_thread_key(platform, msg["subject"], link)
                offer_candidates.append(
                    (thread_key, received_dt, (msg["id"], platform, msg["subject"], link, countdown))
                )

    # Multiple notification emails for the same ongoing conversation / offer
    # negotiation collapse down to just the latest one - see
    # dedupe_latest_per_thread() for why.
    deduped_messages = dedupe_latest_per_thread(message_candidates)
    if len(deduped_messages) != len(message_candidates):
        print(f"\n(deduped 'Messages to Reply To': {len(message_candidates)} email(s) "
              f"-> {len(deduped_messages)} distinct conversation(s))")
    for msg_id, platform, subject, link in deduped_messages:
        message_rows.append(build_row(msg_id, platform, subject, link))

    deduped_offers = dedupe_latest_per_thread(offer_candidates)
    if len(deduped_offers) != len(offer_candidates):
        print(f"(deduped 'Offers to Consider': {len(offer_candidates)} email(s) "
              f"-> {len(deduped_offers)} distinct offer(s))")
    for msg_id, platform, subject, link, countdown in deduped_offers:
        extra = f'<span class="mkt-countdown">{esc(countdown)}</span>'
        offer_rows.append(build_row(msg_id, platform, subject, link, extra))

    print("--- Reading Shopify (Admin API) ---")
    shopify_rows = fetch_shopify_unfulfilled_orders()
    if shopify_rows is not None:
        before = len(order_rows)
        order_rows = [r for r in order_rows
                      if '<span class="mkt-platform">Shopify</span>' not in r]
        if len(order_rows) != before:
            print(f"  (dropped {before - len(order_rows)} Shopify order email(s) - "
                  f"using the API instead)")
        order_rows.extend(shopify_rows)

    print("--- Reading Mercari sales (Nifty snapshot) ---")
    order_rows.extend(load_nifty_mercari_rows())

    print("--- Reading Facebook orders (facebook_orders.json) ---")
    order_rows = load_facebook_rows() + order_rows

    if args.dry_run:
        print(f"\n{len(order_rows)} order row(s) would get a 'Shipped' checkbox.")
        print("\n=== Dry run complete - index.html and git were not touched ===")
        return

    if not INDEX_HTML.exists():
        print(f"ERROR: {INDEX_HTML} not found", file=sys.stderr)
        sys.exit(1)

    html = INDEX_HTML.read_text()
    html = replace_between(html, "<!--MKT_ORDERS_CARD_START-->", "<!--MKT_ORDERS_CARD_END-->", build_section(order_rows))
    html = replace_between(html, "<!--MKT_OFFERS_CARD_START-->", "<!--MKT_OFFERS_CARD_END-->", build_section(offer_rows))
    html = replace_between(html, "<!--MKT_MESSAGES_CARD_START-->", "<!--MKT_MESSAGES_CARD_END-->", build_section(message_rows))

    # "Today at a glance" tiles - same counts as the cards above (post-dedup
    # for offers/messages, so the tile number always matches the card).
    html = replace_between(html, "<!--MKT_ORDERS_TILE_START-->", "<!--MKT_ORDERS_TILE_END-->",
                            build_tile(len(order_rows), "Marketplace orders", "ship"))
    html = replace_between(html, "<!--MKT_OFFERS_TILE_START-->", "<!--MKT_OFFERS_TILE_END-->",
                            build_tile(len(deduped_offers), "Marketplace offers", "warn"))
    html = replace_between(html, "<!--MKT_MESSAGES_TILE_START-->", "<!--MKT_MESSAGES_TILE_END-->",
                            build_tile(len(deduped_messages), "Marketplace messages", "info"))
    html = ensure_shipped_ui(html)

    INDEX_HTML.write_text(html)
    print("index.html updated.")

    git("pull", "--rebase")
    git("add", "index.html")
    commit = git("commit", "-m", "Update marketplace orders/offers/messages")
    print(commit.stdout, commit.stderr)
    if not push_with_retry():
        sys.exit(1)


if __name__ == "__main__":
    main()
