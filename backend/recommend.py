"""Recommendations and the AI autobiography summary.

Candidates always come from real similarity data (Last.fm similar artists, cached in
artist_info). The LLM may only reorder and explain that list; anything it returns that
isn't in the list is dropped. Without ANTHROPIC_API_KEY, plain similarity scores are used.

What the model writes is untrusted text: it is cleaned (validation.clean_text), length-capped, checked against
the facts it was given, and escaped by the page when shown.
"""
import hashlib
import json
import re
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from datetime import timedelta

from sqlalchemy import func, select

import enrich
import llm
import stats
import taste
from db import ArtistInfo, Play
from validation import clean_text


def _seed_artists(s, pid, genre=None, limit=12):
    """Default seeds: what you play most lately; with a genre, your most-played artists tagged with it."""
    q = select(Play.artist, func.count()).where(Play.profile_id == pid)
    if genre:
        q = q.where(Play.artist.in_(stats.genre_artists(genre)))
    else:
        end = stats.last_played(s, pid)
        q = q.where(Play.played_at >= end - timedelta(days=stats.RECENT_DAYS))
    return [a for a, _ in s.execute(q.group_by(Play.artist).order_by(func.count().desc()).limit(limit))]


# "Lil Peep & Lil Tracy", "lil peep, lil tracy", "A feat. B", "A x B": collaboration names Last.fm lists as artists.
_COLLAB = re.compile(r"\s*(?:&|,|\+|/|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\bx\b|\band\b)\s*", re.I)


def _norm(name: str) -> str:
    return re.sub(r"[^\w]+", " ", name.casefold().replace("$", "s")).strip()


def _people(name: str) -> set[str]:
    """Each artist in a name, normalized; a solo artist gives one."""
    parts = {_norm(p) for p in _COLLAB.split(name)}
    return {p for p in parts if p} | {_norm(name)}


def candidates(s, pid, n=15, seeds=None, genre=None):
    """Artists similar to `seeds` (or to your defaults) that you've never played."""
    if not stats.last_played(s, pid):
        return []
    known = {_norm(a) for (a,) in s.execute(select(Play.artist).where(Play.profile_id == pid).distinct())}
    seeds = seeds[:12] if seeds else _seed_artists(s, pid, genre)
    score, because, names = Counter(), defaultdict(list), {}
    for rank, seed in enumerate(seeds):
        info = s.get(ArtistInfo, seed)
        similar = info.similar.split("|") if info and info.similar else []
        for i, cand in enumerate(similar[:15]):
            # Skip anyone you already play, including collabs with them ("Lil Peep & Lil Tracy").
            if not cand or _people(cand) & known:
                continue
            key = _norm(cand)  # "Some Band" and "some band!" are one candidate
            names.setdefault(key, cand)
            score[key] += (12 - rank) * (15 - i)
            if seed not in because[key]:
                because[key].append(seed)
    swipes = taste.load(s, pid, artist_key=_norm)
    if swipes:  # swipes raise or lower artists and genres (see taste.py); no swipes, no change
        genres = stats._artist_genres(s, names.values())
        for k in score:
            score[k] = round(score[k] * swipes.multiplier(k, genres.get(names[k], [])))
    return [{"artist": names[k], "score": sc, "because": because[k][:3]} for k, sc in score.most_common(n)]


class AnswerCache:
    """Finished Claude answers. A call costs money and a few seconds, so revisiting the same picks should never
    pay twice. Least-recently-used entries are evicted past `max_entries`, and every entry expires after `ttl`
    seconds. Keys are SHA-256 digests of exactly what the model was shown (so nothing is reused for different
    data), and each entry remembers its profile so `forget` can drop a profile's answers when its data changes."""

    def __init__(self, max_entries: int = 512, ttl: float = 6 * 3600):
        self.max_entries, self.ttl = max_entries, ttl
        self._entries: OrderedDict[str, tuple[float, int, object]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(parts) -> str:
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()

    def get(self, key: str):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= time.monotonic():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[2]

    def put(self, key: str, pid: int, value) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + self.ttl, pid, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def forget(self, pid: int) -> None:
        with self._lock:
            for key in [k for k, (_, owner, _) in self._entries.items() if owner == pid]:
                del self._entries[key]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


answers = AnswerCache()


def _ai_cached(pid: int, key_parts, make):
    key = AnswerCache.key([pid, *key_parts])
    hit = answers.get(key)
    if hit is not None:
        return hit
    out = make()
    if out is not None:  # don't remember failures; the model may be back next time
        answers.put(key, pid, out)
    return out


def recommend(s, pid, use_ai=True, seeds=None, genre=None):
    cands = candidates(s, pid, seeds=seeds, genre=genre)
    tops = enrich.top_tracks_many(s, [c["artist"] for c in cands])
    passed = taste.load(s, pid).passed  # songs you passed on in Swipe are never suggested again
    for c in cands:
        c["tracks"] = [t for t in tops[c["artist"]] if taste.track_key(c["artist"], t) not in passed][:3]
        c["why"] = f"Fans of {' and '.join(c['because'][:2])} play them a lot."
    if not cands or not use_ai:
        return {"items": cands, "ai": False}

    top_genres = stats.genres(s, pid, stats.Filters())["genres"][:6]
    # Every fact the model may use, per candidate. It can't see anything else, so it has nothing else to mix up.
    listing = "\n".join(
        f'{i}. artist: "{c["artist"]}" | similar to: {", ".join(c["because"])}'
        + (f' | their top songs: {", ".join(c["tracks"])}' if c["tracks"] else "")
        for i, c in enumerate(cands))
    prompt = (
        "You recommend music. The listener's top genres: "
        f"{', '.join(g['genre'] for g in top_genres)}.\n\n"
        f"Candidates, one per line, with the ONLY facts you know about each:\n{listing}\n\n"
        "Pick the best 8 for this listener. Rules:\n"
        "- Choose only from the list, by number, and copy that line's artist name exactly into \"artist\".\n"
        "- Each \"why\" is about that one line only. Mention only that line's artist, the artists it is similar to, "
        "and its top songs. Never name an artist from a different line.\n"
        "- Don't invent facts: no collaborations, members, labels, albums, history or anything not on the line.\n"
        "- One sentence, under 25 words.\n"
        'Reply as JSON: {"picks": [{"index": <number>, "artist": "<exact name>", "why": "<sentence>"}]}'
    )
    out = _ai_cached(pid, ["recommend", prompt], lambda: llm.ask_json(prompt))
    picks = out.get("picks") if isinstance(out, dict) else None
    if not isinstance(picks, list):
        return {"items": cands, "ai": False}
    known = {_norm(a) for (a,) in s.execute(select(Play.artist).where(Play.profile_id == pid)
                                            .group_by(Play.artist).order_by(func.count().desc()).limit(300))}
    ranked, seen = [], set()
    for p in picks:
        if not isinstance(p, dict):
            continue
        i = p.get("index")
        # Reject anything invented, and any pick whose name doesn't match its number (the model mixed up lines).
        if not (isinstance(i, int) and 0 <= i < len(cands) and i not in seen
                and _norm(str(p.get("artist", ""))) == _norm(cands[i]["artist"])):
            continue
        seen.add(i)
        why = clean_text(p.get("why"), 240)
        ranked.append({**cands[i], "why": why if _why_ok(why, cands[i], cands, known) else cands[i]["why"]})
    ranked += [c for i, c in enumerate(cands) if i not in seen]
    return {"items": ranked, "ai": bool(seen)}


_COMMON = {"the", "and", "lil", "big", "young", "little", "boy", "boys", "girl", "girls", "band", "love", "dead", "black",
           "blue", "red", "white", "sad", "baby", "kid", "kids", "king", "new", "old", "mac", "mr", "dj", "mc", "one", "two",
           "music", "sound", "sounds", "song", "songs", "style", "fans", "fan", "rap", "rock", "pop", "emo", "trap", "indie"}


def _words(text: str) -> set[str]:
    return set(_norm(text).split())


def _why_ok(why: str, cand: dict, cands: list[dict], known: set[str]) -> bool:
    """The description may only name this candidate, the artists it's similar to and its songs.

    Fails if it names another candidate or another artist you play, in full or by a distinctive word ("Oso")."""
    if not why.strip():
        return False
    allowed = _norm(" ".join([cand["artist"], *cand["because"], *cand.get("tracks", [])]))
    allowed_words = set(allowed.split())
    text = f" {_norm(why)} "
    others = {_norm(c["artist"]) for c in cands if c is not cand} | {_norm(b) for c in cands for b in c["because"]} | known
    for name in others:
        if not name or name in allowed:
            continue
        if f" {name} " in text:
            return False
        if any(len(w) >= 3 and w not in _COMMON and w not in allowed_words and f" {w} " in text for w in name.split()):
            return False
    return True


def summary(s, pid):
    f = stats.Filters()
    ov = stats.overview(s, pid, f)
    if not ov["plays"]:
        return {"ai": False, "text": "Upload your Spotify history and your liner notes will be written here."}
    era_list = stats.eras(s, pid, f)
    ghost_list = stats.ghosts(s, pid, f, limit=5)
    top = stats.top_artists(s, pid, f, limit=5)
    facts = {
        "hours": round(ov["minutes"] / 60), "span": f"{ov['first'][:10]} to {ov['last'][:10]}",
        "top_artists": [a["artist"] for a in top],
        "eras": [e["headline"] for e in era_list],
        "ghosts": [g["artist"] for g in ghost_list],
    }
    prompt = ("Write a short, warm, slightly funny 'liner notes' paragraph (90-130 words, second person) "
              f"about this person's music history. Use only these facts, invent nothing:\n{facts}")
    text = _ai_cached(pid, ["summary", prompt], lambda: llm.ask_text(prompt))
    text = clean_text(text, 2000) if isinstance(text, str) else ""
    if text:
        return {"text": text, "ai": True}
    arc = []
    for e in era_list:
        g = e["genre"] or e["artist"]
        if not arc or arc[-1] != g:
            arc.append(g)
    eras_txt = ", then ".join(arc[-4:])
    ghost_txt = f" Somewhere along the way you ghosted {', '.join(facts['ghosts'][:3])}." if facts["ghosts"] else ""
    return {"ai": False, "text": (
        f"{facts['hours']:,} hours of music, {facts['span']}. "
        f"The constant: {', '.join(facts['top_artists'][:3])}. "
        f"Your eras went {eras_txt}.{ghost_txt}")}


def _template_note(t):
    months = max(1, round(t["days_gone"] / 30))
    flavor = f"{t['genre']} " if t["genre"] else ""
    return (f"From your {t['era']} {flavor}era: {t['plays']} plays and you almost never skipped it. "
            f"Last heard {months} month{'s' if months != 1 else ''} ago.")


def mixtape(s, pid, length=15, months_gone=6, use_ai=True, fresh=3):
    """A Rediscovery Mixtape: forgotten favourites in story order, each with a liner note.

    Like `recommend`, the LLM may only reorder and annotate the fixed candidate list; anything else is dropped.
    """
    tracks = stats.rediscoveries(s, pid, months_gone, limit=length)
    tracks.sort(key=lambda t: t["peak_month"])  # default order: oldest era first, a walk through time
    for t in tracks:
        t["note"] = _template_note(t)
    result = {"title": f"Rediscovery, {len(tracks)} tracks", "tracks": tracks, "ai": False,
              "fresh": _fresh_picks(s, pid, tracks, fresh)}
    if not tracks or not use_ai:
        return result

    listing = "\n".join(f"{i}. \"{t['track']}\" by {t['artist']} (peaked {t['era']}, {t['plays']} plays, "
                        f"last played {t['days_gone']} days ago)" for i, t in enumerate(tracks))
    out = _ai_cached(pid, ["mixtape", listing], lambda: llm.ask_json(
        "You are making a mixtape of songs this listener loved but forgot. Use ONLY these tracks, by number:\n"
        f"{listing}\n\nOrder ALL of them so the tape flows well, and write a short, warm liner note (max 20 words) "
        "for each using only the facts given. Also give the tape a short title. Reply as JSON: "
        '{"title": "<title>", "order": [{"index": <number>, "note": "<note>"}]}'))
    order = out.get("order") if isinstance(out, dict) else None
    if not isinstance(order, list):
        return result
    ranked, seen = [], set()
    for o in order:
        i = o.get("index") if isinstance(o, dict) else None
        if isinstance(i, int) and 0 <= i < len(tracks) and i not in seen:  # reject anything invented
            seen.add(i)
            ranked.append({**tracks[i], "note": clean_text(o.get("note"), 200) or tracks[i]["note"]})
    if not seen:
        return result
    ranked += [t for i, t in enumerate(tracks) if i not in seen]
    title = clean_text(out.get("title"), 120)
    return {**result, "tracks": ranked, "ai": True, "title": title or result["title"]}


def _fresh_picks(s, pid, tracks, n):
    """A few new songs from artists similar to the ones on the tape (needs Last.fm; empty otherwise)."""
    if not n:
        return []
    known = {a.lower() for (a,) in s.execute(select(Play.artist).where(Play.profile_id == pid).distinct())}
    infos = {i.artist: i for i in s.scalars(select(ArtistInfo).where(ArtistInfo.artist.in_({t["artist"] for t in tracks})))}
    picks, used = [], set()  # (similar artist, the tape artist it's similar to)
    for t in tracks:
        info = infos.get(t["artist"])
        for cand in (info.similar.split("|") if info and info.similar else [])[:5]:
            if cand and cand.lower() not in known and cand not in used:
                used.add(cand)
                picks.append((cand, t["artist"]))
                break
        if len(picks) >= n * 2:  # a few spares in case Last.fm has nothing for some
            break
    tops = enrich.top_tracks_many(s, [c for c, _ in picks])
    return [{"track": tops[c][0], "artist": c, "because": b} for c, b in picks if tops[c]][:n]
