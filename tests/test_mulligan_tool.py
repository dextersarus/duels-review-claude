import json
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "work"))
import mulligan_tool as m

USER = "222222222222222222"
NAMES = ["Tipo - Growing Son", "Willow - Fairy", "Dale - Mischievous Ranger", "Mickey Mouse - Amber Champion",
         "Thomas - Wide-Eyed Recruit", "David - Impressive Surfer", "Belle - Strange But Special",
         "Let It Go", "Cinderella - Stouthearted", "Be Prepared", "Elsa - Spirit of Winter",
         "Hades - King of Olympus", "Fire the Cannons!", "Pawpsicle", "Ariel - Spectacular Singer"]
COST = [1, 1, 2, 3, 3, 4, 4, 5, 6, 7, 8, 8, 1, 1, 3]
DECK = "\n".join(f"4 {n}" for n in NAMES)


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k, v in {"DECKS": tmp_path / "decks", "MULLIGANS": tmp_path / "mulligans",
                 "REVIEWS": tmp_path / "reviews", "HERE": tmp_path}.items():
        monkeypatch.setattr(m, k, v)
    monkeypatch.setattr(m, "CARD_CACHE", tmp_path / "decks" / "cards.json")
    monkeypatch.setattr(m, "THREADS", tmp_path / "decks" / "threads.txt")
    (tmp_path / "reviews").mkdir()
    lines = [f"- {n}: {'action' if c in (5, 7) and 'Let' in n or 'Prepared' in n else 'character'}, cost {c}, "
             f"{'uninkable' if n.startswith(('Willow', 'Belle', 'Be Prepared', 'Elsa')) else 'inkable'}"
             f"{', 2/3 lore 1' if c < 5 else ''} | text" for n, c in zip(NAMES, COST)]
    (tmp_path / "reviews" / "a.transcript.txt").write_text("CARD REFERENCE:\n" + "\n".join(lines), "utf-8")
    monkeypatch.setattr(m, "_lorcast", lambda name, get=None: [])
    return tmp_path


def test_parse_text_formats():
    cards = m.parse_text("Characters (8)\n4x Stitch – Rock Star\n- 2 Let It Go\nBe Prepared x2\nnot a card\n4 stitch - rock star")
    assert cards == [{"n": 8, "name": "Stitch - Rock Star"}, {"n": 2, "name": "Let It Go"}, {"n": 2, "name": "Be Prepared"}]


def test_parse_page_json_and_text():
    data = {"props": {"deck": {"cards": [{"count": 4, "card": {"name": "Stitch", "version": "Rock Star"}},
                                         {"count": 4, "name": "Let It Go"}, {"count": 2, "fullName": "Be Prepared"}]}}}
    page = f'<meta property="og:title" content="Steelsong | Dreamborn"><script id="x" type="application/json">{json.dumps(data)}</script>'
    cards, title = m.parse_page(page)
    assert title == "Steelsong" and cards[0] == {"n": 4, "name": "Stitch - Rock Star"}
    cards, _ = m.parse_page("<div>4x</div><span>Ruby</span><span>3</span><b>Tipo – Growing Son</b><div>2x</div><b>Let It Go</b>")
    assert cards == [{"n": 4, "name": "Tipo - Growing Son"}, {"n": 2, "name": "Let It Go"}]


def test_from_link_rejects_other_sites_and_handles_gone():
    with pytest.raises(m.DeckError, match="Only Dreamborn"):
        m.from_link("https://evil.example/deck")
    import urllib.error
    def gone(url, accept):
        raise urllib.error.HTTPError(url, 404, "nf", {}, None)
    with pytest.raises(m.DeckError, match="doesn't exist"):
        m.from_link("https://dreamborn.ink/decks/abc", get=gone)


def test_lorcast_results_parse():
    body = json.dumps({"results": [{"name": "Stitch", "version": "Rock Star", "cost": 6, "inkwell": True,
                                    "type": ["Character"], "strength": 3, "willpower": 5, "lore": 3, "ink": "Amber",
                                    "text": "Shift 4"}]}).encode()
    cards = m._lorcast("Stitch - Rock Star", get=lambda url, accept: body)
    assert cards == [{"name": "Stitch - Rock Star", "type": "character", "cost": 6, "inkable": True, "ink": "Amber",
                      "text": "Shift 4", "strength": 3, "willpower": 5, "lore": 3}]


def test_save_list_delete(home):
    out = m.save({"user": USER, "name": "Princess Aggro", "text": DECK})
    assert out.startswith("SAVED: Princess Aggro (60 cards, 44 inkable")
    assert "UPDATED" in m.save({"user": USER, "name": "princess aggro", "text": DECK})
    assert "1. princess aggro" in m.list_decks({"user": USER})
    assert m.find_deck(USER, "princess")["name"] == "princess aggro"
    assert m.delete({"user": USER, "name": "Princess Aggro"}).startswith("DELETED")
    assert m.list_decks({"user": USER}).startswith("NO SAVED DECKS")
    with pytest.raises(m.DeckError):
        m.save({"user": "../etc", "name": "x", "text": DECK})
    with pytest.raises(m.DeckError, match="Couldn't find a deck list"):
        m.save({"user": USER, "name": "x", "text": "hello"})


def test_unknown_cards_reported(home):
    out = m.save({"user": USER, "name": "X", "text": DECK + "\n4 Mystery Card"})
    assert "UNKNOWN CARDS" in out and "Mystery Card" in out and "64 cards" in out


def test_file_must_stay_inside(home):
    with pytest.raises(m.DeckError, match="inside this folder"):
        m.read_list({"file": "../../etc/passwd"})


def test_channel(home, monkeypatch):
    monkeypatch.setenv("MULLIGAN_CHANNEL_ID", "111111111111111111")
    assert m.channel("111111111111111111") == "MULLIGAN CHANNEL"
    assert m.channel("999999999999999999") == "NOT THE MULLIGAN CHANNEL"
    monkeypatch.delenv("MULLIGAN_CHANNEL_ID")
    assert m.channel("1").startswith("NO MULLIGAN CHANNEL SET")


def test_deal_keeps_sixty_cards():
    deck = [m.Card(n, c, True, "character") for n, c in zip(NAMES, COST)] * 4
    rng = random.Random(1)
    for _ in range(200):
        hand, rest, sent = m.deal(deck, True, rng)
        assert len(hand) == 7 and len(hand) + len(rest) == 60
        assert sorted(c.name for c in hand + rest) == sorted(c.name for c in deck)


def test_seen_by_matches_simulation():
    rng = random.Random(3)
    hits = 0
    for _ in range(20000):
        cards = list(range(60))
        rng.shuffle(cards)
        hits += any(c < 4 for c in cards[:8])      # on the draw, turn 1: 8 cards seen
    assert abs(hits / 20000 - m.seen_by(4, 60, 1, False)) < 0.015


def test_analyze_end_to_end(home, monkeypatch):
    monkeypatch.setattr(m, "HANDS", 300)
    m.save({"user": USER, "name": "Princess Aggro", "text": DECK})
    out = m.analyze({"user": USER, "deck": "Princess Aggro", "text": DECK, "thread": "444444444444444444", "seed": "5"})
    assert "SAVE ANALYSIS TO:" in out and "OPPONENT EARLY GAME" in out
    assert out.count("Opening 7:") == 20 and "P10." in out and "D10." in out
    assert m.channel("444444444444444444") == "MULLIGAN THREAD"
    assert list((home / "mulligans").glob("*.data.txt"))


def test_record_thread(home):
    assert m.channel("555555555555555555") != "MULLIGAN THREAD"
    assert m.main(["thread", "555555555555555555"]) == 0
    m.record_thread("555555555555555555")
    assert m.channel("555555555555555555") == "MULLIGAN THREAD"
    assert m.THREADS.read_text().split().count("555555555555555555") == 1
    with pytest.raises(m.DeckError):
        m.record_thread("../x")


def test_peek(home):
    assert m.peek({"text": DECK}).startswith("DECK NAME: none (pasted list)\nCARDS: 60")
