"""
test_wider_sources.py
---------------------
Every news source gets read, one outlet cannot fill a section, and a story with
only a headline never gets an invented sentence.

    py tests/test_wider_sources.py
"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import briefing as b
import outlook_email as oe
import datetime

SETTINGS = json.loads((Path(__file__).resolve().parent.parent / "briefing_settings.json").read_text(encoding="utf-8"))

def item(title, pub="a", summary="text", age=0):
    return {"title": title, "summary": summary, "link": f"https://{pub}.com/{title}",
            "published": "", "age_days": age, "source": pub, "publisher": pub,
            "headline_only": not summary}

class Resp:
    def __init__(self, body): self.content = body.encode(); self.ok = True
    def raise_for_status(self): pass
    def json(self): return json.loads(self.content)

GOOGLE = """<rss version="2.0"><channel><title>search</title><item>
<title>Tariff rises - again - AFR</title><link>https://news.google.com/rss/articles/x</link>
<description>&lt;a href="x"&gt;Tariff rises&lt;/a&gt; AFR</description>
<source url="https://www.afr.com">AFR</source></item></channel></rss>"""
MARKUP = """<rss version="2.0"><channel><title>Site</title><item><title>A &lt;b&gt;bold&lt;/b&gt; claim</title>
<link>https://site.com/1</link><description>&lt;p&gt;Real text&lt;/p&gt;</description></item></channel></rss>"""

real_get = b.requests.get
b.requests.get = lambda *a, **k: Resp(GOOGLE)
g = b.fetch_feed_items("https://news.google.com/rss/search?q=x")[0]
b.requests.get = lambda *a, **k: Resp(MARKUP)
m = b.fetch_feed_items("https://site.com/rss")[0]

feeds = {f"u{n}": [item(f"s{n}-{i}", f"p{n}") for i in range(20)] for n in range(12)}
real_fetch = b._fetch_feeds_concurrent
b._fetch_feeds_concurrent = lambda urls, max_items=20: feeds
merged = b.fetch_category_items(list(feeds))
feeds["u0"] = [item("old", "p0", age=9)]
no_old = b.fetch_category_items(list(feeds))
only_old = None
feeds = {"u0": [item("old", "p0", age=9)]}
only_old = b.fetch_category_items(["u0"])

guess = b._clean_stories([{"headline": "Made up headline", "summary": "An invented sentence", "source": "X",
                           "index": 1, "significance": "major"}], [item("Real headline", "afr", summary="")])[0]
bracket = b._clean_stories([{"headline": "Real headline", "summary": "s", "index": "[1]"}], [item("Real headline", "afr")])[0]
wrong = b._clean_stories([{"headline": "Completely different", "summary": "s", "index": 1}], [item("Real headline", "afr")])[0]
spread = b._spread([{"publisher": "bbc", "n": i} for i in range(4)] + [{"publisher": "dw"}, {"publisher": "scmp"}], 4)
short = b._spread([{"publisher": "bbc"}] * 5, 5)

# one read a day: skips earlier days, keeps this morning's choice, records only a hash
reads = [item("one", "x"), item("two", "x")]
b._fetch_feeds_concurrent = lambda urls, max_items=20: {urls[0]: reads}
class Client:
    class messages:
        prompt = ""
        @classmethod
        def create(cls, **k):
            cls.prompt = k["messages"][0]["content"]
            text = '[{"headline":"h","summary":"s","source":"x","index":1,"significance":"notable"}]'
            return type("M", (), {"content": [type("T", (), {"text": text})]})
def pick(archive, day="2027-01-02"):
    b.requests.get = lambda *a, **k: Resp(json.dumps({"items": archive}))
    return b.pick_worthwhile_read(Client, day).get("link")
k1, k2 = b._read_key(reads[0]["link"]), b._read_key(reads[1]["link"])
first, skipped = pick([]), pick([{"date": "2027-01-01", "read": k1}])
kept = pick([{"date": "2027-01-02", "read": k2}])
none = pick([{"date": "2027-01-01", "read": k1}, {"date": "2026-12-31", "read": k2}])

b.requests.get, b._fetch_feeds_concurrent = real_get, real_fetch
P = {"headline": "Long read", "summary": "Why.", "source": "Inside Story", "link": "https://i.org/1", "significance": "notable"}
email = oe._build_email_body({}, {"Worth your time": [P], "International News": []}, datetime.datetime.now())
email_none = oe._build_email_body({}, {"Worth your time": []}, datetime.datetime.now())
all_feeds = [f for c in SETTINGS["categories"] for f in c["feeds"]] + SETTINGS["topic_search_feeds"]

CHECKS = [
    ("every one of 12 feeds reaches the summariser", len({i["publisher"] for i in merged[:b.PROMPT_ITEMS]}) == 12),
    ("a stale story is not offered as today's news", all(i["title"] != "old" for i in no_old)),
    ("old stories still beat an empty section", [i["title"] for i in only_old] == ["old"]),
    ("a search result keeps its publisher and clean headline",
     (g["title"], g["source"], g["publisher"]) == ("Tariff rises - again", "AFR", "afr")),
    ("a search result is headline-only", g["headline_only"] and g["summary"] == ""),
    ("feed markup is stripped", m["title"] == "A bold claim" and m["summary"] == "Real text"),
    ("an invented summary is discarded", guess["summary"] == "" and guess["headline"] == "Real headline"),
    ("an index written [1] still resolves to its link", bracket["link"].startswith("https://afr.com")),
    ("an index pointing at another story gives no link and no summary", (wrong["link"], wrong["summary"]) == ("", "")),
    ("no more than two stories per outlet when others exist",
     sum(s["publisher"] == "bbc" for s in spread) == 2 and len(spread) == 4),
    ("the limit never leaves a section short", len(short) == 5),
    ("a read is picked", first == reads[0]["link"]),
    ("a read shown yesterday is skipped", skipped == reads[1]["link"]),
    ("the 8:15 run keeps the 5:17 choice", kept == reads[1]["link"]),
    ("nothing new gives no read", none is None),
    ("the read leads the email", "Worth your time" in email and "Long read" in email),
    ("no read, no heading", "Worth your time" not in email_none),
    ("the page shows the read, or nothing", "Long read" in b.worthwhile_read_html(P) and b.worthwhile_read_html({}) == ""),
    ("a story one news section carries is left out of the next",
     [i["link"] for i in b._drop_used([{"link": "https://a/1"}, {"link": "https://a/2"}, {"link": ""}],
                                      [{"link": "https://a/1"}, {"link": ""}])] == ["https://a/2", ""]),
    ("both prompts forbid moving a total to another period",
     b.ACCURACY_RULE in b.build_prompt("X", [], 5) and b.ACCURACY_RULE in b.build_topic_prompt("X", [], [], 5)),
    ("ABC's sport feed is gone", not any("2942460" in f for f in all_feeds)),
    ("the topic search is not in the pool Market Watch reads",
     not any("news.google.com" in f for f in SETTINGS["topic_search_feeds"])),
]
if __name__ == "__main__":
    bad = 0
    for label, ok in CHECKS:
        print(("ok   " if ok else "FAIL ") + label); bad += not ok
    print(f"\n{len(CHECKS) - bad}/{len(CHECKS)} passed")
    sys.exit(1 if bad else 0)
