"""
audio_briefing.py  —  Spoken MP3 edition of the morning briefing  (D12)
------------------------------------------------------------------------
Turns the day's top stories, personal topic highlights and work actions
into a ~4 minute spoken briefing, rendered to briefing.mp3 with a
configurable voice and attached to the morning email by briefing.py.

Pipeline:
  1. Claude (Haiku) writes a flowing radio-style script from the top
     stories + personal topics + email actions (falls back to a simple
     template if the API call fails).
  2. edge-tts renders it with a Microsoft neural TTS voice (free,
     no API key needed).

Playback speed:
  AUDIO_RATE sets how fast the file is spoken, as a signed percentage against
  normal speech: "+25%" is roughly 1.25x and is the default. It is baked into
  the mp3, so it is right in every player. "+0%" is normal pace.

Voice selection:
  Set AUDIO_VOICE in your .env or as a GitHub secret to any edge-tts
  voice name. Some good options:

    AUSTRALIAN
      en-AU-WilliamNeural    Male, Australian (default)
      en-AU-NatashaNeural    Female, Australian

    BRITISH
      en-GB-RyanNeural       Male, British
      en-GB-SoniaNeural      Female, British
      en-GB-ThomasNeural     Male, British (older)

    AMERICAN
      en-US-ChristopherNeural  Male, American - the deepest; authoritative (default)
      en-US-GuyNeural          Male, American - classic newsreader, mid-deep
      en-US-SteffanNeural      Male, American - documentary narrator, measured
      en-US-DavisNeural        Male, American - conversational, lighter
      en-US-AndrewNeural       Male, American - warm, newer
      en-US-JennyNeural        Female, American
      en-US-AriaNeural         Female, American (expressive)

    OTHER
      en-NZ-MitchellNeural   Male, New Zealand
      en-NZ-MollyNeural      Female, New Zealand
      en-IE-ConnorNeural     Male, Irish
      en-ZA-LukeNeural       Male, South African

  Full list:  py -c "import edge_tts,asyncio;[print(v['ShortName'],v['Gender']) for v in asyncio.run(edge_tts.list_voices()) if v['Locale'].startswith('en')]"

Requirements:
    pip install edge-tts        (add `edge-tts` to requirements.txt)

briefing.py imports this module inside a try/except — if edge-tts isn't
installed, the briefing simply skips the audio edition.
"""

import os
import re
import asyncio
import datetime
from pathlib import Path

import edge_tts   # hard requirement — briefing.py guards the import

try:
    import anthropic as _anthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:
    _ANTHROPIC_AVAILABLE = False

# Voice — override via AUDIO_VOICE env var or .env
DEFAULT_VOICE = "en-US-ChristopherNeural"   # deep American male, authoritative
# `or` (not a .get default) so an empty GitHub secret also falls back;
# strip removes stray spaces/newlines/quotes pasted into the secret.
VOICE      = (os.environ.get("AUDIO_VOICE") or DEFAULT_VOICE).strip().strip('"').strip("'") or DEFAULT_VOICE
# Playback speed is baked into the file by the TTS engine, so it is right on
# any player rather than something to set every time. "+25%" is about 1.25x
# normal speech. Override with AUDIO_RATE; the format is a signed percentage
# and anything else is ignored rather than passed through to break the render.
DEFAULT_RATE = "+25%"
_rate_raw = (os.environ.get("AUDIO_RATE") or DEFAULT_RATE).strip().strip('"').strip("'")
RATE = _rate_raw if re.fullmatch(r"[+-]\d{1,3}%", _rate_raw or "") else DEFAULT_RATE
MAX_MP3_MB = 8              # sanity cap for the email attachment

# Why the last generate_mp3() returned None. briefing.py reads this and puts it
# in the email, because the printed version only reaches the Actions log.
LAST_ERROR = ""
LAST_INFO  = ""          # words / seconds / source, shown in the run diagnostics
MIN_SCRIPT_WORDS = 300   # a real briefing is 600-750; anything under this is a stub
BYTES_PER_SEC = 6000     # edge-tts default output is 48 kbit/s mono
# GitHub Actions runners use UTC — the 5am/8am AEST runs are still
# "yesterday" in UTC, so always take the date from Brisbane time.
BRISBANE_TZ = datetime.timezone(datetime.timedelta(hours=10))   # QLD has no daylight saving


def _fmt_hm(mins: int) -> str:
    h, m = divmod(max(int(mins or 0), 0), 60)
    if h and m:
        return f"{h} hours {m} minutes"
    if h:
        return f"{h} hour" + ("s" if h != 1 else "")
    return f"{m} minutes"


def _diary_material(fortnight: dict, ranked_tasks: dict,
                    briefings: dict, now: datetime.datetime) -> str:
    """
    Everything an assistant would need to talk you through the day: the shape
    of it, each commitment in order with whatever context exists for it, the
    gaps between them, and what tomorrow opens with.

    Work and personal are deliberately not separated - a school pickup bounds
    the afternoon exactly as firmly as a board meeting does.
    """
    if not fortnight or not fortnight.get("days"):
        return ""

    today   = now.date()
    by_day  = fortnight.get("by_day", {})
    todays  = sorted(by_day.get(today, []), key=lambda e: e.get("start_dt") or now)
    timed   = [e for e in todays if not e.get("is_all_day") and e.get("start_dt")]
    all_day = [e for e in todays if e.get("is_all_day")]

    booked  = fortnight.get("load", {}).get(today, 0)
    lines   = ["", "TODAY'S DIARY - for the walkthrough segment:"]
    lines.append(f"Shape of the day: {len(timed)} timed commitment"
                 + ("s" if len(timed) != 1 else "")
                 + f", {_fmt_hm(booked)} committed.")

    for e in all_day:
        lines.append(f"All day: {e.get('subject','')}"
                     + (" (personal)" if e.get("source") == "personal" else ""))

    prev_end = None
    for e in timed:
        s, en = e["start_dt"], e.get("end_dt") or e["start_dt"]
        if prev_end is not None:
            gap = int((s - prev_end).total_seconds() // 60)
            if gap >= 45:
                lines.append(f"  GAP: {_fmt_hm(gap)} clear between "
                             f"{prev_end.strftime('%I:%M %p').lstrip('0')} and "
                             f"{s.strftime('%I:%M %p').lstrip('0')}.")
        who = "personal" if e.get("source") == "personal" else (e.get("lane") or "work")
        bits = [f"{s.strftime('%I:%M %p').lstrip('0')} to "
                f"{en.strftime('%I:%M %p').lstrip('0')}: {e.get('subject','')} [{who}]"]
        if e.get("location"):
            bits.append(f"at {e['location']}")
        if e.get("attendee_count", 0) > 1:
            bits.append(f"{e['attendee_count']} attendees")
        if e.get("organizer"):
            bits.append(f"organised by {e['organizer']}")
        lines.append("  " + ", ".join(bits) + ".")

        brief = {}
        try:
            import outlook_calendar
            brief = outlook_calendar._brief_for(briefings or {}, e) or {}
        except Exception:
            brief = (briefings or {}).get(e.get("subject", ""), {}) or {}
        for b in (brief.get("bullets") or [])[:3]:
            if b:
                lines.append(f"     context: {b}")
        prev_end = max(prev_end or en, en)

    if not timed and not all_day:
        lines.append("Nothing in the diary today.")

    tomorrow = sorted(by_day.get(today + datetime.timedelta(days=1), []),
                      key=lambda e: e.get("start_dt") or now)
    first_tmw = next((e for e in tomorrow if not e.get("is_all_day")), None)
    if first_tmw:
        lines.append(f"Tomorrow opens with "
                     f"{first_tmw['start_dt'].strftime('%I:%M %p').lstrip('0')} "
                     f"{first_tmw.get('subject','')}.")

    # Deliberately labelled as a separate block: these are a list of their own,
    # not diary context. Mixing them into the walkthrough is what produced
    # invented links between a task and whichever meeting sat near it.
    live = (ranked_tasks or {}).get("live", [])
    if live:
        lines.append("")
        lines.append("SEPARATE LIST - most pressing tasks, in order. These are "
                     "NOT related to the diary above and must not be matched to "
                     "any commitment, gap or time of day:")
        for tsk in live[:3]:
            lines.append(f"  - {tsk.get('title','')} ({tsk.get('urgency_reason','')})")

    return "\n".join(lines)


def _collect_material(sections: dict, analysis: dict,
                      active_topics: list = None,
                      topic_stories: dict = None,
                      diary: str = "") -> str:
    """Flatten the day's content into raw material for the script writer."""
    lines = []

    # ── News categories: all summarised stories (top 5 per category) ──
    for cat, stories in (sections or {}).items():
        for s in (stories or [])[:5]:
            sig = s.get("significance") or ""
            lines.append(f"[{cat}] ({sig}) {s.get('headline') or ''} — "
                         f"{(s.get('summary') or '(headline only, add no detail)')[:220]}")

    # ── Personal topics: top 3 per topic ──
    if active_topics and topic_stories:
        lines.append("")
        lines.append("PERSONAL WATCH TOPICS:")
        for topic in (active_topics or []):
            tid = topic.get("id", "")
            name = topic.get("name", tid)
            stories = (topic_stories or {}).get(tid, [])
            if not stories:
                continue
            for s in stories[:3]:
                sig = s.get("significance") or ""
                lines.append(f"[Topic: {name}] ({sig}) "
                             f"{s.get('headline') or ''} — "
                             f"{(s.get('summary') or '(headline only, add no detail)')[:220]}")

    # ── Work actions ──
    actions = (analysis or {}).get("actions", [])
    if actions:
        lines.append("")
        lines.append(f"WORK ACTIONS TODAY ({len(actions)}):")
        for a in actions[:6]:
            lines.append(f"- {a.get('task', a.get('title', a.get('action', '')))} "
                         f"(urgency: {a.get('urgency', a.get('priority', 'normal'))})")

    # ── Priority emails ──
    digest = (analysis or {}).get("digest", [])
    if digest:
        lines.append("")
        lines.append("PRIORITY EMAILS:")
        for d in digest[:4]:
            lines.append(f"- From {d.get('from', d.get('from_name', ''))}: "
                         f"{d.get('subject', '')}")

    if diary:
        lines.append(diary)

    return "\n".join(lines)


def _write_script(material: str, generated_at: datetime.datetime,
                  api_key: str) -> str:
    """Ask Haiku for a flowing spoken script; fall back to a plain read-out."""
    day = generated_at.day
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    date_spoken = f"{generated_at.strftime('%A')} the {day}{suffix} of {generated_at.strftime('%B')}"
    if _ANTHROPIC_AVAILABLE and api_key:
        try:
            client = _anthropic.Anthropic(api_key=api_key)
            prompt = f"""Write a spoken morning briefing script for Doug McAlpine, who works
at State Gas, a junior Queensland gas explorer focused on the Taroom Trough.
It will be read aloud by a text-to-speech voice, so write for the EAR:

- Open with: "Good morning Doug, it's {date_spoken}. Here's your briefing."
- 600 to 750 words total (about four and a half minutes spoken). Being
  shorter than this is fine; padding to reach it is not.
- Flowing conversational prose. No headings, no bullet points, no asterisks,
  no emoji, no URLs, and never spell out ticker codes letter by letter —
  say the company name instead.
- Structure the briefing in this order:
  1. Headlines: the day's biggest NEW news across all three news sections
     (International News, Australian News, Australian Finance & Markets).
     Cover at least two stories from EACH section, leading with anything
     marked critical or major, whatever the subject.
  2. Markets & business: the key Australian finance and markets stories.
  3. Watch topics: transition with something like "Now, to your watch
     topics." Cover the most significant items from the PERSONAL WATCH
     TOPICS section (energy and gas, AI, and the others), giving priority
     to anything touching Queensland gas, the Taroom Trough or State Gas,
     Comet Ridge, Beach Energy, Santos or Blue Energy. About two minutes.
     Don't repeat a story already covered — just note the connection.
  4. Today's work actions, most urgent first (skip if none).
  5. THE DAY AHEAD - the closing segment. Transition with something like
     "Now, let's walk through your day."
     Using the TODAY'S DIARY material, read the day out plainly:
       - open with one sentence on the shape of the day: how many
         commitments and how much time is committed
       - then take each commitment in order, in TWO TO THREE SENTENCES and
         no more. Say the time in plain speech ("half past nine", "quarter
         to three"), name the commitment, and give only the context lines
         that appear under it in the material. If there are no context
         lines, say the time and the name and move on - a short entry is
         correct, not a gap to fill.
       - state a long clear stretch as a fact if one exists ("you have two
         hours clear after that"). Do not suggest what to do in it.
       - treat personal commitments exactly like work ones, in the same
         two to three sentences.
       - close with what tomorrow opens with, in one sentence.
  6. A one-line sign-off.

HARD RULES for the day-ahead segment - these matter more than fluency:
- Say ONLY what is in the material. Never connect one commitment to another,
  never infer that one relates to, prepares for, follows from, or depends on
  another, and never explain why something is on the diary. If the material
  does not state a relationship, there is no relationship to mention.
- Never match a task to a meeting, a gap or a time of day. The tasks are a
  separate list; read them where they belong and do not weave them in.
- Never guess at a purpose, an agenda, a topic, an attendee's role or what
  might be discussed. A meeting named "Management Meeting" is a management
  meeting and nothing more.
- No commentary on how Doug should feel or approach anything. Nothing about
  the day being busy, heavy, light, challenging, productive or well shaped;
  no encouragement, no reassurance, no "make sure you", "don't forget to",
  "this is a big one", "you'll want to be sharp for this". State the facts
  and stop. He can draw his own conclusions.
- No filler transitions between commitments beyond the plainest ("then",
  "after that", "at eleven").
- Energy and gas must NOT dominate the headlines segment - give broad
  news its fair share.

TODAY'S MATERIAL:
{material}

Respond with ONLY the script text."""
            resp = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=1800,
                messages=[{"role": "user", "content": prompt}],
                timeout=90,
            )
            script = resp.content[0].text.strip()
            words = len(script.split())
            if words >= MIN_SCRIPT_WORDS:
                return script
            # A stub (greeting + sign-off, or a "the material is empty" note)
            # once went out as a 17-second file. Never send that: say why in
            # the log and read the material out plainly instead.
            print(f"   ⚠️  Audio script was only {words} words "
                  f"(material {len(material)} chars) - using plain read-out")
            print("      Script began: " + script[:200].replace("\n", " "))
        except Exception as e:
            print(f"   ⚠️  Audio script generation failed, using fallback: {e}")

    # Plain fallback — just read the material out
    return (f"Good morning Doug, it's {date_spoken}. Here's your briefing. "
            + material.replace("[", " In ").replace("]", ": ")
                      .replace("- ", ". ").replace("\n", " ")[:4500]
            + " That's your briefing for this morning. Have a good day.")


async def _render(script: str, mp3_path: Path) -> None:
    try:
        await edge_tts.Communicate(script, VOICE, rate=RATE).save(str(mp3_path))
    except edge_tts.exceptions.NoAudioReceived:
        if VOICE == DEFAULT_VOICE:
            raise
        # Usually an invalid AUDIO_VOICE name — retry once with the default
        print(f"   ⚠️  Voice '{VOICE}' returned no audio "
              f"(len {len(VOICE)}) — retrying with {DEFAULT_VOICE}")
        mp3_path.unlink(missing_ok=True)
        await edge_tts.Communicate(script, DEFAULT_VOICE, rate=RATE).save(str(mp3_path))


def generate_mp3(sections: dict, analysis: dict, out_dir: Path,
                 api_key: str = "",
                 active_topics: list = None,
                 topic_stories: dict = None,
                 fortnight: dict = None,
                 ranked_tasks: dict = None,
                 briefings: dict = None) -> Path | None:
    """
    Main entry point — called by briefing.py.
    Returns the Path to briefing.mp3, or None if anything went wrong
    (the briefing itself must never fail because of the audio edition).
    """
    global LAST_ERROR
    LAST_ERROR = ""
    try:
        _now_for_diary = datetime.datetime.now(BRISBANE_TZ)
        diary = ""
        try:
            diary = _diary_material(fortnight, ranked_tasks, briefings, _now_for_diary)
        except Exception as e:
            print(f"   WARNING: diary walkthrough skipped ({e})")
        material = _collect_material(sections, analysis,
                                     active_topics, topic_stories, diary)
        if not material.strip():
            LAST_ERROR = "no material to read"
            print("   ⚠️  No material for audio briefing — skipping")
            return None
        now = datetime.datetime.now(BRISBANE_TZ)
        script = _write_script(material, now, api_key)
        mp3_path = out_dir / "briefing.mp3"
        print(f"   🎙️  Voice: {VOICE}  Rate: {RATE}")
        global LAST_INFO
        words = len(script.split())
        asyncio.run(_render(script, mp3_path))
        # The voice service occasionally returns a truncated stream without
        # raising. Speech runs at roughly 2.5 words a second, so a file far
        # shorter than the script implies is retried once.
        def _secs():
            return mp3_path.stat().st_size / BYTES_PER_SEC if mp3_path.exists() else 0
        expected = words / 2.6
        if _secs() < expected * 0.5:
            print(f"   ⚠️  Audio came back {_secs():.0f}s for a {words}-word script "
                  f"(expected ~{expected:.0f}s) - rendering again")
            mp3_path.unlink(missing_ok=True)
            asyncio.run(_render(script, mp3_path))
        LAST_INFO = f"{words} words, {_secs()/60:.1f} min"
        print(f"   🎙️  {LAST_INFO}")
        if _secs() < expected * 0.5:
            LAST_ERROR = (f"voice service returned {_secs():.0f}s of audio for a "
                          f"{words}-word script")
            print(f"   ⚠️  {LAST_ERROR} - not attaching")
            return None
        if not mp3_path.exists() or mp3_path.stat().st_size < 10_000:
            _size = mp3_path.stat().st_size if mp3_path.exists() else 0
            LAST_ERROR = f"render produced no usable file ({_size} bytes)"
            print("   ⚠️  Audio render produced no usable file — skipping")
            return None
        if mp3_path.stat().st_size > MAX_MP3_MB * 1024 * 1024:
            LAST_ERROR = (f"{mp3_path.stat().st_size / 1048576:.1f} MB exceeds "
                          f"the {MAX_MP3_MB} MB attachment cap")
            print("   ⚠️  Audio file too large to attach — skipping")
            return None
        return mp3_path
    except Exception as e:
        LAST_ERROR = f"{type(e).__name__}: {e}"
        print(f"   ⚠️  Audio briefing error: {e}")
        return None


if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv()
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        demo_sections = {"Energy & Gas": [{
            "headline": "Queensland gas exploration accelerates",
            "summary":  "Several Taroom Trough players announced expanded drilling programs.",
            "significance": "major",
        }]}
        demo_analysis = {"actions": [{"task": "Review the drilling contract",
                                      "urgency": "high"}]}
        demo_topics = [{"id": "crimson-desert", "name": "Crimson Desert",
                        "emoji": "🎮"}]
        demo_topic_stories = {"crimson-desert": [{
            "headline": "Crimson Desert release date confirmed",
            "summary": "Pearl Abyss announces Q4 2026 launch window.",
            "significance": "major",
        }]}
        p = generate_mp3(demo_sections, demo_analysis, Path("."),
                         os.environ.get("ANTHROPIC_API_KEY", ""),
                         demo_topics, demo_topic_stories)
        print(f"Result: {p}")
    else:
        print("Usage: py audio_briefing.py test")
        print(f"Current voice: {VOICE}")
        print("Set AUDIO_VOICE env var or in .env to change")
