"""All listening stats. Mostly SQL aggregations; the queries are portable (SQLite + Postgres).

Every function takes the profile id from the caller's session, never from the request, so one listener's
numbers can't be asked for by another.
"""
import math
from collections import Counter, defaultdict
from datetime import timedelta

from sqlalchemy import and_, case, func, literal, select

from db import ArtistInfo, LocalTag, Play, PlaylistTrack, TrackInfo

RECENT_DAYS = 180
GHOST_MIN_DAYS = 30  # played in the last month = not a ghost, however rarely
SKIP_MS = 30_000  # basic export has no skip flag; < 30s counts as a skip

# Extended exports carry a real skip flag; otherwise approximate with play length.
skip_expr = case((Play.skipped.is_not(None), case((Play.skipped, 1), else_=0)),
                 (Play.ms_played < SKIP_MS, 1), else_=0)
minutes = func.sum(Play.ms_played) / 60000.0
IN_BATCH = 500  # names per IN (...) list: SQLite caps bound parameters per statement


def like_escape(text: str) -> str:
    """Escape LIKE's wildcards so user text matches literally (use with escape="\\")."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def genre_artists(genre: str):
    """Subquery: the artists tagged with exactly `genre`. Genres are stored comma-separated ("indie folk,indie"),
    so the match is against ",<genre>," and "emo" never matches "emo rap" or "demo"."""
    tagged = literal(",") + func.coalesce(ArtistInfo.genres, "") + literal(",")
    return select(ArtistInfo.artist).where(tagged.like(f"%,{like_escape(genre.lower().strip())},%", escape="\\"))


class Filters:
    def __init__(self, start: int | None = None, end: int | None = None, genre: str | None = None):
        self.start, self.end, self.genre = start, end, (genre or "").lower().strip() or None

    def where(self, s, pid):
        conds = [Play.profile_id == pid]
        if self.start:
            conds.append(Play.year >= self.start)
        if self.end:
            conds.append(Play.year <= self.end)
        if self.genre:
            conds.append(Play.artist.in_(genre_artists(self.genre)))
        return and_(*conds)


def _artist_genres(s, artists) -> dict[str, list[str]]:
    """Genres per artist from the shared cache, looked up in batches so a big library stays within SQLite's limit."""
    names, out = list(dict.fromkeys(artists)), {}
    for i in range(0, len(names), IN_BATCH):
        for a, gs in s.execute(select(ArtistInfo.artist, ArtistInfo.genres)
                               .where(ArtistInfo.artist.in_(names[i:i + IN_BATCH]))):
            out[a] = [g for g in (gs or "").split(",") if g]
    return out


def last_played(s, pid):
    return s.scalar(select(func.max(Play.played_at)).where(Play.profile_id == pid))


def overview(s, pid, f: Filters):
    w = f.where(s, pid)
    r = s.execute(select(func.count(), minutes, func.count(func.distinct(Play.artist)),
                         func.min(Play.played_at), func.max(Play.played_at)).where(w)).one()
    tracks = s.scalar(select(func.count()).select_from(
        select(Play.artist, Play.track).where(w).group_by(Play.artist, Play.track).subquery()))
    years = [y for (y,) in s.execute(select(Play.year).where(Play.profile_id == pid).distinct().order_by(Play.year))]
    genres = Counter()
    for gs in _artist_genres(s, [a for (a,) in s.execute(
            select(Play.artist).where(Play.profile_id == pid).distinct())]).values():
        genres.update(gs[:2])
    return {"plays": r[0], "minutes": round(r[1] or 0), "artists": r[2], "tracks": tracks,
            "first": r[3].isoformat() if r[3] else None, "last": r[4].isoformat() if r[4] else None,
            "years": years, "genres": [g for g, _ in genres.most_common(40)]}


def top_tracks(s, pid, f, by="plays", limit=50):
    order = func.count() if by == "plays" else minutes
    rows = s.execute(select(Play.track, Play.artist, func.count(), minutes, func.sum(skip_expr), func.max(Play.uri))
                     .where(f.where(s, pid)).group_by(Play.track, Play.artist)
                     .order_by(order.desc()).limit(limit))
    return [{"track": t, "artist": a, "plays": n, "minutes": round(m), "skip_rate": round(sk / n, 2), "uri": u}
            for t, a, n, m, sk, u in rows]


def top_artists(s, pid, f, by="minutes", limit=50):
    order = func.count() if by == "plays" else minutes
    rows = s.execute(select(Play.artist, func.count(), minutes, func.min(Play.played_at))
                     .where(f.where(s, pid)).group_by(Play.artist).order_by(order.desc()).limit(limit)).all()
    genres = _artist_genres(s, [r[0] for r in rows])
    return [{"artist": a, "plays": n, "minutes": round(m), "since": first.date().isoformat(),
             "genres": genres.get(a, [])[:3]} for a, n, m, first in rows]


def timeline(s, pid, f, per_month=5, ranked=10):
    """Minutes per month across every artist. Anyone who makes a month's top `per_month` gets a line, so short
    spikes show up; `ranking` holds each month's top `ranked` artists from all of them, biggest first."""
    w = f.where(s, pid)
    months = [m for (m,) in s.execute(select(Play.month).where(w).distinct().order_by(Play.month))]
    by_month = defaultdict(list)
    for a, m, mins in s.execute(select(Play.artist, Play.month, minutes).where(w).group_by(Play.artist, Play.month)):
        by_month[m].append((round(mins), a))
    for rows in by_month.values():
        rows.sort(key=lambda r: (-r[0], r[1]))
    peak = {}  # artist -> best minutes in a month where they ranked top `per_month`
    for rows in by_month.values():
        for mins, a in rows[:per_month]:
            peak[a] = max(peak.get(a, 0), mins)
    lined = sorted(peak, key=peak.get, reverse=True)
    series = {a: dict.fromkeys(months, 0) for a in lined}
    for m, rows in by_month.items():
        for mins, a in rows:
            if a in series:
                series[a][m] = mins
    return {"months": months, "total": [sum(r[0] for r in by_month[m]) for m in months],
            "ranking": [[{"artist": a, "minutes": mins} for mins, a in by_month[m][:ranked]] for m in months],
            "series": [{"artist": a, "data": list(series[a].values())} for a in lined]}


def clock(s, pid, f):
    grid = [[0] * 24 for _ in range(7)]
    for wd, hr, n in s.execute(select(Play.weekday, Play.hour, func.count())
                               .where(f.where(s, pid)).group_by(Play.weekday, Play.hour)):
        grid[wd][hr] = n
    return {"grid": grid}


def eras(s, pid, f):
    """Each half-year gets a headline: its dominant genre and artist."""
    w = f.where(s, pid)
    period = func.substr(Play.month, 1, 4)
    half = case((func.substr(Play.month, 6, 2) <= "06", "H1"), else_="H2")
    rows = s.execute(select(period, half, Play.artist, minutes).where(w)
                     .group_by(period, half, Play.artist)).all()
    genres = _artist_genres(s, {r[2] for r in rows})
    buckets = defaultdict(lambda: {"artists": Counter(), "genres": Counter(), "minutes": 0.0})
    for year, h, artist, mins in rows:
        b = buckets[(year, h)]
        b["artists"][artist] += mins
        b["minutes"] += mins
        for i, g in enumerate(genres.get(artist, [])[:3]):
            b["genres"][g] += mins / (i + 1)
    out = []
    for (year, h), b in sorted(buckets.items()):
        genre = b["genres"].most_common(1)[0][0] if b["genres"] else None
        artist, amins = b["artists"].most_common(1)[0]
        label = f"{'early' if h == 'H1' else 'late'} {year}"
        out.append({"period": label, "minutes": round(b["minutes"]), "genre": genre,
                    "artist": artist, "artist_share": round(amins / b["minutes"], 2),
                    "headline": f"Your {label} {genre} era" if genre else f"Your {label} {artist} era",
                    "top": [a for a, _ in b["artists"].most_common(5)]})
    return out


def ghosts(s, pid, f, limit=25):
    """Artists with a real past footprint who've gone (nearly) silent in the last RECENT_DAYS.

    "Nearly": up to 3% of their old play count may still land in that window (a stray shuffle), but anyone played
    within GHOST_MIN_DAYS of your latest play is still around, so they don't count."""
    end = last_played(s, pid)
    if not end:
        return []
    cutoff = end - timedelta(days=RECENT_DAYS)
    is_recent = case((Play.played_at >= cutoff, 1), else_=0)
    rows = s.execute(select(Play.artist, func.count(), func.sum(is_recent), minutes, func.max(Play.played_at))
                     .where(f.where(s, pid)).group_by(Play.artist).having(func.count() >= 15)).all()
    out = []
    for artist, n, recent, mins, last in rows:
        past = n - recent
        if past >= 15 and recent <= past * 0.03 and (end - last).days >= GHOST_MIN_DAYS:
            out.append({"artist": artist, "plays": n, "minutes": round(mins), "recent_plays": recent,
                        "last_played": last.date().isoformat(), "days_gone": (end - last).days})
    out.sort(key=lambda g: (-g["minutes"], g["artist"]))
    out = out[:limit]
    # Each ghost's busiest month, for all of them in one query (ties go to the earlier month).
    peaks: dict[str, tuple[int, str]] = {}
    for artist, month, n in s.execute(select(Play.artist, Play.month, func.count())
                                      .where(Play.profile_id == pid, Play.artist.in_([g["artist"] for g in out]))
                                      .group_by(Play.artist, Play.month)):
        best = peaks.get(artist)
        if best is None or n > best[0] or (n == best[0] and month < best[1]):
            peaks[artist] = (n, month)
    for g in out:
        g["peak_plays"], g["peak_month"] = peaks.get(g["artist"], (0, None))
    return out


def decades(s, pid, f):
    # Group this profile's plays per song first, then look each song's year up by primary key (the shared
    # track_info cache is keyed "artist<TAB>track"), instead of loading the whole cache.
    songs = (select(Play.artist, Play.track, func.count().label("n")).where(f.where(s, pid))
             .group_by(Play.artist, Play.track).subquery())
    rows = s.execute(select(songs.c.artist, songs.c.track, songs.c.n, TrackInfo.release_year)
                     .outerjoin(TrackInfo, TrackInfo.key == songs.c.artist + literal("\t") + songs.c.track))
    dec, unknown, examples = Counter(), 0, defaultdict(Counter)
    for artist, track, n, y in rows:
        if y:
            d = f"{y // 10 * 10}s"
            dec[d] += n
            examples[d][f"{track} — {artist}"] += n
        else:
            unknown += n
    return {"decades": [{"decade": d, "plays": dec[d], "examples": [e for e, _ in examples[d].most_common(3)]}
                        for d in sorted(dec)], "unknown": unknown}


def genres(s, pid, f):
    rows = s.execute(select(Play.artist, minutes).where(f.where(s, pid)).group_by(Play.artist)).all()
    gmap = _artist_genres(s, [a for a, _ in rows])
    primary, unknown = Counter(), 0
    for a, mins in rows:
        gs = gmap.get(a)
        if gs:
            primary[gs[0]] += mins
        else:
            unknown += mins
    return {"genres": [{"genre": g, "minutes": round(m)} for g, m in primary.most_common(20)],
            "unknown_minutes": round(unknown)}


def _track_stats(s, pid, f):
    return s.execute(select(Play.track, Play.artist, func.count(), func.sum(skip_expr), func.avg(Play.ms_played),
                            func.max(Play.ms_played), func.max(Play.uri))
                     .where(f.where(s, pid)).group_by(Play.track, Play.artist)).all()


def _playlist_index(s, pid):
    idx = defaultdict(set)
    for t, a, pl in s.execute(select(PlaylistTrack.track, PlaylistTrack.artist, PlaylistTrack.playlist)
                              .where(PlaylistTrack.profile_id == pid)):
        idx[(t.lower(), a.lower())].add(pl)
    return idx


def count_vs_love(s, pid, f):
    """Loved-but-rare: always finished, never skipped, few plays.  Played-not-loved: frequent and frequently skipped."""
    pls = _playlist_index(s, pid)
    loved, tolerated = [], []
    for t, a, n, sk, avg_ms, max_ms, uri in _track_stats(s, pid, f):
        completion = avg_ms / max_ms if max_ms else 0
        row = {"track": t, "artist": a, "plays": n, "skip_rate": round(sk / n, 2),
               "completion": round(completion, 2), "uri": uri, "playlists": sorted(pls.get((t.lower(), a.lower()), []))}
        if 2 <= n <= 6 and sk == 0 and completion >= 0.9:
            loved.append(row)
        elif n >= 10 and sk / n >= 0.4:
            tolerated.append(row)
    loved.sort(key=lambda r: (-len(r["playlists"]), -r["plays"]))
    tolerated.sort(key=lambda r: -r["skip_rate"] * r["plays"])
    return {"loved_rarely": loved[:30], "played_not_loved": tolerated[:30]}


REPEAT_GAP = timedelta(days=2)  # plays of one song this close together are one stretch
REPEAT_MIN = 8  # plays a stretch needs to count as being stuck on repeat


def repeats(s, pid, f, limit=40):
    """Songs you were stuck on: runs of one track where each play is within REPEAT_GAP of the last.

    A song can have several phases if you came back to it later. Biggest phases first."""
    rows = s.execute(select(Play.track, Play.artist, Play.played_at).where(f.where(s, pid))
                     .order_by(Play.artist, Play.track, Play.played_at))
    phases, run, key = [], [], None

    def close():
        if len(run) >= REPEAT_MIN:
            days = Counter(t.date() for t in run)
            peak_day, peak_plays = max(days.items(), key=lambda d: (d[1], d[0]))
            phases.append({"track": key[0], "artist": key[1], "plays": len(run),
                           "start": run[0].date().isoformat(), "end": run[-1].date().isoformat(),
                           "days": (run[-1].date() - run[0].date()).days + 1, "active_days": len(days),
                           "peak_day": peak_day.isoformat(), "peak_day_plays": peak_plays})

    for track, artist, at in rows:
        if (track, artist) != key or at - run[-1] > REPEAT_GAP:
            close()
            run, key = [], (track, artist)
        run.append(at)
    close()
    # Most plays first; a tighter stretch wins a tie.
    phases.sort(key=lambda p: (-p["plays"], p["days"]))
    return phases[:limit]


def skips(s, pid, f):
    pls = _playlist_index(s, pid)
    out = []
    for t, a, n, sk, _avg, _max, uri in _track_stats(s, pid, f):
        if n >= 5 and sk / n >= 0.5:
            out.append({"track": t, "artist": a, "attempts": n, "skips": sk, "skip_rate": round(sk / n, 2),
                        "uri": uri, "playlists": sorted(pls.get((t.lower(), a.lower()), []))})
    out.sort(key=lambda r: (-bool(r["playlists"]), -r["skips"]))
    return out[:60]


def dead_weight(s, pid, days=365):
    """Playlist tracks you haven't played in `days`."""
    end = last_played(s, pid)
    if not end:
        return []
    recent = {(t.lower(), a.lower()) for t, a in s.execute(
        select(Play.track, Play.artist).where(Play.profile_id == pid, Play.played_at >= end - timedelta(days=days))
        .distinct())}
    by_pl = defaultdict(list)
    for pl, t, a, uri in s.execute(select(PlaylistTrack.playlist, PlaylistTrack.track, PlaylistTrack.artist,
                                          PlaylistTrack.uri).where(PlaylistTrack.profile_id == pid)):
        if (t.lower(), a.lower()) not in recent:
            by_pl[pl].append({"track": t, "artist": a, "uri": uri})
    sizes = Counter(pl for (pl,) in s.execute(select(PlaylistTrack.playlist).where(PlaylistTrack.profile_id == pid)))
    return [{"playlist": pl, "size": sizes[pl], "dead": tracks} for pl, tracks in
            sorted(by_pl.items(), key=lambda kv: -len(kv[1]) / sizes[kv[0]])]


def ghost_playlist(s, pid, per_artist=3):
    out = []
    for g in ghosts(s, pid, Filters(), limit=15):
        for t, uri, n in s.execute(select(Play.track, func.max(Play.uri), func.count())
                                   .where(Play.profile_id == pid, Play.artist == g["artist"])
                                   .group_by(Play.track).order_by(func.count().desc()).limit(per_artist)):
            out.append({"track": t, "artist": g["artist"], "uri": uri, "plays": n})
    return out


def artist_vector(s, pid) -> dict[str, float]:
    rows = s.execute(select(Play.artist, minutes).where(Play.profile_id == pid).group_by(Play.artist)).all()
    total = sum(m for _, m in rows) or 1
    return {a: m / total for a, m in rows}


def compare(s, pid_a, pid_b):
    va, vb = artist_vector(s, pid_a), artist_vector(s, pid_b)
    dot = sum(va[a] * vb[a] for a in va.keys() & vb.keys())
    norm = math.sqrt(sum(v * v for v in va.values())) * math.sqrt(sum(v * v for v in vb.values()))
    shared = sorted(va.keys() & vb.keys(), key=lambda a: -(va[a] * vb[a]))
    first = lambda pid: dict(s.execute(select(Play.artist, func.min(Play.played_at))  # noqa: E731
                                       .where(Play.profile_id == pid).group_by(Play.artist)).all())
    fa, fb = first(pid_a), first(pid_b)
    intros = []
    for a in shared[:60]:
        gap = (fb[a] - fa[a]).days
        if abs(gap) >= 30:
            intros.append({"artist": a, "first_by": "a" if gap > 0 else "b", "days_ahead": abs(gap)})
    ga, gb = Counter(), Counter()
    gmap = _artist_genres(s, va.keys() | vb.keys())
    for vec, gc in ((va, ga), (vb, gb)):
        for a, w in vec.items():
            for g in gmap.get(a, [])[:1]:
                gc[g] += w
    return {"compatibility": round(100 * dot / norm) if norm else 0,
            "shared_count": len(shared), "only_a": len(va) - len(shared), "only_b": len(vb) - len(shared),
            "shared": [{"artist": a, "a_share": round(va[a] * 100, 1), "b_share": round(vb[a] * 100, 1)}
                       for a in shared[:20]],
            "intros": intros[:15],
            "genres_a": [g for g, _ in ga.most_common(6)], "genres_b": [g for g, _ in gb.most_common(6)]}


def local_scene(s, pid):
    tags = s.execute(select(LocalTag.id, LocalTag.artist, LocalTag.city).where(LocalTag.profile_id == pid)).all()
    counts = dict(s.execute(select(Play.artist, func.count()).where(
        Play.profile_id == pid, Play.artist.in_([t[1] for t in tags])).group_by(Play.artist)).all())
    return [{"id": i, "artist": a, "city": c, "plays": counts.get(a, 0)} for i, a, c in tags]


def _era_label(month: str) -> str:
    return f"{'early' if month[5:7] <= '06' else 'late'} {month[:4]}"


def rediscoveries(s, pid, months_gone=6, min_plays=5, per_artist=2, limit=40):
    """Tracks you loved (played a lot, rarely skipped) but haven't played in `months_gone` months.

    Each comes with the era it peaked in, so the mixtape can tell the story of when it mattered.
    """
    end = last_played(s, pid)
    if not end:
        return []
    cutoff = end - timedelta(days=30 * months_gone)
    rows = s.execute(select(Play.track, Play.artist, Play.month, func.count(), func.sum(skip_expr),
                            func.max(Play.played_at), func.max(Play.uri))
                     .where(Play.profile_id == pid).group_by(Play.track, Play.artist, Play.month)).all()
    tracks = {}
    for t, a, month, n, sk, last, uri in rows:
        r = tracks.setdefault((t, a), {"track": t, "artist": a, "plays": 0, "skips": 0, "last": last,
                                       "uri": uri, "peak": (0, month)})
        r["plays"] += n
        r["skips"] += sk or 0
        r["last"] = max(r["last"], last)
        r["uri"] = r["uri"] or uri
        r["peak"] = max(r["peak"], (n, month))
    genres = _artist_genres(s, {a for _, a in tracks})
    picks = []
    for r in tracks.values():
        if r["last"] >= cutoff or r["plays"] < min_plays:
            continue
        skip_rate = r["skips"] / r["plays"]
        if skip_rate > 0.3:
            continue
        # Love = plays you actually finished; a bit of weight for how long you've missed it.
        days_gone = (end - r["last"]).days
        score = r["plays"] * (1 - skip_rate) * (1 + min(days_gone, 730) / 730)
        peak_month = r["peak"][1]
        picks.append({"track": r["track"], "artist": r["artist"], "uri": r["uri"], "plays": r["plays"],
                      "skip_rate": round(skip_rate, 2), "days_gone": days_gone,
                      "last_played": r["last"].date().isoformat(), "peak_month": peak_month,
                      "era": _era_label(peak_month), "genre": (genres.get(r["artist"]) or [None])[0],
                      "score": round(score, 1)})
    picks.sort(key=lambda p: -p["score"])
    out, per = [], Counter()
    for p in picks:  # cap per artist so one ghost doesn't take over the tape
        if per[p["artist"]] < per_artist:
            per[p["artist"]] += 1
            out.append(p)
        if len(out) >= limit:
            break
    return out
