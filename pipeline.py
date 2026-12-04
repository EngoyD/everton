#!/usr/bin/env python3
"""
Everton goal pipeline: pull StatsBomb open data, extract every Everton goal,
build 3D trajectories, emit data/goals.json.

Data honesty: StatsBomb gives a MEASURED shot origin (x, y) and a MEASURED
end location (x, y, z) where the ball crossed the goal line. It does NOT give
ball speed, spin, or the flight path between those points. The curve between
the two measured endpoints is therefore MODELLED, not reconstructed. Every
record carries `trajectory_modelled: true` and the viewer states it.

Run:  python3 pipeline.py
"""

import http.client
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------------------
# CONFIG — all tunables in one place
# ---------------------------------------------------------------------------
CONFIG = {
    "base_url": "https://raw.githubusercontent.com/statsbomb/open-data/master/data",
    "team": "Everton",
    "raw_dir": Path("data/raw"),
    "out_path": Path("data/goals.json"),

    "max_retries": 4,
    "backoff_base_s": 2.0,
    "timeout_s": 45,

    # StatsBomb normalises every pitch to 120 x 80 units, which are nominal
    # yards. Keeping that frame makes the GOAL exactly right (8 yd wide,
    # 2.67 yd / 8 ft crossbar), which is where the eye goes. Converted to
    # metres for display.
    "yard_m": 0.9144,
    "pitch_x_units": 120.0,
    "pitch_y_units": 80.0,
    "goal_y_min": 36.0,
    "goal_y_max": 44.0,
    "crossbar_units": 2.67,

    # trajectory model
    "samples": 40,
    "ball_start_z_m": 0.15,          # ball sits just off the turf
    "bulge_per_m": 0.075,            # apex lift per metre of horizontal travel
    "bulge_min_m": 0.25,
    "bulge_max_m": 5.0,
    # techniques that loft the ball more than a driven shot
    "lofted_techniques": {"Lob", "Overhead Kick", "Backheel", "Diving Header"},
    "lofted_mult": 1.9,
    "header_mult": 1.35,
    "volley_mult": 1.15,
    "freekick_mult": 1.6,
    "penalty_mult": 0.45,            # penalties are driven, near-flat
    "coord_round": 3,
}

YARD_M = CONFIG["yard_m"]
PITCH_L_M = CONFIG["pitch_x_units"] * YARD_M     # 109.73 m
PITCH_W_M = CONFIG["pitch_y_units"] * YARD_M     # 73.15 m


# ---------------------------------------------------------------------------
# Fetch + cache
# ---------------------------------------------------------------------------
def fetch_json(url: str, cache_file: Path, cfg) -> dict:
    """GET json with retries, cached on disk. Never refetch a cached file."""
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text())
        except ValueError:          # JSONDecodeError subclasses ValueError
            print(f"[cache] {cache_file.name} corrupt; refetching", file=sys.stderr)

    last_err = None
    for attempt in range(cfg["max_retries"]):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "everton-goals/1.0"})
            with urllib.request.urlopen(req, timeout=cfg["timeout_s"]) as r:
                payload = json.loads(r.read().decode("utf-8"))
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.rename(cache_file)
            return payload
        except urllib.error.HTTPError as e:
            if e.code == 404:       # absent file: retrying cannot help
                raise RuntimeError(f"404 for {url}") from e
            last_err = e
        # OSError covers URLError/ConnectionReset/timeouts; ValueError covers
        # JSON and decode failures; HTTPException covers IncompleteRead.
        except (OSError, http.client.HTTPException, ValueError) as e:
            last_err = e
        if attempt < cfg["max_retries"] - 1:
            wait = cfg["backoff_base_s"] * (2 ** attempt)
            print(f"[fetch] {url} attempt {attempt + 1} failed: {last_err}; retry in {wait:.0f}s",
                  file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"Failed to fetch {url} after {cfg['max_retries']} attempts: {last_err}")


def find_everton_matches(cfg):
    """Every (competition, season, match) in the open data featuring Everton."""
    comps = fetch_json(f"{cfg['base_url']}/competitions.json",
                       cfg["raw_dir"] / "competitions.json", cfg)
    out = []
    seen = set()
    for c in comps:
        key = (c["competition_id"], c["season_id"])
        if key in seen:
            continue
        seen.add(key)
        try:
            matches = fetch_json(
                f"{cfg['base_url']}/matches/{key[0]}/{key[1]}.json",
                cfg["raw_dir"] / f"matches_{key[0]}_{key[1]}.json", cfg)
        except RuntimeError as e:
            # Skipping here would drop these matches from `scoreline_total` too,
            # hiding the loss from reconciliation. Fail loudly instead.
            raise RuntimeError(
                f"Season fetch failed for {c['competition_name']} {c['season_name']}: {e}. "
                "Refusing to emit a silently incomplete dataset.") from e
        for m in matches:
            h = m["home_team"]["home_team_name"]
            a = m["away_team"]["away_team_name"]
            if cfg["team"] in (h, a):
                out.append((c, m))
    return out


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------
def to_pitch_m(sb_x, sb_y, sb_z=0.0):
    """StatsBomb units -> metres, origin at pitch centre.
    +x toward the attacked goal, +y across the pitch, +z up.

    No mirroring: StatsBomb event coordinates are ALREADY attack-normalised,
    so every shot (home or away) runs toward x=120. Flipping away goals would
    send them to the wrong end.
    """
    return [round((sb_x - CONFIG["pitch_x_units"] / 2) * YARD_M, CONFIG["coord_round"]),
            round((CONFIG["pitch_y_units"] / 2 - sb_y) * YARD_M, CONFIG["coord_round"]),
            round((sb_z or 0.0) * YARD_M, CONFIG["coord_round"])]


def arc_multiplier(shot: dict) -> float:
    """How much the ball was lofted, from the categorical fields we DO have."""
    cfg = CONFIG
    tech = (shot.get("technique") or {}).get("name", "")
    body = (shot.get("body_part") or {}).get("name", "")
    stype = (shot.get("type") or {}).get("name", "")
    if stype == "Penalty":
        return cfg["penalty_mult"]
    m = 1.0
    if tech in cfg["lofted_techniques"]:
        m *= cfg["lofted_mult"]
    elif tech in ("Volley", "Half Volley"):
        m *= cfg["volley_mult"]
    if body == "Head":
        m *= cfg["header_mult"]
    if stype == "Free Kick":
        m *= cfg["freekick_mult"]
    return m


def build_trajectory(start_m, end_m, shot: dict, cfg):
    """Quadratic arc between two MEASURED endpoints.

    Horizontal path is a straight line (no spin data exists to curve it).
    Vertical path is a parabola through start height and the measured end
    height, with an apex scaled by distance and shot technique.
    """
    sx, sy, sz = start_m
    ex, ey, ez = end_m
    dist = math.hypot(ex - sx, ey - sy)
    bulge = min(max(dist * cfg["bulge_per_m"], cfg["bulge_min_m"]), cfg["bulge_max_m"])
    bulge *= arc_multiplier(shot)

    pts = []
    n = cfg["samples"]
    for i in range(n):
        t = i / (n - 1)
        x = sx + (ex - sx) * t
        y = sy + (ey - sy) * t
        # linear height interpolation + symmetric parabolic lift
        z = sz + (ez - sz) * t + bulge * 4 * t * (1 - t)
        pts.append([round(x, cfg["coord_round"]),
                    round(y, cfg["coord_round"]),
                    round(max(z, 0.0), cfg["coord_round"])])
    apex = max(p[2] for p in pts)
    return pts, round(dist, 2), round(apex, 2)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Match links
#
# There is no free, keyless way to resolve a per-goal video clip for these
# seasons, and there never will be: in 2015/16 UK near-live clip rights sat
# with the broadcasters and rights holders were barred from publishing
# highlights online before midnight, so no public per-match archive was ever
# built. TheSportsDB returns a null strVideo for every 2015/16 Premier League
# fixture. The Premier League's own archive now reaches back to 1992/93 but
# sits behind a sign-in and its video ids are not derivable from the page.
#
# So the links below are resolved once, here, and committed. Nothing is
# fetched at render time and nothing can rot silently.
#
#   opta  the Opta game id in premierleague.com/en/match/{id}. All 28 were
#         verified by fetching the page and checking the title names both
#         clubs, in the right order, in the right season: 0 mismatches.
#   bbc   the BBC Sport report id, parsed from the Wikipedia season article's
#         {{Football box collapsible}} templates. 26 of 28 — there is nothing
#         for 2003/04, whose article carries no report links at all.
#   clip  a hand-verified Everton YouTube upload, where one exists. Only three
#         do. These are NOT auto-matched: a strict scoreline-and-club filter
#         hits the wrong season often enough to be useless, because scorelines
#         repeat (EVERTON 3-1 CHELSEA is both 2015 and 2019). Each was checked
#         by eye and then by oembed. 1yP0Whs9R_M returns 401 from oembed, which
#         means embedding is disabled, not that the video is gone — we link out
#         rather than embed, so it is fine. Only a 400 is a dead id.
#
# Run `python3 pipeline.py --check-links` to re-validate every URL.
MATCH_LINKS = {
    "2003-08-16": (3080, None, None),
    "2004-01-07": (3901, None, None),
    "2015-08-08": (803170, "33744642", None),
    "2015-08-15": (803175, "33832170", "KhOGyNFaxuk"),
    "2015-09-12": (803204, "34160707", "1yP0Whs9R_M"),
    "2015-09-28": (803227, "34311167", "Bvvf-xerVhI"),
    "2015-10-04": (803233, "34372497", None),
    "2015-10-24": (803254, "34558443", None),
    "2015-11-01": (803270, "34630289", None),
    "2015-11-07": (803274, "34686366", None),
    "2015-11-21": (803283, "34818235", None),
    "2015-11-28": (803294, "34887539", None),
    "2015-12-07": (803304, "34960773", None),
    "2015-12-12": (803314, "35014112", None),
    "2015-12-19": (803325, "35078549", None),
    "2015-12-26": (803334, "35139941", None),
    "2015-12-28": (803349, "35148469", None),
    "2016-01-03": (803361, "35155491", None),
    "2016-01-16": (803374, "35270645", None),
    "2016-02-03": (803401, "35416325", None),
    "2016-02-06": (803404, "35447704", None),
    "2016-03-01": (803434, "35637723", None),
    "2016-03-05": (803451, "35675847", None),
    "2016-04-09": (803485, "35949298", None),
    "2016-04-16": (803496, "36003812", None),
    "2016-04-30": (803513, "36118581", None),
    "2016-05-07": (803524, "36176623", None),
    "2016-05-15": (803538, "36240381", None),
}

PL_MATCH = "https://www.premierleague.com/en/match/{}"
BBC_REPORT = "https://www.bbc.co.uk/sport/football/{}"
YT_WATCH = "https://www.youtube.com/watch?v={}"


def match_links(date):
    """(match-centre URL, BBC report URL or None, clip URL or None)."""
    row = MATCH_LINKS.get(date)
    if not row:
        return None, None, None
    opta, bbc, clip = row
    return (PL_MATCH.format(opta),
            BBC_REPORT.format(bbc) if bbc else None,
            YT_WATCH.format(clip) if clip else None)


def extract_goals(cfg):
    pairs = find_everton_matches(cfg)
    if not pairs:
        raise RuntimeError("No Everton matches found in StatsBomb open data — aborting.")
    print(f"Everton matches in open data: {len(pairs)}")

    goals, own_goals, missing_end, missing_z = [], [], [], []
    scoreline_total = 0

    for comp, m in sorted(pairs, key=lambda p: p[1]["match_date"]):
        mid = m["match_id"]
        home = m["home_team"]["home_team_name"]
        away = m["away_team"]["away_team_name"]
        is_home = home == cfg["team"]
        scoreline_total += m["home_score"] if is_home else m["away_score"]
        score = f'{m["home_score"]}-{m["away_score"]}'
        pl_url, bbc_url, clip_url = match_links(m["match_date"])

        try:
            events = fetch_json(f"{cfg['base_url']}/events/{mid}.json",
                                cfg["raw_dir"] / f"events_{mid}.json", cfg)
        except RuntimeError as e:
            print(f"[events] match {mid} FAILED: {e}", file=sys.stderr)
            continue

        # index assists: the pass whose id is referenced by the shot
        passes = {e["id"]: e for e in events if e["type"]["name"] == "Pass"}

        for e in events:
            tname = e["type"]["name"]

            # opponent own goals count for Everton but carry no shot data
            if tname == "Own Goal For" and e["team"]["name"] == cfg["team"]:
                own_goals.append({
                    "match_id": mid, "minute": e["minute"],
                    "date": m["match_date"],
                    "opponent": away if is_home else home,
                })
                continue

            if tname != "Shot" or e["team"]["name"] != cfg["team"]:
                continue
            if e.get("period") == 5:      # penalty shoot-out, not a match goal
                continue
            shot = e["shot"]
            if (shot.get("outcome") or {}).get("name") != "Goal":
                continue

            end = shot.get("end_location")
            if not end or len(end) < 2:
                missing_end.append(f"{m['match_date']} {e.get('player',{}).get('name')}")
                continue
            has_z = len(end) >= 3
            if not has_z:
                missing_z.append(f"{m['match_date']} {(e.get('player') or {}).get('name')}")
            sb_z = end[2] if has_z else 0.0

            start_m = to_pitch_m(e["location"][0], e["location"][1],
                                 cfg["ball_start_z_m"] / YARD_M)
            end_m = to_pitch_m(end[0], end[1], sb_z)
            pts, dist, apex = build_trajectory(start_m, end_m, shot, cfg)

            assist = None
            kp = shot.get("key_pass_id")
            if kp and kp in passes:
                assist = passes[kp].get("player", {}).get("name")

            freeze = []
            for f in (shot.get("freeze_frame") or []):
                fx, fy = f["location"][0], f["location"][1]
                p = to_pitch_m(fx, fy, 0.0)
                freeze.append({
                    "name": f.get("player", {}).get("name"),
                    "teammate": bool(f.get("teammate")),
                    "keeper": (f.get("position") or {}).get("name") == "Goalkeeper",
                    "x": p[0], "y": p[1],
                })

            if pl_url is None:
                raise RuntimeError(
                    f'Everton scored on {m["match_date"]} ({home} v {away}) but '
                    f'MATCH_LINKS has no row for that date. Add one (see the note '
                    f'above the table) rather than shipping a goal with no way to '
                    f'look it up.')

            goals.append({
                "id": f"{mid}-{e['id'][:8]}",
                "match_id": mid,
                "date": m["match_date"],
                "competition": comp["competition_name"],
                "season": comp["season_name"],
                "home_team": home,
                "away_team": away,
                "opponent": away if is_home else home,
                "venue": (m.get("stadium") or {}).get("name"),
                "is_home": is_home,
                "score": score,
                "pl_match_url": pl_url,
                "bbc_report_url": bbc_url,
                "clip_url": clip_url,
                "minute": e["minute"],
                "second": e.get("second", 0),
                "period": e.get("period"),
                "player": (e.get("player") or {}).get("name"),
                "assist": assist,
                "xg": round(shot.get("statsbomb_xg", 0.0), 4),
                "body_part": (shot.get("body_part") or {}).get("name"),
                "technique": (shot.get("technique") or {}).get("name"),
                "shot_type": (shot.get("type") or {}).get("name"),
                "play_pattern": (e.get("play_pattern") or {}).get("name"),
                "first_time": bool(shot.get("first_time")),
                "start": start_m,
                "end": end_m,
                "shot_distance_m": dist,
                "apex_m": apex,
                "end_height_m": end_m[2],
                "end_height_measured": has_z,
                "trajectory_modelled": True,
                "points": pts,
                "freeze_frame": freeze,
            })

    return goals, own_goals, missing_end, missing_z, scoreline_total


def main():
    cfg = CONFIG
    cfg["raw_dir"].mkdir(parents=True, exist_ok=True)

    goals, own_goals, missing_end, missing_z, scoreline_total = extract_goals(cfg)
    if not goals:
        raise RuntimeError("Zero Everton goals extracted — aborting (no synthetic fallback).")

    # ---- reconciliation against the official scorelines -------------------
    accounted = len(goals) + len(own_goals)
    print(f"\nGoals from scorelines:        {scoreline_total}")
    print(f"Shot events with outcome Goal: {len(goals)}")
    print(f"Opponent own goals:            {len(own_goals)}")
    print(f"Shots missing end_location:    {len(missing_end)}")
    for s in missing_end:
        print(f"  dropped: {s}")
    gap = scoreline_total - accounted
    if missing_z:
        print(f"Goals whose end_location carried no height: {len(missing_z)}")
        for s_ in missing_z:
            print(f"  no z: {s_}")
    if gap:
        raise RuntimeError(
            f"UNRECONCILED: {gap} goal(s) in the official scorelines have no matching "
            f"event. Refusing to write an incomplete goals.json.")
    print("Reconciliation: exact match against official scorelines.")

    heights = [g["end_height_m"] for g in goals]
    on_floor = sum(1 for h in heights if h < 0.3)
    print(f"\nMeasured end heights: min={min(heights):.2f} max={max(heights):.2f} "
          f"mean={sum(heights)/len(heights):.2f} m  ({on_floor} crossed the line along the turf)")
    print(f"xG range: {min(g['xg'] for g in goals):.3f} .. {max(g['xg'] for g in goals):.3f}")
    with_ff = sum(1 for g in goals if g["freeze_frame"])
    print(f"Goals with freeze-frame player positions: {with_ff}/{len(goals)}")

    seasons = sorted({g["season"] for g in goals})
    out = {
        "meta": {
            "team": cfg["team"],
            "source": "StatsBomb Open Data (CC BY-NC-SA 4.0)",
            "source_url": "https://github.com/statsbomb/open-data",
            "seasons": seasons,
            "goals_total": len(goals),
            "own_goals_for": len(own_goals),
            "scoreline_total": scoreline_total,
            "unreconciled": gap,
            "dropped_missing_end": len(missing_end),
            "missing_end_height": len(missing_z),
            "venues": sorted({g["venue"] for g in goals if g["venue"]}),
            "pitch_m": [round(PITCH_L_M, 2), round(PITCH_W_M, 2)],
            "goal_width_m": round((cfg["goal_y_max"] - cfg["goal_y_min"]) * YARD_M, 2),
            "goal_height_m": round(cfg["crossbar_units"] * YARD_M, 2),
            "coordinate_system": "metres; origin pitch centre; +x toward attacked goal; +z up",
            "trajectory_note": (
                "Shot origin and goal-line end point (including height) are MEASURED by "
                "StatsBomb. Ball speed, spin and the flight path between them are not "
                "recorded anywhere in public data, so the curve joining the two measured "
                "endpoints is modelled from shot distance and technique."
            ),
            "direction_note": (
                "StatsBomb coordinates are attack-normalised, so every goal (home or away) "
                "already runs toward the same end. No mirroring is applied."
            ),
        },
        "goals": goals,
        "own_goals": own_goals,
    }

    cfg["out_path"].parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg["out_path"].with_suffix(".tmp")
    tmp.write_text(json.dumps(out))
    tmp.rename(cfg["out_path"])
    size = cfg["out_path"].stat().st_size / 1e6
    print(f"\nWrote {cfg['out_path']} ({size:.2f} MB): {len(goals)} goals "
          f"across {len(seasons)} season(s)")



def url_or(why):
    return "" if not why else f"[{why}] "


def channel_base():
    """The YouTube channel-search base the viewer actually links to.

    Read out of goals.html rather than duplicated here, so the two cannot
    drift apart. That URL is the only video link for most goals, so a dead
    handle matters more than any single clip.
    """
    html = (Path(__file__).parent / "goals.html").read_text(encoding="utf-8")
    m = re.search(r"'(https://www\.youtube\.com/@[^/']+)/search", html)
    return m.group(1) if m else None


def season_label(date):
    """'2015-08-23' -> '2015/2016', matching premierleague.com page titles."""
    y, mo = int(date[:4]), int(date[5:7])
    return f"{y}/{y + 1}" if mo >= 7 else f"{y - 1}/{y}"


def check_links():
    """Re-validate every committed match link. Exit non-zero on a dead one."""

    def fetch(url):
        """(status, body) — body is '' on any non-200."""
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, ""
        # IncompleteRead is an HTTPException, not an OSError: a truncated body
        # would otherwise kill the whole run instead of flagging one link.
        except (OSError, http.client.HTTPException) as e:
            return f"network: {e}", ""

    def head(url):
        return fetch(url)[0]

    def match_ok(url, date):
        """premierleague.com answers 200 for ANY match id, serving a shell page
        with no <title>. Status alone can never fail, so check the title: it
        reads '<home> vs <away> Match Preview & Report | <season> | Premier
        League', which pins both the season and that Everton were playing."""
        code, body = fetch(url)
        if code in (429, 500, 502, 503, 504):
            time.sleep(20)                     # transient, not a dead id
            code, body = fetch(url)
        if code != 200:
            return code, (f"rate-limited or server error: HTTP {code}"
                          if code in (429, 500, 502, 503, 504) else f"HTTP {code}")
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        title = (m.group(1).strip() if m else "")
        if not title:
            return code, "no <title> — dead match id"
        want = season_label(date)
        if want not in title:
            return code, f"season {want} not in title: {title!r}"
        if "Everton" not in title:
            return code, f"Everton not in title: {title!r}"
        return code, None

    dead = []

    base = channel_base()
    if not base:
        dead.append(("-", "channel", "goals.html", "no channel URL found"))
    else:
        code = head(base)
        print(f"{'base':10} chan  {code} {base}")
        if code != 200:
            dead.append(("-", "channel", base, code))
    for date in sorted(MATCH_LINKS):
        pl_url, bbc_url, clip_url = match_links(date)
        code, why = match_ok(pl_url, date)
        print(f"{date} match {code} {url_or(why)}{pl_url}")
        if why:
            dead.append((date, "match", pl_url, why))
        time.sleep(3)              # premierleague.com starts 429ing below ~2s
        if bbc_url:
            code = head(bbc_url)
            print(f"{date} bbc   {code} {bbc_url}")
            if code != 200:
                dead.append((date, "bbc", bbc_url, code))
            time.sleep(3)
        if clip_url:
            vid = clip_url.rsplit("=", 1)[-1]
            code = head("https://www.youtube.com/oembed?url=https%3A//www.youtube.com"
                        f"/watch%3Fv%3D{vid}&format=json")
            print(f"{date} clip  {code} {clip_url}")
            # 401 means embedding is disabled, not that the video is gone, and
            # we link out rather than embed. Only 400 is a dead id.
            if code not in (200, 401):
                dead.append((date, "clip", clip_url, code))
            time.sleep(1)

    if dead:
        print(f"\n{len(dead)} DEAD LINK(S):", file=sys.stderr)
        for d in dead:
            print("  ", d, file=sys.stderr)
        sys.exit(1)
    print(f"\nAll links live across {len(MATCH_LINKS)} matches "
          f"(titles checked, channel base {base}).")


if __name__ == "__main__":
    if "--check-links" in sys.argv:
        check_links()
    else:
        main()
