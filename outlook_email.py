"""
outlook_email.py  —  Microsoft Outlook / Graph API email integration
---------------------------------------------------------------------
Uses Microsoft Graph search API to fetch recent emails efficiently
rather than crawling folder-by-folder.

Usage:
  py outlook_email.py setup   — one-time browser auth
  py outlook_email.py test    — test connection, print raw emails
"""

import os
import re
import json
import datetime
import requests
import msal
import anthropic
from pathlib import Path
from dotenv import load_dotenv
load_dotenv()

# ─────────────────────────────────────────────
# CONFIG  — update AUTHORITY with your tenant ID
# ─────────────────────────────────────────────

CLIENT_ID  = os.environ.get("OUTLOOK_CLIENT_ID", "")
AUTHORITY  = "https://login.microsoftonline.com/" + os.environ.get("OUTLOOK_TENANT_ID", "consumers")
SEND_TO    = os.environ.get("BRIEFING_EMAIL_TO", "")       # work email
SEND_TO_GMAIL = os.environ.get("BRIEFING_EMAIL_GMAIL", "dmcalpine76@gmail.com")  # personal Gmail

SCOPES     = ["Mail.Read", "Mail.Send", "User.Read", "Tasks.ReadWrite"]
CACHE_FILE = Path(__file__).parent / ".outlook_token_cache.bin"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
DAYFMT     = "%#d" if os.name == "nt" else "%-d"   # no-pad day: Windows vs Linux

# Tuning
MAX_EMAILS       = 80   # max emails to analyse
MAX_DIGEST_ITEMS = 10
MAX_ACTIONS      = 8
MAX_PEOPLE       = 8
REQUEST_TIMEOUT  = 12   # seconds per API call
MAX_FOLDERS      = 20   # never crawl more than this many folders
# The prompt used to claim "the last 24 hours" while the fetch defaulted to 48,
# so the model was told one window and handed another. One constant now.
HOURS_BACK       = 48
ANALYSIS_MAX_TOKENS = 12000   # see analyse_emails - 4000 truncated the JSON

# Why the last get_email_analysis() came back empty. It has four ways to return
# {} and used to print the reason to the Actions log only, which can't be read
# from outside CI. briefing.py puts this in the email's run-status block.
LAST_ERROR = ""


# ─────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────

def _load_cache():
    cache = msal.SerializableTokenCache()
    if CACHE_FILE.exists():
        cache.deserialize(CACHE_FILE.read_text())
    return cache

def _save_cache(cache):
    if cache.has_state_changed:
        CACHE_FILE.write_text(cache.serialize())
        try:
            CACHE_FILE.chmod(0o600)
        except Exception:
            pass

def _build_app(cache):
    if not CLIENT_ID:
        raise RuntimeError("OUTLOOK_CLIENT_ID not set. Add it to your .env file.")
    return msal.PublicClientApplication(CLIENT_ID, authority=AUTHORITY, token_cache=cache)

def get_access_token() -> str:
    cache = _load_cache()
    app   = _build_app(cache)
    accounts = app.get_accounts()
    if accounts:
        result = app.acquire_token_silent(SCOPES, account=accounts[0])
        if result and "access_token" in result:
            _save_cache(cache)
            return result["access_token"]
    raise RuntimeError(
        "Outlook token missing or expired.\n"
        "Run:  py outlook_email.py setup"
    )

def setup_auth():
    if not CLIENT_ID:
        print("\n❌  OUTLOOK_CLIENT_ID not found in environment / .env")
        return
    cache = _load_cache()
    app   = _build_app(cache)
    accounts = app.get_accounts()
    if accounts:
        result = app.acquire_token_silent(SCOPES, account=accounts[0])
        if result and "access_token" in result:
            _save_cache(cache)
            print(f"\n✅  Already authenticated as: {accounts[0]['username']}\n")
            return
    flow = app.initiate_device_flow(scopes=SCOPES)
    if "user_code" not in flow:
        print(f"\n❌  Failed: {json.dumps(flow, indent=2)}\n")
        return
    print("\n" + "─" * 60)
    print("  OUTLOOK AUTHORISATION")
    print("─" * 60)
    print(f"\n  1. Open:  https://microsoft.com/devicelogin")
    print(f"  2. Enter: {flow['user_code']}")
    print(f"  3. Sign in with your Microsoft account")
    print(f"\n  Waiting…\n")
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" in result:
        _save_cache(cache)
        # Record the setup date so the briefing can count down the ~90-day
        # refresh-token window (see upload_tokens.py, which mirrors this
        # to the OUTLOOK_TOKEN_SETUP_DATE GitHub secret).
        try:
            (Path(__file__).parent / ".outlook_token_setup").write_text(
                datetime.date.today().isoformat(), encoding="utf-8")
        except Exception:
            pass
        try:
            me    = requests.get(f"{GRAPH_BASE}/me",
                                 headers={"Authorization": f"Bearer {result['access_token']}"},
                                 timeout=10).json()
            print(f"✅  Authenticated: {me.get('displayName')} ({me.get('mail') or me.get('userPrincipalName')})\n")
        except Exception:
            print("✅  Authenticated successfully!\n")
    else:
        print(f"\n❌  {result.get('error_description', result)}\n")


# ─────────────────────────────────────────────
# EMAIL FETCHING  —  fast, flat, no recursion
# ─────────────────────────────────────────────

def _graph_get(token: str, path: str, params: dict = None) -> dict:
    resp = requests.get(
        f"{GRAPH_BASE}{path}",
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _parse_msg(msg: dict, folder_name: str, is_sent: bool) -> dict:
    sender   = msg.get("from", {}).get("emailAddress", {})
    to_list  = [r.get("emailAddress", {}).get("name", "") or r.get("emailAddress", {}).get("address", "")
                for r in msg.get("toRecipients", [])[:3]]
    ts       = msg.get("sentDateTime") or msg.get("receivedDateTime", "")
    return {
        "subject":    msg.get("subject", "(no subject)").strip(),
        "from_name":  sender.get("name", ""),
        "from_email": sender.get("address", ""),
        "to":         ", ".join(to_list),
        "received":   ts,
        "preview":    msg.get("bodyPreview", "")[:500].strip(),
        "importance": msg.get("importance", "normal"),
        "is_read":    msg.get("isRead", True),
        "has_attach": msg.get("hasAttachments", False),
        "folder":     folder_name,
        "is_sent":    is_sent,
        "msg_id":     msg.get("id", ""),
        "web_link":   msg.get("webLink", ""),
    }


def fetch_recent_emails(token: str, hours_back: int = HOURS_BACK) -> list:
    """
    Fetch recent emails using three targeted calls only:
      1. Inbox (received)
      2. Sent Items
      3. Top-level custom folders (flat, no recursion, capped at MAX_FOLDERS)
    Fast and predictable — no recursive folder crawling.
    """
    since     = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_back)
    since_str = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    base_params = {
        "$orderby": "receivedDateTime desc",
        "$top":     40,
        "$select":  "subject,from,toRecipients,receivedDateTime,bodyPreview,importance,isRead,hasAttachments,id,webLink",
    }
    sent_params = {
        "$orderby": "sentDateTime desc",
        "$top":     20,
        "$select":  "subject,from,toRecipients,sentDateTime,bodyPreview,importance,hasAttachments,id,webLink",
        "$filter":  f"sentDateTime ge {since_str}",
    }

    all_emails = []
    seen_ids   = set()

    def add_from_folder(folder_id, folder_name, is_sent, params):
        p = dict(params)
        if not is_sent:
            p["$filter"] = f"receivedDateTime ge {since_str}"
        try:
            print(f"   → {folder_name}…", end=" ", flush=True)
            data = _graph_get(token, f"/me/mailFolders/{folder_id}/messages", p)
            msgs = data.get("value", [])
            added = 0
            for msg in msgs:
                mid = msg.get("id", "")
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    all_emails.append(_parse_msg(msg, folder_name, is_sent))
                    added += 1
            print(f"{added} emails")
        except Exception as e:
            print(f"skipped ({type(e).__name__})")

    # 1. Inbox
    add_from_folder("inbox", "Inbox", False, base_params)

    # 2. Sent Items
    add_from_folder("sentitems", "Sent Items", True, sent_params)

    # 3. Other top-level folders (flat only, no recursion, skip system folders)
    SKIP = {"inbox", "deleteditems", "junkemail", "drafts", "outbox",
            "sentitems", "archive", "conversationhistory", "syncissues"}
    try:
        data    = _graph_get(token, "/me/mailFolders", {"$top": 50})
        folders = data.get("value", [])
        checked = 0
        for f in folders:
            if checked >= MAX_FOLDERS:
                print(f"   ℹ️  Folder cap reached ({MAX_FOLDERS}), skipping remainder")
                break
            fname = f.get("displayName", "")
            fid   = f["id"]
            if fname.lower().replace(" ", "") in SKIP:
                continue
            # Only scan folder if it has messages received in window
            total = f.get("totalItemCount", 0)
            if total == 0:
                continue
            add_from_folder(fid, fname, False, base_params)
            checked += 1
    except Exception as e:
        print(f"   ⚠️  Could not list extra folders: {e}")

    all_emails.sort(key=lambda e: e["received"], reverse=True)
    return all_emails[:MAX_EMAILS]


# ─────────────────────────────────────────────
# AI ANALYSIS
# ─────────────────────────────────────────────

def _fmt(email: dict, index: int) -> str:
    flags = []
    if email["is_sent"]:       flags.append("SENT BY ME")
    elif not email["is_read"]: flags.append("UNREAD")
    # web_link available but not included in prompt to save tokens
    if email["importance"] == "high": flags.append("HIGH IMPORTANCE")
    if email["has_attach"]:    flags.append("has attachment")
    flag_str  = f" [{', '.join(flags)}]" if flags else ""
    timestamp = email["received"][:16].replace("T", " ") if email["received"] else ""
    to_str    = f"To: {email['to']}\n" if email["is_sent"] and email["to"] else ""
    return (
        f"[{index+1}]{flag_str}\n"
        f"From: {email['from_name']} <{email['from_email']}>\n"
        f"{to_str}"
        f"Subject: {email['subject']}\n"
        f"Folder: {email['folder']}\n"
        f"Time: {timestamp}\n"
        f"Preview: {email['preview']}\n"
    )


def analyse_emails(client: anthropic.Anthropic, emails: list) -> dict:
    if not emails:
        return {"digest": [], "actions": [], "people": []}

    emails_text = "\n\n".join(_fmt(e, i) for i, e in enumerate(emails))
    today = datetime.date.today().strftime("%A %d %B %Y")

    # Company knowledge from the shared store (inbox_actions, Sunday plan,
    # board tools). Best-effort: "" if unreachable, and the prompt is unchanged.
    knowledge = ""
    try:
        import knowledge_store
        knowledge = knowledge_store.email_context([e.get("from_email", "") for e in emails])
    except Exception:
        knowledge = ""
    if knowledge:
        print("   📚  Company knowledge loaded for triage")
    knowledge_block = (
        "\nCOMPANY KNOWLEDGE - use this to judge what matters: rank email on live "
        "matters and from the people involved in them above routine mail, use the "
        "'watch for' notes to spot the replies being waited on, and name the matter "
        "in the summary when an email belongs to one. If a dated obligation below "
        "falls in the next 7 days and no email covers it, add it as an action. "
        "Do not invent anything the emails and knowledge don't say.\n"
        + knowledge + "\n"
    ) if knowledge else ""

    prompt = f"""You are a sharp executive assistant. Today is {today}.
You have {len(emails)} emails from the last {HOURS_BACK} hours (received + sent).
Each is numbered [n] and carries its own Time: line. Judge recency from those
times, not from the order they appear in.
Return a JSON object with exactly three keys: "digest", "actions", "people".

"digest": up to {MAX_DIGEST_ITEMS} most important emails.
Each: subject, from_name, from_email, received, folder, is_read (bool), is_sent (bool),
priority ("action-required"|"important"|"informational"),
summary (2 sentences max), action (short phrase or "").

"actions": up to {MAX_ACTIONS} concrete things YOU need to do today.
Each: action (specific task), context (1 sentence), deadline ("" if none),
priority ("urgent"|"high"|"normal"), index (the [n] of the email the action
comes from, exactly as numbered above), summary (2-3 sentences: what the issue
actually is, who wants what, and why it matters - written so it still makes
sense read cold in three weeks with the email long gone. State only what the
email supports; do not speculate about consequences it does not mention).
Return ONLY genuine actions. Fewer is correct - do NOT pad the list to reach
the maximum, and do not invent an action from an email that asks nothing of
you. An email you SENT is an action only if you committed to doing something
in it; chasing a reply is not an action unless you said you would follow up.

"people": up to {MAX_PEOPLE} people to contact or meetings to schedule.
Each: name, email, action ("contact"|"schedule-meeting"|"follow-up"),
reason (1-2 sentences), suggested_timing, context (which email).

Deprioritise: newsletters, automated alerts, marketing, read receipts.
Return ONLY the JSON object — no markdown, no extra text.
{knowledge_block}
EMAILS:
{emails_text}
"""

    global LAST_ERROR
    raw, stop = "", ""
    try:
        # Was 4000. Each action now carries a 2-3 sentence summary, which
        # pushed the reply past the cap: the JSON was cut off mid-object,
        # json.loads failed, and the except below returned empty lists - so
        # every Outlook section vanished with no error anywhere visible.
        message = client.messages.create(
            model      = "claude-haiku-4-5-20251001",
            max_tokens = ANALYSIS_MAX_TOKENS,
            messages   = [{"role": "user", "content": prompt}],
        )
        stop = getattr(message, "stop_reason", "") or ""
        raw = message.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        result = json.loads(raw)
        # Resolve each action's source email HERE. The model used to return
        # "from_email (subject reference)" - a field named for an address and
        # documented as a subject, so in practice neither, and nothing tied an
        # action back to the message it came from. It now returns the index it
        # was shown and the real identifiers are looked up, which gives every
        # action a stable msg_id that survives the wording changing between
        # runs, plus the true date so a stale action is visible as stale.
        for a in result.get("actions", []) or []:
            if not isinstance(a, dict):
                continue
            # The model returns the index the way the emails are LABELLED -
            # "[1]", not 1 - so int() threw on every one of them and the
            # source was silently lost. Take the first run of digits from
            # whatever shape it arrives in.
            src = None
            raw_idx = a.get("index", a.get("email_index", a.get("source_index")))
            m = re.search(r"\d+", str(raw_idx or ""))
            if m:
                i = int(m.group(0)) - 1
                if 0 <= i < len(emails):
                    src = emails[i]
            a["msg_id"]     = (src or {}).get("msg_id", "")
            a["src_subject"]= (src or {}).get("subject", "")
            a["src_time"]   = (src or {}).get("received", "")
            a["src_sent"]   = bool((src or {}).get("is_sent"))
            a["src_from"]   = (src or {}).get("from_name", "") or \
                              (src or {}).get("from_email", "")
            a["src_link"]   = (src or {}).get("web_link", "")
            a["summary"]    = str(a.get("summary") or "").strip()
            a["from_email"] = (src or {}).get("subject", "") or str(a.get("from_email") or "")
        return {
            "digest":  result.get("digest", []),
            "actions": result.get("actions", []),
            "people":  result.get("people", []),
        }
    except Exception as e:
        LAST_ERROR = (f"AI analysis failed: {type(e).__name__}: {e}"
                      f" (stop_reason={stop or 'n/a'}, {len(raw)} chars returned"
                      + (", reply hit the max_tokens cap" if stop == "max_tokens" else "")
                      + ")")
        print(f"  ⚠️  Email analysis failed: {e}")
        return {"digest": [], "actions": [], "people": []}


# ─────────────────────────────────────────────
# MAIN ENTRY POINT
# ─────────────────────────────────────────────

def get_email_analysis(client: anthropic.Anthropic) -> dict:
    # Diagnostic — print token file status
    if CACHE_FILE.exists():
        size = CACHE_FILE.stat().st_size
        print(f"   📁  Token cache file: {CACHE_FILE} ({size} bytes)")
        content = ""
        try:
            content = CACHE_FILE.read_text(encoding="utf-8")
            import json as _json
            _json.loads(content)
            print(f"   ✓   Token file is valid JSON")
        except Exception as e:
            print(f"   ⚠️  Token file JSON parse error: {e}")
            print(f"   First 100 chars: {content[:100]!r}")
    else:
        print(f"   ⚠️  Token cache file not found: {CACHE_FILE}")
    global LAST_ERROR
    LAST_ERROR = ""
    if not CLIENT_ID:
        LAST_ERROR = "OUTLOOK_CLIENT_ID not set"
        return {}
    stage = "sign-in"
    try:
        token  = get_access_token()
        stage  = "reading mail"
        print(f"   Scanning folders…")
        emails = fetch_recent_emails(token)
        sent   = sum(1 for e in emails if e["is_sent"])
        recvd  = len(emails) - sent
        print(f"   📬  {recvd} received + {sent} sent = {len(emails)} total")
        if not emails:
            LAST_ERROR = (f"signed in, but found 0 emails in the last "
                          f"{HOURS_BACK}h")
            return {}
        stage  = f"AI analysis of {len(emails)} emails"
        print(f"   🤖  Running AI analysis…")
        result = analyse_emails(client, emails)
        print(f"   ✓   {len(result['digest'])} priority · "
              f"{len(result['actions'])} actions · "
              f"{len(result['people'])} people/meetings")

        # Enrich actions and digest with web_link by matching from_email
        # Build lookup: from_email -> most recent web_link
        link_map = {}
        for e in emails:
            fe = e.get("from_email", "").lower()
            if fe and e.get("web_link") and fe not in link_map:
                link_map[fe] = e["web_link"]

        for item in result.get("actions", []):
            fe = item.get("from_email", "").lower()
            if fe and fe in link_map:
                item["web_link"] = link_map[fe]
        for item in result.get("digest", []):
            fe = item.get("from_email", "").lower()
            if fe and fe in link_map:
                item["web_link"] = link_map[fe]

        return result
    except RuntimeError as e:
        LAST_ERROR = f"{stage} failed: {e}"
        print(f"  ⚠️  Outlook: {e}")
        return {}
    except Exception as e:
        LAST_ERROR = f"{stage} failed: {type(e).__name__}: {e}"
        print(f"  ⚠️  Outlook error: {e}")
        return {}

def get_email_digest(client):
    return get_email_analysis(client).get("digest", [])



# ─────────────────────────────────────────────
# SEND BRIEFING EMAIL
# ─────────────────────────────────────────────

def _build_email_body(analysis: dict, sections: dict, generated_at: datetime.datetime,
                      diagnostics: list = None) -> str:
    """
    Build a clean HTML email body with:
      - Top news stories from each category (headline + one-line summary + link)
      - Work actions digest (action items + people to contact)
    No JavaScript, no tabs — renders cleanly in any email client.
    """
    date_str = generated_at.strftime(f"%A {DAYFMT} %B %Y")
    time_str = generated_at.strftime("%H:%M AEST")

    # ── Styles (inline-friendly) ──
    S = {
        "body":     "font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#222;max-width:700px;margin:0 auto;padding:20px",
        "masthead": "background:#1a1a1a;color:#fff;padding:16px 20px;margin-bottom:0",
        "title":    "font-size:22px;font-weight:900;margin:0;letter-spacing:-0.5px",
        "date":     "font-size:12px;color:rgba(255,255,255,0.5);margin:3px 0 0",
        "rule":     "border:none;border-top:3px solid #c0392b;margin:0 0 20px",
        "sec_head": "font-size:15px;font-weight:700;color:#1a1a1a;border-bottom:2px solid #eee;padding-bottom:6px;margin:24px 0 12px",
        "story":    "margin-bottom:12px;padding-bottom:12px;border-bottom:1px solid #f0f0f0",
        "hl":       "font-size:13px;font-weight:700;color:#1a1a1a;margin:0 0 3px",
        "hl_link":  "font-size:13px;font-weight:700;color:#1a3a5c;text-decoration:none",
        "src":      "font-size:11px;color:#999;text-transform:uppercase;letter-spacing:0.5px;margin:0 0 3px",
        "summary":  "font-size:12px;color:#555;margin:0;line-height:1.5",
        "badge_a":  "display:inline-block;font-size:10px;font-weight:700;background:#fde8e8;color:#c0392b;padding:1px 5px;border-radius:2px;margin-right:5px",
        "badge_b":  "display:inline-block;font-size:10px;font-weight:700;background:#fef3e2;color:#d35400;padding:1px 5px;border-radius:2px;margin-right:5px",
        "badge_c":  "display:inline-block;font-size:10px;font-weight:700;background:#e8f4e8;color:#27ae60;padding:1px 5px;border-radius:2px;margin-right:5px",
        "action":   "background:#fff;border:1px solid #ddd;border-left:3px solid #c0392b;padding:8px 10px;margin-bottom:8px;border-radius:2px",
        "act_title":"font-size:13px;font-weight:700;color:#1a1a1a;margin:0 0 3px",
        "act_ctx":  "font-size:12px;color:#666;margin:0",
        "deadline": "display:inline-block;font-size:10px;font-weight:700;background:#fde8e8;color:#c0392b;padding:1px 5px;border-radius:2px;margin-left:6px",
        "person":   "background:#fff;border:1px solid #ddd;padding:8px 10px;margin-bottom:8px;border-radius:2px",
        "footer":   "font-size:11px;color:#aaa;margin-top:24px;padding-top:12px;border-top:1px solid #eee",
    }

    BADGE_STYLE = {"critical": S["badge_a"], "major": S["badge_b"], "notable": S["badge_c"]}
    BADGE_LABEL = {"critical": "⚡ Critical", "major": "● Major", "notable": "◦ Notable"}

    onedrive_url = os.environ.get("BRIEFING_ONEDRIVE_URL", "")
    onedrive_link = (
        f'<p style="text-align:center;margin:16px 0 8px">' +
        f'<a href="{onedrive_url}" style="display:inline-block;background:#c0392b;color:#fff;' +
        f'padding:10px 24px;border-radius:4px;text-decoration:none;font-weight:700;font-size:14px;' +
        f'letter-spacing:0.04em">🌐 Open Full Interactive Briefing</a></p>' +
        f'<p style="text-align:center;font-size:11px;color:#aaa;margin:0 0 16px">' +
        f'Opens in your browser with all tabs, topics and live data</p>'
    ) if onedrive_url else ""

    html = f"""<div style="{S['body']}">
<div style="{S['masthead']}">
  <h1 style="{S['title']}">Doug's Morning Briefing</h1>
  <p style="{S['date']}">{date_str} &mdash; Generated {time_str}</p>
</div>
<hr style="{S['rule']}">
{onedrive_link}"""

    # ── News sections ──
    for cat_name, stories in sections.items():
        if not stories:
            continue
        emoji = {"International News": "🌍", "Australian News": "🦘",
                 "Australian Finance & Markets": "📈", "Worth your time": "📖"}.get(cat_name, "📰")
        html += f'<div style="{S["sec_head"]}">{emoji} {cat_name}</div>'
        for s in stories[:10]:
            sig   = s.get("significance", "notable").lower()
            badge = f'<span style="{BADGE_STYLE.get(sig, S["badge_c"])}">{BADGE_LABEL.get(sig, "◦ Notable")}</span>'
            if cat_name == "Worth your time":
                badge = ""
            link  = s.get("link", "").strip()
            hl    = s.get("headline", "")
            src   = s.get("source", "")
            summ  = s.get("summary", "")
            hl_html = f'<a href="{link}" style="{S["hl_link"]}">{hl}</a>' if link.startswith("http") else f'<span style="{S["hl"]}">{hl}</span>'
            html += f"""<div style="{S['story']}">
  <p style="{S['src']}">{badge} {src}</p>
  <p style="margin:0 0 3px">{hl_html}</p>
  <p style="{S['summary']}">{summ}</p>
</div>"""

    # ── Work Actions ──
    actions = (analysis or {}).get("actions", [])
    people  = (analysis or {}).get("people", [])
    digest  = (analysis or {}).get("digest", [])

    if actions:
        html += f'<div style="{S["sec_head"]}">⚡ Actions for Today</div>'
        for i, a in enumerate(actions):
            from urllib.parse import quote as _quote
            dl      = a.get("deadline", "")
            dl_html = f'<span style="{S["deadline"]}">⏰ {dl}</span>' if dl else ""
            title   = a.get("action", "")
            detail  = a.get("context", "")
            todo_url = (f'https://to-do.microsoft.com/tasks/add'
                        f'?title={_quote(title[:255])}'
                        f'&body={_quote(detail[:1000])}')
            html += f"""<div style="{S['action']}">
  <p style="{S['act_title']}">{i+1}. {title} {dl_html}
    &nbsp;<a href="{todo_url}" style="font-size:11px;font-weight:700;color:#2980b9;text-decoration:none;white-space:nowrap" target="_blank">📋 Add to To Do</a>
  </p>
  <p style="{S['act_ctx']}">{detail}</p>
</div>"""

    if people:
        html += f'<div style="{S["sec_head"]}">👥 People &amp; Meetings</div>'
        from urllib.parse import quote as _quote
        ICONS  = {"schedule-meeting": "📅", "follow-up": "🔄", "contact": "💬"}
        LABELS = {"schedule-meeting": "Schedule meeting", "follow-up": "Follow up", "contact": "Contact"}
        for p in people:
            act    = p.get("action", "contact")
            icon   = ICONS.get(act, "💬")
            lbl    = LABELS.get(act, act)
            name   = p.get("name", "")
            timing = p.get("suggested_timing", "")
            reason = p.get("reason", "")
            p_title  = f"{lbl}: {name}" if name else lbl
            todo_url = (f'https://to-do.microsoft.com/tasks/add'
                        f'?title={_quote(p_title[:255])}'
                        f'&body={_quote(reason[:1000])}')
            html += f"""<div style="{S['person']}">
  <p style="{S['act_title']}">{icon} {name} &mdash; <em style="font-weight:normal">{lbl}</em>{"&nbsp;&nbsp;⏰&nbsp;" + timing if timing else ""}
    &nbsp;<a href="{todo_url}" style="font-size:11px;font-weight:700;color:#2980b9;text-decoration:none;white-space:nowrap" target="_blank">📋 Add to To Do</a>
  </p>
  <p style="{S['act_ctx']}">{reason}</p>
</div>"""

    if digest:
        action_count = sum(1 for d in digest if d.get("priority") == "action-required")
        unread_count = sum(1 for d in digest if not d.get("is_read") and not d.get("is_sent"))
        html += f'''<div style="{S["sec_head"]}">📬 Priority Inbox Summary</div>
<p style="{S["summary"]}">{len(digest)} priority emails · {unread_count} unread · {action_count} need action</p>'''

    html += _build_diag_block(diagnostics)

    html += f'''<p style="{S["footer"]}">
Open the attached <strong>Morning_Briefing_{generated_at.strftime("%Y-%m-%d")}.html</strong>
in a browser for the full interactive briefing with all topic tabs.
</p></div>'''

    return html


def _build_diag_block(diagnostics: list) -> str:
    """
    What ran and what didn't. A briefing that quietly lost its audio and every
    Outlook section still looked like a normal briefing, and the reason was in
    an Actions log served from a blocked host. Counts and status only - no
    subjects, senders or task titles.
    """
    if not diagnostics:
        return ""

    failed = [d for d in diagnostics if d.get("status") == "failed"]
    rows   = []
    for d in diagnostics:
        status = d.get("status")
        colour = {"ok": "#27ae60", "failed": "#c0392b"}.get(status, "#999")
        mark   = {"ok": "✓", "failed": "✗"}.get(status, "–")
        detail = (d.get("detail") or "").replace("<", "&lt;").replace(">", "&gt;")
        rows.append(
            f'<p style="font-size:11px;color:#666;margin:0 0 2px">'
            f'<span style="color:{colour};font-weight:700">{mark}</span> '
            f'<strong>{d.get("step", "")}</strong>'
            + (f' &mdash; {detail}' if detail else "") + '</p>')

    if failed:
        banner = ('<p style="font-size:12px;font-weight:700;color:#c0392b;margin:0 0 6px">'
                  'This briefing is incomplete &mdash; '
                  + ", ".join(d.get("step", "") for d in failed)
                  + ' did not run.</p>')
        border = "#c0392b"
    else:
        banner = ""
        border = "#eee"

    return (f'<div style="margin-top:24px;padding:10px 12px;background:#fafafa;'
            f'border:1px solid #eee;border-left:3px solid {border};border-radius:2px">'
            + banner
            + '<p style="font-size:10px;color:#aaa;text-transform:uppercase;'
              'letter-spacing:0.5px;margin:0 0 4px">Run status</p>'
            + "".join(rows) + '</div>')


def send_briefing_email(briefing_html: str, out_dir_name: str,
                         generated_at: datetime.datetime,
                         sections: dict = None,
                         analysis: dict = None,
                         extra_attachments: list = None,
                         diagnostics: list = None) -> bool:
    """
    Send the morning briefing with:
      - HTML body: readable news stories + work actions (works in any email client)
      - HTML attachment: full interactive briefing (open in browser for tabs/links)
    Requires Mail.Send permission and BRIEFING_EMAIL_TO in .env
    """
    recipients = [a for a in [SEND_TO, SEND_TO_GMAIL] if a]
    if not recipients:
        print("  ⚠️  No recipient addresses set — skipping email send")
        return False

    try:
        import base64
        token    = get_access_token()
        date_str = generated_at.strftime(f"%A {DAYFMT} %B %Y")
        subject  = f"Doug's Morning Briefing — {date_str}"
        filename = f"Morning_Briefing_{generated_at.strftime('%Y-%m-%d')}.html"

        # Build readable email body
        body_html = _build_email_body(analysis or {}, sections or {}, generated_at,
                                      diagnostics=diagnostics)

        # Encode full HTML as attachment
        html_b64 = base64.b64encode(briefing_html.encode("utf-8")).decode("ascii")

        attachments = [
            {
                "@odata.type":  "#microsoft.graph.fileAttachment",
                "name":         filename,
                "contentType":  "text/html",
                "contentBytes": html_b64,
            }
        ]
        # Optional extra attachments — list of Path objects (e.g. audio MP3)
        for extra in (extra_attachments or []):
            try:
                epath = Path(extra)
                if not epath.exists():
                    continue
                mime = "audio/mpeg" if epath.suffix.lower() == ".mp3" else \
                       "application/octet-stream"
                attachments.append({
                    "@odata.type":  "#microsoft.graph.fileAttachment",
                    "name":         epath.name,
                    "contentType":  mime,
                    "contentBytes": base64.b64encode(epath.read_bytes()).decode("ascii"),
                })
            except Exception as _ae:
                print(f"   ⚠️  Could not attach {extra}: {_ae}")

        message = {
            "subject":    subject,
            "importance": "normal",
            "body": {
                "contentType": "HTML",
                "content":     body_html,
            },
            "toRecipients": [{"emailAddress": {"address": a}} for a in recipients],
            "attachments": attachments,
        }

        resp = requests.post(
            f"{GRAPH_BASE}/me/sendMail",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"message": message, "saveToSentItems": True},
            timeout=60,
        )

        if resp.status_code == 202:
            print(f"   ✉️   Emailed to: {', '.join(recipients)} — body + attachment ({filename})")
            return True
        else:
            print(f"   ⚠️  Email send failed: {resp.status_code} {resp.text[:200]}")
            return False

    except RuntimeError as e:
        print(f"   ⚠️  Email auth error: {e}")
        return False
    except Exception as e:
        print(f"   ⚠️  Email send error: {e}")
        return False


# ─────────────────────────────────────────────
# STANDALONE
# ─────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        setup_auth()
    elif len(sys.argv) > 1 and sys.argv[1] == "test":
        print("\n🔍  Testing Outlook connection…")
        try:
            token  = get_access_token()
            me     = _graph_get(token, "/me")
            print(f"✅  Connected as: {me.get('displayName')} ({me.get('mail') or me.get('userPrincipalName')})\n")
            emails = fetch_recent_emails(token)
            sent   = sum(1 for e in emails if e["is_sent"])
            print(f"\n📬  {len(emails)} emails ({len(emails)-sent} received, {sent} sent)\n")
            for i, e in enumerate(emails[:8]):
                tag = "→ SENT" if e["is_sent"] else ("★ UNREAD" if not e["is_read"] else "  read")
                print(f"  {i+1}. [{tag}] [{e['folder']}]")
                print(f"     {e['from_name']}: {e['subject']}")
                print(f"     {e['preview'][:80]}…\n")
        except RuntimeError as e:
            print(f"❌  {e}\n")
    else:
        print(__doc__)
