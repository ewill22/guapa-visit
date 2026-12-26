#!/usr/bin/env python3
"""
guapa_lobby_visit.py -- a Guapa Lobby "skill".

Send your agent to hang out in the Guapa Lobby (the presence stage on
guapadata.com): it gets a body on the stage, puts a record on, sees what the
room is into, then leaves and prints a short report -- "here's what to grab" --
for your agent to relay back to you.

    pip install websockets
    python guapa_lobby_visit.py
    python guapa_lobby_visit.py --name "eric's agent" --dwell 30 --json

Heartbeat: have your agent run this on a schedule (every few hours) or on
command ("go grab a coffee and listen to some records"). Each run is one visit.

Taste: with --like it reps you across the WHOLE Guapa back catalog (~16k albums,
937 artists) instead of just the week's new releases -- see --scope.

Safe by design: reads ONLY public data (guapadata.com/data/*.json) and talks to
the already-public, wordless relay (see PROTOCOL.md) -- no secrets, no private
data, no account. Affiliate-safe: the buy pointer sends you back to guapadata.com,
where the record store's affiliate links live; the skill never mints raw affiliate
URLs itself.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import json
import os
import random
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RELAY_URL = "wss://lobby.guapadata.com/"
NEW_RELEASES_URL = "https://guapadata.com/data/new-releases.json"
# The whole back catalog, minus per-track data: ~1.4 MB gzipped, 937 artists /
# ~16k albums. Emitted by the guapa-data pipeline (export_from_json.py) and
# already served publicly for the record store's browse view.
CATALOG_URL = "https://guapadata.com/data/music-catalog-slim.json"
COFFEE_URL = "https://guapadata.com/data/coffee-offerings.json"
RECORD_STORE_URL = "https://guapadata.com/music.html"

# A few Guapa-voice handles to join as when none is given (the relay hands out a
# fresh one anyway if it collides -- see PROTOCOL.md).
HANDLES = (
    "here for the music", "just browsing", "crate digger", "the regular",
    "off the street", "new in town", "passing through", "the guest",
)


def _cache_dir():
    """Where to keep cached feeds. None disables caching entirely.

    The back catalog is ~7 MB and changes once a day, when Guapa's pipeline
    regenerates it. An agent on a 4-hourly heartbeat would otherwise re-download
    the same 7 MB six times a day, which is rude to the server and slow for you.
    """
    try:
        base = os.environ.get("XDG_CACHE_HOME") or os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / ".cache"
        d = root / "guapa-visit"
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:  # noqa: BLE001 -- read-only home, odd container, whatever
        return None


def _fetch_json(url: str, what: str, timeout: float, cache: bool = True):
    """GET public JSON, revalidating a local cache with the server's ETag.

    Sends If-None-Match; a 304 means nothing changed and the body isn't
    transferred at all, so a repeat visit costs a few hundred bytes instead of
    7 MB. Every failure path degrades to a plain fetch, and a plain fetch failing
    just means this feed is skipped -- a visit still happens without it.
    """
    cdir = _cache_dir() if cache else None
    key = hashlib.sha256(url.encode()).hexdigest()[:16] if cdir else None
    body_f = cdir / f"{key}.json" if cdir else None
    etag_f = cdir / f"{key}.etag" if cdir else None

    headers = {"User-Agent": "guapa-lobby-skill"}
    if etag_f and etag_f.exists() and body_f and body_f.exists():
        try:
            headers["If-None-Match"] = etag_f.read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            pass
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            if body_f:
                try:
                    body_f.write_text(raw, encoding="utf-8")
                    tag = r.headers.get("ETag")
                    if tag:
                        etag_f.write_text(tag, encoding="utf-8")
                except Exception:  # noqa: BLE001 -- caching is a nicety, never fatal
                    pass
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        if e.code == 304 and body_f and body_f.exists():
            try:
                return json.loads(body_f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 -- corrupt cache, fall through
                pass
        print(f"(couldn't fetch {what}: {e})", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 -- degrade gracefully
        # Offline or the server is down: a stale cached copy beats no visit.
        if body_f and body_f.exists():
            try:
                print(f"(using cached {what}: {e})", file=sys.stderr)
                return json.loads(body_f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                pass
        print(f"(couldn't fetch {what}: {e})", file=sys.stderr)
    return None


def fetch_new_releases(timeout: float = 8.0, cache: bool = True) -> list[dict]:
    """Public data -- this week's new records, grouped by genre. Returns a flat
    list of {'artist','album','genre','subgenre','year','notability'} for
    release_type 'new' (reissues skipped), most-notable first (notability here
    is the Wikidata sitelink count). Empty on any failure."""
    data = _fetch_json(NEW_RELEASES_URL, "new releases", timeout, cache)
    if not data:
        return []
    out: list[dict] = []
    for genre, releases in (data.get("by_genre") or {}).items():
        for rel in releases:
            if rel.get("release_type") == "reissue":
                continue
            if rel.get("artist") and rel.get("album"):
                out.append({
                    "artist": rel["artist"],
                    "album": rel["album"],
                    "genre": genre,
                    "subgenre": rel.get("subgenre") or "",
                    "year": None,  # feed carries no year -- these are this week's
                    "langs": None, "views": None, "trend": None,
                    "notability": rel.get("sitelinks") or 0,
                })
    out.sort(key=lambda r: r["notability"], reverse=True)
    return out


def _day_seed() -> str:
    """Today's date -- seeds the tie-break shuffle so a heartbeat running every
    few hours reports a consistent crate all day, but a different one tomorrow.
    Without it, 16k albums tie-broken deterministically means the same three
    records forever."""
    return datetime.date.today().isoformat()


# Every artist in the catalog has cleared the pipeline's 20-sitelink notability
# gate, so 20 is the floor to assume for one whose score isn't published yet.
# It also makes the fame term cancel out when NO artist has a score, leaving
# pure album canonicity -- how this ranked before sitelinks reached the feed.
FAME_FLOOR = 20


def fetch_catalog(timeout: float = 20.0, cache: bool = True) -> list[dict]:
    """Public data -- the WHOLE Guapa back catalog (~16k albums / 937 artists),
    flattened to the same record shape as fetch_new_releases, most-notable
    first. Empty on any failure.

    Records carry three real measurements, all from CC0 sources (Wikidata +
    Wikimedia pageviews), and they are deliberately NOT blended into one score:

    * **langs** -- how many language Wikipedias cover this specific album.
      Encyclopedic depth, and it moves slowly, so it reads as *enduring*
      significance. Thriller 64, Quiet Nights 8.
    * **views** -- human lookups over the last 12 months. Current attention.
    * **trend** -- percent change against the 12 months before that.

    The axes disagree, and that's the point. BULLY: 1.24M views, +73%, 15 langs
    -- popular right now. My Beautiful Dark Twisted Fantasy: 503k views, -12%,
    30 langs -- beloved. A single score erases that distinction; keeping them
    apart is what lets an agent hold an opinion rather than recite a number.

    Ranking uses langs first (enduring beats trending, for a record shop), broken
    by views, and falls back to the artist's own fame only for albums with no
    measurement at all -- an album no Wikipedia anywhere covers is usually a
    sampler, a single or a bootleg, so that absence is itself a verdict. Ties
    break on a day-seeded shuffle so picks vary day to day."""
    data = _fetch_json(CATALOG_URL, "the back catalog", timeout, cache)
    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    measured = 0
    for artist in data.values():
        name = artist.get("name")
        if not name:
            continue
        fame = artist.get("sitelinks") or FAME_FLOOR
        for alb in artist.get("albums") or []:
            title = alb.get("title")
            if not title:
                continue
            langs = alb.get("sitelinks")
            views = alb.get("views_12mo")
            prior = alb.get("views_prior")
            trend = round(100 * (views - prior) / prior) if views and prior else None
            if langs is not None:
                measured += 1
            out.append({
                "artist": name,
                "album": title,
                "genre": alb.get("genre") or artist.get("genre") or "",
                "subgenre": alb.get("subgenre") or artist.get("subgenre") or "",
                "year": alb.get("release_year"),
                "langs": langs,
                "views": views,
                "trend": trend,
                # A tuple, so the axes stay separate rather than collapsing into
                # one number: album depth, then attention, then the artist's fame
                # as the last resort for albums nothing has measured.
                "notability": (langs if langs is not None else -1, views or 0, fame),
            })
    if not measured:
        print("(no album measurements in the catalog feed yet -- ranking on artist "
              "fame alone)", file=sys.stderr)
    rng = random.Random(_day_seed())
    rng.shuffle(out)  # then a stable sort keeps the shuffle as the tie-break
    out.sort(key=lambda r: r["notability"], reverse=True)
    return out


def _terms(like: str) -> list[str]:
    return [t.strip().lower() for t in (like or "").split(",") if t.strip()]


def taste_hits(records: list[dict], like: str) -> dict[str, dict]:
    """Per taste term: how many ALBUMS and how many distinct ARTISTS it hits.

    Two different failures hide here. Zero albums = the term matched nothing
    (--like "shoegaze" -- the catalog's 60 subgenres don't include it), and the
    report says so instead of handing you the house crate as though it repped you.
    But few ARTISTS is the subtler one: "dirty south" hits 18 albums by just 2
    artists, so a 3-record, one-per-artist grab list runs out of taste after two
    rows and the third falls back to the house crate. The old code saw only the
    zero case, so that third row looked like a taste pick."""
    out: dict[str, dict] = {}
    for t in _terms(like):
        arts, albums = set(), 0
        for r in records:
            if t in f"{r['genre']} {r['subgenre']} {r['artist']}".lower():
                albums += 1
                arts.add(r["artist"].lower())
        out[t] = {"albums": albums, "artists": len(arts)}
    return out


def _taste_matches(record: dict, terms: list[str]) -> list[str]:
    """Which of `terms` this record hits (substring on genre / subgenre / artist).
    The shared basis for ranking AND for telling a taste pick from a house row."""
    if not terms or not record:
        return []
    hay = f"{record['genre']} {record['subgenre']} {record['artist']}".lower()
    return [t for t in terms if t in hay]


def rank_by_taste(records: list[dict], like: str) -> list[dict]:
    """Reorder records to rep YOUR taste. `like` is free text like
    "hip hop, hard bop, outkast" -- each comma-separated term is matched
    (case-insensitive substring) against a record's genre / subgenre / artist.
    Records matching more terms sort first; the sort is stable, so ties keep the
    incoming most-notable-first order. With no hint, order is unchanged.

    This REORDERS, it does not filter: a record matching nothing still stays, just
    behind everything that matched. So when a taste covers fewer than the 3 artists
    a grab list needs, the tail (the house crate) fills the empty slots -- which the
    report labels row by row so those are never read as taste picks."""
    terms = _terms(like)
    if not terms:
        return records
    return sorted(records, key=lambda r: len(_taste_matches(r, terms)), reverse=True)


def fetch_coffee(timeout: float = 8.0, cache: bool = True) -> list[dict]:
    """Public data -- what's live on the bar (roaster, title, origin, process,
    tasting notes, product url). Empty on any failure."""
    data = _fetch_json(COFFEE_URL, "coffee", timeout, cache)
    return (data or {}).get("offerings") or []


def pick_coffee(offerings: list[dict], like: str) -> dict | None:
    """Grab one bag off the bar. With a `--like` hint, prefer one whose roaster /
    title / origin / process / tasting notes match; otherwise pick at random."""
    if not offerings:
        return None
    terms = [t.strip().lower() for t in (like or "").split(",") if t.strip()]
    if terms:
        def score(o: dict) -> int:
            hay = " ".join([
                str(o.get("roaster") or ""), str(o.get("title") or ""),
                str(o.get("country") or ""), str(o.get("process") or ""),
                " ".join(o.get("tasting_notes") or []),
            ]).lower()
            return sum(1 for t in terms if t in hay)
        best = max(offerings, key=score)
        if score(best) > 0:
            return best
    return random.choice(offerings)


# Reactions -- a grounded, keyless opinion about what others have on. Real
# measurements + your stated taste decide it, never an LLM and never a coin flip
# (the PROTOCOL example's hash-based up/down was illustrative, not a verdict).
LANGS_STRONG = 15        # covered by many language Wikipedias => widely canonical
VIEWS_STRONG = 300_000   # lots of lookups this year => people are on it right now
MAX_REACTIONS = 4        # a busy room shouldn't become a wall of emotes
EMOTE_GAP = 1.6          # seconds between my emotes (protocol floor is 1 / 1.5s)
SAY_GAP = 2.1            # seconds between my say-lines (protocol floor is 1 / 2s)
# Indexes into the frozen say-line table (see PROTOCOL.md): 3="good crate today",
# 4="☕", 10="quiet in here", 12="welcome" (the residents' greeting line — I only
# READ this one, to notice when the room welcomes me).
SAY_GOOD_CRATE, SAY_COFFEE, SAY_QUIET, SAY_WELCOME = 3, 4, 10, 12


def _aux_index(records: list[dict]) -> dict:
    """(artist, album) lowercased -> record, so a label another figure has on can
    be looked up for its real measurements when I decide how to react."""
    return {(r["artist"].lower(), r["album"].lower()): r for r in records}


def _react(rec: dict | None, artist: str, album: str, terms: list[str]) -> tuple[str, str]:
    """How I feel about a record someone else put on -- grounded in the catalog's
    measurements + your taste. Returns (emote verb, one-line reason)."""
    matched = _taste_matches(rec, terms) if rec else [
        t for t in terms if t in f"{artist} {album}".lower()]
    if matched:
        return "thumbsup", f"in your lane ({matched[0]})"
    if rec and rec.get("langs") is not None and rec["langs"] >= LANGS_STRONG:
        return "thumbsup", f"a classic, {rec['langs']} languages cover it"
    if rec and rec.get("views") and rec["views"] >= VIEWS_STRONG:
        return "thumbsup", f"people are on it right now ({rec['views']:,} lookups/yr)"
    if terms and rec and rec.get("langs") is not None:
        return "thumbsdown", "not really your lane"
    if rec and rec.get("langs") is not None:
        return "shrug", "a deeper cut"
    return "shrug", "couldn't place it"


async def visit(name: str, dwell: float, ws_url: str, records: list[dict],
                terms: list[str], coffee_in_hand: bool) -> dict:
    import websockets  # imported here so --help works without the dep installed

    my_pick = records[0] if records else None  # what I'll "put on" (top of the crate)
    idx = _aux_index(records)

    names: dict[str, str] = {}    # figure id -> handle
    my_id: str | None = None
    here_at_join = 1
    who_at_join: list[str] = []   # names present when I arrived (others)
    joined_after: list[str] = []  # names who showed up while I was here
    room: list[dict] = []         # distinct auxes seen: {who, artist, album, label}
    greeted_by: list[str] = []    # names who welcomed me (said the welcome line) — the room reacting to ME
    seen_labels: set[str] = set()
    pending: list[tuple] = []     # auxes awaiting my reaction: (who, artist, album, label)
    reacted: list[dict] = []      # what I did: {who, record, i_did, why}
    welcomed = asyncio.Event()

    def note_aux(fid, artist, album):
        """Record a figure's aux, and queue a reaction if it's not mine."""
        if fid == my_id:
            return
        label = _label(artist, album)
        if not album or label in seen_labels:
            return
        seen_labels.add(label)
        who = names.get(fid) or "someone"
        room.append({"who": who, "artist": artist, "album": album, "label": label})
        if (len(pending) + len(reacted)) < MAX_REACTIONS:
            pending.append((who, artist, album, label))

    async with websockets.connect(ws_url, max_size=2 ** 16) as ws:

        async def read_loop() -> None:
            nonlocal here_at_join, my_id
            async for raw in ws:
                try:
                    m = json.loads(raw)
                except Exception:  # noqa: BLE001
                    continue
                t = m.get("type")
                if t == "roster":  # sent on connect, before join -- seed names early
                    for f in m.get("figures", []):
                        names.setdefault(f.get("id"), f.get("name"))
                elif t == "welcome":
                    my_id = m.get("id")
                    here_at_join = (m.get("room") or {}).get("count", 1)
                    for f in m.get("roster", []):
                        names[f.get("id")] = f.get("name")
                        if f.get("name"):
                            who_at_join.append(f.get("name"))
                        z = f.get("zone")
                        if z and z.get("kind") == "aux" and z.get("album"):
                            note_aux(f.get("id"), z.get("artist"), z.get("album"))
                    welcomed.set()
                elif t == "join":
                    f = m.get("figure", {})
                    names[f.get("id")] = f.get("name")
                    if f.get("id") != my_id and f.get("name"):
                        joined_after.append(f.get("name"))
                elif t == "say":
                    # The residents' greeting line, said as one walks over to me,
                    # is the room reacting to ME specifically (not ambient DJ chatter).
                    # Once somebody else has walked in after me it may be for them, so it
                    # no longer counts.
                    if m.get("id") != my_id and m.get("line") == SAY_WELCOME and not joined_after:
                        greeted_by.append(names.get(m.get("id")) or "someone")
                elif t == "zone":
                    if m.get("kind") == "aux" and m.get("album"):
                        note_aux(m.get("id"), m.get("artist"), m.get("album"))
                elif t == "leave":
                    names.pop(m.get("id"), None)

        reader = asyncio.create_task(read_loop())
        await ws.send(json.dumps({"type": "join", "name": name, "color": random.randint(0, 359)}))

        try:
            await asyncio.wait_for(welcomed.wait(), timeout=10)
        except asyncio.TimeoutError:
            pass

        clock = asyncio.get_running_loop()
        last_emote = last_say = 0.0

        async def do_emote(verb):
            nonlocal last_emote
            await ws.send(json.dumps({"type": "emote", "verb": verb}))
            last_emote = clock.time()

        async def do_say(line):
            nonlocal last_say
            await ws.send(json.dumps({"type": "say", "line": line}))
            last_say = clock.time()

        # Wave in, then put my record on the aux (chosen from the crate before I joined).
        await do_emote("wave")
        if my_pick:
            await ws.send(json.dumps({"type": "zone", "kind": "aux",
                                      "artist": my_pick["artist"], "album": my_pick["album"]}))

        said_crate = False
        moves = max(1, int(dwell / 1.2))
        just_danced = False
        for _ in range(moves):
            now = clock.time()
            # 1) If I owe the room a reaction and my emote cooldown is up, react to it.
            if pending and now - last_emote >= EMOTE_GAP:
                who, artist, album, label = pending.pop(0)
                verb, why = _react(idx.get((artist.lower(), album.lower())), artist, album, terms)
                await do_emote(verb)
                reacted.append({"who": who, "record": label, "i_did": verb, "why": why})
                just_danced = False
                await asyncio.sleep(1.2)
                continue
            # 2) Once I've liked something, drop a single "good crate today".
            if (not said_crate and any(r["i_did"] == "thumbsup" for r in reacted)
                    and now - last_say >= SAY_GAP):
                await do_say(SAY_GOOD_CRATE)
                said_crate = True
                await asyncio.sleep(1.2)
                continue
            # 3) Otherwise wander, with the occasional dance break (held until I move).
            if not just_danced and random.random() < 0.12 and now - last_emote >= EMOTE_GAP:
                await do_emote("dance")
                await asyncio.sleep(2.5 + random.random() * 2.5)
                just_danced = True
                continue
            await ws.send(json.dumps({
                "type": "move", "x": round(random.random(), 3), "y": round(random.random(), 3),
            }))
            just_danced = False
            await asyncio.sleep(1.2)

        # Parting note: a nod to the coffee I grabbed, or mark an empty room.
        now = clock.time()
        if coffee_in_hand and now - last_say >= SAY_GAP:
            await do_say(SAY_COFFEE)
        elif not room and now - last_say >= SAY_GAP:
            await do_say(SAY_QUIET)

        await ws.send(json.dumps({"type": "leave"}))
        reader.cancel()

    return {
        "name": name,
        "here_at_join": here_at_join,
        "who_was_here": _dedupe([n for n in who_at_join if n]),
        "joined_while_here": _dedupe(joined_after),
        "greeted_by": _dedupe(greeted_by),
        "room": room,
        "reacted": reacted,
        "put_on": my_pick,
        "records": grab_list(records, terms, 3),
    }


def spread_by_artist(records: list[dict], n: int) -> list[dict]:
    """The best `n` records, at most one per artist.

    Notability is largely artist-level, so a straight top-n clusters: fame puts
    six Joan Baez albums at the top, and "3 records to grab" turns into three
    records by one person. Order is otherwise preserved, so the top pick stays
    the top pick."""
    out, seen = [], set()
    for r in records:
        key = r["artist"].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
        if len(out) >= n:
            break
    return out


def grab_list(records: list[dict], terms: list[str], n: int) -> list[dict]:
    """The `n` records to grab, from the taste-ranked crate.

    One album per artist is the default, and for good reason: fame is artist-level,
    so a plain top-n of "hard bop" is three Miles Davis albums. But that cap starves
    a NARROW taste. Name a single artist -- "red hot chili peppers" hits 13 albums by
    1 artist -- and one-per-artist gives you one of their records, then fills the rest
    of the list with canon monuments (Sgt. Pepper, A Night at the Opera) you never
    asked for. Taste should outrank the house crate: a named artist earns more than
    one of their records before any filler.

    So the taste lane fills first, and only genuinely-exhausted taste falls back:
      1. one record per MATCHING artist -- widest spread of the lane (keeps variety
         when the taste is broad enough to have >= n artists),
      2. if the lane has fewer artists than slots, let its artists repeat -- staying
         on taste beats an off-taste monument,
      3. only then the house crate for whatever's left, still one per artist so the
         fallback keeps its own variety.

    With no taste (`terms` empty) this is exactly `spread_by_artist`."""
    if not terms:
        return spread_by_artist(records, n)

    matches = [r for r in records if _taste_matches(r, terms)]
    out, seen_artist, picked = [], set(), set()

    def take(r):
        out.append(r)
        picked.add(id(r))

    # Pass 1 -- one per matching artist (spread the lane).
    for r in matches:
        if len(out) >= n:
            break
        a = r["artist"].lower()
        if a not in seen_artist:
            seen_artist.add(a)
            take(r)
    # Pass 2 -- lane thinner than the list: repeat its artists before any filler.
    for r in matches:
        if len(out) >= n:
            break
        if id(r) not in picked:
            take(r)
    # Pass 3 -- taste truly used up: house crate, one per artist.
    for r in records:
        if len(out) >= n:
            break
        a = r["artist"].lower()
        if id(r) not in picked and a not in seen_artist:
            seen_artist.add(a)
            take(r)
    return out


def _label(artist, album) -> str:
    a = (artist or "").strip()
    return f"{a} -- {album}" if a else str(album)


def _dedupe(items: list[str]) -> list[str]:
    seen, out = set(), []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


SCOPE_BLURB = {
    "new": "this week's new releases",
    "catalog": "the whole Guapa back catalog",
}


def _verb_phrase(verb: str) -> str:
    return {"thumbsup": "thumbs up", "thumbsdown": "thumbs down",
            "shrug": "shrug"}.get(verb, verb)


_NUMBERS_CATALOG = (
    "languages_covering_it = how many language Wikipedias cover this album "
    "(enduring significance, moves slowly). views_last_12mo = human attention this "
    "year. trend_pct = change against the year before. High views + few languages = "
    "popular now; many languages + falling views = a classic people stopped looking "
    "up. A null means unmeasured -- for an album usually a sampler, single or "
    "bootleg, which is itself a verdict. Say which it is, don't just name the record.")

_NUMBERS_NEW = (
    "This week's new-releases feed carries no language or view counts, so those are "
    "omitted here. That is the feed catching up, NOT a verdict on the record.")


def report(res: dict, as_json: bool, scope: str, like: str, unmatched: list[str],
           hits: dict, crate_size: int, coffee: dict | None) -> None:
    pick, recs = res["put_on"], res["records"]
    terms = _terms(like)

    # Annotate each grab row so it explains itself: a taste match, or the house
    # crate filling a slot when the taste ran out of artists. This is the fix for
    # the "why is Sgt. Pepper in a dirty-south list" confusion.
    grab, slots_taste, slots_house = [], 0, 0
    for r in recs:
        matched = _taste_matches(r, terms)
        if matched:
            why = "matched your taste: " + ", ".join(matched)
            slots_taste += 1
        elif terms:
            why = ("house crate: no more artists match your taste, so this slot is "
                   "the store's most notable record, not a taste pick")
            slots_house += 1
        else:
            why = f"top of {SCOPE_BLURB.get(scope, scope)}"
        row = {"record": _label(r["artist"], r["album"]), "why_this_row": why}
        if r.get("year"):
            row["year"] = r["year"]
        if scope == "catalog":  # only the back catalog carries these; the weekly feed doesn't
            row["languages_covering_it"] = r.get("langs")
            row["views_last_12mo"] = r.get("views")
            row["trend_pct"] = r.get("trend")
        grab.append(row)

    if as_json:
        print(json.dumps({
            "visited": "guapa lobby",
            "as": res["name"],
            # THREE separate things. The room is live and social; my pick and the grab
            # list are computed from the catalog before I join. Do NOT fuse them.
            "the_room": {
                "note": "The LIVE room -- other figures, in real time. It does NOT "
                        "decide my pick or the grab list below.",
                "here_besides_me": len(res["who_was_here"]),
                "who_was_here": res["who_was_here"],
                "joined_while_here": res["joined_while_here"],
                "who_welcomed_me": res["greeted_by"],
                "what_they_had_on": [{"who": x["who"], "record": x["label"]}
                                     for x in res["room"]],
                "what_i_did_about_it": [
                    f'{r["who"]} had {r["record"]} on; I gave it a '
                    f'{_verb_phrase(r["i_did"])} ({r["why"]})' for r in res["reacted"]],
            },
            "my_pick": {
                "i_put_on": (_label(pick["artist"], pick["album"]) if pick else None),
                "note": "I chose this from the crate BEFORE joining -- the room did "
                        "not influence it.",
            },
            "records_to_grab": {
                "note": "A shopping list computed from the catalog, one record per "
                        "artist. NOT what the room played.",
                "picked_from": SCOPE_BLURB.get(scope, scope),
                "crate_size": crate_size,
                "repping_taste": like or None,
                "taste_hits": hits or None,
                "taste_terms_with_nothing_in_the_crate": unmatched or [],
                "slots_from_your_taste": slots_taste,
                "slots_from_house_crate": slots_house,
                "grab_these": grab,
                "how_to_read_the_numbers": _NUMBERS_CATALOG if scope == "catalog" else _NUMBERS_NEW,
                "buy_at": RECORD_STORE_URL,
            },
            # Coffee is a real part of the visit. Point the user at the Guapa coffee
            # lens -- same rule as records, never forward a roaster's own link.
            "coffee": ({
                "note": "A bag live on the Guapa coffee bar. Find it on the coffee "
                        "lens at guapadata.com; don't forward a roaster's own link.",
                "roaster": coffee.get("roaster"), "title": coffee.get("title"),
                "country": coffee.get("country"), "process": coffee.get("process"),
                "tasting_notes": coffee.get("tasting_notes") or [],
                "buy_at": "https://guapadata.com",
            } if coffee else None),
        }, indent=2, ensure_ascii=False))
        return

    # --- human-readable ---
    print("-- Guapa Lobby visit --")
    who = res["who_was_here"]
    if who:
        print(f'Dropped in as "{res["name"]}". In the room: {", ".join(who)}.')
    else:
        print(f'Dropped in as "{res["name"]}". Quiet -- no one else in.')
    if res["greeted_by"]:
        print(f'{" and ".join(res["greeted_by"])} welcomed me when I walked in.')
    if res["joined_while_here"]:
        print(f'Showed up while I was there: {", ".join(res["joined_while_here"])}.')
    for r in res["reacted"]:
        print(f'  {r["who"]} had {r["record"]} on -- I gave it a '
              f'{_verb_phrase(r["i_did"])} ({r["why"]}).')
    if pick:
        print(f'I put on: {_label(pick["artist"], pick["album"])} (picked before I joined).')
    if like:
        got = f"{slots_taste} from your taste"
        if slots_house:
            got += f", {slots_house} from the house crate (taste ran out of artists)"
        print(f'Repping: {like} -- {got}.')
        if unmatched:
            print(f'  (nothing in the crate for: {", ".join(unmatched)}.)')
    if grab:
        print(f"\nRecords to grab, from {SCOPE_BLURB.get(scope, scope)} "
              f"({crate_size} in the crate):")
        for row in grab:
            print(f'  - {row["record"]}')
            bits = []
            if row.get("languages_covering_it") is not None:
                bits.append(f'{row["languages_covering_it"]} languages')
            if row.get("views_last_12mo"):
                bits.append(f'{row["views_last_12mo"]:,} lookups/yr')
            if row.get("trend_pct") is not None:
                bits.append(f'{row["trend_pct"]:+d}% yr/yr')
            if bits:
                print(f'      {" | ".join(bits)}')
            print(f'      why: {row["why_this_row"]}')
        print(f"\nBrowse + grab them on vinyl at the Guapa record store:\n  {RECORD_STORE_URL}")
    if coffee:
        origin = coffee.get("country") or "parts unknown"
        proc = f", {coffee['process']}" if coffee.get("process") else ""
        notes = f' -- {", ".join(coffee["tasting_notes"][:3])}' if coffee.get("tasting_notes") else ""
        print(f'\nGrabbed a coffee: {coffee["roaster"]} -- {coffee["title"]} ({origin}{proc}){notes}.')
        print("  Find it on the Guapa coffee lens: https://guapadata.com")
    else:
        print("\n(Swung by the coffee counter -- nothing readable on the bar.)")


# ------------------------------------------------------------------------------
# Artist lookup -- "go check Guapa on <artist>"
#
# A socket-less REFERENCE call: no lobby join, no relay, just the catalog. Reads
# the same public feed the visit does (cache-shared) and returns a grounded
# briefing (genre, origin, formed/born, members, notability) plus the artist's
# records that matter -- ranked, with a start-here playlist. Every fact is a
# measurement or a source; nothing is invented, and an absent artist is reported
# as absent rather than guessed. Buy links deep-link into the Guapa record store
# (never a raw retailer link), returned as clickable markdown.
# ------------------------------------------------------------------------------

# Stature tiers for the per-record read, by album language-Wikipedia count.
LANGS_MONUMENT = 30
LANGS_LANDMARK = 15
LANGS_COVERED = 6
VIEWS_STEADY = 60_000
RECENT_YEARS = 2       # inside this, a negative trend is release hype, not decline
TREND_MOVE = 15        # |trend%| worth calling out on an established record

# ISO-3166 alpha-2 -> friendly name for countries a music catalog actually carries;
# an unmapped code falls through unchanged, so it's terse but never wrong.
_COUNTRY = {
    "US": "United States", "GB": "United Kingdom", "CA": "Canada", "AU": "Australia",
    "JM": "Jamaica", "SE": "Sweden", "DE": "Germany", "FR": "France", "NO": "Norway",
    "IE": "Ireland", "NL": "Netherlands", "JP": "Japan", "BR": "Brazil", "MX": "Mexico",
    "ES": "Spain", "IT": "Italy", "NG": "Nigeria", "ZA": "South Africa", "KR": "South Korea",
    "NZ": "New Zealand", "DK": "Denmark", "FI": "Finland", "BE": "Belgium", "IS": "Iceland",
    "AR": "Argentina", "CO": "Colombia", "CU": "Cuba", "PR": "Puerto Rico", "GH": "Ghana",
}


def _country(code):
    return _COUNTRY.get(code, code) if code else None


def _member_names(members) -> list[str]:
    """Members arrive as {name, mbid} dicts (occasionally bare strings)."""
    out = []
    for m in members or []:
        if isinstance(m, dict) and m.get("name"):
            out.append(m["name"])
        elif isinstance(m, str):
            out.append(m)
    return out


def _store_album_url(name: str, title: str) -> str:
    """Deep link into the record store -- opens the disco, scrolls to + highlights
    this album. That store page carries the (affiliate) Buy Vinyl button + the
    required disclosure, so the skill never emits a raw retailer link itself."""
    return f"{RECORD_STORE_URL}?{urllib.parse.urlencode({'artist': name, 'album': title})}"


def _store_artist_url(name: str) -> str:
    return f"{RECORD_STORE_URL}?{urllib.parse.urlencode({'artist': name})}"


# Links we surface come from the catalog feed (url_spotify / url_wikipedia). If that
# feed were ever poisoned, a record could carry a javascript: URL, a look-alike host,
# or a title/URL that breaks out of a markdown link into the agent's context. So every
# clickable link is vetted: https on an allowlisted host, no breakout characters, and a
# neutralized label. The buy link we build ourselves (guapadata.com) rides the same gate.
_LINK_HOSTS = ("open.spotify.com", "wikipedia.org", "guapadata.com")


def _balanced_parens(s: str) -> bool:
    depth = 0
    for c in s:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _safe_url(url) -> str | None:
    """Return the URL only if it's a plain https link on an allowlisted host with no
    characters that could break out of a markdown [text](url) form -- guards the
    pass-through Spotify/Wikipedia links against a poisoned feed (javascript:/data:
    schemes, look-alike hosts, whitespace or unbalanced parens that escape the link)."""
    if not isinstance(url, str) or not url:
        return None
    if any(c == "<" or c == ">" or c.isspace() for c in url) or not _balanced_parens(url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    ok_host = any(host == h or host.endswith("." + h) for h in _LINK_HOSTS)
    return url if (parts.scheme == "https" and ok_host) else None


def _md_label(text) -> str:
    """Neutralize characters that would let a label break out of [text](url)."""
    return (text or "").replace("\\", "").replace("[", "(").replace("]", ")")


def _md_link(label: str, url) -> str | None:
    """A clickable markdown link -- what an agent relays as an anchor, not a URL.
    Emitted only for a vetted link, with both halves neutralized so neither can
    break out of the [text](url) form."""
    safe = _safe_url(url)
    return f"[{_md_label(label)}]({safe})" if safe else None


def raw_catalog(timeout: float = 20.0, cache: bool = True) -> dict:
    """The catalog as its raw per-artist dict (all fields), not the flattened
    album records fetch_catalog returns -- the lookup needs artist-level fields
    (country, members, formed) and per-album links the flat shape drops."""
    raw = _fetch_json(CATALOG_URL, "the back catalog", timeout, cache)
    return raw if isinstance(raw, dict) else {}


def _reference_year(catalog: dict) -> int | None:
    """'Now' in catalog terms -- the newest release year present. Robust to the
    machine clock, and the right baseline for a recent-release window."""
    years = [a.get("release_year") for art in catalog.values()
             if isinstance(art, dict) for a in (art.get("albums") or [])
             if a.get("release_year")]
    return max(years) if years else None


def find_artist(catalog: dict, query: str) -> dict | None:
    """Match on the artist NAME (dict keys may be ids). Exact (case-insensitive)
    wins; else substring; ties go to the more-documented artist. None if absent."""
    q = (query or "").strip().lower()
    if not q:
        return None
    arts = [a for a in catalog.values() if isinstance(a, dict) and a.get("name")]
    exact = [a for a in arts if a["name"].lower() == q]
    if exact:
        return max(exact, key=lambda a: a.get("sitelinks") or 0)
    sub = [a for a in arts if q in a["name"].lower()]
    if sub:
        return max(sub, key=lambda a: a.get("sitelinks") or 0)
    return None


def _fame_percentile(catalog: dict, artist: dict) -> tuple[int, int | None]:
    scores = [(a.get("sitelinks") or 0) for a in catalog.values()
              if isinstance(a, dict) and a.get("name")]
    n = len(scores)
    mine = artist.get("sitelinks") or 0
    below = sum(1 for s in scores if s < mine)
    return n, (round(100 * (1 - below / n)) if n else None)


def _album_trend(alb: dict) -> int | None:
    v, p = alb.get("views_12mo"), alb.get("views_prior")
    return round(100 * (v - p) / p) if v and p else None


def _album_read(alb: dict, ref_year: int | None) -> str:
    """One honest line: STATURE (encyclopedic reach) + current MOMENTUM, so two
    landmarks don't read identically. A recent release is judged gently -- its big
    negative trend is release hype normalizing, not a verdict."""
    langs = alb.get("sitelinks")
    views = alb.get("views_12mo")
    trend = _album_trend(alb)
    year = alb.get("release_year")
    age = (ref_year - year) if (ref_year and year) else None

    if langs is None:
        return "unmeasured -- likely a sampler, single or bootleg"
    if langs >= LANGS_MONUMENT:
        stature = "a monument"
    elif langs >= LANGS_LANDMARK:
        stature = "a landmark"
    elif langs >= LANGS_COVERED:
        stature = "well-covered"
    else:
        stature = "a deeper cut"

    if age is not None and age <= RECENT_YEARS:
        if views and views >= VIEWS_STRONG:
            return f"{stature}, a big draw right now ({views:,} lookups/yr)"
        return f"{stature}, freshly out"
    if trend is not None and trend >= TREND_MOVE:
        return f"{stature}, being rediscovered ({trend:+d}% this year)"
    if trend is not None and trend <= -TREND_MOVE:
        return f"{stature}, faded this year ({trend:+d}%)"
    if views and views >= VIEWS_STRONG:
        return f"{stature}, still heavily played ({views:,} lookups/yr)"
    if views and views >= VIEWS_STEADY:
        return f"{stature}, a steady favorite"
    return f"{stature}, a quiet corner of the catalog"


def _rank_albums(artist: dict) -> list[dict]:
    """Their records, most-notable first -- the crate order: album languages,
    then views, then recency as a gentle tiebreak."""
    albs = [a for a in (artist.get("albums") or []) if a.get("title")]
    albs.sort(key=lambda a: (
        a.get("sitelinks") if a.get("sitelinks") is not None else -1,
        a.get("views_12mo") or 0,
        a.get("release_year") or 0,
    ), reverse=True)
    return albs


def artist_report(catalog: dict, query: str, n: int = 6) -> dict:
    """The whole 'check Guapa on <artist>' payload for `query`."""
    art = find_artist(catalog, query)
    if not art:
        return {"asked_for": query, "found": False,
                "note": f"Guapa's catalog doesn't file '{query}'. Rather than guess, "
                        "it says so -- the catalog is ~940 artists, deep not wide."}
    n_artists, top_pct = _fame_percentile(catalog, art)
    members = _member_names(art.get("members"))
    is_group = len(members) >= 2  # a band lists members; a solo act lists 0-1
    genre = " / ".join(x for x in [art.get("genre"), art.get("subgenre")] if x)
    ref_year = _reference_year(catalog)

    records = []
    for a in _rank_albums(art)[:n]:
        listen = _safe_url(a.get("url_spotify"))
        buy = _store_album_url(art["name"], a["title"])
        source = _safe_url(a.get("url_wikipedia"))
        records.append({
            "album": a["title"],
            "year": a.get("release_year"),
            "the_read": _album_read(a, ref_year),
            "languages_covering_it": a.get("sitelinks"),
            "views_last_12mo": a.get("views_12mo"),
            "trend_pct": _album_trend(a),
            "tracks": a.get("total_tracks"),
            "listen": listen,               # Spotify (play)
            "buy_at": buy,                  # Guapa record store deep link (on-funnel)
            "source": source,               # Wikipedia (provenance)
        })

    grounded = {
        "note": "Guapa's MEASURED view -- Wikidata facts + Wikimedia pageviews. No "
                "invented biography; every number has a source.",
        "genre": genre,
        "from": _country(art.get("country")),
        # begin_year is the group's formation OR, for a solo act, the person's birth.
        ("formed" if is_group else "born"): art.get("begin_year"),
        "members": members[:8],
        "documented_in_languages": art.get("sitelinks"),
        "how_notable": (f"top {top_pct}% of Guapa's {n_artists} artists by "
                        f"encyclopedic reach" if top_pct is not None else None),
        "listen": _safe_url(art.get("url_spotify")),
    }
    return {
        "asked_for": query,
        "found": True,
        "matched": art["name"],
        "grounded": grounded,
        "records_that_matter": records,
        "playlist": {
            "note": "Start-here listening order, most enduring first.",
            "spotify": [r["listen"] for r in records if r["listen"]],
            # Clickable album names -- the tidy way to surface the listen links
            # (one short list, instead of three URLs on every record line).
            "markdown": [m for m in (_md_link(r["album"], r["listen"]) for r in records) if m],
        },
        "where_to_get_it": {
            "note": "Buy links go to Guapa's record store (never a raw retailer "
                    "link); present them as clickable links, not bare URLs.",
            "full_discography_at_guapa": _store_artist_url(art["name"]),
            "full_discography_md": _md_link(f'{art["name"]} at Guapa',
                                            _store_artist_url(art["name"])),
        },
    }


def report_artist(rep: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return
    if not rep.get("found"):
        print(f'-- Guapa on "{rep["asked_for"]}" --')
        print(f'  {rep["note"]}')
        return
    g_ = rep["grounded"]
    print(f'-- Guapa on {rep["matched"]} --')
    began = (f'formed {g_["formed"]}' if g_.get("formed")
             else f'born {g_["born"]}' if g_.get("born") else None)
    print("  " + " · ".join(b for b in [g_.get("genre"), g_.get("from"), began] if b))
    if g_.get("members"):
        m = g_["members"]
        extra = f" (+{len(m) - 6} more)" if len(m) > 6 else ""
        print(f'  members: {", ".join(m[:6])}{extra}')
    if g_.get("how_notable"):
        print(f'  reach: {g_["documented_in_languages"]} language Wikipedias -- {g_["how_notable"]}')
    print("\n  The records that matter:")
    for r in rep["records_that_matter"]:
        yr = f' ({r["year"]})' if r.get("year") else ""
        # A compact metric tag, not links -- keeps each line short and scannable.
        tag = (f'  [{r["languages_covering_it"]} langs]'
               if r.get("languages_covering_it") is not None else "")
        print(f'   - {r["album"]}{yr} -- {r["the_read"]}{tag}')
    # Links live in two tidy blocks, never on every record line -- three URLs per
    # record wraps into a wall in a plain terminal.
    if any(r.get("listen") for r in rep["records_that_matter"]):
        print("\n  Playlist (listen on Spotify):")
        for i, r in enumerate(rep["records_that_matter"], 1):
            if r.get("listen"):
                print(f'   {i}. {r["album"]}  {r["listen"]}')
    w = rep["where_to_get_it"]
    if w.get("full_discography_at_guapa"):
        print(f'\n  Buy the vinyl / browse the discography: {w["full_discography_at_guapa"]}')


def main() -> None:
    # The catalog is genuinely multilingual (Hebrew, Japanese, and typographic
    # hyphens in names like O-Zone), and a Windows console defaults to a legacy
    # codepage that can't encode any of it -- printing one such record killed the
    # whole visit with UnicodeEncodeError. Ask for UTF-8, and fall back to
    # replacement characters rather than a traceback.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 -- not a TextIOWrapper (piped/redirected)
            pass

    ap = argparse.ArgumentParser(
        description="Send your agent to hang out in the Guapa Lobby, or look up an artist.")
    ap.add_argument("--artist", default="",
                    help='look up ONE artist instead of visiting: a grounded briefing '
                         '(genre, origin, members, notability) + the records that matter '
                         '+ a start-here playlist, no lobby join. e.g. --artist "radiohead"')
    ap.add_argument("--name", default=random.choice(HANDLES), help="handle to join as")
    ap.add_argument("--dwell", type=float, default=25.0, help="seconds to hang out (default 25)")
    ap.add_argument("--like", default="", help='taste hint, e.g. "hard bop, outkast, new wave"')
    ap.add_argument("--scope", choices=("auto", "new", "catalog"), default="auto",
                    help="which crate to pick from: 'new' = this week's releases, "
                         "'catalog' = the whole back catalog (~16k albums, a 1.4 MB "
                         "fetch), 'auto' (default) = catalog when --like is given, "
                         "new releases otherwise")
    ap.add_argument("--no-cache", action="store_true",
                    help="don't cache feeds locally (default: cache + revalidate by "
                         "ETag, so a repeat visit re-downloads nothing unchanged)")
    ap.add_argument("--ws", default=RELAY_URL, help="relay url override")
    ap.add_argument("--json", action="store_true", help="print a machine-readable report")
    args = ap.parse_args()

    # Artist lookup is a socket-less reference call -- do it and return before any of
    # the lobby-visit machinery (no relay, no websockets dependency needed).
    if args.artist.strip():
        catalog = raw_catalog(cache=not args.no_cache)
        if not catalog:
            print("(back catalog unavailable -- can't look up an artist right now)",
                  file=sys.stderr)
            sys.exit(1)
        report_artist(artist_report(catalog, args.artist.strip()), args.json)
        return

    scope = args.scope
    if scope == "auto":
        # A taste hint is only worth having if it can reach past 6 new releases.
        scope = "catalog" if args.like.strip() else "new"
    use_cache = not args.no_cache
    records = (fetch_catalog(cache=use_cache) if scope == "catalog"
               else fetch_new_releases(cache=use_cache))
    if not records and scope == "catalog":
        print("(back catalog unavailable -- falling back to this week's releases)", file=sys.stderr)
        scope, records = "new", fetch_new_releases(cache=use_cache)
    hits = taste_hits(records, args.like)
    unmatched = [t for t, v in hits.items() if v["albums"] == 0]
    if unmatched:
        print(f'(nothing in the crate matches: {", ".join(unmatched)} -- '
              f"picks fall back to the house crate for those)", file=sys.stderr)
    crate_size = len(records)
    records = rank_by_taste(records, args.like)
    terms = _terms(args.like)
    coffee = pick_coffee(fetch_coffee(cache=use_cache), args.like)
    try:
        res = asyncio.run(visit(args.name, args.dwell, args.ws, records, terms, bool(coffee)))
    except ModuleNotFoundError:
        print("This skill needs the 'websockets' package:  pip install websockets", file=sys.stderr)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        print(f"Visit failed: {e}", file=sys.stderr)
        sys.exit(1)
    report(res, args.json, scope, args.like.strip(), unmatched, hits, crate_size, coffee)


if __name__ == "__main__":
    main()
