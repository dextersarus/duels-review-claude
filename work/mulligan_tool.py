#!/usr/bin/env python3
"""Saved decks and mulligan analysis for the mulligan channel.

Usage:
  python3 mulligan_tool.py channel <chat_id>
  python3 mulligan_tool.py thread  <thread_id>
  python3 mulligan_tool.py peek    (--link <dreamborn link> | --file <path> | --text "<list>")
  python3 mulligan_tool.py save    --user <user_id> --name "<deck name>" (--link <dreamborn link> | --file <path> | --text "<list>")
  python3 mulligan_tool.py list    --user <user_id>
  python3 mulligan_tool.py delete  --user <user_id> --name "<deck name>"
  python3 mulligan_tool.py analyze --user <user_id> --deck "<saved deck name>" (--link ... | --file ... | --text ...) [--thread <id>] [--seed <n>]

channel: says whether a chat is the mulligan channel (MULLIGAN_CHANNEL_ID) or one of its threads.
thread:  records a thread the bot opened in the mulligan channel, so replies there count too.
peek:    reads a posted deck and prints its name (the Dreamborn deck name, if it has one).
save:    stores a deck list under a name for that Discord user (same name replaces it).
analyze: runs 10,000 simulated opening hands on the play and on the draw for the saved deck,
         works out the opponent deck's early game the same way, and deals 20 sample hands
         (10 on the play, 10 on the draw) with their mulligan cards and next draws, for Claude to
         play out. It prints everything and the path to save the write-up to.

Card costs and inkability come from, in order: the local cache (decks/cards.json), the card
reference in saved replay transcripts (reviews/*.transcript.txt), then the Lorcast card API.
Standard library only.
"""

from __future__ import annotations

import html as htmllib
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from itertools import combinations
from pathlib import Path

HERE = Path(__file__).resolve().parent
DECKS = HERE / "decks"
MULLIGANS = HERE / "mulligans"
REVIEWS = HERE / "reviews"
CARD_CACHE = DECKS / "cards.json"
THREADS = DECKS / "threads.txt"

LORCAST = "https://api.lorcast.com/v0/cards/search?q={q}"
DREAMBORN_RE = re.compile(r"https://(?:[\w-]+\.)*dreamborn\.ink/[^\s<>\"']+", re.I)
ID_RE = re.compile(r"^\d{15,22}$")
MAX_PAGE = 3_000_000
UA = "duels-review (mulligan_tool, 1.0)"

HANDS = 10_000          # simulated hands per side (play, draw)
SAMPLES_PER_SIDE = 10   # sample hands for Claude to play out, per side
TURNS = 4               # turns tracked in the curve stats


class DeckError(Exception):
    pass


# ---------------------------------------------------------------- names and deck text

def clean_name(s: str) -> str:
    s = htmllib.unescape(str(s))
    s = re.sub(r"\s*\$\s?[\d.,]+\s*$", "", s)          # "Stitch - Rock Star $15.35"
    s = re.sub(r"\s+[–—-]\s+", " - ", s)
    return re.sub(r"\s+", " ", s).strip()[:80]


def key(name: str) -> str:
    """Loose match key: case, dashes, apostrophes and spacing don't matter."""
    s = clean_name(name).lower().replace("’", "'")
    s = re.sub(r"[^a-z0-9' ]+", " ", s.replace(" - ", " "))
    return re.sub(r"\s+", " ", s).strip()


def merge(cards: list[tuple[int, str]]) -> list[dict]:
    by: dict[str, dict] = {}
    for n, name in cards:
        name = clean_name(name)
        if not name or not 1 <= n <= 99:
            continue
        k = key(name)
        if k in by:
            by[k]["n"] = min(99, by[k]["n"] + n)
        else:
            by[k] = {"n": n, "name": name}
    return list(by.values())[:120]


def parse_text(text: str) -> list[dict]:
    """'4 Stitch - Rock Star', '4x Stitch - Rock Star' or 'Stitch - Rock Star x4', one per line."""
    out = []
    for raw in str(text or "").splitlines()[:300]:
        line = raw.strip().lstrip("-*•").strip()
        m = re.match(r"^(\d{1,2})\s*[x×]?\s+(.+)$", line, re.I)
        if m:
            out.append((int(m.group(1)), m.group(2)))
            continue
        m = re.match(r"^(.+?)\s+[x×]\s?(\d{1,2})$", line, re.I)
        if m:
            out.append((int(m.group(2)), m.group(1)))
    return merge(out)


def total(cards: list[dict]) -> int:
    return sum(c["n"] for c in cards)


# ---------------------------------------------------------------- Dreamborn

def fetch(url: str, accept: str = "*/*") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read(MAX_PAGE + 1)
    if len(body) > MAX_PAGE:
        raise DeckError("That page is too big to read.")
    return body


def _json_decks(page: str) -> list[list[dict]]:
    found = []
    for body in re.findall(r"<script\b[^>]*>([\s\S]*?)</script>", page, re.I):
        body = body.strip()
        if not body[:1] in "[{":
            continue
        try:
            data = json.loads(body)
        except ValueError:
            continue
        stack = [data]
        while stack:
            v = stack.pop()
            if isinstance(v, dict):
                stack.extend(v.values())
            elif isinstance(v, list):
                cards = []
                for x in v:
                    if not isinstance(x, dict):
                        continue
                    n = next((x[k] for k in ("count", "quantity", "qty", "amount", "copies") if k in x), None)
                    card = x["card"] if isinstance(x.get("card"), dict) else x
                    name = card.get("fullName") or card.get("full_name") or card.get("name") or card.get("title")
                    ver = card.get("version") or card.get("subtitle")
                    if isinstance(name, str) and ver and " - " not in name:
                        name = f"{name} - {ver}"
                    if isinstance(name, str) and isinstance(n, (int, float)):
                        cards.append((int(n), name))
                if len(cards) >= 3:
                    found.append(merge(cards))
                stack.extend(v)
    return found


def _text_deck(page: str) -> list[dict]:
    page = re.sub(r"<(script|style|svg|noscript)\b[\s\S]*?</\1>", " ", page, flags=re.I)
    tokens = [re.sub(r"\s+", " ", htmllib.unescape(t)).strip() for t in re.split(r"<[^>]+>", page)]
    tokens = [t for t in tokens if t]
    inks = {"amber", "amethyst", "emerald", "ruby", "sapphire", "steel"}
    out, i = [], 0
    while i < len(tokens):
        m = re.match(r"^(\d{1,2})\s?[x×]$", tokens[i], re.I)
        if m:
            for j in range(i + 1, min(len(tokens), i + 8)):
                x = tokens[j]
                if re.match(r"^(\d{1,2})\s?[x×]$", x, re.I):
                    break
                if x.lower() in inks or re.match(r"^\d{1,2}$", x) or re.match(r"^\$[\d.,]+$", x):
                    continue
                if 2 <= len(x) <= 90:
                    out.append((int(m.group(1)), x))
                    i = j
                break
        i += 1
    return merge(out)


def parse_page(page: str) -> tuple[list[dict], str]:
    candidates = _json_decks(page) + [_text_deck(page)]
    candidates = [c for c in candidates if c]
    if not candidates:
        return [], ""
    cards = min(candidates, key=lambda c: abs(total(c) - 60))
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)', page, re.I)
    title = htmllib.unescape(m.group(1)) if m else ""
    return cards, re.sub(r"\s*\|.*$", "", title).strip()[:60]


def from_link(url: str, get=fetch) -> tuple[list[dict], str]:
    m = DREAMBORN_RE.search(url or "")
    if not m:
        raise DeckError("Only Dreamborn deck links can be read. Paste the deck list as text instead.")
    try:
        page = get(m.group(0), "text/html").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise DeckError("Dreamborn says that deck doesn't exist (it may be deleted or private).")
        raise DeckError(f"Dreamborn returned an error ({e.code}).")
    except (urllib.error.URLError, TimeoutError) as e:
        raise DeckError(f"Couldn't reach Dreamborn ({getattr(e, 'reason', e)}).")
    cards, title = parse_page(page)
    if total(cards) < 40:
        raise DeckError("Couldn't read the card list from that Dreamborn page. Paste the deck list as text instead.")
    return cards, title


# ---------------------------------------------------------------- card data

CARD_LINE = re.compile(r"^- (.+?): (\w+), cost (\d+), (inkable|uninkable)(?:, (\d+)/(\d+) lore (\d+))? \| ?(.*)$")


def _from_transcripts() -> dict[str, dict]:
    found = {}
    for path in sorted(REVIEWS.glob("*.transcript.txt")):
        try:
            text = path.read_text("utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            m = CARD_LINE.match(line)
            if m:
                name, kind, cost, ink, s, w, lore, rules = m.groups()
                found[key(name)] = {"name": name, "type": kind.lower(), "cost": int(cost),
                                    "inkable": ink == "inkable", "text": rules[:400],
                                    **({"strength": int(s), "willpower": int(w), "lore": int(lore)} if s else {})}
    return found


def _lorcast(name: str, get=fetch) -> list[dict]:
    base = name.split(" - ")[0]
    try:
        data = json.loads(get(LORCAST.format(q=urllib.parse.quote(base)), "application/json"))
    except (urllib.error.URLError, TimeoutError, ValueError):
        return []
    out = []
    for r in (data.get("results") if isinstance(data, dict) else data) or []:
        if not isinstance(r, dict) or "cost" not in r:
            continue
        full = r.get("name", "") + (f" - {r['version']}" if r.get("version") else "")
        kind = r.get("type")
        kind = (kind[0] if isinstance(kind, list) and kind else kind or "?").lower()
        card = {"name": full, "type": kind, "cost": int(r.get("cost") or 0),
                "inkable": bool(r.get("inkwell", r.get("inkable"))), "ink": r.get("ink"),
                "text": str(r.get("text") or "").replace("\n", " ")[:400]}
        for f in ("strength", "willpower", "lore"):
            if isinstance(r.get(f), int):
                card[f] = r[f]
        out.append(card)
    return out


def resolve(cards: list[dict], get=fetch) -> tuple[dict[str, dict], list[str]]:
    """Card data for each deck card, and the names that couldn't be found."""
    try:
        cache = json.loads(CARD_CACHE.read_text("utf-8"))
    except (OSError, ValueError):
        cache = {}
    missing = [c["name"] for c in cards if key(c["name"]) not in cache]
    if missing:
        cache.update({k: v for k, v in _from_transcripts().items() if k not in cache})
    changed = False
    for c in cards:
        k = key(c["name"])
        if k in cache:
            continue
        for r in _lorcast(c["name"], get):
            cache.setdefault(key(r["name"]), r)
            changed = True
        if k not in cache:   # name without subtitle, e.g. "Let It Go" when the list said "Let It Go - Song"
            alts = [v for kk, v in cache.items() if kk.startswith(k + " ") or k.startswith(kk + " ")]
            if len(alts) == 1:
                cache[k] = alts[0]
    if changed or missing:
        DECKS.mkdir(exist_ok=True)
        CARD_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True), "utf-8")
    info = {c["name"]: cache[key(c["name"])] for c in cards if key(c["name"]) in cache}
    return info, [c["name"] for c in cards if c["name"] not in info]


# ---------------------------------------------------------------- saved decks

def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "deck"


def user_dir(user: str) -> Path:
    if not ID_RE.match(user or ""):
        raise DeckError("A Discord user ID is needed.")
    return DECKS / user


def saved_decks(user: str) -> list[dict]:
    out = []
    for p in sorted(user_dir(user).glob("*.json")):
        try:
            out.append(json.loads(p.read_text("utf-8")))
        except (OSError, ValueError):
            pass
    return out


def find_deck(user: str, name: str) -> dict:
    decks = saved_decks(user)
    want = key(name)
    for d in decks:
        if key(d["name"]) == want or slug(d["name"]) == slug(name):
            return d
    close = [d for d in decks if want and (want in key(d["name"]) or key(d["name"]) in want)]
    if len(close) == 1:
        return close[0]
    names = ", ".join(d["name"] for d in decks) or "none yet"
    raise DeckError(f"No saved deck called \"{name}\". Saved decks: {names}.")


def read_list(args: dict) -> tuple[list[dict], str, str]:
    """Deck cards, a title (from Dreamborn), and where they came from."""
    if args.get("link"):
        cards, title = from_link(args["link"])
        return cards, title, DREAMBORN_RE.search(args["link"]).group(0)
    if args.get("file"):
        path = (HERE / args["file"]).resolve()
        if HERE not in path.parents:
            raise DeckError("The deck file must be inside this folder.")
        text = path.read_text("utf-8")
    else:
        text = args.get("text", "")
    m = DREAMBORN_RE.search(text)
    if m and len(parse_text(text)) < 5:
        cards, title = from_link(m.group(0))
        return cards, title, m.group(0)
    cards = parse_text(text)
    if total(cards) < 40:
        raise DeckError(f"Couldn't find a deck list there (read {total(cards)} cards). "
                        "Use one card per line like `4 Stitch - Rock Star`, or a Dreamborn link.")
    return cards, "", "pasted list"


def deck_line(cards: list[dict], info: dict[str, dict]) -> str:
    inks = sorted({info[c["name"]].get("ink") for c in cards if info.get(c["name"], {}).get("ink")})
    ink_count = sum(c["n"] for c in cards if info.get(c["name"], {}).get("inkable"))
    known = sum(c["n"] for c in cards if c["name"] in info)
    bits = [f"{total(cards)} cards", f"{ink_count} inkable" + ("" if known == total(cards) else f" of {known} known")]
    if inks:
        bits.append("/".join(inks))
    return ", ".join(bits)


def save(args: dict) -> str:
    name = clean_name(args.get("name", ""))
    if not name:
        raise DeckError("Give the deck a name.")
    cards, _, source = read_list(args)
    info, missing = resolve(cards)
    d = user_dir(args["user"])
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{slug(name)}.json"
    existed = path.exists()
    path.write_text(json.dumps({"name": name, "user": args["user"], "saved": time.strftime("%Y-%m-%d"),
                                "source": source, "cards": cards}, indent=1), "utf-8")
    out = [f"{'UPDATED' if existed else 'SAVED'}: {name} ({deck_line(cards, info)})"]
    if total(cards) != 60:
        out.append(f"NOTE: the list has {total(cards)} cards, not 60.")
    if missing:
        out.append("UNKNOWN CARDS (cost and ink not found, so the simulation skips them): " + "; ".join(missing))
    return "\n".join(out)


def list_decks(args: dict) -> str:
    decks = saved_decks(args["user"])
    if not decks:
        return "NO SAVED DECKS for this user."
    return "SAVED DECKS:\n" + "\n".join(f"{i}. {d['name']} ({total(d['cards'])} cards, saved {d['saved']})"
                                        for i, d in enumerate(decks, 1))


def delete(args: dict) -> str:
    d = find_deck(args["user"], args.get("name", ""))
    (user_dir(args["user"]) / f"{slug(d['name'])}.json").unlink()
    return f"DELETED: {d['name']}"


def record_thread(thread_id: str) -> str:
    if not ID_RE.match(thread_id or ""):
        raise DeckError("A Discord thread ID is needed.")
    try:
        known = set(THREADS.read_text("utf-8").split())
    except OSError:
        known = set()
    if thread_id not in known:
        DECKS.mkdir(exist_ok=True)
        with THREADS.open("a", encoding="utf-8") as f:
            f.write(thread_id + "\n")
    return f"RECORDED THREAD: {thread_id}"


def channel(chat_id: str) -> str:
    want = os.environ.get("MULLIGAN_CHANNEL_ID", "").strip()
    try:
        threads = set(THREADS.read_text("utf-8").split())
    except OSError:
        threads = set()
    if chat_id and (chat_id == want or chat_id in threads):
        return "MULLIGAN CHANNEL" if chat_id == want else "MULLIGAN THREAD"
    if not want:
        return "NO MULLIGAN CHANNEL SET (MULLIGAN_CHANNEL_ID is empty)"
    return "NOT THE MULLIGAN CHANNEL"


# ---------------------------------------------------------------- simulation

class Card:
    __slots__ = ("name", "cost", "ink", "kind")

    def __init__(self, name: str, cost: int, ink: bool, kind: str):
        self.name, self.cost, self.ink, self.kind = name, cost, ink, kind


def build(cards: list[dict], info: dict[str, dict]) -> list[Card]:
    deck = []
    for c in cards:
        i = info.get(c["name"])
        if i:
            deck += [Card(c["name"], i["cost"], i["inkable"], i.get("type", "?"))] * c["n"]
    return deck


def standard_keep(hand: list[Card]) -> list[Card]:
    """A plain curve mulligan used for the overall numbers: keep 1-2 drops, up to two 3-drops and
    one 4-drop; bottom the rest. (Claude's advice for real hands comes from the sample hands.)"""
    keep, threes, fours = [], 0, 0
    for c in sorted(hand, key=lambda c: c.cost):
        if c.cost <= 2:
            keep.append(c)
        elif c.cost == 3 and threes < 2:
            keep.append(c)
            threes += 1
        elif c.cost == 4 and fours < 1:
            keep.append(c)
            fours += 1
    return keep


def best_spend(hand: list[Card], ink: int) -> tuple[int, tuple]:
    """The most ink you can spend this turn, and the cards that spend it (fewest cards on ties)."""
    best, pick = 0, ()
    cheap = [c for c in hand if c.cost <= ink]
    for r in range(1, min(len(cheap), 4) + 1):
        for combo in combinations(cheap, r):
            s = sum(c.cost for c in combo)
            if best < s <= ink:
                best, pick = s, combo
                if best == ink:
                    return best, pick
    return best, pick


def play_turns(hand: list[Card], draws: list[Card], on_play: bool, turns: int = TURNS):
    """Goldfish the first turns: ink once a turn (the card that leaves the best spend), then spend
    as much ink as possible. Returns per-turn (ink after the drop, ink spent)."""
    hand, draws, ink, out = list(hand), list(draws), 0, []
    for t in range(1, turns + 1):
        if t > 1 or not on_play:
            if draws:
                hand.append(draws.pop(0))
        choices = [c for c in hand if c.ink]
        if choices:
            def score(c):
                rest = list(hand)
                rest.remove(c)
                return (best_spend(rest, ink + 1)[0], c.cost)
            pick = max(choices, key=score)
            hand.remove(pick)
            ink += 1
        spent, used = best_spend(hand, ink)
        for c in used:
            hand.remove(c)
        out.append((ink, spent))
    return out


def deal(deck: list[Card], on_play: bool, rng: random.Random, mull=standard_keep):
    cards = list(deck)
    rng.shuffle(cards)
    hand, rest = cards[:7], cards[7:]
    keep = mull(hand) if mull else list(hand)
    bottomed = list(hand)
    for c in keep:
        bottomed.remove(c)
    sent = len(bottomed)
    hand = keep + rest[:sent]
    rest = rest[sent:] + bottomed
    rng.shuffle(rest)   # the rules shuffle the deck after a mulligan
    return hand, rest, sent


def curve_stats(deck: list[Card], on_play: bool, hands: int, rng: random.Random, mull=standard_keep) -> dict:
    ink_ok = [0] * TURNS
    full = [0] * TURNS
    spent = [0] * TURNS
    sent_total = 0
    open_ink = Counter()
    for _ in range(hands):
        cards = list(deck)
        rng.shuffle(cards)
        open_ink[sum(c.ink for c in cards[:7])] += 1
        hand, rest, sent = deal(deck, on_play, rng, mull)
        sent_total += sent
        for t, (ink, s) in enumerate(play_turns(hand, rest[:TURNS + 1], on_play)):
            ink_ok[t] += ink == t + 1
            full[t] += s == t + 1
            spent[t] += s
    return {"ink_ok": [x / hands for x in ink_ok], "full": [x / hands for x in full],
            "spent": [x / hands for x in spent], "sent": sent_total / hands,
            "open_ink": {k: v / hands for k, v in sorted(open_ink.items())}}


def p_none(pool: int, copies: int, drawn: int) -> float:
    if drawn > pool - copies:
        return 0.0
    return math.comb(pool - copies, drawn) / math.comb(pool, drawn)


def seen_by(copies: int, deck_size: int, turn: int, on_play: bool, hunt: int = 0) -> float:
    """Chance to have seen at least one copy by your turn `turn`: keeping 7, or bottoming `hunt`
    other cards when the opening 7 has none (exact, from the hypergeometric distribution)."""
    draws = turn - (1 if on_play else 0)
    miss = p_none(deck_size, copies, 7)
    if hunt:
        miss *= p_none(deck_size - 7, copies, hunt)
    miss *= p_none(deck_size - 7, copies, draws)
    return 1 - miss


# ---------------------------------------------------------------- report

def pct(x: float) -> str:
    return f"{round(100 * x)}%"


def label(c: Card) -> str:
    return f"{c.name} ({c.cost}{'' if c.ink else ', uninkable'})"


def card_table(cards: list[dict], info: dict[str, dict]) -> list[str]:
    rows = []
    for c in sorted(cards, key=lambda c: (info.get(c["name"], {}).get("cost", 99), c["name"])):
        i = info.get(c["name"])
        if not i:
            rows.append(f"- {c['n']}x {c['name']}: UNKNOWN (not in the simulation)")
            continue
        stats = f", {i['strength']}/{i['willpower']} lore {i['lore']}" if "strength" in i and "willpower" in i else ""
        rows.append(f"- {c['n']}x {i['name']}: {i.get('type', '?')}, cost {i['cost']}, "
                    f"{'inkable' if i['inkable'] else 'uninkable'}{stats} | {i.get('text', '')}")
    return rows


def curve_block(title: str, deck: list[Card], rng: random.Random) -> list[str]:
    lines = [title]
    for on_play in (True, False):
        side = "On the play" if on_play else "On the draw"
        keep = curve_stats(deck, on_play, HANDS, rng, None)
        mull = curve_stats(deck, on_play, HANDS, rng)
        lines.append(f"{side} ({HANDS:,} hands each):")
        lines.append("  Ink on curve (an ink drop every turn), turns 1-4: keep 7 "
                     + " / ".join(pct(x) for x in keep["ink_ok"])
                     + "; standard mulligan " + " / ".join(pct(x) for x in mull["ink_ok"]))
        lines.append("  Spends all ink, turns 1-4: keep 7 " + " / ".join(pct(x) for x in keep["full"])
                     + "; standard mulligan " + " / ".join(pct(x) for x in mull["full"])
                     + f" (standard mulligan sends {mull['sent']:.1f} cards on average)")
    oi = curve_stats(deck, True, 2000, rng, None)["open_ink"]
    lines.append("Inkable cards in the opening 7: " + ", ".join(f"{k}: {pct(v)}" for k, v in oi.items() if v >= 0.005))
    return lines


def _odds(copies: int, deck_size: int) -> str:
    play = "/".join(pct(seen_by(copies, deck_size, t, True)) for t in (1, 2, 3))
    draw = "/".join(pct(seen_by(copies, deck_size, t, False)) for t in (1, 2, 3))
    hunt = "/".join(pct(seen_by(copies, deck_size, t, True, 5)) for t in (1, 2, 3))
    return f"play {play}, draw {draw}, play bottoming 5 others to dig {hunt}"


def odds_block(cards: list[dict], info: dict[str, dict], deck_size: int) -> list[str]:
    """Chance of having a card by turns 1/2/3, by copy count and by cost group (exact)."""
    known = [c for c in cards if c["name"] in info]
    lines = ["Chance to have at least one by turn 1/2/3 (keeping 7 unless it says dig):"]
    for n in sorted({c["n"] for c in known}, reverse=True):
        lines.append(f"- any {n}-of: {_odds(n, deck_size)}")
    groups = [("1-drop", lambda k: k == 1), ("1- or 2-drop", lambda k: k <= 2),
              ("2-drop", lambda k: k == 2), ("3-drop", lambda k: k == 3), ("4-drop", lambda k: k == 4)]
    for title, ok in groups:
        n = sum(c["n"] for c in known if ok(info[c["name"]]["cost"]))
        if n:
            lines.append(f"- any {title} ({n} cards): {_odds(n, deck_size)}")
    for cost in (1, 2, 3, 4):
        here = [f"{c['n']}x {c['name']}" for c in known if info[c["name"]]["cost"] == cost]
        if here:
            lines.append(f"- cost {cost}: " + ", ".join(here))
    return lines


def kind_of(hand: list[Card]) -> tuple[int, int, int]:
    inks = sum(c.ink for c in hand)
    cheap = sum(c.cost <= 2 for c in hand)
    big = sum(c.cost >= 5 for c in hand)
    return (0 if inks <= 2 else 1 if inks <= 4 else 2, min(cheap, 3), min(big, 2))


def sample_hands(deck: list[Card], on_play: bool, rng: random.Random, n: int) -> list[dict]:
    """n hands that cover different kinds of opener (ink-light, ink-heavy, low curve, top-heavy),
    roughly in proportion to how often each comes up."""
    pool = []
    for _ in range(600):
        cards = list(deck)
        rng.shuffle(cards)
        pool.append(cards)
    groups: dict[tuple, list] = {}
    for cards in pool:
        groups.setdefault(kind_of(cards[:7]), []).append(cards)
    order = sorted(groups.values(), key=len, reverse=True)
    picked, i = [], 0
    while len(picked) < n and any(order):
        g = order[i % len(order)]
        if g:
            picked.append(g.pop())
        i += 1
    picked.sort(key=lambda cards: kind_of(cards[:7]))
    return [{"hand": cards[:7], "replace": cards[7:14], "draws": cards[14:20]} for cards in picked]


def opp_snapshot(cards: list[dict], info: dict[str, dict]) -> list[str]:
    deck = build(cards, info)
    by_cost = Counter(min(c.cost, 7) for c in deck)
    lines = ["Cost curve: " + ", ".join(f"{k if k < 7 else '7+'}: {by_cost[k]}" for k in sorted(by_cost))]
    lines += odds_block(cards, info, len(deck) or 60)
    return lines


def peek(args: dict) -> str:
    cards, title, source = read_list(args)
    return f"DECK NAME: {title or 'none (pasted list)'}\nCARDS: {total(cards)}, from {source}"


def analyze(args: dict) -> str:
    mine = find_deck(args["user"], args.get("deck", ""))
    opp_cards, opp_title, opp_source = read_list(args)
    info_me, miss_me = resolve(mine["cards"])
    info_op, miss_op = resolve(opp_cards)
    seed = int(args.get("seed") or random.SystemRandom().randrange(1, 10**9))
    rng = random.Random(seed)
    me = build(mine["cards"], info_me)
    op = build(opp_cards, info_op)
    if len(me) < 40:
        raise DeckError(f"Only {len(me)} cards of \"{mine['name']}\" have known costs, too few to simulate.")
    aid = time.strftime("%Y%m%d-%H%M%S") + f"-{seed % 10000:04d}"
    MULLIGANS.mkdir(exist_ok=True)
    out = MULLIGANS / f"{aid}.md"
    if args.get("thread"):
        record_thread(args["thread"])

    lines = [f"MULLIGAN ANALYSIS {aid} (seed {seed})",
             f"YOUR DECK: {mine['name']} ({deck_line(mine['cards'], info_me)})",
             f"OPPONENT DECK: {opp_title or 'posted list'} ({deck_line(opp_cards, info_op)}), from {opp_source}",
             f"SAVE ANALYSIS TO: {out}", ""]
    for who, miss in (("your deck", miss_me), ("their deck", miss_op)):
        if miss:
            lines.append(f"UNKNOWN CARDS in {who} (left out of the numbers): " + "; ".join(miss))
    lines += ["", "YOUR DECK LIST:", *card_table(mine["cards"], info_me), "",
              "OPPONENT DECK LIST:", *card_table(opp_cards, info_op), ""]
    lines += curve_block(f"YOUR CURVE NUMBERS (goldfish: ink once a turn, spend as much ink as possible; "
                         f"ignores Shift, singing and card abilities):", me, rng)
    lines += ["", "YOUR KEY EARLY CARDS:", *odds_block(mine["cards"], info_me, len(me)), ""]
    if len(op) >= 40:
        lines += ["OPPONENT EARLY GAME:", *opp_snapshot(opp_cards, info_op)]
        lines += curve_block("Their curve numbers:", op, rng)
        lines.append("")
    for on_play in (True, False):
        side = "ON THE PLAY" if on_play else "ON THE DRAW"
        lines.append(f"SAMPLE HANDS {side} (draws start turn {2 if on_play else 1}). If you bottom k cards, "
                     "you draw the first k replacement cards, then your turn draws in order:")
        for i, s in enumerate(sample_hands(me, on_play, rng, SAMPLES_PER_SIDE), 1):
            tag = "P" if on_play else "D"
            lines.append(f"{tag}{i}. Opening 7: " + "; ".join(label(c) for c in s["hand"])
                         + f"  [{sum(c.ink for c in s['hand'])} inkable]")
            lines.append("    Replacements: " + "; ".join(label(c) for c in s["replace"]))
            lines.append("    Draws: " + "; ".join(label(c) for c in s["draws"]))
        lines.append("")
    text = "\n".join(lines)
    (MULLIGANS / f"{aid}.data.txt").write_text(text, "utf-8")
    return text


# ---------------------------------------------------------------- command line

def parse_args(argv: list[str]) -> tuple[str, dict]:
    if not argv:
        return "", {}
    cmd, rest, args = argv[0], argv[1:], {}
    i = 0
    while i < len(rest):
        if rest[i].startswith("--") and i + 1 < len(rest):
            args[rest[i][2:]] = rest[i + 1]
            i += 2
        else:
            args.setdefault("_", []).append(rest[i])
            i += 1
    return cmd, args


def main(argv: list[str]) -> int:
    cmd, args = parse_args(argv)
    actions = {"peek": peek, "save": save, "list": list_decks, "delete": delete, "analyze": analyze}
    try:
        if cmd == "channel" and args.get("_"):
            print(channel(args["_"][0]))
        elif cmd == "thread" and args.get("_"):
            print(record_thread(args["_"][0]))
        elif cmd in actions:
            print(actions[cmd](args))
        else:
            print("\n".join(__doc__.strip().splitlines()[2:10]))
            return 2
        return 0
    except DeckError as e:
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
