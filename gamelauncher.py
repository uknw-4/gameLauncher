#!/usr/bin/env python3
"""
gameLauncher — ta ludothèque perso façon Backloggd, 100 % en local.

- Base de données SQLite (gamelauncher.db) : jeux, notes, statuts, sessions
- Jaquettes téléchargées et rangées dans le dossier covers/
- Scan des jeux installés (Steam, Epic) + import de ta bibliothèque Steam
- Chrono automatique : une session démarre quand un jeu installé tourne
- Recherche dans un catalogue de jeux (Steam sans clé, RAWG avec clé gratuite pour les consoles)

Lancer :  python gamelauncher.py   (ou double-clic sur gameLauncher.exe)
Uniquement la bibliothèque standard de Python ; psutil est utilisé s'il est installé.
"""
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import psutil  # optionnel, plus rapide pour lister les programmes lancés
except ImportError:
    psutil = None

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "gamelauncher.db"
COVERS = BASE / "covers"
INDEX_HTML = BASE / "index.html"
PORT = int(os.environ.get("GAMELAUNCHER_PORT", "8765"))
POLL_SECONDS = 15          # fréquence de vérification des jeux lancés
MIN_SESSION_MIN = 2        # une session plus courte est ignorée

STATUSES = ["backlog", "en_cours", "joue", "termine", "complete", "pause", "abandonne", "wishlist"]
PLATFORMS = ["PC", "PS5", "PS4", "Switch", "Xbox", "Mobile", "Rétro", "Autre"]

# Outils Steam qui ne sont pas des jeux
IGNORED_APPIDS = {228980, 1070560, 1391110, 1628350, 1493710, 961940, 1161040, 1580130,
                  2180100, 250820, 1826330, 1887720, 2348590}
IGNORED_NAME_RE = re.compile(r"(Redistributable|Proton|Steam Linux Runtime|Steamworks|SteamVR|"
                             r"Dedicated Server|\bSDK\b|Soundtrack)", re.I)

# ---------------------------------------------------------------- base de données

SCHEMA = """
CREATE TABLE IF NOT EXISTS games(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT NOT NULL,
  platform      TEXT NOT NULL DEFAULT 'PC',
  source        TEXT NOT NULL DEFAULT 'manuel',   -- steam, epic, manuel
  steam_appid   INTEGER,
  epic_id       TEXT,
  rawg_id       INTEGER,
  install_dir   TEXT,
  installed     INTEGER NOT NULL DEFAULT 0,
  status        TEXT NOT NULL DEFAULT 'backlog',
  rating        REAL,                              -- 0.5 à 5
  review        TEXT NOT NULL DEFAULT '',
  favorite      INTEGER NOT NULL DEFAULT 0,
  cover_url     TEXT,                              -- adresse d'origine
  cover_file    TEXT,                              -- fichier local dans covers/
  release_year  INTEGER,
  steam_minutes INTEGER NOT NULL DEFAULT 0,
  added_at      TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id  INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  start    TEXT NOT NULL,
  end      TEXT NOT NULL,
  minutes  INTEGER NOT NULL DEFAULT 0,
  source   TEXT NOT NULL DEFAULT 'manuel',          -- auto ou manuel
  note     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_game ON sessions(game_id);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS lists(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  ranked      INTEGER NOT NULL DEFAULT 0,          -- liste classée (1, 2, 3…)
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS achievements(
  game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  apiname     TEXT NOT NULL,
  name        TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  icon        TEXT,
  icon_gray   TEXT,
  hidden      INTEGER NOT NULL DEFAULT 0,
  achieved    INTEGER NOT NULL DEFAULT 0,
  unlock_time INTEGER,                              -- horodatage Unix
  percent     REAL,                                 -- % des joueurs qui l'ont
  PRIMARY KEY(game_id, apiname)
);
CREATE TABLE IF NOT EXISTS news(
  gid        TEXT PRIMARY KEY,
  appid      INTEGER NOT NULL,
  title      TEXT NOT NULL,
  url        TEXT NOT NULL,
  author     TEXT NOT NULL DEFAULT '',
  feedlabel  TEXT NOT NULL DEFAULT '',
  feedname   TEXT NOT NULL DEFAULT '',
  official   INTEGER NOT NULL DEFAULT 0,
  date       INTEGER NOT NULL,
  excerpt    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_news_app ON news(appid, date);
CREATE TABLE IF NOT EXISTS cards(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  rarity      TEXT NOT NULL,                        -- commune, rare, epique, legendaire
  obtained_at TEXT NOT NULL,
  source      TEXT NOT NULL DEFAULT 'booster'       -- booster ou fabrication
);
CREATE INDEX IF NOT EXISTS idx_cards_game ON cards(game_id, rarity);
CREATE TABLE IF NOT EXISTS card_defs(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id    INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,                         -- perso, boss, arme, lieu, ennemi, objet, succes, scene, jaquette
  name       TEXT NOT NULL,
  image_url  TEXT,
  image_file TEXT,
  rarity     TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  ord        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_defs_game ON card_defs(game_id);
CREATE TABLE IF NOT EXISTS list_items(
  list_id  INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
  game_id  INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  position INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(list_id, game_id)
);
"""

# colonnes ajoutées après coup (les anciennes bases sont mises à jour toutes seules)
MIGRATIONS = {"games": {"finished_at": "TEXT", "reviewed_at": "TEXT", "hero_file": "TEXT", "hero_url": "TEXT",
                        "ach_total": "INTEGER", "ach_unlocked": "INTEGER", "ach_synced_at": "TEXT",
                        "steam_2weeks": "INTEGER", "steam_last_played": "INTEGER", "steam_synced_at": "TEXT",
                        "ttb_main": "INTEGER", "ttb_extra": "INTEGER", "ttb_complete": "INTEGER",
                        "ttb_source": "TEXT", "ttb_id": "INTEGER", "ttb_checked_at": "TEXT",
                        "news_checked_at": "TEXT", "drops_claimed": "INTEGER",
                        "cards_built_at": "TEXT", "wiki_found": "TEXT", "wiki_url": "TEXT"},
              "cards": {"def_id": "INTEGER"},
              "achievements": {"source": "TEXT"}}


@contextmanager
def conn():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def now():
    return datetime.now().isoformat(timespec="seconds")


SYNC_LOCK = threading.RLock()   # un seul scan / une seule synchro à la fois (évite les doublons)
MERGE_FILL = ["rating", "review", "cover_file", "cover_url", "hero_file", "hero_url", "install_dir", "steam_appid",
              "epic_id", "rawg_id", "release_year", "finished_at", "reviewed_at", "ttb_main", "ttb_extra",
              "ttb_complete", "ttb_source", "ttb_id", "ttb_checked_at", "steam_2weeks", "steam_last_played",
              "steam_synced_at", "ach_synced_at"]


def dedupe_games():
    """Fusionne les jeux en double (même jeu Steam, ou même nom sur la même plateforme).
    Notes, critiques, sessions, succès et listes sont conservés sur la fiche gardée."""
    merged = 0
    with SYNC_LOCK, conn() as con:
        groups = [r["ids"] for r in con.execute(
            """SELECT GROUP_CONCAT(id) ids FROM games WHERE steam_appid IS NOT NULL
               GROUP BY platform, steam_appid HAVING COUNT(*) > 1""").fetchall()]
        groups += [r["ids"] for r in con.execute(
            """SELECT GROUP_CONCAT(id) ids FROM games GROUP BY platform, lower(trim(name))
               HAVING COUNT(*) > 1 AND COUNT(DISTINCT steam_appid) <= 1""").fetchall()]
        gone = set()
        for ids in groups:
            rows = [dict(r) for r in con.execute(
                f"""SELECT g.*, (SELECT COUNT(*) FROM sessions s WHERE s.game_id=g.id) ns,
                    (SELECT COUNT(*) FROM achievements a WHERE a.game_id=g.id AND a.achieved=1) na
                    FROM games g WHERE g.id IN ({",".join(str(int(i)) for i in ids.split(","))})""").fetchall()
                    if r["id"] not in gone]
            if len(rows) < 2:
                continue
            score = lambda g: (g["ns"] + g["na"] + (5 if g["rating"] else 0) + (5 if (g["review"] or "").strip() else 0)
                               + (3 if g["status"] != "backlog" else 0) + (2 if g["favorite"] else 0)
                               + (1 if g["cover_file"] else 0), -g["id"])
            rows.sort(key=score, reverse=True)
            keep, others = rows[0], rows[1:]
            for o in others:
                upd = {c: o[c] for c in MERGE_FILL if keep.get(c) in (None, "") and o.get(c) not in (None, "")}
                if keep["status"] == "backlog" and o["status"] != "backlog":
                    upd["status"] = o["status"]
                upd["steam_minutes"] = max(keep["steam_minutes"] or 0, o["steam_minutes"] or 0)
                upd["installed"] = max(keep["installed"] or 0, o["installed"] or 0)
                upd["favorite"] = max(keep["favorite"] or 0, o["favorite"] or 0)
                if "steam_appid" in upd:  # libère l'identifiant avant de le recopier
                    con.execute("UPDATE games SET steam_appid=NULL WHERE id=?", (o["id"],))
                con.execute(f"UPDATE games SET {', '.join(f'{k}=?' for k in upd)} WHERE id=?", (*upd.values(), keep["id"]))
                keep.update(upd)
                con.execute("UPDATE sessions SET game_id=? WHERE game_id=?", (keep["id"], o["id"]))
                con.execute("""UPDATE achievements SET achieved=1, unlock_time=COALESCE(unlock_time,
                               (SELECT unlock_time FROM achievements b WHERE b.game_id=? AND b.apiname=achievements.apiname))
                               WHERE game_id=? AND apiname IN (SELECT apiname FROM achievements WHERE game_id=? AND achieved=1)""",
                            (o["id"], keep["id"], o["id"]))
                con.execute("UPDATE OR IGNORE achievements SET game_id=? WHERE game_id=?", (keep["id"], o["id"]))
                con.execute("UPDATE OR IGNORE list_items SET game_id=? WHERE game_id=?", (keep["id"], o["id"]))
                for key in ("favorites",):
                    r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                    if r and r["value"]:
                        try:
                            fav = [keep["id"] if x == o["id"] else x for x in json.loads(r["value"])]
                            seen, fav2 = set(), []
                            for x in fav:
                                fav2.append(None if x in seen and x else x)
                                if x:
                                    seen.add(x)
                            con.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(fav2), key))
                        except ValueError:
                            pass
                con.execute("UPDATE settings SET value=? WHERE key='backdrop_game' AND value=?", (str(keep["id"]), str(o["id"])))
                con.execute("DELETE FROM games WHERE id=?", (o["id"],))  # le reste (succès en trop…) part en cascade
                for f in list(COVERS.glob(f"{o['id']}.*")) + list(COVERS.glob(f"{o['id']}_hero.*")):
                    if f.name not in (keep.get("cover_file"), keep.get("hero_file")):
                        f.unlink(missing_ok=True)
                gone.add(o["id"])
                merged += 1
        for gid in {r[0] for r in con.execute("SELECT DISTINCT game_id FROM achievements").fetchall()}:
            t, u = con.execute("SELECT COUNT(*), COALESCE(SUM(achieved),0) FROM achievements WHERE game_id=?", (gid,)).fetchone()
            con.execute("UPDATE games SET ach_total=?, ach_unlocked=? WHERE id=?", (t or None, u, gid))
    if merged:
        print(f"[{now()}] {merged} jeu(x) en double fusionné(s)")
    return {"merged": merged}


def init_db():
    COVERS.mkdir(exist_ok=True)
    old = BASE / "ludolog.db"  # ancienne version de l'appli : on garde tes données
    if old.exists() and not DB_PATH.exists():
        old.rename(DB_PATH)
    with conn() as con:
        con.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    dedupe_games()
    with conn() as con:  # empêche définitivement deux fiches pour le même jeu Steam
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_games_steam ON games(platform, steam_appid) "
                    "WHERE steam_appid IS NOT NULL")


def get_setting(key, default=""):
    with conn() as con:
        r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r and r["value"] is not None else default


def set_setting(key, value):
    with conn() as con:
        con.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def game_row(r):
    g = dict(r)
    g["cover"] = f"/covers/{g['cover_file']}" if g.get("cover_file") else None
    g["hero"] = f"/covers/{g['hero_file']}" if g.get("hero_file") else None
    return g


def list_games():
    with conn() as con:
        rows = con.execute("""
            SELECT g.*, COALESCE(SUM(s.minutes),0) AS tracked_minutes,
                   COALESCE(SUM(CASE WHEN s.start >= strftime('%Y-%m-%dT%H:%M:%S','now','localtime','-14 days') THEN s.minutes END),0) AS tracked_2w,
                   COUNT(s.id) AS session_count, MAX(s.start) AS last_played
            FROM games g LEFT JOIN sessions s ON s.game_id = g.id
            GROUP BY g.id ORDER BY g.name COLLATE NOCASE""").fetchall()
    return [game_row(r) for r in rows]


def get_game(gid):
    with conn() as con:
        r = con.execute("""
            SELECT g.*, COALESCE(SUM(s.minutes),0) AS tracked_minutes,
                   COUNT(s.id) AS session_count, MAX(s.start) AS last_played
            FROM games g LEFT JOIN sessions s ON s.game_id = g.id
            WHERE g.id=? GROUP BY g.id""", (gid,)).fetchone()
    return game_row(r) if r else None


# ---------------------------------------------------------------- réseau & jaquettes

def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "gameLauncher/1.0 (+local)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_json(url, timeout=15):
    return json.loads(http_get(url, timeout).decode("utf-8"))


def steam_cover_candidates(appid):
    return [
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900_2x.jpg",
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900.jpg",
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
    ]


def steam_hero_candidates(appid):
    return [
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/library_hero.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_hero.jpg",
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/page_bg_generated_v6b.jpg",
        f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/capsule_616x353.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
    ]


def download_image(urls):
    for url in urls:
        if not url:
            continue
        try:
            data = http_get(url, timeout=20)
        except Exception:
            continue
        if len(data) < 2000:
            continue
        ext = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".webp" if data[8:12] == b"WEBP" else ".jpg"
        return url, data, ext
    return None


def download_hero(gid, urls):
    """Grande affiche (bannière large) du jeu, enregistrée dans covers/<id>_hero.jpg."""
    got = download_image(urls)
    if not got:
        with conn() as con:
            con.execute("UPDATE games SET hero_url='none' WHERE id=? AND hero_file IS NULL", (gid,))
        return None
    url, data, ext = got
    for old in COVERS.glob(f"{gid}_hero.*"):
        old.unlink(missing_ok=True)
    name = f"{gid}_hero{ext}"
    (COVERS / name).write_bytes(data)
    with conn() as con:
        con.execute("UPDATE games SET hero_file=?, hero_url=?, updated_at=? WHERE id=?", (name, url, now(), gid))
    return name


def fetch_hero_for(gid):
    g = get_game(gid)
    if not g:
        return None
    urls = []
    if g.get("steam_appid"):
        urls += steam_hero_candidates(g["steam_appid"])
    if g.get("hero_url") and g["hero_url"] != "none":
        urls.insert(0, g["hero_url"])
    if not urls and get_setting("rawg_key"):
        try:
            res = [r for r in catalog_search(g["name"], g["platform"]) if r.get("heroes")]
            if res:
                urls += res[0]["heroes"]
        except Exception:
            pass
    if not urls and g.get("cover_url", "") and "steam" not in (g.get("cover_url") or "") and g["cover_url"] != "none":
        urls.append(g["cover_url"])  # image paysage RAWG
    return download_hero(gid, urls)


def download_cover(gid, urls):
    """Télécharge la première jaquette qui répond et l'enregistre dans covers/."""
    for url in urls:
        if not url:
            continue
        try:
            data = http_get(url, timeout=20)
        except Exception:
            continue
        if len(data) < 2000:  # image vide / erreur
            continue
        ext = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".webp" if data[8:12] == b"WEBP" else ".jpg"
        name = f"{gid}{ext}"
        for old in COVERS.glob(f"{gid}.*"):
            old.unlink(missing_ok=True)
        (COVERS / name).write_bytes(data)  # jaquette verticale
        with conn() as con:
            con.execute("UPDATE games SET cover_file=?, cover_url=?, updated_at=? WHERE id=?",
                        (name, url, now(), gid))
        return name
    return None


def fetch_cover_for(gid):
    g = get_game(gid)
    if not g:
        return None
    urls = []
    if g.get("cover_url") and not g.get("cover_file"):
        urls.append(g["cover_url"])
    if g.get("steam_appid"):
        urls += steam_cover_candidates(g["steam_appid"])
    if not urls:  # on cherche dans le catalogue par le nom
        try:
            res = catalog_search(g["name"], g["platform"])
            if res:
                best = res[0]
                if (best.get("steam_appid") and g["platform"] == "PC"
                        and best["name"].strip().lower() == g["name"].strip().lower()):
                    try:
                        with conn() as con:
                            con.execute("UPDATE games SET steam_appid=COALESCE(steam_appid,?) WHERE id=?",
                                        (best["steam_appid"], gid))
                    except sqlite3.IntegrityError:
                        pass  # ce jeu Steam est déjà dans la ludothèque
                urls += best.get("covers", [])
        except Exception:
            pass
    return download_cover(gid, urls)


class CoverQueue(threading.Thread):
    """Télécharge les jaquettes manquantes en arrière-plan."""
    daemon = True

    def __init__(self):
        super().__init__()
        self.event = threading.Event()
        self.pending = 0

    def run(self):
        while True:
            self.event.wait(60)
            self.event.clear()
            with conn() as con:
                ids = [r["id"] for r in con.execute(
                    "SELECT id FROM games WHERE cover_file IS NULL AND COALESCE(cover_url,'') != 'none' "
                    "ORDER BY id").fetchall()]
            self.pending = len(ids)
            for gid in ids:
                if not fetch_cover_for(gid):
                    with conn() as con:  # on ne réessaie pas en boucle
                        con.execute("UPDATE games SET cover_url='none' WHERE id=? AND cover_file IS NULL", (gid,))
                self.pending -= 1
            with conn() as con:
                ids = [r["id"] for r in con.execute(
                    "SELECT id FROM games WHERE hero_file IS NULL AND COALESCE(hero_url,'') != 'none' "
                    "ORDER BY id").fetchall()]
            self.pending += len(ids)
            for gid in ids:
                fetch_hero_for(gid)
                self.pending -= 1
            self.pending = 0


covers_worker = CoverQueue()


# ---------------------------------------------------------------- catalogue de jeux

def catalog_search(q, platform="PC"):
    """Cherche un jeu : RAWG si une clé est réglée (toutes plateformes), sinon le magasin Steam."""
    results = []
    key = get_setting("rawg_key")
    if key:
        try:
            url = "https://api.rawg.io/api/games?" + urllib.parse.urlencode(
                {"key": key, "search": q, "page_size": 12, "search_precise": "true"})
            for it in http_json(url).get("results", []):
                plats = [p["platform"]["name"] for p in (it.get("platforms") or [])]
                results.append({
                    "name": it["name"],
                    "rawg_id": it["id"],
                    "steam_appid": None,
                    "year": int(it["released"][:4]) if it.get("released") else None,
                    "platforms": plats,
                    "thumb": it.get("background_image"),
                    "covers": [it.get("background_image")] if it.get("background_image") else [],
                    "heroes": [it.get("background_image")] if it.get("background_image") else [],
                    "playtime": it.get("playtime") or None,
                    "source": "RAWG",
                })
        except Exception as e:
            print("RAWG indisponible :", e)
    try:
        url = "https://store.steampowered.com/api/storesearch/?" + urllib.parse.urlencode(
            {"term": q, "l": "french", "cc": "FR"})
        for it in http_json(url).get("items", [])[:10]:
            results.append({
                "name": it["name"],
                "rawg_id": None,
                "steam_appid": it["id"],
                "year": None,
                "platforms": ["PC (Steam)"],
                "thumb": steam_cover_candidates(it["id"])[1],
                "thumb_fallback": it.get("tiny_image"),
                "covers": steam_cover_candidates(it["id"]),
                "heroes": steam_hero_candidates(it["id"]),
                "source": "Steam",
            })
    except Exception as e:
        print("Recherche Steam indisponible :", e)
    # Sur PC on préfère Steam (jaquettes verticales), sur console RAWG
    if platform == "PC":
        results.sort(key=lambda r: 0 if r["source"] == "Steam" else 1)
    return results


# ---------------------------------------------------------------- scan du PC

def parse_vdf(text):
    """Lit le format texte de Steam (libraryfolders.vdf, appmanifest_*.acf)."""
    tokens = re.findall(r'"((?:\\.|[^"\\])*)"|([{}])', text)
    stack, key = [{}], None
    for s, brace in tokens:
        if brace == "{":
            d = {}
            stack[-1][key] = d
            stack.append(d)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        else:
            s = s.replace("\\\\", "\\").replace('\\"', '"')
            if key is None:
                key = s.lower()
            else:
                stack[-1][key] = s
                key = None
    return stack[0]


def steam_root():
    cands = []
    custom = get_setting("steam_path")
    if custom:
        cands.append(custom)
    if sys.platform == "win32":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam")
            cands.append(winreg.QueryValueEx(k, "SteamPath")[0])
        except OSError:
            pass
        cands += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
    elif sys.platform == "darwin":
        cands.append(os.path.expanduser("~/Library/Application Support/Steam"))
    else:
        cands += [os.path.expanduser("~/.steam/steam"), os.path.expanduser("~/.local/share/Steam")]
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "steamapps")):
            return os.path.normpath(c)
    return None


def read_text(path):
    with open(path, encoding="utf-8", errors="ignore") as f:
        return f.read()


def scan_steam():
    root = steam_root()
    if not root:
        return [], "Steam introuvable (règle son dossier dans Réglages si besoin)"
    libs = {root}
    lf = os.path.join(root, "steamapps", "libraryfolders.vdf")
    if os.path.isfile(lf):
        data = parse_vdf(read_text(lf))
        for v in data.get("libraryfolders", {}).values():
            if isinstance(v, dict) and v.get("path"):
                libs.add(os.path.normpath(v["path"]))
            elif isinstance(v, str) and os.path.isdir(v):
                libs.add(os.path.normpath(v))
    found = []
    for lib in libs:
        for acf in glob.glob(os.path.join(lib, "steamapps", "appmanifest_*.acf")):
            try:
                st = parse_vdf(read_text(acf)).get("appstate", {})
                appid = int(st.get("appid", 0) or 0)
            except Exception:
                continue
            name = st.get("name", "").strip()
            if not appid or not name or appid in IGNORED_APPIDS or IGNORED_NAME_RE.search(name):
                continue
            found.append({"name": name, "steam_appid": appid, "epic_id": None, "source": "steam",
                          "install_dir": os.path.join(lib, "steamapps", "common", st.get("installdir", ""))})
    return found, f"Steam : {len(found)} jeu(x) dans {len(libs)} bibliothèque(s)"


def scan_epic():
    folder = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                          "Epic", "EpicGamesLauncher", "Data", "Manifests")
    if not os.path.isdir(folder):
        return [], "Epic : non installé"
    found = []
    for f in glob.glob(os.path.join(folder, "*.item")):
        try:
            j = json.loads(read_text(f))
        except Exception:
            continue
        cats = j.get("AppCategories") or []
        if cats and "games" not in cats:
            continue
        if j.get("DisplayName") and j.get("InstallLocation"):
            found.append({"name": j["DisplayName"], "steam_appid": None, "epic_id": j.get("AppName"),
                          "source": "epic", "install_dir": j["InstallLocation"]})
    return found, f"Epic : {len(found)} jeu(x)"


# Battle.net : on ne garde que WoW Forever (sous-dossier _forever_ de World of Warcraft)
WOW_FOREVER_NAME = "World of Warcraft : Forever"


def wow_roots():
    roots = []
    if sys.platform != "win32":
        return roots
    import winreg

    def val(k, n):
        try:
            return str(winreg.QueryValueEx(k, n)[0] or "")
        except OSError:
            return ""

    for hive, path in [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                       (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                       (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]:
        try:
            k = winreg.OpenKey(hive, path)
        except OSError:
            continue
        for i in range(winreg.QueryInfoKey(k)[0]):
            try:
                sub = winreg.OpenKey(k, winreg.EnumKey(k, i))
            except OSError:
                continue
            if "world of warcraft" in val(sub, "DisplayName").lower():
                loc = val(sub, "InstallLocation").strip().strip('"')
                if loc:
                    roots.append(loc)
    for key in (r"SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft",
                r"SOFTWARE\Blizzard Entertainment\World of Warcraft"):
        try:
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key)
            p = val(k, "InstallPath")
            if p:
                roots.append(os.path.dirname(os.path.normpath(p)) if os.path.basename(os.path.normpath(p)).startswith("_") else p)
        except OSError:
            pass
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(var):
            roots.append(os.path.join(os.environ[var], "World of Warcraft"))
    for drive in "CDEFG":
        roots += [f"{drive}:\\World of Warcraft", f"{drive}:\\Games\\World of Warcraft", f"{drive}:\\Jeux\\World of Warcraft"]
    return roots


def scan_blizzard():
    custom = get_setting("wow_forever_path").strip().strip('"')
    cands = ([custom] if custom else []) + wow_roots()
    for root in cands:
        for folder in (os.path.join(root, "_forever_"), root):
            if os.path.isdir(folder) and (folder.rstrip("\\/").endswith("_forever_") or folder == custom) \
                    and glob.glob(os.path.join(folder, "*.exe")):
                return ([{"name": WOW_FOREVER_NAME, "steam_appid": None, "epic_id": None, "source": "blizzard",
                          "install_dir": os.path.normpath(folder)}], "WoW Forever : trouvé")
    return [], ("WoW Forever : introuvable (indique son dossier dans Réglages)" if sys.platform == "win32" else "")


def save_scanned(items):
    with SYNC_LOCK:
        return _save_scanned(items)


def _save_scanned(items):
    added = updated = 0
    t = now()
    with conn() as con:
        for it in items:
            row = None
            if it["steam_appid"]:
                row = con.execute("SELECT id FROM games WHERE platform='PC' AND steam_appid=?",
                                  (it["steam_appid"],)).fetchone()
            if not row and it["epic_id"]:
                row = con.execute("SELECT id FROM games WHERE platform='PC' AND epic_id=?",
                                  (it["epic_id"],)).fetchone()
            if not row:
                row = con.execute("SELECT id FROM games WHERE platform='PC' AND lower(name)=lower(?)",
                                  (it["name"],)).fetchone()
            if row:
                con.execute("""UPDATE games SET install_dir=?, installed=1,
                               steam_appid=COALESCE(steam_appid,?), epic_id=COALESCE(epic_id,?),
                               updated_at=? WHERE id=?""",
                            (it["install_dir"], it["steam_appid"], it["epic_id"], t, row["id"]))
                updated += 1
            else:
                con.execute("""INSERT INTO games(name,platform,source,steam_appid,epic_id,install_dir,
                               installed,status,added_at,updated_at) VALUES(?,?,?,?,?,?,1,'backlog',?,?)""",
                            (it["name"], "PC", it["source"], it["steam_appid"], it["epic_id"],
                             it["install_dir"], t, t))
                added += 1
        # les jeux désinstallés ne sont plus marqués « installé »
        for r in con.execute("SELECT id, install_dir FROM games WHERE install_dir IS NOT NULL").fetchall():
            con.execute("UPDATE games SET installed=? WHERE id=?",
                        (1 if r["install_dir"] and os.path.isdir(r["install_dir"]) else 0, r["id"]))
    covers_worker.event.set()
    queue_missing_ttb()
    queue_achievement_lists()
    queue_card_sets()
    return added, updated


def scan_pc():
    with SYNC_LOCK:
        return _scan_pc()


def _scan_pc():
    s_items, s_msg = scan_steam()
    b_items, b_msg = scan_blizzard()
    e_items, e_msg = scan_epic()
    added, updated = save_scanned(s_items + b_items + e_items)
    try:  # jeux Steam joués mais désinstallés + temps de jeu
        sync = steam_sync(use_api=False)
        added += sync["added"]
    except Exception as e:
        print("Synchro Steam locale :", e)
    details = [s_msg] + ([b_msg] if b_msg else []) + ([e_msg] if e_items else [])
    return {"added": added, "updated": updated, "details": details}


# ---------------------------------------------------------------- compte Steam

def resolve_steamid(key, sid):
    sid = sid.strip().rstrip("/")
    m = re.search(r"/profiles/(\d{17})", sid)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{17}", sid):
        return sid
    m = re.search(r"/id/([^/]+)", sid)
    vanity = m.group(1) if m else sid
    data = http_json("https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/?" +
                     urllib.parse.urlencode({"key": key, "vanityurl": vanity}))
    r = data.get("response", {})
    if r.get("success") != 1:
        raise ValueError("Profil Steam introuvable. Colle l'adresse de ton profil Steam.")
    return r["steamid"]


STEAM_ID64_BASE = 76561197960265728


def steam_local_playtime():
    """Lit le temps de jeu enregistré par Steam sur ce PC (userdata/*/config/localconfig.vdf).
    Marche sans clé API et inclut les jeux désinstallés."""
    root = steam_root()
    if not root:
        return {}
    files = glob.glob(os.path.join(root, "userdata", "*", "config", "localconfig.vdf"))
    if not files:
        return {}
    sid = get_setting("steam_id").strip()
    chosen = None
    if re.fullmatch(r"\d{17}", sid):
        acc = str(int(sid) - STEAM_ID64_BASE)
        chosen = next((f for f in files if os.path.basename(os.path.dirname(os.path.dirname(f))) == acc), None)
    chosen = chosen or max(files, key=os.path.getmtime)  # le compte utilisé le plus récemment
    try:
        data = parse_vdf(read_text(chosen))
    except Exception:
        return {}
    apps = (data.get("userlocalconfigstore", {}).get("software", {}).get("valve", {})
            .get("steam", {}).get("apps", {}))
    out = {}
    for appid, v in apps.items():
        if not appid.isdigit() or not isinstance(v, dict):
            continue
        mins, last = int(v.get("playtime", 0) or 0), int(v.get("lastplayed", 0) or 0)
        if mins or last:
            out[int(appid)] = {"minutes": mins, "two_weeks": int(v.get("playtime2wks", 0) or 0),
                               "last_played": last, "name": None}
    return out


def steam_api_owned():
    key, sid = get_setting("steam_api_key").strip(), get_setting("steam_id").strip()
    if not key or not sid:
        return None
    if not re.fullmatch(r"\d{17}", sid):
        sid = resolve_steamid(key, sid)
        set_setting("steam_id", sid)
    data = http_json("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?" +
                     urllib.parse.urlencode({"key": key, "steamid": sid, "include_appinfo": 1,
                                             "include_played_free_games": 1, "format": "json"}), 30)
    games = data.get("response", {}).get("games", [])
    if not games:
        raise ValueError("Aucun jeu reçu : mets « Détails du jeu » en Public dans la confidentialité "
                         "de ton profil Steam, puis réessaie.")
    return {g["appid"]: {"minutes": g.get("playtime_forever", 0), "two_weeks": g.get("playtime_2weeks", 0),
                         "last_played": g.get("rtime_last_played", 0), "name": g.get("name")} for g in games}


def steam_app_name(appid):
    try:
        d = http_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=french&filters=basic", 15)
        info = d.get(str(appid), {})
        if info.get("success") and info["data"].get("type") in ("game", "dlc", "demo", "mod"):
            return info["data"]["name"] if info["data"]["type"] == "game" else None
    except Exception:
        pass
    return None


def steam_sync(use_api=True):
    with SYNC_LOCK:
        return _steam_sync(use_api)


def _steam_sync(use_api=True):
    """Met à jour le temps de jeu Steam de chaque jeu (installé ou non) et crée une session « Steam »
    pour le temps joué pendant que gameLauncher était fermé."""
    merged = steam_local_playtime()
    api_error = None
    owned = None
    if use_api:
        try:
            owned = steam_api_owned()
        except Exception as e:
            api_error = str(e)
    for appid, v in (owned or {}).items():
        m = merged.setdefault(appid, {"minutes": 0, "two_weeks": 0, "last_played": 0, "name": None})
        m["minutes"] = max(m["minutes"], v["minutes"])
        m["two_weeks"] = max(m["two_weeks"], v["two_weeks"])
        m["last_played"] = max(m["last_played"], v["last_played"])
        m["name"] = v["name"]
        m["owned"] = True
    added = updated = offline = 0
    t = now()
    with conn() as con:
        known = {r["steam_appid"]: r for r in con.execute(
            "SELECT * FROM games WHERE platform='PC' AND steam_appid IS NOT NULL").fetchall()}
    for appid, v in merged.items():
        if appid in IGNORED_APPIDS:
            continue
        row = known.get(appid)
        if not row:
            name = v.get("name") or steam_app_name(appid)
            if not name or IGNORED_NAME_RE.search(name):
                continue
            with conn() as con:
                if con.execute("SELECT 1 FROM games WHERE platform='PC' AND steam_appid=?", (appid,)).fetchone():
                    continue
                con.execute("""INSERT INTO games(name,platform,source,steam_appid,status,steam_minutes,steam_2weeks,
                               steam_last_played,steam_synced_at,added_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            (name, "PC", "steam", appid, "joue" if v["minutes"] > 0 else "backlog", v["minutes"],
                             v["two_weeks"], v["last_played"] or None, t, t, t))
            added += 1
            continue
        old, new = row["steam_minutes"] or 0, v["minutes"]
        with conn() as con:
            if row["steam_synced_at"] and new - old >= MIN_SESSION_MIN:
                tracked = con.execute("""SELECT COALESCE(SUM(minutes),0) FROM sessions WHERE game_id=?
                                         AND source='auto' AND end >= ?""",
                                      (row["id"], row["steam_synced_at"])).fetchone()[0]
                missing = (new - old) - tracked
                if missing >= MIN_SESSION_MIN:
                    end_dt = datetime.fromtimestamp(v["last_played"]) if v["last_played"] else datetime.now()
                    start_dt = end_dt - timedelta(minutes=missing)
                    con.execute("""INSERT INTO sessions(game_id,start,end,minutes,source,note)
                                   VALUES(?,?,?,?,'steam',?)""",
                                (row["id"], start_dt.isoformat(timespec="seconds"), end_dt.isoformat(timespec="seconds"),
                                 missing, "Temps enregistré par Steam pendant que gameLauncher était fermé"))
                    offline += 1
            con.execute("""UPDATE games SET steam_minutes=MAX(steam_minutes,?), steam_2weeks=?,
                           steam_last_played=?, steam_synced_at=?,
                           status=CASE WHEN status='backlog' AND ?>0 THEN 'joue' ELSE status END WHERE id=?""",
                        (new, v["two_weeks"], v["last_played"] or row["steam_last_played"], t, new, row["id"]))
        updated += 1
    set_setting("steam_last_sync", t)
    covers_worker.event.set()
    if owned and ach_auto():
        ach_worker.add_all()
    queue_achievement_lists()
    return {"added": added, "updated": updated, "total": len(merged), "offline_sessions": offline,
            "api_error": api_error, "used_api": owned is not None}


def steam_import():
    if not get_setting("steam_api_key").strip() or not get_setting("steam_id").strip():
        raise ValueError("Renseigne ta clé API Steam et ton profil Steam dans Réglages.")
    r = steam_sync()
    if r["api_error"]:
        raise ValueError(r["api_error"])
    return r


class SteamSync(threading.Thread):
    """Toutes les 30 minutes : temps de jeu Steam, jeux non installés, sessions faites appli fermée."""
    daemon = True

    def run(self):
        time.sleep(5)
        while True:
            try:
                r = steam_sync()
                if r["added"] or r["offline_sessions"]:
                    print(f"Steam : {r['added']} jeu(x) ajouté(s), {r['offline_sessions']} session(s) récupérée(s)")
            except Exception as e:
                print("Synchro Steam :", e)
            time.sleep(1800)


# ---------------------------------------------------------------- succès Steam

def steam_creds():
    key, sid = get_setting("steam_api_key").strip(), get_setting("steam_id").strip()
    if not key or not sid:
        raise ValueError("Connecte ton compte Steam dans Réglages pour voir tes succès.")
    if not re.fullmatch(r"\d{17}", sid):
        sid = resolve_steamid(key, sid)
        set_setting("steam_id", sid)
    return key, sid


def sync_achievements(gid):
    """Récupère la liste des succès d'un jeu Steam, ceux que tu as débloqués et leur rareté."""
    g = get_game(gid)
    if not g or not g.get("steam_appid"):
        raise ValueError("Ce jeu n'est pas lié à Steam.")
    key, sid = steam_creds()
    appid = g["steam_appid"]
    api = "https://api.steampowered.com"
    schema = http_json(f"{api}/ISteamUserStats/GetSchemaForGame/v2/?" +
                       urllib.parse.urlencode({"key": key, "appid": appid, "l": "french"}), 20)
    defs = ((schema.get("game") or {}).get("availableGameStats") or {}).get("achievements") or []
    mine, owned = {}, True
    if defs:
        try:
            pdata = http_json(f"{api}/ISteamUserStats/GetPlayerAchievements/v1/?" +
                              urllib.parse.urlencode({"key": key, "steamid": sid, "appid": appid}), 20)
            for a in (pdata.get("playerstats") or {}).get("achievements") or []:
                mine[a["apiname"]] = a
        except urllib.error.HTTPError:
            owned = False  # jeu pas possédé sur ce compte, ou profil privé
        pct = {}
        try:
            gp = http_json(f"{api}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid={appid}", 20)
            pct = {a["name"]: float(a["percent"]) for a in (gp.get("achievementpercentages") or {}).get("achievements") or []}
        except Exception:
            pass
    unlocked = 0
    with conn() as con:
        manual = {r["name"]: r for r in con.execute(
            "SELECT name, achieved, unlock_time FROM achievements WHERE game_id=? AND source='steam_page'", (gid,)).fetchall()}
        con.execute("DELETE FROM achievements WHERE game_id=? AND COALESCE(source,'') != 'custom'", (gid,))
        if not owned:  # jeu pas sur ce compte : on garde les cases cochées à la main
            for d in defs:
                old = manual.get(d.get("displayName") or d["name"])
                if old and old["achieved"]:
                    mine[d["name"]] = {"achieved": 1, "unlocktime": old["unlock_time"]}
        for d in defs:
            m = mine.get(d["name"], {})
            got = 1 if m.get("achieved") else 0
            unlocked += got
            con.execute("""INSERT INTO achievements(game_id,apiname,name,description,icon,icon_gray,hidden,
                           achieved,unlock_time,percent,source) VALUES(?,?,?,?,?,?,?,?,?,?,'steam_api')""",
                        (gid, d["name"], d.get("displayName") or d["name"], d.get("description") or "",
                         d.get("icon"), d.get("icongray"), int(d.get("hidden") or 0), got,
                         m.get("unlocktime") or None, pct.get(d["name"])))
        con.execute("UPDATE games SET ach_synced_at=? WHERE id=?", (now(), gid))
    recount_achievements(gid)
    return {"total": len(defs), "unlocked": unlocked, "owned": owned}


def recount_achievements(gid):
    with conn() as con:
        t, u = con.execute("SELECT COUNT(*), COALESCE(SUM(achieved),0) FROM achievements WHERE game_id=?",
                           (gid,)).fetchone()
        con.execute("UPDATE games SET ach_total=?, ach_unlocked=? WHERE id=?", (t or None, u, gid))


def scrape_steam_achievements(gid):
    """Liste des succès depuis la page publique de Steam (aucune clé API). Tu coches ceux que tu as."""
    g = get_game(gid)
    if not g or not g.get("steam_appid"):
        raise ValueError("Ce jeu n'est pas lié à Steam : ajoute tes propres succès.")
    html = http_get(f"https://steamcommunity.com/stats/{g['steam_appid']}/achievements/?l=french", 20).decode("utf-8", "ignore")
    rows = []
    for chunk in html.split('class="achieveRow')[1:]:
        img = re.search(r'<img[^>]+src="([^"]+)"', chunk)
        pct = re.search(r'achievePercent">\s*([\d.,]+)\s*%', chunk)
        h3 = re.search(r"<h3>(.*?)</h3>", chunk, re.S)
        h5 = re.search(r"<h5>(.*?)</h5>", chunk, re.S)
        if not h3:
            continue
        clean = lambda x: re.sub(r"<[^>]+>", "", __import__("html").unescape(x)).strip()
        rows.append({"name": clean(h3.group(1)), "description": clean(h5.group(1)) if h5 else "",
                     "icon": img.group(1) if img else None,
                     "percent": float(pct.group(1).replace(",", ".")) if pct else None})
    if not rows:
        raise ValueError("Aucun succès trouvé pour ce jeu sur Steam.")
    with conn() as con:
        mine = {r["name"]: r for r in con.execute(
            "SELECT name, achieved, unlock_time FROM achievements WHERE game_id=?", (gid,)).fetchall()}
        con.execute("DELETE FROM achievements WHERE game_id=? AND COALESCE(source,'') != 'custom'", (gid,))
        for i, r in enumerate(rows):
            old = mine.get(r["name"])
            con.execute("""INSERT OR REPLACE INTO achievements(game_id,apiname,name,description,icon,icon_gray,hidden,
                           achieved,unlock_time,percent,source) VALUES(?,?,?,?,?,?,0,?,?,?,'steam_page')""",
                        (gid, f"page:{i}:{r['name']}", r["name"], r["description"], r["icon"], r["icon"],
                         old["achieved"] if old else 0, old["unlock_time"] if old else None, r["percent"]))
        con.execute("UPDATE games SET ach_synced_at=? WHERE id=?", (now(), gid))
    recount_achievements(gid)
    return {"total": len(rows)}


def ach_auto():
    """Cocher les succès automatiquement avec le compte Steam ? (désactivé par défaut : tu coches toi-même)"""
    return get_setting("ach_auto", "0") == "1" and bool(get_setting("steam_api_key") and get_setting("steam_id"))


def queue_achievement_lists():
    """Récupère en arrière-plan la liste des succès de tous les jeux Steam (sans rien cocher)."""
    with conn() as con:
        ids = [r["id"] for r in con.execute(
            """SELECT id FROM games WHERE platform='PC' AND steam_appid IS NOT NULL AND ach_synced_at IS NULL
               ORDER BY CASE status WHEN 'en_cours' THEN 0 WHEN 'joue' THEN 1 WHEN 'termine' THEN 2 ELSE 3 END,
               steam_minutes DESC""").fetchall()]
    ach_list_worker.add(ids)
    return {"queued": len(ids)}


def _scrape_quiet(gid):
    try:
        scrape_steam_achievements(gid)
    except ValueError:
        with conn() as con:  # jeu sans succès : on ne réessaie pas à chaque démarrage
            con.execute("UPDATE games SET ach_synced_at=? WHERE id=?", (now(), gid))


def load_achievements(gid):
    """Par défaut : liste publique de Steam, tu coches toi-même.
    Option : cocher automatiquement avec ton compte Steam (Réglages)."""
    g = get_game(gid) or {}
    if ach_auto() and g.get("steam_appid"):
        try:
            r = sync_achievements(gid)
            if r["owned"]:
                return r
        except Exception as e:
            print("Succès (API) :", e)
    return scrape_steam_achievements(gid)


def toggle_achievement(gid, b):
    key, on = b.get("apiname"), 1 if b.get("achieved") else 0
    with conn() as con:
        con.execute("UPDATE achievements SET achieved=?, unlock_time=? WHERE game_id=? AND apiname=?",
                    (on, int(time.time()) if on else None, gid, key))
    recount_achievements(gid)
    return game_achievements(gid)


def add_custom_achievement(gid, b):
    name = (b.get("name") or "").strip()
    if not name:
        raise ValueError("Donne un nom au succès.")
    with conn() as con:
        con.execute("""INSERT INTO achievements(game_id,apiname,name,description,achieved,source)
                       VALUES(?,?,?,?,0,'custom')""",
                    (gid, f"custom:{int(time.time()*1000)}", name, (b.get("description") or "").strip()))
    recount_achievements(gid)
    return game_achievements(gid)


def delete_custom_achievement(gid, b):
    with conn() as con:
        con.execute("DELETE FROM achievements WHERE game_id=? AND apiname=? AND source='custom'", (gid, b.get("apiname")))
    recount_achievements(gid)
    return game_achievements(gid)


def game_achievements(gid):
    with conn() as con:
        rows = [dict(r) for r in con.execute(
            """SELECT * FROM achievements WHERE game_id=?
               ORDER BY achieved DESC, unlock_time DESC, percent DESC""", (gid,)).fetchall()]
    g = get_game(gid) or {}
    return {"items": rows, "total": g.get("ach_total"), "unlocked": g.get("ach_unlocked"),
            "synced_at": g.get("ach_synced_at"), "steam": bool(g.get("steam_appid")),
            "api": ach_auto()}


class AchievementSync(threading.Thread):
    """Synchronise les succès de tous tes jeux Steam en arrière-plan."""
    daemon = True

    def __init__(self):
        super().__init__()
        self.queue, self.lock, self.event = [], threading.Lock(), threading.Event()
        self.done = self.total = 0

    def add(self, ids):
        with self.lock:
            new = [i for i in ids if i not in self.queue]
            self.queue += new
            self.total += len(new)
        self.event.set()

    def add_all(self):
        with conn() as con:
            ids = [r["id"] for r in con.execute(
                """SELECT id FROM games WHERE platform='PC' AND steam_appid IS NOT NULL
                   AND (source='steam' OR steam_minutes > 0 OR installed=1)
                   ORDER BY steam_minutes DESC""").fetchall()]
        self.add(ids)
        return {"queued": len(ids)}

    def pending(self):
        return len(self.queue)

    def run(self):
        while True:
            self.event.wait()
            while True:
                with self.lock:
                    if not self.queue:
                        self.event.clear()
                        self.done = self.total = 0
                        break
                    gid = self.queue[0]
                try:
                    sync_achievements(gid)
                except Exception as e:
                    print("Succès :", gid, e)
                with self.lock:
                    if self.queue and self.queue[0] == gid:
                        self.queue.pop(0)
                    self.done += 1
                time.sleep(0.3)


ach_worker = AchievementSync()


# ---------------------------------------------------------------- actualités des jeux (Steam News)
# On ne garde que le titre, la date, la source, un court extrait et le lien vers l'article d'origine.

NEWS_TTL_HOURS = 3
NEWS_EXCERPT = 240


def clean_excerpt(text):
    import html as _html
    t = re.sub(r"\{STEAM_CLAN_IMAGE\}\S*|\{STEAM_[A-Z_]+\}\S*", " ", text or "")
    t = re.sub(r"\[img[^\]]*\].*?\[/img\]", " ", t, flags=re.S | re.I)
    t = re.sub(r"\[/?[a-z0-9*]+(=[^\]]*)?\]", " ", t, flags=re.I)  # BBCode
    t = re.sub(r"<[^>]+>", " ", t)                                    # HTML
    t = _html.unescape(t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return (t[:NEWS_EXCERPT].rsplit(" ", 1)[0] + "…") if len(t) > NEWS_EXCERPT else t


def fetch_news(appid):
    data = http_json("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?" + urllib.parse.urlencode(
        {"appid": appid, "count": 12, "maxlength": 600, "format": "json"}), 20)
    items = (data.get("appnews") or {}).get("newsitems") or []
    with conn() as con:
        for it in items:
            official = 1 if it.get("feed_type") == 1 or it.get("feedname") in ("steam_community_announcements", "steam_updates") else 0
            con.execute("""INSERT OR REPLACE INTO news(gid,appid,title,url,author,feedlabel,feedname,official,date,excerpt)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (str(it["gid"]), appid, (it.get("title") or "").strip(), it.get("url") or "",
                         (it.get("author") or "").strip(), it.get("feedlabel") or "", it.get("feedname") or "",
                         official, int(it.get("date") or 0), clean_excerpt(it.get("contents"))))
        con.execute("UPDATE games SET news_checked_at=? WHERE platform='PC' AND steam_appid=?", (now(), appid))
    return len(items)


def news_stale(g):
    return not g.get("news_checked_at") or g["news_checked_at"] < (datetime.now() - timedelta(hours=NEWS_TTL_HOURS)).isoformat()


def news_games(limit=40):
    """Les jeux dont on suit l'actualité : en cours, joués récemment, installés, favoris."""
    rank = {"en_cours": 0, "joue": 1, "pause": 2, "backlog": 3, "termine": 4, "complete": 5, "wishlist": 3, "abandonne": 9}
    games = [g for g in list_games() if g["platform"] == "PC" and g.get("steam_appid") and g["status"] != "abandonne"]
    games.sort(key=lambda g: (0 if g["favorite"] else 1, rank.get(g["status"], 5), -(g.get("steam_last_played") or 0),
                              0 if g["installed"] else 1))
    return games[:limit]


def news_feed(game_id=None, kind="all", limit=80):
    q = """SELECT n.*, g.id AS game_id, g.name AS game, g.cover_file, g.hero_file FROM news n
           JOIN games g ON g.steam_appid=n.appid AND g.platform='PC' WHERE 1=1"""
    args = []
    if game_id:
        q += " AND g.id=?"; args.append(int(game_id))
    if kind == "official":
        q += " AND n.official=1"
    elif kind == "press":
        q += " AND n.official=0"
    q += " ORDER BY n.date DESC LIMIT ?"; args.append(int(limit))
    with conn() as con:
        rows = [dict(r) for r in con.execute(q, args).fetchall()]
    for r in rows:
        r["cover"] = f"/covers/{r['cover_file']}" if r.get("cover_file") else None
        r["hero"] = f"/covers/{r['hero_file']}" if r.get("hero_file") else None
    seen = int(get_setting("news_seen", "0") or 0)
    return {"items": rows, "seen": seen, "unread": sum(1 for r in rows if r["date"] > seen and r["official"])}


def game_news(gid):
    g = get_game(gid)
    if g and g.get("steam_appid") and news_stale(g):
        try:
            fetch_news(g["steam_appid"])
        except Exception as e:
            print("Actus :", e)
    return news_feed(game_id=gid, limit=30)


class NewsSync(threading.Thread):
    """Met à jour les actus de tes jeux suivis toutes les 3 heures."""
    daemon = True

    def run(self):
        time.sleep(20)
        while True:
            for g in news_games():
                if news_stale(g):
                    try:
                        fetch_news(g["steam_appid"])
                    except Exception as e:
                        print("Actus :", g["name"], e)
                    time.sleep(1.2)
            with conn() as con:  # on garde 6 mois d'actus
                con.execute("DELETE FROM news WHERE date < ?", (int(time.time()) - 183 * 86400,))
            time.sleep(NEWS_TTL_HOURS * 3600)


def refresh_news_now():
    n = 0
    for g in news_games(25):
        try:
            n += fetch_news(g["steam_appid"])
        except Exception as e:
            print("Actus :", e)
    return {"fetched": n}


# ---------------------------------------------------------------- durée pour finir (HowLongToBeat)

_hltb_install_tried = False


def hltb_module():
    """Bibliothèque howlongtobeatpy (installée automatiquement la première fois)."""
    global _hltb_install_tried
    try:
        from howlongtobeatpy import HowLongToBeat
        return HowLongToBeat
    except ImportError:
        if _hltb_install_tried:
            return None
        _hltb_install_tried = True
        py = Path(sys.executable)
        if py.name.lower() == "pythonw.exe":
            py = py.with_name("python.exe")
        print("Installation de howlongtobeatpy…")
        subprocess.run([str(py), "-m", "pip", "install", "--user", "--quiet", "howlongtobeatpy"],
                       capture_output=True, timeout=300, creationflags=0x08000000 if sys.platform == "win32" else 0)
        import importlib, site
        try:
            site.addsitedir(site.getusersitepackages())
        except Exception:
            pass
        importlib.invalidate_caches()
        try:
            from howlongtobeatpy import HowLongToBeat
            return HowLongToBeat
        except ImportError:
            return None


def norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower().replace("&", "and")).strip()


def fetch_time_to_beat(gid):
    g = get_game(gid)
    if not g:
        return None
    main = extra = complete = hid = None
    source = None
    H = hltb_module()
    if H:
        try:
            res = H(0.3).search(re.sub(r"[™®©]", "", g["name"]), similarity_case_sensitive=False) or []
            res.sort(key=lambda e: (norm_title(e.game_name) == norm_title(g["name"]), e.similarity), reverse=True)
            if res:
                e = res[0]
                to_min = lambda h: int(round(float(h) * 60)) if h and float(h) > 0 else None
                main, extra, complete = to_min(e.main_story), to_min(e.main_extra), to_min(e.completionist)
                hid, source = int(e.game_id), "HowLongToBeat"
        except Exception as e:
            print("HowLongToBeat :", e)
    if not main and get_setting("rawg_key"):
        try:
            for r in catalog_search(g["name"], g["platform"]):
                if r["source"] == "RAWG" and norm_title(r["name"]) == norm_title(g["name"]) and r.get("playtime"):
                    main, source = r["playtime"] * 60, "RAWG (moyenne des joueurs)"
                    break
        except Exception:
            pass
    with conn() as con:
        if main or extra or complete:
            con.execute("""UPDATE games SET ttb_main=?, ttb_extra=?, ttb_complete=?, ttb_source=?, ttb_id=?,
                           ttb_checked_at=? WHERE id=? AND COALESCE(ttb_source,'') != 'manuel'""",
                        (main, extra, complete, source, hid, now(), gid))
        else:
            con.execute("UPDATE games SET ttb_checked_at=? WHERE id=?", (now(), gid))
    return get_game(gid)


class JobQueue(threading.Thread):
    """File de tâches en arrière-plan (une à la fois)."""
    daemon = True

    def __init__(self, fn, pause=0.5):
        super().__init__()
        self.fn, self.pause = fn, pause
        self.queue, self.lock, self.event = [], threading.Lock(), threading.Event()

    def add(self, ids):
        with self.lock:
            self.queue += [i for i in ids if i not in self.queue]
        self.event.set()

    def run(self):
        while True:
            self.event.wait()
            with self.lock:
                if not self.queue:
                    self.event.clear()
                    continue
                gid = self.queue.pop(0)
            try:
                self.fn(gid)
            except Exception as e:
                print("Tâche :", e)
            time.sleep(self.pause)


ttb_worker = JobQueue(fetch_time_to_beat, pause=1.0)
ach_list_worker = JobQueue(lambda gid: _scrape_quiet(gid), pause=1.5)


def queue_missing_ttb():
    with conn() as con:
        ids = [r["id"] for r in con.execute(
            """SELECT id FROM games WHERE ttb_checked_at IS NULL AND status != 'wishlist'
               ORDER BY CASE status WHEN 'en_cours' THEN 0 WHEN 'backlog' THEN 1 ELSE 2 END, id""").fetchall()]
    ttb_worker.add(ids)
    return {"queued": len(ids)}


def set_time_to_beat(gid, b):
    mins = lambda v: int(round(float(v) * 60)) if v not in (None, "") and float(v) > 0 else None
    with conn() as con:
        con.execute("""UPDATE games SET ttb_main=?, ttb_extra=?, ttb_complete=?, ttb_source='manuel', ttb_checked_at=?
                       WHERE id=?""", (mins(b.get("main")), mins(b.get("extra")), mins(b.get("complete")), now(), gid))
    return get_game(gid)


# ---------------------------------------------------------------- chrono automatique

def running_exe_paths():
    paths = set()
    if psutil:
        for p in psutil.process_iter(["exe"]):
            try:
                e = p.info.get("exe")
            except Exception:
                continue
            if e:
                paths.add(os.path.normcase(os.path.normpath(e)))
    elif sys.platform == "win32":
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-Process | Where-Object {$_.Path} | Select-Object -ExpandProperty Path"],
                capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout
            paths = {os.path.normcase(os.path.normpath(l.strip())) for l in out.splitlines() if l.strip()}
        except Exception:
            pass
    else:
        for exe in glob.glob("/proc/[0-9]*/exe"):
            try:
                paths.add(os.path.normcase(os.readlink(exe)))
            except OSError:
                pass
    return paths


class Watcher(threading.Thread):
    daemon = True

    def __init__(self):
        super().__init__()
        self.active = {}   # game_id -> {"sid":…, "start": datetime, "name":…}
        self.lock = threading.Lock()

    def run(self):
        with conn() as con:  # nettoyage des sessions trop courtes laissées par un arrêt brutal
            con.execute("DELETE FROM sessions WHERE source='auto' AND minutes < ?", (MIN_SESSION_MIN,))
        while True:
            try:
                self.tick()
            except Exception as e:
                print("Chrono : erreur", e)
            time.sleep(POLL_SECONDS)

    def tick(self):
        with conn() as con:
            games = con.execute("""SELECT id, name, install_dir, status FROM games
                                   WHERE platform='PC' AND installed=1
                                   AND COALESCE(install_dir,'') != ''""").fetchall()
        exes = running_exe_paths() if games else set()
        running = {}
        for g in games:
            d = os.path.normcase(os.path.normpath(g["install_dir"])) + os.sep
            if any(p.startswith(d) for p in exes):
                running[g["id"]] = g
        t = datetime.now()
        ts = t.isoformat(timespec="seconds")
        with self.lock, conn() as con:
            for gid, g in running.items():
                if gid not in self.active:
                    cur = con.execute("INSERT INTO sessions(game_id,start,end,minutes,source) "
                                      "VALUES(?,?,?,0,'auto')", (gid, ts, ts))
                    self.active[gid] = {"sid": cur.lastrowid, "start": t, "name": g["name"]}
                    if g["status"] in ("backlog", "wishlist"):
                        con.execute("UPDATE games SET status='en_cours' WHERE id=?", (gid,))
                    print(f"▶ Session démarrée : {g['name']}")
            for gid in list(self.active):
                a = self.active[gid]
                mins = int((t - a["start"]).total_seconds() // 60)
                con.execute("UPDATE sessions SET end=?, minutes=? WHERE id=?", (ts, mins, a["sid"]))
                if gid not in running:
                    if mins < MIN_SESSION_MIN:
                        con.execute("DELETE FROM sessions WHERE id=?", (a["sid"],))
                    print(f"■ Session terminée : {a['name']} ({mins} min)")
                    del self.active[gid]
                    threading.Thread(target=grant_drops, daemon=True).start()
                    if ach_auto():  # succès débloqués pendant la session
                        r = con.execute("SELECT steam_appid FROM games WHERE id=?", (gid,)).fetchone()
                        if r and r["steam_appid"]:
                            ach_worker.add([gid])

    def live(self):
        with self.lock:
            t = datetime.now()
            return [{"game_id": gid, "name": a["name"], "start": a["start"].isoformat(timespec="seconds"),
                     "minutes": int((t - a["start"]).total_seconds() // 60)} for gid, a in self.active.items()]


watcher = Watcher()


# ---------------------------------------------------------------- accueil (hub) et lancement des jeux

def find_game_exe(folder):
    """Devine l'exécutable principal d'un dossier de jeu (le plus gros .exe, hors outils)."""
    if not folder or not os.path.isdir(folder):
        return None
    skip = re.compile(r"unins|setup|crash|report|redist|vc_?redist|dxsetup|launcher_helper|ue4prereq|helper|update", re.I)
    exes = []
    for root, dirs, files in os.walk(folder):
        if root[len(folder):].count(os.sep) > 2:
            dirs[:] = []
            continue
        for f in files:
            if f.lower().endswith(".exe") and not skip.search(f):
                p = os.path.join(root, f)
                try:
                    exes.append((os.path.getsize(p), p))
                except OSError:
                    pass
    return max(exes)[1] if exes else None


def launch_game(gid):
    g = get_game(gid)
    if not g:
        raise ValueError("Jeu introuvable")
    if g["platform"] != "PC":
        raise ValueError(f"Ce jeu est sur {g['platform']} : lance-le sur ta console !")
    # jeux Steam : c'est Steam qui lance (et installe si besoin) ; sinon l'exécutable du dossier du jeu
    if g.get("steam_appid"):
        target = f"steam://rungameid/{g['steam_appid']}"
    else:
        target = find_game_exe(g.get("install_dir"))
    if not target:
        raise ValueError("Je ne sais pas comment lancer ce jeu : indique son dossier dans la fiche > Infos.")
    if sys.platform == "win32":
        if target.startswith("steam://"):
            os.startfile(target)
        else:
            subprocess.Popen([target], cwd=os.path.dirname(target), creationflags=0x00000008)  # DETACHED_PROCESS
    else:
        subprocess.Popen(["xdg-open" if sys.platform != "darwin" else "open", target])
    print(f"▶ Lancement : {g['name']}")
    return {"ok": True, "target": "Steam" if target.startswith("steam://") else os.path.basename(target)}


def hub():
    nowdt = datetime.now()
    monday = (nowdt - timedelta(days=nowdt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = monday.isoformat(timespec="seconds")
    since7 = (nowdt - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    games = list_games()
    by_id = {g["id"]: g for g in games}
    with conn() as con:
        q = lambda sql, *a: con.execute(sql, a).fetchall()
        one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
        week_min = one("SELECT COALESCE(SUM(minutes),0) FROM sessions WHERE start >= ?", week_start)
        week_sessions = one("SELECT COUNT(*) FROM sessions WHERE start >= ?", week_start)
        week_ach = one("SELECT COUNT(*) FROM achievements WHERE achieved=1 AND unlock_time >= ?", int(monday.timestamp()))
        days = []
        for i in range(7):
            d = since7 + timedelta(days=i)
            m = one("SELECT COALESCE(SUM(minutes),0) FROM sessions WHERE substr(start,1,10)=?", d.strftime("%Y-%m-%d"))
            days.append({"date": d.strftime("%Y-%m-%d"), "minutes": m})
        recent_sessions = [dict(r) for r in q("""SELECT s.game_id, MAX(s.end) AS last FROM sessions s
                                                 GROUP BY s.game_id ORDER BY last DESC LIMIT 12""")]
    # dernier jeu joué (sessions ou Steam)
    def last_of(g):
        a = g.get("last_played") or ""
        b = datetime.fromtimestamp(g["steam_last_played"]).isoformat(timespec="seconds") if g.get("steam_last_played") else ""
        return max(a, b)
    played = sorted([g for g in games if last_of(g)], key=last_of, reverse=True)
    resume = played[0] if played else next((g for g in games if g["status"] == "en_cours"), None)
    two_weeks = sum(max(g.get("tracked_2w") or 0, g.get("steam_2weeks") or 0) for g in games)
    playing = [g for g in games if g["status"] == "en_cours" and (not resume or g["id"] != resume["id"])]
    playing.sort(key=last_of, reverse=True)
    backlog_short = sorted([g for g in games if g["status"] == "backlog" and g.get("ttb_main")],
                           key=lambda g: g["ttb_main"])[:6]
    almost = sorted([g for g in games if g.get("ach_total") and 0 < (g.get("ach_unlocked") or 0) < g["ach_total"]],
                    key=lambda g: (g["ach_unlocked"] or 0) / g["ach_total"], reverse=True)[:5]
    forgotten = sorted([g for g in games if g["status"] in ("en_cours", "pause") and last_of(g)
                        and last_of(g) < (nowdt - timedelta(days=30)).isoformat()], key=last_of)[:4]
    added = sorted(games, key=lambda g: g["added_at"], reverse=True)[:8]
    installed_unplayed = [g for g in games if g["installed"] and not last_of(g) and not (g.get("steam_minutes") or 0)][:6]
    return {
        "username": get_setting("username", "Joueur"), "avatar": avatar_url(),
        "resume": resume, "resume_last": last_of(resume) if resume else None,
        "week": {"minutes": week_min, "sessions": week_sessions, "achievements": week_ach, "two_weeks": two_weeks,
                 "days": days},
        "playing": playing[:8], "played": played[:12], "backlog_short": backlog_short, "almost": almost,
        "forgotten": forgotten, "added": added, "installed_unplayed": installed_unplayed,
        "news": news_feed(kind="official", limit=4),
        "boosters": (lambda st: st["available"] + st["game_packs_total"])(cards_counts()),
        "counts": {"games": len(games), "backlog": sum(1 for g in games if g["status"] == "backlog"),
                   "installed": sum(1 for g in games if g["installed"])},
    }


# ---------------------------------------------------------------- mini-jeu : cartes et boosters

import random as _random
RNG = _random.SystemRandom()
RARITIES = ["commune", "rare", "epique", "legendaire"]
RARITY_ODDS = [("commune", 60), ("rare", 27), ("epique", 10), ("legendaire", 3)]
DUST_VALUE = {"commune": 5, "rare": 20, "epique": 80, "legendaire": 300}
CRAFT_COST = {"commune": 40, "rare": 100, "epique": 400, "legendaire": 1600}
PACK_SIZE = 5
WELCOME_BOOSTERS = 3


DROP_EVERY_MIN = 60   # une carte du jeu par heure jouée…


def drops_for(minutes):
    """…les 2 premières vite (1 h, 2 h), puis une de plus toutes les 4 h : plus tu joues, plus tu débloques."""
    h = int(minutes or 0) // DROP_EVERY_MIN
    return min(h, 2 + max(0, h - 2) // 4)


def next_drop_in(minutes):
    cur = drops_for(minutes)
    h = int(minutes or 0) // DROP_EVERY_MIN
    while drops_for((h + 1) * DROP_EVERY_MIN) <= cur:
        h += 1
    return (h + 1) * DROP_EVERY_MIN - int(minutes or 0)


def game_minutes(g):
    return max(g.get("tracked_minutes") or 0, g.get("steam_minutes") or 0)


GAME_PACK_SIZE = 3


def game_boosters():
    try:
        return {int(k): v for k, v in json.loads(get_setting("game_boosters", "{}") or "{}").items() if v > 0}
    except ValueError:
        return {}


def grant_drops():
    """Comme sur Steam : jouer à un jeu fait tomber des boosters de CE jeu."""
    new = {}
    with SYNC_LOCK:
        packs = game_boosters()
        with conn() as con:
            for g in [g for g in list_games() if g["status"] != "wishlist"]:
                due = drops_for(game_minutes(g)) - (g.get("drops_claimed") or 0)
                if due > 0:
                    packs[g["id"]] = packs.get(g["id"], 0) + due
                    new[g["id"]] = due
                    con.execute("UPDATE games SET drops_claimed=? WHERE id=?", (drops_for(game_minutes(g)), g["id"]))
        if new:
            set_setting("game_boosters", json.dumps({str(k): v for k, v in packs.items()}))
            unseen = json.loads(get_setting("drops_unseen", "[]") or "[]")
            if not isinstance(unseen, list) or (unseen and not isinstance(unseen[0], int)):
                unseen = []
            set_setting("drops_unseen", json.dumps(sorted(set(unseen) | set(new))))
    return new


def booster_sources():
    """D'où viennent tes boosters (tout est recalculé à partir de ta façon de jouer)."""
    p = profile()
    c = p["counts"]
    with conn() as con:
        session_min = con.execute("SELECT COALESCE(SUM(minutes),0) FROM sessions").fetchone()[0]
    badges = sum(1 for b in p["badges"] if b["got"] and b["family"] not in CARD_FAMILIES)
    days = json.loads(get_setting("daily_claims", "[]") or "[]")
    return [
        {"id": "welcome", "label": "Cadeau de bienvenue", "icon": "🎉", "count": WELCOME_BOOSTERS, "hint": ""},
        {"id": "hours", "label": "1 booster toutes les 2 h de jeu", "icon": "⏱️", "count": session_min // 120,
         "hint": f"{fmtmin(120 - session_min % 120)} de jeu avant le prochain", "progress": round(100 * (session_min % 120) / 120)},
        {"id": "sets", "label": "1 booster par set complété", "icon": "📒", "count": c["sets"], "hint": ""},
        {"id": "finished", "label": "1 booster par jeu terminé", "icon": "🏁", "count": c["finished"], "hint": ""},
        {"id": "ach", "label": "1 booster tous les 10 succès", "icon": "🏆", "count": c["achievements"] // 10,
         "hint": f"encore {10 - c['achievements'] % 10} succès"},
        {"id": "badges", "label": "1 booster par badge gagné", "icon": "🎖️", "count": badges, "hint": ""},
        {"id": "daily", "label": "Bonus quotidien", "icon": "📅", "count": len(days), "hint": ""},
    ]


def fmtmin(m):
    m = int(m)
    return f"{m // 60} h {m % 60:02d}" if m >= 60 else f"{m} min"


# ---------------------------------------------------------------- sets de cartes par jeu (wikis des jeux)
# Chaque jeu a son set : personnages, boss, armes, lieux, ennemis, objets… pris sur le wiki communautaire du jeu
# (Fandom ou wiki.gg). Sans wiki : captures d'écran Steam et succès. Plus une carte « collector » (la jaquette).

KIND_LABEL = {"perso": "Personnage", "boss": "Boss", "arme": "Arme", "lieu": "Lieu", "ennemi": "Ennemi",
              "objet": "Objet", "succes": "Succès", "scene": "Paysage", "jaquette": "Collector",
              "couverture": "Jaquette", "affiche": "Affiche", "doree": "Édition dorée"}
WIKI_CATEGORIES = [
    ("perso", ["Characters", "Playable characters", "Playable Characters", "Main characters", "NPCs", "Companions", "Heroes"], 5),
    ("boss", ["Bosses", "Boss", "Boss enemies", "Bosses and Mini-Bosses"], 3),
    ("arme", ["Weapons", "Swords", "Guns", "Firearms", "Melee weapons"], 3),
    ("lieu", ["Locations", "Areas", "Regions", "Maps", "Levels", "Zones", "Biomes", "Worlds", "Places"], 3),
    ("ennemi", ["Enemies", "Monsters", "Creatures"], 2),
    ("objet", ["Items", "Equipment", "Charms", "Vehicles", "Artifacts", "Armor"], 2),
]
RARITY_PLAN = {"boss": ["legendaire", "epique", "epique"], "perso": ["epique", "rare", "rare", "commune", "commune"],
               "arme": ["rare", "commune", "commune"], "lieu": ["rare", "commune", "commune"],
               "ennemi": ["commune", "commune"], "objet": ["rare", "commune"]}
WIKI_OVERRIDES = {"world of warcraft": "https://warcraft.wiki.gg", "wow": "https://warcraft.wiki.gg"}
CARDS_DIR = COVERS / "cards"
WIKI_SKIP = re.compile(r"^(List of|Category:|Template:)|/|\(disambiguation\)", re.I)


def wiki_api(base, params, timeout=20):
    p = {**params, "format": "json", "formatversion": "2"}
    return http_json(base.rstrip("/") + "/api.php?" + urllib.parse.urlencode(p), timeout)


BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def http_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "fr,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def name_variants(name):
    """« Baldur's Gate 3 » → baldursgate3, baldurs-gate-3, baldursgate, bg3…"""
    clean = re.sub(r"[™®©]", "", name).strip()
    main = re.split(r"\s*[:–—]\s+|\s+-\s+", clean)[0]
    roman = {" ii": " 2", " iii": " 3", " iv": " 4", " v": " 5"}
    out = []
    for n in (clean, main, re.sub(r"^the\s+", "", main, flags=re.I)):
        low = n.lower().replace("&", "and").replace("'", "").replace("’", "")
        for k, v in roman.items():
            if low.endswith(k):
                low = low[: -len(k)] + v
        no_num = re.sub(r"\s*\d+$", "", low)
        words = re.findall(r"[a-z0-9]+", low)
        for v in (low, no_num):
            out += [re.sub(r"[^a-z0-9]", "", v), re.sub(r"[^a-z0-9]+", "-", v).strip("-")]
        if len(words) > 2:  # sigles : wow, gta5, bg3…
            out.append("".join(w[0] if not w.isdigit() else w for w in words))
            out.append("".join(w[0] if not w.isdigit() else w for w in words if w not in ("of", "the", "and", "a")))
    seen, res = set(), []
    for s in out:
        if s and len(s) >= 2 and s not in seen:
            seen.add(s)
            res.append(s)
    return res


def mw_base(url):
    """Trouve l'adresse de l'API MediaWiki d'un site (…/api.php ou …/w/api.php)."""
    m = re.match(r"(https?://[^/]+)(/[a-z]{2}(?:-[a-z]+)?)?(?=/|$)", url)
    if not m:
        return None
    host, lang = m.group(1), m.group(2) or ""
    for base in ([host + lang] if lang else []) + [host, host + "/w", host + "/wiki"]:
        try:
            d = wiki_api(base, {"action": "query", "meta": "siteinfo", "siprop": "general"}, 10)
            site = (d.get("query") or {}).get("general") or {}
            if site.get("sitename"):
                return base, site
        except Exception:
            continue
    return None


def search_wiki_hosts(g):
    """Recherche : moteur commun de Fandom, puis recherche web « nom du jeu wiki »."""
    name = re.sub(r"[™®©]", "", g["name"]).strip()
    hosts = []

    def add(h):
        h = h.rstrip("/")
        if h not in hosts and not re.search(r"//(community|www|auth|services|static|ucp|about)\.", h):
            hosts.append(h)

    try:
        html = http_text("https://community.fandom.com/wiki/Special:Search?" + urllib.parse.urlencode(
            {"query": name, "scope": "cross-wiki", "navigationSearch": "true"}), 20)
        counts = {}
        for h in re.findall(r"https://([a-z0-9-]+)\.fandom\.com(/[a-z]{2}(?:-[a-z]+)?)?/wiki/", html):
            k = f"https://{h[0]}.fandom.com{h[1] or ''}"
            counts[k] = counts.get(k, 0) + 1
        for k, _ in sorted(counts.items(), key=lambda x: -x[1])[:5]:
            add(k)
    except Exception as e:
        print("Recherche Fandom :", e)
    for q in (f"{name} wiki", f"{name} wiki characters"):
        try:
            html = urllib.parse.unquote(http_text("https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q}), 20))
        except Exception as e:
            print("Recherche web :", e)
            continue
        for h in re.findall(r"https?://((?:[a-z0-9-]+\.)+(?:fandom\.com|wiki\.gg|wikia\.com))", html):
            add("https://" + h.replace("wikia.com", "fandom.com"))
        for h in re.findall(r"https?://((?:[a-z0-9-]+\.)*[a-z0-9-]*wiki[a-z0-9-]*\.(?:com|org|net|gg|fr|io))/", html):
            if not re.search(r"wikipedia|wikimedia|wikidata|wikihow|wiktionary|wikiwand|duckduckgo", h):
                add("https://" + h)
        if len(hosts) >= 6:
            break
    return hosts[:10]


GENERIC_WORDS = {"the", "and", "edition", "remastered", "definitive", "game", "world", "legend", "legends", "tales",
                 "story", "saga", "simulator", "online", "ultimate", "collection", "deluxe", "complete", "chronicles",
                 "forever", "remake", "new", "super", "battle", "war", "wars", "age", "life", "dark", "last", "final"}


def site_matches(g, site, base):
    words = [w for w in re.findall(r"[a-z0-9]+", g["name"].lower().replace("'", "")) if len(w) > 3 and w not in GENERIC_WORDS]
    hay = ((site.get("sitename") or "") + " " + base + " " + (site.get("mainpage") or "")).lower().replace(" ", "").replace("-", "")
    if any(w in hay for w in words) or any(len(v) > 4 and v.replace("-", "") in hay for v in name_variants(g["name"])[:4]):
        return True
    sub = re.sub(r"^https?://", "", base).split(".")[0].lower()  # gta.fandom.com ↔ « gta5 », bg3.wiki ↔ « bg3 »
    variants = name_variants(g["name"])
    return len(sub) >= 3 and (sub in variants or sub in {re.sub(r"\d+$", "", v) for v in variants if len(v) >= 4})


def find_wiki(g):
    """Cherche le wiki du jeu par tous les moyens, et vérifie qu'il parle bien de ce jeu."""
    custom = (g.get("wiki_url") or "").strip().rstrip("/")
    if custom:
        r = mw_base(custom if custom.startswith("http") else "https://" + custom)
        if r:
            return r[0], r[1].get("sitename") or r[0]
    tried = set()
    low = g["name"].lower()
    guesses = [v for k, v in WIKI_OVERRIDES.items() if low.startswith(k)]
    for slug in name_variants(g["name"])[:8]:
        guesses += [f"https://{slug}.wiki.gg", f"https://{slug}.fandom.com"]
    for stage in (guesses, None):
        for base in (stage if stage is not None else search_wiki_hosts(g)):
            if base in tried:
                continue
            tried.add(base)
            r = mw_base(base)
            if r and site_matches(g, r[1], r[0]):
                return r[0], r[1].get("sitename") or r[0]
    return None, None


# repère les catégories utiles, quel que soit leur nom exact (anglais ou français)
KIND_PATTERNS = [
    ("boss", re.compile(r"^(bosse?s?|boss fights?|boss enemies|mini-?bosses|bosses and .*|.*\bbosses)$", re.I)),
    ("perso", re.compile(r"^((playable |main |non-playable |major |minor |recurring )?characters?|npcs?|personnages?( jouables)?|companions?|heroes|héros|protagonists|villagers|villageois|residents|citizens|cast|people|survivors|champions|agents|operators|.*\b(characters|npcs))$", re.I)),
    ("arme", re.compile(r"^(weapons?|armes?|guns?|firearms|swords?|melee weapons|ranged weapons|.*\bweapons)$", re.I)),
    ("lieu", re.compile(r"^(locations?|areas?|regions?|maps?|levels?|zones?|biomes?|worlds?|places?|lieux|cartes|chapters?|chapitres|stages?|dungeons?|donjons|cities|towns|villes|planets?|planètes|islands?|.*\b(locations|areas|maps|dungeons))$", re.I)),
    ("ennemi", re.compile(r"^(enemies|ennemis|monsters?|monstres|creatures?|.*\benemies)$", re.I)),
    ("objet", re.compile(r"^(items?|objets?|equipment|équipements?|charms?|vehicles?|véhicules|artifacts?|armou?rs?|consumables|tools?|outils|relics?|reliques|spells?|sorts|abilities|.*\bitems)$", re.I)),
]
KIND_TAKE = {k: n for k, _, n in WIKI_CATEGORIES}


def wiki_find_categories(base):
    """Liste les catégories du wiki et garde la meilleure pour chaque type de carte."""
    found, cont = {}, {}
    for _ in range(6):  # jusqu'à 3 000 catégories
        params = {"action": "query", "list": "allcategories", "aclimit": 500, "acmin": 3, "acprop": "size", **cont}
        try:
            d = wiki_api(base, params, 20)
        except Exception:
            break
        for c in (d.get("query") or {}).get("allcategories") or []:
            title = c.get("category") or c.get("*") or ""
            size = c.get("pages", c.get("size", 0)) or 0
            for kind, pat in KIND_PATTERNS:
                if pat.match(title.strip()):
                    exact = title.lower() in [x.lower() for x in dict((k, v) for k, v, _ in WIKI_CATEGORIES)[kind]]
                    score = (1 if exact else 0, size)
                    if kind not in found or score > found[kind][1]:
                        found[kind] = (title, score)
                    break
        cont = d.get("continue") or {}
        if not cont:
            break
    return {k: v[0] for k, v in found.items()}


def wiki_category_items(base, cat):
    d = wiki_api(base, {"action": "query", "generator": "categorymembers", "gcmtitle": f"Category:{cat}",
                        "gcmlimit": 50, "gcmnamespace": 0, "gcmtype": "page", "prop": "pageimages",
                        "piprop": "thumbnail", "pithumbsize": 480, "pilimit": 50, "pilicense": "any"})
    pages = (d.get("query") or {}).get("pages") or []
    if isinstance(pages, dict):
        pages = list(pages.values())
    pages = [p for p in pages if not WIKI_SKIP.search(p.get("title", ""))]
    items = [(p["title"], p["thumbnail"]["source"]) for p in pages if p.get("thumbnail")]
    if len(items) < 3 and pages:  # wiki sans PageImages : on prend la première image de chaque page
        items += wiki_first_images(base, [p["title"] for p in pages if not p.get("thumbnail")][:20])
    return items


def wiki_first_images(base, titles):
    if not titles:
        return []
    try:
        d = wiki_api(base, {"action": "query", "titles": "|".join(titles), "prop": "images", "imlimit": "max"})
    except Exception:
        return []
    firsts = {}
    for p in (d.get("query") or {}).get("pages") or []:
        for im in p.get("images") or []:
            t = im.get("title", "")
            if re.search(r"\.(png|jpe?g|webp|gif)$", t, re.I) and not re.search(r"icon|logo|button|flag|arrow|sprite_?sheet|banner|placeholder", t, re.I):
                firsts[p["title"]] = t
                break
    if not firsts:
        return []
    try:
        d = wiki_api(base, {"action": "query", "titles": "|".join(firsts.values()), "prop": "imageinfo",
                            "iiprop": "url", "iiurlwidth": 480})
    except Exception:
        return []
    urls = {}
    for p in (d.get("query") or {}).get("pages") or []:
        ii = (p.get("imageinfo") or [{}])[0]
        if ii.get("thumburl") or ii.get("url"):
            urls[p["title"]] = ii.get("thumburl") or ii.get("url")
    return [(page, urls[f]) for page, f in firsts.items() if f in urls]


def steam_screenshots(appid):
    try:
        d = http_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=french", 15)
        info = d.get(str(appid)) or {}
        return [s["path_full"] for s in ((info.get("data") or {}).get("screenshots") or [])][:6]
    except Exception:
        return []


def build_card_set(gid, force=False):
    """Construit (une fois) le set de cartes d'un jeu et télécharge les images en local."""
    g = get_game(gid)
    if not g or (g.get("cards_built_at") and not force):
        return
    rnd = _random.Random(gid * 7919)
    defs = []
    base, sitename = (None, None)
    try:
        base, sitename = find_wiki(g)
    except Exception as e:
        print("Wiki :", e)
    if base:
        discovered = {}
        try:
            discovered = wiki_find_categories(base)
        except Exception as e:
            print("Catégories :", e)
        for kind, cats, n in WIKI_CATEGORIES:
            for cat in ([discovered[kind]] if kind in discovered else []) + [c for c in cats if c != discovered.get(kind)]:
                try:
                    items = wiki_category_items(base, cat)
                except Exception:
                    items = []
                if items:
                    pick = rnd.sample(items, min(n, len(items)))
                    for i, (title, img) in enumerate(pick):
                        defs.append({"kind": kind, "name": title, "image_url": img, "rarity": RARITY_PLAN[kind][i],
                                     "source": sitename, "source_url": f"{base}/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"})
                    break
    if len(defs) < 4:  # pas (assez) de wiki : captures d'écran et succès
        if g.get("steam_appid"):
            for i, url in enumerate(steam_screenshots(g["steam_appid"])[:4]):
                defs.append({"kind": "scene", "name": f"Panorama {i + 1}", "image_url": url,
                             "rarity": "rare" if i == 0 else "commune", "source": "Steam",
                             "source_url": f"https://store.steampowered.com/app/{g['steam_appid']}"})
        with conn() as con:
            achs = con.execute("""SELECT name, icon, percent FROM achievements WHERE game_id=? AND icon IS NOT NULL
                                  ORDER BY COALESCE(percent, 50) LIMIT 4""", (gid,)).fetchall()
        for a in achs:
            p = a["percent"] if a["percent"] is not None else 50
            defs.append({"kind": "succes", "name": a["name"], "image_url": a["icon"],
                         "rarity": "epique" if p < 5 else "rare" if p < 20 else "commune", "source": "Steam", "source_url": ""})
    if len(defs) < 6:  # set minimum : la jaquette et l'affiche du jeu en plusieurs éditions
        defs.append({"kind": "couverture", "name": "Jaquette", "image_url": None, "rarity": "commune", "source": "", "source_url": ""})
        if g.get("hero_file"):
            defs.append({"kind": "affiche", "name": "Affiche", "image_url": None, "rarity": "rare", "source": "", "source_url": ""})
        defs.append({"kind": "doree", "name": "Édition dorée", "image_url": None, "rarity": "epique", "source": "", "source_url": ""})
    defs.append({"kind": "jaquette", "name": "Édition collector", "image_url": None, "rarity": "legendaire",
                 "source": "", "source_url": ""})
    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    with SYNC_LOCK:
        with conn() as con:
            old = [dict(r) for r in con.execute("SELECT * FROM card_defs WHERE game_id=?", (gid,)).fetchall()]
            con.execute("DELETE FROM card_defs WHERE game_id=? AND id NOT IN (SELECT DISTINCT def_id FROM cards WHERE def_id IS NOT NULL)", (gid,))
            kept = {(r["kind"], r["name"]) for r in con.execute("SELECT kind, name FROM card_defs WHERE game_id=?", (gid,)).fetchall()}
            for i, d in enumerate(defs):
                if (d["kind"], d["name"]) in kept:
                    continue
                con.execute("""INSERT INTO card_defs(game_id,kind,name,image_url,rarity,source,source_url,ord)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (gid, d["kind"], d["name"], d["image_url"], d["rarity"], d["source"], d["source_url"], i))
            con.execute("UPDATE games SET cards_built_at=?, wiki_found=? WHERE id=?", (now(), sitename or "", gid))
        attach_orphan_cards(gid)
    # images en local (pour que tout marche hors ligne)
    with conn() as con:
        todo = [dict(r) for r in con.execute(
            "SELECT id, image_url FROM card_defs WHERE game_id=? AND image_url IS NOT NULL AND image_file IS NULL", (gid,)).fetchall()]
    for d in todo:
        got = download_image([d["image_url"]])
        if got:
            _, data, ext = got
            name = f"{d['id']}{ext}"
            (CARDS_DIR / name).write_bytes(data)
            with conn() as con:
                con.execute("UPDATE card_defs SET image_file=? WHERE id=?", (name, d["id"]))
    print(f"Cartes : set de « {g['name']} » prêt ({len(defs)} cartes{', wiki ' + sitename if sitename else ''})")


def attach_orphan_cards(gid):
    """Les cartes obtenues avant la création du set reçoivent une vraie carte de même rareté."""
    with conn() as con:
        defs = [dict(r) for r in con.execute("SELECT id, rarity FROM card_defs WHERE game_id=?", (gid,)).fetchall()]
        if not defs:
            return
        for c in con.execute("SELECT id, rarity FROM cards WHERE game_id=? AND def_id IS NULL", (gid,)).fetchall():
            d = pick_def(defs, c["rarity"])
            con.execute("UPDATE cards SET def_id=?, rarity=? WHERE id=?", (d["id"], d["rarity"], c["id"]))


def pick_def(defs, rarity):
    """Une carte du set de la rareté tirée (ou la plus proche s'il n'y en a pas)."""
    order = sorted(RARITIES, key=lambda r: abs(RARITIES.index(r) - RARITIES.index(rarity)) + (0.5 if RARITIES.index(r) > RARITIES.index(rarity) else 0))
    for r in order:
        pool = [d for d in defs if d["rarity"] == r]
        if pool:
            return RNG.choice(pool)
    return RNG.choice(defs)


def game_defs(gid, build=True):
    with conn() as con:
        defs = [dict(r) for r in con.execute("SELECT * FROM card_defs WHERE game_id=? ORDER BY ord", (gid,)).fetchall()]
    if not defs and build:
        build_card_set(gid, force=True)
        return game_defs(gid, build=False)
    return defs


cardset_worker = JobQueue(lambda gid: build_card_set(gid), pause=1.0)


def queue_card_sets():
    with conn() as con:
        if get_setting("cards_discovery", "") != "v2":
            con.execute("UPDATE games SET cards_built_at=NULL WHERE cards_built_at IS NOT NULL AND COALESCE(wiki_found,'')=''")
        con.execute("UPDATE games SET cards_built_at=NULL WHERE COALESCE(wiki_found,'')='' AND cards_built_at < ?",
                    ((datetime.now() - timedelta(days=3)).isoformat(),))
        ids = [r["id"] for r in con.execute(
            """SELECT g.id FROM games g WHERE g.cards_built_at IS NULL AND g.status != 'wishlist'
               ORDER BY (SELECT COUNT(*) FROM cards c WHERE c.game_id=g.id) DESC, g.steam_minutes DESC""").fetchall()]
    cardset_worker.add(ids)
    set_setting("cards_discovery", "v2")
    return {"queued": len(ids)}


def card_json(d, g, n=0, num=None, total=None):
    img = f"/covers/cards/{d['image_file']}" if d.get("image_file") else d.get("image_url")
    cover = f"/covers/{g['cover_file']}" if g.get("cover_file") else None
    if d["kind"] in ("jaquette", "couverture", "doree"):
        img = cover
    elif d["kind"] == "affiche":
        img = f"/covers/{g['hero_file']}" if g.get("hero_file") else cover
    return {"def_id": d["id"], "game_id": g["id"], "game": g["name"], "kind": d["kind"], "kind_label": KIND_LABEL.get(d["kind"], ""),
            "name": d["name"], "image": img, "cover": cover, "rarity": d["rarity"], "source": d.get("source") or "",
            "source_url": d.get("source_url") or "", "platform": g["platform"], "count": n,
            "num": num or (d.get("ord", 0) + 1), "total": total}


def cards_counts():
    """Version légère (pour l'accueil et les pastilles)."""
    sources = booster_sources()
    earned = sum(x["count"] for x in sources)
    grant_drops()
    packs = game_boosters()
    return {"available": max(0, earned - int(get_setting("mixed_opened", "0") or 0)), "game_packs_total": sum(packs.values())}


def cards_state():
    grant_drops()
    sources = booster_sources()
    earned = sum(x["count"] for x in sources)
    opened = int(get_setting("mixed_opened", "0") or 0)
    opened_total = int(get_setting("boosters_opened", "0") or 0)
    today = datetime.now().strftime("%Y-%m-%d")
    days = json.loads(get_setting("daily_claims", "[]") or "[]")
    games = {g["id"]: g for g in list_games()}
    with conn() as con:
        defs = [dict(r) for r in con.execute("SELECT * FROM card_defs ORDER BY game_id, ord").fetchall()]
        owned = {r["def_id"]: r["n"] for r in con.execute(
            "SELECT def_id, COUNT(*) n FROM cards WHERE def_id IS NOT NULL GROUP BY def_id").fetchall()}
        orphans = {r["game_id"]: r["n"] for r in con.execute(
            "SELECT game_id, COUNT(*) n FROM cards WHERE def_id IS NULL GROUP BY game_id").fetchall()}
    by_game = {}
    for d in defs:
        by_game.setdefault(d["game_id"], []).append(d)
    packs = game_boosters()
    binder, total_defs, owned_defs, sets_done = [], 0, 0, 0
    for g in sorted(games.values(), key=lambda g: g["name"].lower()):
        if g["status"] == "wishlist":
            continue
        gd = by_game.get(g["id"], [])
        cards = [card_json(d, g, owned.get(d["id"], 0), i + 1, len(gd)) for i, d in enumerate(gd)]
        have = sum(1 for c in cards if c["count"])
        total_defs += len(cards)
        owned_defs += have
        done = bool(cards) and have == len(cards)
        sets_done += done
        best = max([c for c in cards if c["count"]], key=lambda c: RARITIES.index(c["rarity"]), default=None)
        mins = game_minutes(g)
        binder.append({"game_id": g["id"], "game": g["name"], "cover": f"/covers/{g['cover_file']}" if g.get("cover_file") else None,
                       "cards": cards, "have": have, "total": len(cards), "complete": done, "best": best,
                       "built": bool(g.get("cards_built_at")), "wiki": g.get("wiki_found") or "", "pending": orphans.get(g["id"], 0),
                       "minutes": mins, "drops": drops_for(mins), "next_drop": next_drop_in(mins), "packs": packs.get(g["id"], 0)})
    gpacks = [{"game_id": gid, "game": games[gid]["name"],
               "cover": f"/covers/{games[gid]['cover_file']}" if games[gid].get("cover_file") else None, "count": n}
              for gid, n in packs.items() if gid in games]
    gpacks.sort(key=lambda x: -x["count"])
    try:
        unseen = [i for i in json.loads(get_setting("drops_unseen", "[]") or "[]") if isinstance(i, int)]
    except ValueError:
        unseen = []
    return {"available": max(0, earned - opened), "earned": earned, "opened": opened_total, "sources": sources,
            "daily_available": today not in days, "dust": int(get_setting("card_dust", "0") or 0),
            "binder": binder, "sets_done": sets_done, "unique": owned_defs, "total_possible": total_defs,
            "game_packs": gpacks, "game_packs_total": sum(x["count"] for x in gpacks), "new_packs": len(unseen),
            "building": len(cardset_worker.queue), "craft_cost": CRAFT_COST, "dust_value": DUST_VALUE,
            "odds": dict(RARITY_ODDS), "kinds": KIND_LABEL}


def claim_daily():
    today = datetime.now().strftime("%Y-%m-%d")
    days = json.loads(get_setting("daily_claims", "[]") or "[]")
    if today in days:
        raise ValueError("Bonus du jour déjà récupéré : reviens demain !")
    days.append(today)
    set_setting("daily_claims", json.dumps(days[-400:]))
    return {"ok": True}


def roll_rarity():
    x = RNG.uniform(0, 100)
    for r, w in RARITY_ODDS:
        if x < w:
            return r
        x -= w
    return "commune"


def _draw(con, g, defs, rarity, owned):
    d = pick_def(defs, rarity)
    con.execute("INSERT INTO cards(game_id,def_id,rarity,obtained_at,source) VALUES(?,?,?,?,'booster')",
                (g["id"], d["id"], d["rarity"], now()))
    c = card_json(d, g, 0, defs.index(d) + 1, len(defs))
    c["new"] = d["id"] not in owned
    owned.add(d["id"])
    return c


def open_game_booster(gid):
    """Booster d'un jeu : 3 cartes de ce jeu (au moins une rare ou mieux)."""
    packs = game_boosters()
    if packs.get(gid, 0) <= 0:
        raise ValueError("Plus de booster pour ce jeu : joue encore un peu pour en gagner un !")
    g = get_game(gid)
    defs = game_defs(gid)
    with SYNC_LOCK:
        rar = [roll_rarity() for _ in range(GAME_PACK_SIZE)]
        if all(r == "commune" for r in rar):
            rar[-1] = "rare"
        with conn() as con:
            owned = {r[0] for r in con.execute("SELECT DISTINCT def_id FROM cards WHERE def_id IS NOT NULL").fetchall()}
            out = [_draw(con, g, defs, r, owned) for r in rar]
        packs = game_boosters()
        packs[gid] = packs.get(gid, 0) - 1
        set_setting("game_boosters", json.dumps({str(k): v for k, v in packs.items() if v > 0}))
        set_setting("boosters_opened", str(int(get_setting("boosters_opened", "0") or 0) + 1))
    note_lucky(out)
    out.sort(key=lambda c: RARITIES.index(c["rarity"]))
    return {"cards": out, "available": max(0, packs.get(gid, 0)), "game_id": gid}


def open_booster(b=None):
    if b and b.get("game_id"):
        return open_game_booster(int(b["game_id"]))
    st = cards_counts()
    if st["available"] <= 0:
        raise ValueError("Plus de booster : joue, termine des jeux ou débloque des succès pour en gagner !")
    games = [g for g in list_games() if g["status"] != "wishlist"]
    if not games:
        raise ValueError("Ajoute d'abord des jeux à ta ludothèque.")
    weights = [1 + min(9, game_minutes(g) / 600) + (2 if g["favorite"] else 0) for g in games]
    rar = [roll_rarity() for _ in range(PACK_SIZE)]
    if all(r == "commune" for r in rar):  # au moins une rare garantie
        rar[-1] = "rare"
    chosen = [RNG.choices(games, weights=weights)[0] for _ in rar]
    defs = {g["id"]: game_defs(g["id"]) for g in chosen}
    with SYNC_LOCK:
        with conn() as con:
            owned = {r[0] for r in con.execute("SELECT DISTINCT def_id FROM cards WHERE def_id IS NOT NULL").fetchall()}
            out = [_draw(con, g, defs[g["id"]], r, owned) for g, r in zip(chosen, rar)]
        set_setting("mixed_opened", str(int(get_setting("mixed_opened", "0") or 0) + 1))
        set_setting("boosters_opened", str(int(get_setting("boosters_opened", "0") or 0) + 1))
    note_lucky(out)
    out.sort(key=lambda c: RARITIES.index(c["rarity"]))  # la plus rare à la fin, pour le suspense
    return {"cards": out, "available": st["available"] - 1}


def note_lucky(cards):
    if sum(1 for c in cards if c["rarity"] == "legendaire") >= 2:
        set_setting("lucky_packs", str(int(get_setting("lucky_packs", "0") or 0) + 1))


def recycle_duplicates(b):
    """Garde un exemplaire de chaque carte et transforme les doublons en poussière."""
    did = b.get("def_id")
    dust = 0
    with conn() as con:
        q = "SELECT def_id, rarity, COUNT(*) n, MIN(id) keep FROM cards WHERE def_id IS NOT NULL"
        args = []
        if did:
            q += " AND def_id=?"
            args = [int(did)]
        for r in con.execute(q + " GROUP BY def_id HAVING n > 1", args).fetchall():
            con.execute("DELETE FROM cards WHERE def_id=? AND id != ?", (r["def_id"], r["keep"]))
            dust += (r["n"] - 1) * DUST_VALUE.get(r["rarity"], 5)
    set_setting("card_dust", str(int(get_setting("card_dust", "0") or 0) + dust))
    set_setting("dust_total", str(int(get_setting("dust_total", "0") or 0) + dust))
    return {"dust_gained": dust}


def craft_card(b):
    did = int(b.get("def_id") or 0)
    with conn() as con:
        d = con.execute("SELECT * FROM card_defs WHERE id=?", (did,)).fetchone()
    if not d:
        raise ValueError("Carte inconnue.")
    cost = CRAFT_COST[d["rarity"]]
    dust = int(get_setting("card_dust", "0") or 0)
    if dust < cost:
        raise ValueError(f"Il te faut {cost} poussières (tu en as {dust}).")
    set_setting("card_dust", str(dust - cost))
    set_setting("crafted", str(int(get_setting("crafted", "0") or 0) + 1))
    with conn() as con:
        con.execute("INSERT INTO cards(game_id,def_id,rarity,obtained_at,source) VALUES(?,?,?,?,'fabrication')",
                    (d["game_id"], did, d["rarity"], now()))
    return {"ok": True}


def rebuild_card_set(gid):
    build_card_set(gid, force=True)
    return {"ok": True}


# ---------------------------------------------------------------- statistiques

def game_stats(gid):
    """Infos utiles pour un jeu : temps total, 2 dernières semaines, rythme de jeu…"""
    g = get_game(gid)
    if not g:
        raise ValueError("Jeu introuvable")
    with conn() as con:
        ss = [dict(r) for r in con.execute(
            "SELECT start, end, minutes, source FROM sessions WHERE game_id=? ORDER BY start", (gid,)).fetchall()]
    nowdt = datetime.now()
    since14 = (nowdt - timedelta(days=14)).isoformat(timespec="seconds")
    month = nowdt.strftime("%Y-%m")
    tracked = sum(x["minutes"] for x in ss)
    two_weeks_tracked = sum(x["minutes"] for x in ss if x["start"] >= since14)
    last = max([x["end"] for x in ss] or [""])
    if g.get("steam_last_played"):
        sl = datetime.fromtimestamp(g["steam_last_played"]).isoformat(timespec="seconds")
        last = max(last, sl)
    longest = max(ss, key=lambda x: x["minutes"], default=None)
    monday = (nowdt - timedelta(days=nowdt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    weeks = []
    for i in range(11, -1, -1):
        a, b = monday - timedelta(weeks=i), monday - timedelta(weeks=i - 1)
        weeks.append({"week": a.strftime("%Y-%m-%d"),
                      "minutes": sum(x["minutes"] for x in ss if a.isoformat() <= x["start"] < b.isoformat())})
    weekday = [0] * 7
    for x in ss:
        weekday[datetime.fromisoformat(x["start"]).weekday()] += x["minutes"]
    days = sorted({x["start"][:10] for x in ss})
    return {
        "total": max(g.get("steam_minutes") or 0, tracked),
        "steam_total": g.get("steam_minutes") or 0,
        "tracked": tracked,
        "two_weeks": max(g.get("steam_2weeks") or 0, two_weeks_tracked),
        "this_month": sum(x["minutes"] for x in ss if x["start"].startswith(month)),
        "sessions": len(ss),
        "avg_session": round(tracked / len(ss)) if ss else 0,
        "longest": longest,
        "first_played": ss[0]["start"] if ss else None,
        "last_played": last or None,
        "days_played": len(days),
        "weeks": weeks,
        "weekday": weekday,
        "ach_total": g.get("ach_total"), "ach_unlocked": g.get("ach_unlocked"),
        "by_source": {src: sum(x["minutes"] for x in ss if x["source"] == src) for src in ("auto", "steam", "manuel")},
    }


def stats():
    with conn() as con:
        q = lambda sql, *a: con.execute(sql, a).fetchall()
        total = q("SELECT COALESCE(SUM(minutes),0) m, COUNT(*) n FROM sessions")[0]
        by_status = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM games GROUP BY status")}
        by_platform = {r["platform"]: r["n"] for r in q("SELECT platform, COUNT(*) n FROM games GROUP BY platform")}
        ratings = {str(r["rating"]): r["n"] for r in q(
            "SELECT rating, COUNT(*) n FROM games WHERE rating IS NOT NULL GROUP BY rating")}
        avg = q("SELECT AVG(rating) a, COUNT(rating) n FROM games")[0]
        since = (datetime.now().replace(day=1) - timedelta(days=330)).strftime("%Y-%m")
        months = {r["m"]: r["mins"] for r in q(
            "SELECT substr(start,1,7) m, SUM(minutes) mins FROM sessions WHERE substr(start,1,7) >= ? "
            "GROUP BY m", since)}
        top = [dict(r) for r in q("""SELECT g.id, g.name, SUM(s.minutes) mins FROM sessions s
                                     JOIN games g ON g.id=s.game_id GROUP BY g.id ORDER BY mins DESC LIMIT 10""")]
        top_steam = [dict(r) for r in q("SELECT id, name, steam_minutes mins FROM games WHERE steam_minutes>0 "
                                        "ORDER BY steam_minutes DESC LIMIT 10")]
        steam_total = q("SELECT COALESCE(SUM(steam_minutes),0) m FROM games")[0]["m"]
        ach = dict(q("""SELECT COALESCE(SUM(ach_unlocked),0) unlocked, COALESCE(SUM(ach_total),0) total,
                        COUNT(CASE WHEN ach_total>0 AND ach_unlocked=ach_total THEN 1 END) perfect,
                        AVG(CASE WHEN ach_total>0 AND ach_unlocked>0 THEN 100.0*ach_unlocked/ach_total END) avg
                        FROM games""")[0])
        top_ach = [dict(r) for r in q("""SELECT id, name, ach_unlocked, ach_total FROM games
                                         WHERE ach_total>0 AND ach_unlocked>0
                                         ORDER BY 1.0*ach_unlocked/ach_total DESC, ach_unlocked DESC LIMIT 10""")]
        games_count = q("SELECT COUNT(*) n FROM games")[0]["n"]
    # 12 derniers mois, même vides
    labels, d = [], datetime.now().replace(day=1)
    for _ in range(12):
        labels.append(d.strftime("%Y-%m"))
        d = (d - timedelta(days=1)).replace(day=1)
    labels.reverse()
    return {"achievements": ach, "top_achievements": top_ach, "tracked_minutes": total["m"], "sessions": total["n"], "games": games_count,
            "by_status": by_status, "by_platform": by_platform, "ratings": ratings,
            "avg_rating": round(avg["a"], 2) if avg["a"] else None, "rated": avg["n"],
            "months": [{"month": m, "minutes": months.get(m, 0)} for m in labels],
            "top": top, "top_steam": top_steam, "steam_minutes": steam_total}


# ---------------------------------------------------------------- profil (façon Letterboxd)

PROFILE_EXTRA_DEFAULT = {
    "status": "", "pronouns": "", "accent": "orange", "genres": [], "platforms": [],
    "links": {"steam": "", "discord": "", "twitch": "", "youtube": "", "instagram": "", "x": "", "site": ""},
    "sections": {"playing": True, "favorites": True, "badges": True, "year": True, "activity": True,
                 "achievements": True, "reviews": True, "ratings": True, "diary": True, "lists": True},
    "banner_mode": "game",   # game (affiche d'un jeu) ou custom (image importée)
}


def profile_extra():
    try:
        d = json.loads(get_setting("profile_extra", "{}"))
    except ValueError:
        d = {}
    out = json.loads(json.dumps(PROFILE_EXTRA_DEFAULT))
    for k, v in d.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def banner_url():
    f = next(iter(sorted(BASE.glob("banner.*"))), None)
    return f"/banner?v={int(f.stat().st_mtime)}" if f else None


# Badges par familles : chaque palier a une difficulté (bronze, argent, or, platine)
BADGE_FAMILIES = [
    # (clé du compteur, emoji, [(objectif, niveau, titre, description)])
    ("finished", "🏁", [(1, "bronze", "Première victoire", "Terminer 1 jeu"),
                        (10, "argent", "Finisseur", "Terminer 10 jeux"),
                        (25, "or", "Vétéran", "Terminer 25 jeux"),
                        (50, "platine", "Légende", "Terminer 50 jeux")]),
    ("hours", "⏱️", [(10, "bronze", "Échauffement", "10 heures de jeu"),
                     (100, "argent", "Centurion", "100 heures de jeu"),
                     (500, "or", "Accro", "500 heures de jeu"),
                     (1000, "platine", "Sans sommeil", "1 000 heures de jeu")]),
    ("games", "📚", [(25, "bronze", "Étagère", "25 jeux dans la ludothèque"),
                     (100, "argent", "Collectionneur", "100 jeux dans la ludothèque"),
                     (250, "or", "Musée", "250 jeux dans la ludothèque"),
                     (500, "platine", "Archiviste", "500 jeux dans la ludothèque")]),
    ("achievements", "🏆", [(10, "bronze", "Premiers trophées", "Débloquer 10 succès"),
                            (100, "argent", "Chasseur de succès", "Débloquer 100 succès"),
                            (500, "or", "Trophées en série", "Débloquer 500 succès"),
                            (1000, "platine", "Platine", "Débloquer 1 000 succès")]),
    ("perfect", "⭐", [(1, "argent", "Perfectionniste", "Un jeu à 100 % des succès"),
                       (5, "or", "Complétionniste", "5 jeux à 100 %"),
                       (10, "platine", "Maître du 100 %", "10 jeux à 100 %")]),
    ("rare", "🦄", [(1, "or", "Rareté", "Un succès que moins de 5 % des joueurs ont")]),
    ("ultra_rare", "💎", [(1, "platine", "Licorne", "Un succès que moins de 1 % des joueurs ont")]),
    ("longest", "🏃", [(180, "bronze", "Longue soirée", "Une session de 3 h"),
                       (300, "argent", "Marathonien", "Une session de 5 h"),
                       (600, "or", "Ultra-marathon", "Une session de 10 h")]),
    ("streak", "📅", [(3, "bronze", "Régulier", "Jouer 3 jours d'affilée"),
                      (7, "argent", "Assidu", "Jouer 7 jours d'affilée"),
                      (30, "or", "Inarrêtable", "Jouer 30 jours d'affilée")]),
    ("night", "🌙", [(1, "bronze", "Noctambule", "Jouer entre 2 h et 5 h du matin"),
                     (10, "argent", "Créature de la nuit", "10 sessions entre 2 h et 5 h")]),
    ("reviews", "✍️", [(1, "bronze", "Premier avis", "Écrire une critique"),
                       (5, "argent", "Critique", "Écrire 5 critiques"),
                       (20, "or", "Plume d'or", "Écrire 20 critiques")]),
    ("lists", "🗂️", [(1, "bronze", "Organisé", "Créer une liste"),
                     (3, "argent", "Curateur", "Créer 3 listes")]),
    ("platforms", "🕹️", [(2, "bronze", "Multiplateforme", "Des jeux sur 2 plateformes"),
                         (4, "or", "Toutes les consoles", "Des jeux sur 4 plateformes")]),
    ("max_game_hours", "❤️", [(50, "argent", "Fidèle", "50 heures sur un même jeu"),
                              (200, "or", "Âme sœur", "200 heures sur un même jeu"),
                              (1000, "platine", "Une vie entière", "1 000 heures sur un même jeu")]),
    ("this_year", "🧭", [(5, "bronze", "Explorateur", "Jouer à 5 jeux différents cette année"),
                         (15, "argent", "Globe-trotteur", "Jouer à 15 jeux différents cette année")]),
    ("finished_year", "📆", [(3, "argent", "Bonne année", "Terminer 3 jeux cette année"),
                             (12, "or", "Un par mois", "Terminer 12 jeux cette année")]),
    ("cards_unique", "🃏", [(10, "bronze", "Premières cartes", "Collectionner 10 cartes différentes"),
                            (50, "argent", "Classeur", "Collectionner 50 cartes différentes"),
                            (150, "or", "Album complet", "Collectionner 150 cartes différentes")]),
    ("cards_legend", "🌈", [(1, "or", "Holo !", "Obtenir une carte légendaire"),
                            (5, "platine", "Main d'or", "Obtenir 5 cartes légendaires différentes")]),
    ("boosters_opened", "🎁", [(1, "bronze", "Déballage", "Ouvrir un booster"),
                               (25, "argent", "Accro aux boosters", "Ouvrir 25 boosters"),
                               (100, "or", "Collectionneur fou", "Ouvrir 100 boosters")]),
]
BADGE_FAMILIES.append(("sets", "📒", [(1, "bronze", "Premier set", "Compléter le set de cartes d'un jeu"),
                                     (5, "argent", "Classeur bien rempli", "Compléter 5 sets"),
                                     (20, "or", "Maître du classeur", "Compléter 20 sets"),
                                     (50, "platine", "Collection légendaire", "Compléter 50 sets")]))
BADGE_FAMILIES += [
    ("boss_cards", "🐉", [(3, "bronze", "Tueur de boss", "Collectionner 3 cartes Boss"),
                          (15, "argent", "Chasseur de boss", "Collectionner 15 cartes Boss"),
                          (40, "or", "Fléau des boss", "Collectionner 40 cartes Boss")]),
    ("perso_cards", "🎭", [(10, "bronze", "Casting", "Collectionner 10 cartes Personnage"),
                           (40, "argent", "Grand casting", "Collectionner 40 cartes Personnage"),
                           (100, "or", "Toute la troupe", "Collectionner 100 cartes Personnage")]),
    ("arme_cards", "⚔️", [(5, "bronze", "Armurier", "Collectionner 5 cartes Arme"),
                          (20, "argent", "Arsenal", "Collectionner 20 cartes Arme"),
                          (50, "or", "Maître d'armes", "Collectionner 50 cartes Arme")]),
    ("lieu_cards", "🗺️", [(5, "bronze", "Voyageur", "Collectionner 5 cartes Lieu"),
                          (20, "argent", "Cartographe", "Collectionner 20 cartes Lieu"),
                          (50, "or", "Atlas vivant", "Collectionner 50 cartes Lieu")]),
    ("collector", "💿", [(1, "or", "Édition collector", "Obtenir une carte Collector (jaquette holographique)"),
                         (10, "platine", "Vitrine de collectionneur", "Obtenir 10 cartes Collector")]),
    ("crafted", "🔨", [(1, "bronze", "Artisan", "Fabriquer une carte avec de la poussière"),
                       (10, "argent", "Forgeron", "Fabriquer 10 cartes"),
                       (30, "or", "Maître artisan", "Fabriquer 30 cartes")]),
    ("dust_total", "✨", [(500, "bronze", "Poussière d'étoiles", "Récolter 500 poussières"),
                          (5000, "argent", "Alchimiste", "Récolter 5 000 poussières")]),
    ("daily", "☀️", [(7, "bronze", "Fidèle au poste", "Récupérer 7 bonus quotidiens"),
                     (30, "argent", "Un mois de bonus", "Récupérer 30 bonus quotidiens"),
                     (100, "or", "Habitué", "Récupérer 100 bonus quotidiens")]),
    ("rated", "📝", [(10, "bronze", "Noteur", "Noter 10 jeux"),
                     (50, "argent", "Juge", "Noter 50 jeux"),
                     (150, "or", "Jury suprême", "Noter 150 jeux")]),
    ("favorites", "💘", [(5, "bronze", "Coups de cœur", "Mettre 5 jeux en coup de cœur")]),
    # badges secrets : leur nom reste caché tant qu'ils ne sont pas gagnés
    ("early_bird", "🌅", [(1, "bronze", "Lève-tôt", "Lancer une session entre 5 h et 8 h du matin")]),
    ("harsh", "🧊", [(1, "bronze", "Critique sévère", "Donner 1 étoile ou moins à un jeu")]),
    ("retro", "👾", [(1, "argent", "Nostalgique", "Ajouter un jeu rétro à ta ludothèque")]),
    ("lucky", "🍀", [(1, "platine", "Main chanceuse", "Obtenir 2 légendaires dans le même booster")]),
]
SECRET_FAMILIES = {"early_bird", "harsh", "retro", "lucky", "night"}
CARD_FAMILIES = {"cards_unique", "cards_legend", "boosters_opened", "sets", "boss_cards", "perso_cards", "arme_cards",
                 "lieu_cards", "collector", "crafted", "dust_total", "lucky"}  # ces badges ne donnent pas de boosters
TIER_ORDER = {"bronze": 0, "argent": 1, "or": 2, "platine": 3}


def compute_badges(c):
    out = []
    for key, icon, tiers in BADGE_FAMILIES:
        cur = c.get(key, 0) or 0
        for target, tier, title, desc in tiers:
            out.append({"id": f"{key}_{target}", "family": key, "title": title, "desc": desc, "icon": icon,
                        "tier": tier, "got": cur >= target, "current": min(cur, target), "target": target,
                        "secret": key in SECRET_FAMILIES})
    return out


def best_streak(days):
    best = cur = 0
    prev = None
    for d in sorted(days):
        dt = datetime.fromisoformat(d)
        cur = cur + 1 if prev and (dt - prev).days == 1 else 1
        best, prev = max(best, cur), dt
    return best


def avatar_url():
    f = next(iter(sorted(BASE.glob("avatar.*"))), None)
    return f"/avatar?v={int(f.stat().st_mtime)}" if f else None


def profile():
    year = str(datetime.now().year)
    try:
        fav_ids = json.loads(get_setting("favorites", "[]"))
    except ValueError:
        fav_ids = []
    fav_ids = (fav_ids + [None] * 4)[:4]
    favorites = [get_game(i) if i else None for i in fav_ids]
    with conn() as con:
        q = lambda sql, *a: con.execute(sql, a).fetchall()
        one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
        counts = {
            "games": one("SELECT COUNT(*) FROM games WHERE status != 'wishlist'"),
            "this_year": one("""SELECT COUNT(DISTINCT id) FROM (
                                  SELECT game_id id FROM sessions WHERE substr(start,1,4)=?
                                  UNION SELECT id FROM games WHERE substr(COALESCE(finished_at,''),1,4)=?)""",
                             year, year),
            "finished": one("SELECT COUNT(*) FROM games WHERE status IN ('termine','complete')"),
            "finished_year": one("SELECT COUNT(*) FROM games WHERE substr(COALESCE(finished_at,''),1,4)=?", year),
            "hours": round(one("""SELECT COALESCE(SUM(MAX(COALESCE(g.steam_minutes,0), COALESCE(t.m,0))),0)
                                   FROM games g LEFT JOIN (SELECT game_id, SUM(minutes) m FROM sessions GROUP BY game_id) t
                                   ON t.game_id=g.id""") / 60),
            "two_weeks": one("""SELECT COALESCE(SUM(MAX(COALESCE(g.steam_2weeks,0), COALESCE(t.m,0))),0)
                                FROM games g LEFT JOIN (SELECT game_id, SUM(minutes) m FROM sessions
                                WHERE start >= strftime('%Y-%m-%dT%H:%M:%S','now','localtime','-14 days') GROUP BY game_id) t ON t.game_id=g.id"""),
            "reviews": one("SELECT COUNT(*) FROM games WHERE TRIM(review) != ''"),
            "achievements": one("SELECT COALESCE(SUM(ach_unlocked),0) FROM games"),
            "perfect": one("SELECT COUNT(*) FROM games WHERE ach_total > 0 AND ach_unlocked = ach_total"),
            "lists": one("SELECT COUNT(*) FROM lists"),
            "backlog": one("SELECT COUNT(*) FROM games WHERE status='backlog'"),
            "wishlist": one("SELECT COUNT(*) FROM games WHERE status='wishlist'"),
        }
        ratings = {str(r["rating"]): r["n"] for r in q(
            "SELECT rating, COUNT(*) n FROM games WHERE rating IS NOT NULL GROUP BY rating")}
        # activité récente : jeux joués récemment (une vignette par jeu, la plus récente)
        recent = [game_row(r) for r in q("""
            SELECT g.*, MAX(s.start) AS last_played, SUM(s.minutes) AS tracked_minutes
            FROM sessions s JOIN games g ON g.id=s.game_id
            GROUP BY g.id ORDER BY last_played DESC LIMIT 6""")]
        reviews = [game_row(r) for r in q("""
            SELECT * FROM games WHERE TRIM(review) != ''
            ORDER BY COALESCE(reviewed_at, updated_at) DESC LIMIT 4""")]
        diary = [dict(r) for r in q("""
            SELECT s.id, s.start, s.minutes, s.source, s.note, g.id AS game_id, g.name, g.rating,
                   g.cover_file, g.platform FROM sessions s JOIN games g ON g.id=s.game_id
            ORDER BY s.start DESC LIMIT 8""")]
        lists = list_summaries(con, limit=3)
        last_ach = [dict(r) for r in q("""
            SELECT a.name, a.description, a.icon, a.unlock_time, a.percent, g.id AS game_id, g.name AS game
            FROM achievements a JOIN games g ON g.id=a.game_id WHERE a.achieved=1 AND a.unlock_time IS NOT NULL
            ORDER BY a.unlock_time DESC LIMIT 12""")]
        rare_ach = [dict(r) for r in q("""
            SELECT a.name, a.description, a.icon, a.unlock_time, a.percent, g.id AS game_id, g.name AS game
            FROM achievements a JOIN games g ON g.id=a.game_id WHERE a.achieved=1 AND a.percent IS NOT NULL
            ORDER BY a.percent ASC LIMIT 6""")]
        playing = [game_row(r) for r in q("""
            SELECT g.*, MAX(s.start) AS last_played, COALESCE(SUM(s.minutes),0) AS tracked_minutes
            FROM games g LEFT JOIN sessions s ON s.game_id=g.id WHERE g.status='en_cours'
            GROUP BY g.id ORDER BY last_played DESC LIMIT 8""")]
    backdrop = None
    bid = get_setting("backdrop_game")
    if bid and bid.isdigit():
        backdrop = get_game(int(bid))
    if not backdrop or not backdrop.get("hero"):
        for g in favorites + playing + recent:
            if g and g.get("hero"):
                backdrop = g
                break
    extra = profile_extra()
    with conn() as con:
        q1 = lambda sql, *a: con.execute(sql, a).fetchone()[0]
        counts["longest"] = q1("SELECT COALESCE(MAX(minutes),0) FROM sessions")
        counts["night"] = q1("SELECT COUNT(*) FROM sessions WHERE CAST(substr(start,12,2) AS INTEGER) BETWEEN 2 AND 4")
        counts["rare"] = q1("SELECT COUNT(*) FROM achievements WHERE achieved=1 AND percent < 5")
        counts["ultra_rare"] = q1("SELECT COUNT(*) FROM achievements WHERE achieved=1 AND percent < 1")
        counts["platforms"] = q1("SELECT COUNT(DISTINCT platform) FROM games WHERE status != 'wishlist'")
        counts["max_game_hours"] = round(q1("""SELECT COALESCE(MAX(MAX(COALESCE(g.steam_minutes,0), COALESCE(t.m,0))),0)
            FROM games g LEFT JOIN (SELECT game_id, SUM(minutes) m FROM sessions GROUP BY game_id) t ON t.game_id=g.id""") / 60)
        counts["cards_unique"] = q1("SELECT COUNT(DISTINCT def_id) FROM cards WHERE def_id IS NOT NULL")
        counts["cards_legend"] = q1("SELECT COUNT(DISTINCT def_id) FROM cards WHERE def_id IS NOT NULL AND rarity='legendaire'")
        for kind in ("boss", "perso", "arme", "lieu"):
            counts[f"{kind}_cards"] = q1("""SELECT COUNT(DISTINCT c.def_id) FROM cards c JOIN card_defs d ON d.id=c.def_id
                                            WHERE d.kind=?""", kind)
        counts["collector"] = q1("""SELECT COUNT(DISTINCT c.def_id) FROM cards c JOIN card_defs d ON d.id=c.def_id
                                    WHERE d.kind='jaquette'""")
        counts["crafted"] = int(get_setting("crafted", "0") or 0)
        counts["dust_total"] = int(get_setting("dust_total", "0") or 0)
        counts["daily"] = len(json.loads(get_setting("daily_claims", "[]") or "[]"))
        counts["rated"] = q1("SELECT COUNT(*) FROM games WHERE rating IS NOT NULL")
        counts["favorites"] = q1("SELECT COUNT(*) FROM games WHERE favorite=1")
        counts["early_bird"] = q1("SELECT COUNT(*) FROM sessions WHERE CAST(substr(start,12,2) AS INTEGER) BETWEEN 5 AND 7")
        counts["harsh"] = q1("SELECT COUNT(*) FROM games WHERE rating IS NOT NULL AND rating <= 1")
        counts["retro"] = q1("SELECT COUNT(*) FROM games WHERE platform='Rétro'")
        counts["lucky"] = int(get_setting("lucky_packs", "0") or 0)
        counts["boosters_opened"] = int(get_setting("boosters_opened", "0") or 0)
        counts["sets"] = q1("""SELECT COUNT(*) FROM (SELECT d.game_id, COUNT(*) total,
                                  SUM(EXISTS(SELECT 1 FROM cards c WHERE c.def_id=d.id)) have
                                  FROM card_defs d GROUP BY d.game_id) WHERE total > 0 AND have = total""")
        days = [r[0] for r in con.execute("SELECT DISTINCT substr(start,1,10) FROM sessions").fetchall()]
        counts["streak"] = best_streak(days)
        counts["backlog_ttb"] = q1("SELECT COALESCE(SUM(ttb_main),0) FROM games WHERE status='backlog'")
        counts["backlog_ttb_n"] = q1("SELECT COUNT(*) FROM games WHERE status='backlog' AND ttb_main > 0")
        yr = {
            "minutes": q1("SELECT COALESCE(SUM(minutes),0) FROM sessions WHERE substr(start,1,4)=?", year),
            "sessions": q1("SELECT COUNT(*) FROM sessions WHERE substr(start,1,4)=?", year),
            "days": q1("SELECT COUNT(DISTINCT substr(start,1,10)) FROM sessions WHERE substr(start,1,4)=?", year),
            "achievements": q1("""SELECT COUNT(*) FROM achievements WHERE achieved=1 AND unlock_time IS NOT NULL
                                  AND strftime('%Y', unlock_time, 'unixepoch', 'localtime')=?""", year),
        }
        top = con.execute("""SELECT g.id, g.name, g.cover_file, SUM(s.minutes) m FROM sessions s JOIN games g ON g.id=s.game_id
                             WHERE substr(s.start,1,4)=? GROUP BY g.id ORDER BY m DESC LIMIT 1""", (year,)).fetchone()
        yr["top"] = game_row(top) if top else None
        bm = con.execute("""SELECT substr(start,6,2) mo, SUM(minutes) m FROM sessions WHERE substr(start,1,4)=?
                            GROUP BY mo ORDER BY m DESC LIMIT 1""", (year,)).fetchone()
        yr["best_month"] = int(bm["mo"]) if bm else None
    yr["games"], yr["finished"] = counts["this_year"], counts["finished_year"]
    badges = compute_badges(counts)
    return {"extra": extra, "banner": banner_url(), "badges": badges, "year_recap": yr,
            "playing": playing, "backdrop": backdrop if backdrop and backdrop.get("hero") else None,"username": get_setting("username", "Joueur"), "bio": get_setting("bio", ""),
            "location": get_setting("location", ""), "avatar": avatar_url(),
            "favorites": favorites, "counts": counts, "ratings": ratings,
            "recent": recent, "reviews": reviews, "diary": diary, "lists": lists, "year": year,
            "last_achievements": last_ach, "rare_achievements": rare_ach}


def list_summaries(con, limit=None):
    rows = con.execute("""SELECT l.*, COUNT(li.game_id) AS count FROM lists l
                          LEFT JOIN list_items li ON li.list_id=l.id
                          GROUP BY l.id ORDER BY l.updated_at DESC""" + (f" LIMIT {int(limit)}" if limit else "")).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = [f"/covers/{c['cover_file']}" if c["cover_file"] else None for c in con.execute(
            """SELECT g.cover_file FROM list_items li JOIN games g ON g.id=li.game_id
               WHERE li.list_id=? ORDER BY li.position LIMIT 5""", (r["id"],)).fetchall()]
        d["names"] = [c["name"] for c in con.execute(
            """SELECT g.name FROM list_items li JOIN games g ON g.id=li.game_id
               WHERE li.list_id=? ORDER BY li.position LIMIT 5""", (r["id"],)).fetchall()]
        out.append(d)
    return out


def get_list(lid):
    with conn() as con:
        l = con.execute("SELECT * FROM lists WHERE id=?", (lid,)).fetchone()
        if not l:
            raise ValueError("Liste introuvable")
        items = [game_row(r) for r in con.execute(
            """SELECT g.*, li.position FROM list_items li JOIN games g ON g.id=li.game_id
               WHERE li.list_id=? ORDER BY li.position""", (lid,)).fetchall()]
    return {**dict(l), "items": items}


# ---------------------------------------------------------------- serveur web local

EDITABLE = {"name", "platform", "status", "rating", "review", "favorite", "steam_appid",
            "install_dir", "release_year", "wiki_url"}


class Handler(BaseHTTPRequestHandler):
    server_version = "gameLauncher/1.0"

    def log_message(self, *args):
        pass  # console silencieuse

    # -- réponses
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache" if ctype.startswith("text/html") else "max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def guard(self, fn, *a):
        try:
            res = fn(*a)
            if res is not None:
                self.send_json(res)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:
            print("Erreur :", repr(e))
            self.send_json({"error": f"Erreur : {e}"}, 500)

    # -- routes
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p, qs = u.path, urllib.parse.parse_qs(u.query)
        if p in ("/", "/index.html"):
            return self.send_file(INDEX_HTML, "text/html; charset=utf-8")
        if p == "/icon.png" and (BASE / "icon.png").is_file():
            return self.send_file(BASE / "icon.png", "image/png")
        if p.startswith("/covers/"):
            f = (CARDS_DIR if p.startswith("/covers/cards/") else COVERS) / os.path.basename(p)
            if f.is_file():
                ext = f.suffix.lower()
                return self.send_file(f, {"png": "image/png", "webp": "image/webp"}.get(ext[1:], "image/jpeg"))
            self.send_response(404)
            return self.end_headers()
        if p == "/banner":
            f = next(iter(sorted(BASE.glob("banner.*"))), None)
            if f:
                return self.send_file(f, {".png": "image/png", ".webp": "image/webp",
                                          ".gif": "image/gif"}.get(f.suffix.lower(), "image/jpeg"))
            self.send_response(404)
            return self.end_headers()
        if p == "/avatar":
            f = next(iter(sorted(BASE.glob("avatar.*"))), None)
            if f:
                return self.send_file(f, {".png": "image/png", ".webp": "image/webp",
                                          ".gif": "image/gif"}.get(f.suffix.lower(), "image/jpeg"))
            self.send_response(404)
            return self.end_headers()
        if p == "/api/games":
            return self.guard(list_games)
        if p == "/api/profile":
            return self.guard(profile)
        if p == "/api/hub":
            return self.guard(hub)
        if p == "/api/cards":
            return self.guard(cards_state)
        if p == "/api/cards/summary":
            return self.guard(cards_counts)
        if p == "/api/news":
            return self.guard(news_feed, qs.get("game", [None])[0], qs.get("kind", ["all"])[0])
        m = re.fullmatch(r"/api/games/(\d+)/news", p)
        if m:
            return self.guard(game_news, int(m.group(1)))
        if p == "/api/lists":
            return self.guard(self.lists_all)
        m = re.fullmatch(r"/api/lists/(\d+)", p)
        if m:
            return self.guard(get_list, int(m.group(1)))
        m = re.fullmatch(r"/api/games/(\d+)", p)
        if m:
            return self.guard(lambda: get_game(int(m.group(1))) or {"error": "introuvable"})
        m = re.fullmatch(r"/api/games/(\d+)/sessions", p)
        if m:
            return self.guard(self.game_sessions, int(m.group(1)))
        m = re.fullmatch(r"/api/games/(\d+)/stats", p)
        if m:
            return self.guard(game_stats, int(m.group(1)))
        if p == "/api/sessions":
            return self.guard(self.all_sessions)
        if p == "/api/search":
            return self.guard(catalog_search, qs.get("q", [""])[0], qs.get("platform", ["PC"])[0])
        if p == "/api/live":
            return self.guard(lambda: {"live": watcher.live(), "covers_pending": covers_worker.pending,
                                       "version": local_version(), "update": UPDATE["available"] and UPDATE["latest"],
                                       "update_state": UPDATE["state"],
                                       "ach_pending": ach_worker.pending(), "ach_done": ach_worker.done,
                                       "ach_total": ach_worker.total})
        m = re.fullmatch(r"/api/games/(\d+)/achievements", p)
        if m:
            return self.guard(game_achievements, int(m.group(1)))
        if p == "/api/stats":
            return self.guard(stats)
        if p == "/api/system":
            return self.guard(system_info)
        if p == "/api/update":
            return self.guard(lambda: {**UPDATE, "current": local_version(), "auto": get_setting("auto_update", "1") == "1"})
        if p == "/api/settings":
            return self.guard(lambda: {
                "steam_api_key": get_setting("steam_api_key"), "steam_id": get_setting("steam_id"),
                "steam_path": get_setting("steam_path"), "rawg_key": get_setting("rawg_key"),
                "wow_forever_path": get_setting("wow_forever_path"), "ach_auto": get_setting("ach_auto", "0") == "1", "steam_last_sync": get_setting("steam_last_sync"),
                "steam_local": bool(steam_local_playtime()),
                "steam_detected": steam_root(), "psutil": bool(psutil), "db": str(DB_PATH),
                "statuses": STATUSES, "platforms": PLATFORMS})
        self.send_json({"error": "route inconnue"}, 404)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/api/games":
            return self.guard(self.add_game, self.body())
        if p == "/api/scan":
            return self.guard(scan_pc)
        if p == "/api/steam/import":
            return self.guard(steam_import)
        if p == "/api/sessions":
            return self.guard(self.add_session, self.body())
        if p == "/api/settings":
            return self.guard(self.save_settings, self.body())
        if p == "/api/profile":
            return self.guard(self.save_profile, self.body())
        if p == "/api/profile/avatar":
            return self.guard(self.save_avatar, self.body())
        if p == "/api/lists":
            return self.guard(self.create_list, self.body())
        m = re.fullmatch(r"/api/lists/(\d+)/items", p)
        if m:
            return self.guard(self.list_add, int(m.group(1)), self.body())
        m = re.fullmatch(r"/api/lists/(\d+)/order", p)
        if m:
            return self.guard(self.list_order, int(m.group(1)), self.body())
        m = re.fullmatch(r"/api/games/(\d+)/achievements", p)
        if m:
            return self.guard(lambda: (load_achievements(int(m.group(1))), game_achievements(int(m.group(1))))[1])
        m = re.fullmatch(r"/api/games/(\d+)/achievements/(toggle|custom|custom-delete)", p)
        if m:
            fn = {"toggle": toggle_achievement, "custom": add_custom_achievement,
                  "custom-delete": delete_custom_achievement}[m.group(2)]
            return self.guard(fn, int(m.group(1)), self.body())
        m = re.fullmatch(r"/api/games/(\d+)/ttb", p)
        if m:
            return self.guard(set_time_to_beat, int(m.group(1)), self.body())
        m = re.fullmatch(r"/api/games/(\d+)/ttb/fetch", p)
        if m:
            return self.guard(lambda: (self.reset_ttb(int(m.group(1))), fetch_time_to_beat(int(m.group(1))))[1])
        m = re.fullmatch(r"/api/games/(\d+)/launch", p)
        if m:
            return self.guard(launch_game, int(m.group(1)))
        if p == "/api/news/seen":
            return self.guard(lambda: (set_setting("news_seen", str(int(time.time()))), {"ok": True})[1])
        if p == "/api/news/refresh":
            return self.guard(refresh_news_now)
        if p == "/api/cards/open":
            return self.guard(open_booster, self.body())
        if p == "/api/cards/drops-seen":
            return self.guard(lambda: (set_setting("drops_unseen", "[]"), {"ok": True})[1])
        if p == "/api/cards/daily":
            return self.guard(claim_daily)
        if p == "/api/cards/recycle":
            return self.guard(recycle_duplicates, self.body())
        if p == "/api/cards/craft":
            return self.guard(craft_card, self.body())
        m = re.fullmatch(r"/api/cards/rebuild/(\d+)", p)
        if m:
            return self.guard(rebuild_card_set, int(m.group(1)))
        if p == "/api/dedupe":
            return self.guard(dedupe_games)
        if p == "/api/ttb/all":
            return self.guard(queue_missing_ttb)
        if p == "/api/profile/banner":
            return self.guard(self.save_banner, self.body())
        if p == "/api/achievements/sync":
            return self.guard(lambda: ach_worker.add_all() if ach_auto() else queue_achievement_lists())
        if p == "/api/achievements/auto":
            return self.guard(lambda: (set_setting("ach_auto", "1" if self.body().get("on") else "0"),
                                       ach_worker.add_all() if ach_auto() else {"queued": 0})[1])
        if p == "/api/update/check":
            return self.guard(lambda: {**check_update(), "auto": get_setting("auto_update", "1") == "1"})
        if p == "/api/update/apply":
            return self.guard(apply_update)
        if p == "/api/update/auto":
            return self.guard(lambda: (set_setting("auto_update", "1" if self.body().get("on") else "0"), {"ok": True})[1])
        if p == "/api/quit":
            return self.guard(quit_app)
        if p == "/api/system/autostart":
            return self.guard(lambda: (set_autostart(bool(self.body().get("on"))), system_info())[1])
        if p == "/api/system/shortcuts":
            return self.guard(create_shortcuts)
        if p == "/api/window":
            return self.guard(lambda: (open_window(f"http://127.0.0.1:{PORT}"), {"ok": True})[1])
        if p == "/api/covers/refresh":
            return self.guard(self.refresh_missing_covers)
        m = re.fullmatch(r"/api/games/(\d+)/cover", p)
        if m:
            return self.guard(self.set_cover, int(m.group(1)), self.body())
        self.send_json({"error": "route inconnue"}, 404)

    def do_PATCH(self):
        p = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/games/(\d+)", p)
        if m:
            return self.guard(self.update_game, int(m.group(1)), self.body())
        m = re.fullmatch(r"/api/lists/(\d+)", p)
        if m:
            return self.guard(self.update_list, int(m.group(1)), self.body())
        self.send_json({"error": "route inconnue"}, 404)

    def do_DELETE(self):
        p = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/games/(\d+)", p)
        if m:
            return self.guard(self.delete_game, int(m.group(1)))
        m = re.fullmatch(r"/api/sessions/(\d+)", p)
        if m:
            return self.guard(self.delete_session, int(m.group(1)))
        m = re.fullmatch(r"/api/lists/(\d+)", p)
        if m:
            return self.guard(self.delete_list, int(m.group(1)))
        m = re.fullmatch(r"/api/lists/(\d+)/items/(\d+)", p)
        if m:
            return self.guard(self.list_remove, int(m.group(1)), int(m.group(2)))
        self.send_json({"error": "route inconnue"}, 404)

    # -- actions
    def game_sessions(self, gid):
        with conn() as con:
            return [dict(r) for r in con.execute(
                "SELECT * FROM sessions WHERE game_id=? ORDER BY start DESC", (gid,)).fetchall()]

    def all_sessions(self):
        with conn() as con:
            return [dict(r) for r in con.execute(
                """SELECT s.*, g.name, g.cover_file, g.platform FROM sessions s
                   JOIN games g ON g.id=s.game_id ORDER BY s.start DESC LIMIT 500""").fetchall()]

    def add_game(self, b):
        name = (b.get("name") or "").strip()
        if not name:
            raise ValueError("Donne un nom au jeu.")
        platform = b.get("platform") if b.get("platform") in PLATFORMS else "PC"
        status = b.get("status") if b.get("status") in STATUSES else "backlog"
        t = now()
        with conn() as con:
            if b.get("steam_appid") and platform == "PC":
                dup = con.execute("SELECT id FROM games WHERE platform='PC' AND steam_appid=?",
                                  (b["steam_appid"],)).fetchone()
                if dup:
                    raise ValueError("Ce jeu est déjà dans ta ludothèque.")
            cur = con.execute("""INSERT INTO games(name,platform,source,steam_appid,rawg_id,status,
                                 release_year,added_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                              (name, platform, "manuel", b.get("steam_appid"), b.get("rawg_id"), status,
                               b.get("year"), t, t))
            gid = cur.lastrowid
        covers = [c for c in (b.get("covers") or []) if isinstance(c, str) and c.startswith("http")]
        if covers:
            download_cover(gid, covers)
        else:
            fetch_cover_for(gid)
        ttb_worker.add([gid])
        heroes = [h for h in (b.get("heroes") or []) if isinstance(h, str) and h.startswith("http")]
        if heroes:
            download_hero(gid, heroes)
        else:
            covers_worker.event.set()
        return get_game(gid)

    def update_game(self, gid, b):
        fields = {k: v for k, v in b.items() if k in EDITABLE}
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError("Statut inconnu")
        if "rating" in fields and fields["rating"] is not None:
            r = float(fields["rating"])
            if not 0.5 <= r <= 5:
                raise ValueError("La note va de 0,5 à 5")
            fields["rating"] = round(r * 2) / 2
        if "install_dir" in fields:
            d = (fields["install_dir"] or "").strip().strip('"')
            fields["install_dir"] = d or None
            fields["installed"] = 1 if d and os.path.isdir(d) else 0
        if fields.get("status") in ("termine", "complete"):
            old = get_game(gid)
            if old and old["status"] not in ("termine", "complete"):
                fields["finished_at"] = now()
        if "review" in fields:
            fields["reviewed_at"] = now() if (fields["review"] or "").strip() else None
        if "finished_at" in b:
            fields["finished_at"] = b["finished_at"] or None
        if fields:
            fields["updated_at"] = now()
            cols = ", ".join(f"{k}=?" for k in fields)
            with conn() as con:
                con.execute(f"UPDATE games SET {cols} WHERE id=?", (*fields.values(), gid))
        return get_game(gid)

    def delete_game(self, gid):
        with conn() as con:
            con.execute("DELETE FROM games WHERE id=?", (gid,))
        for f in list(COVERS.glob(f"{gid}.*")) + list(COVERS.glob(f"{gid}_hero.*")):
            f.unlink(missing_ok=True)
        return {"ok": True}

    def set_cover(self, gid, b):
        """Nouvelle jaquette : adresse d'image, appid Steam, ou recherche auto."""
        if b.get("kind") == "hero":
            urls = ([b["url"].strip()] if b.get("url") else []) + (b.get("heroes") or [])
            if not urls or not download_hero(gid, urls):
                raise ValueError("Impossible de récupérer cette image.")
            return get_game(gid)
        urls = []
        if b.get("url"):
            urls.append(b["url"].strip())
        if b.get("covers"):
            urls += b["covers"]
        if b.get("steam_appid"):
            urls += steam_cover_candidates(int(b["steam_appid"]))
        name = download_cover(gid, urls) if urls else fetch_cover_for(gid)
        if not name:
            raise ValueError("Impossible de récupérer cette image.")
        return get_game(gid)

    def refresh_missing_covers(self):
        with conn() as con:
            con.execute("UPDATE games SET cover_url=NULL WHERE cover_url='none' AND cover_file IS NULL")
            con.execute("UPDATE games SET hero_url=NULL WHERE hero_url='none' AND hero_file IS NULL")
        covers_worker.event.set()
        return {"ok": True}

    def add_session(self, b):
        gid = int(b.get("game_id") or 0)
        minutes = int(b.get("minutes") or 0)
        if not gid or minutes <= 0:
            raise ValueError("Choisis un jeu et une durée.")
        date = b.get("date") or datetime.now().strftime("%Y-%m-%d")
        start = datetime.fromisoformat(f"{date}T{b.get('time') or '20:00'}")
        end = start + timedelta(minutes=minutes)
        with conn() as con:
            con.execute("INSERT INTO sessions(game_id,start,end,minutes,source,note) VALUES(?,?,?,?,'manuel',?)",
                        (gid, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"),
                         minutes, (b.get("note") or "").strip()))
            con.execute("UPDATE games SET status='en_cours' WHERE id=? AND status IN ('backlog','wishlist')", (gid,))
        return {"ok": True}

    def delete_session(self, sid):
        with conn() as con:
            con.execute("DELETE FROM sessions WHERE id=?", (sid,))
        return {"ok": True}

    # -- profil
    def save_profile(self, b):
        for k in ("username", "bio", "location", "backdrop_game"):
            if k in b:
                set_setting(k, (b[k] or "").strip()[:2000])
        if isinstance(b.get("extra"), dict):
            cur = profile_extra()
            for k, v in b["extra"].items():
                if k in PROFILE_EXTRA_DEFAULT:
                    if isinstance(v, dict) and isinstance(cur.get(k), dict):
                        cur[k].update({kk: vv for kk, vv in v.items() if kk in PROFILE_EXTRA_DEFAULT[k]})
                    else:
                        cur[k] = v
            set_setting("profile_extra", json.dumps(cur, ensure_ascii=False))
        if "favorites" in b:
            ids = [int(i) if i else None for i in (b["favorites"] or [])][:4]
            set_setting("favorites", json.dumps(ids))
        return profile()

    def save_banner(self, b):
        if b.get("remove"):
            for old in BASE.glob("banner.*"):
                old.unlink(missing_ok=True)
            return {"banner": None}
        r = self.save_avatar(b, stem="banner")
        return {"banner": banner_url()}

    def save_avatar(self, b, stem="avatar"):
        import base64
        m = re.match(r"data:image/(png|jpe?g|webp|gif);base64,(.+)", b.get("data") or "", re.S)
        if not m:
            raise ValueError("Image non reconnue (PNG, JPG, WEBP ou GIF).")
        data = base64.b64decode(m.group(2))
        if len(data) > 8_000_000:
            raise ValueError("Image trop lourde (8 Mo max).")
        for old in BASE.glob(f"{stem}.*"):
            old.unlink(missing_ok=True)
        ext = {"jpeg": "jpg"}.get(m.group(1), m.group(1))
        (BASE / f"{stem}.{ext}").write_bytes(data)
        return {"avatar": avatar_url()}

    def reset_ttb(self, gid):
        with conn() as con:
            con.execute("UPDATE games SET ttb_source=NULL WHERE id=? AND ttb_source='manuel'", (gid,))

    # -- listes
    def lists_all(self):
        with conn() as con:
            return list_summaries(con)

    def create_list(self, b):
        name = (b.get("name") or "").strip()
        if not name:
            raise ValueError("Donne un nom à ta liste.")
        t = now()
        with conn() as con:
            cur = con.execute("INSERT INTO lists(name,description,ranked,created_at,updated_at) VALUES(?,?,?,?,?)",
                              (name, (b.get("description") or "").strip(), 1 if b.get("ranked") else 0, t, t))
            lid = cur.lastrowid
            for i, gid in enumerate(b.get("game_ids") or []):
                con.execute("INSERT OR IGNORE INTO list_items(list_id,game_id,position) VALUES(?,?,?)", (lid, gid, i))
        return get_list(lid)

    def update_list(self, lid, b):
        fields = {k: b[k] for k in ("name", "description", "ranked") if k in b}
        if "ranked" in fields:
            fields["ranked"] = 1 if fields["ranked"] else 0
        fields["updated_at"] = now()
        with conn() as con:
            con.execute(f"UPDATE lists SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), lid))
        return get_list(lid)

    def delete_list(self, lid):
        with conn() as con:
            con.execute("DELETE FROM lists WHERE id=?", (lid,))
        return {"ok": True}

    def list_add(self, lid, b):
        gid = int(b.get("game_id") or 0)
        with conn() as con:
            pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM list_items WHERE list_id=?", (lid,)).fetchone()[0]
            con.execute("INSERT OR IGNORE INTO list_items(list_id,game_id,position) VALUES(?,?,?)", (lid, gid, pos))
            con.execute("UPDATE lists SET updated_at=? WHERE id=?", (now(), lid))
        return get_list(lid)

    def list_remove(self, lid, gid):
        with conn() as con:
            con.execute("DELETE FROM list_items WHERE list_id=? AND game_id=?", (lid, gid))
        return get_list(lid)

    def list_order(self, lid, b):
        with conn() as con:
            for i, gid in enumerate(b.get("game_ids") or []):
                con.execute("UPDATE list_items SET position=? WHERE list_id=? AND game_id=?", (i, lid, gid))
            con.execute("UPDATE lists SET updated_at=? WHERE id=?", (now(), lid))
        return get_list(lid)

    def save_settings(self, b):
        for k in ("steam_api_key", "steam_id", "steam_path", "rawg_key", "wow_forever_path"):
            if k in b:
                set_setting(k, (b[k] or "").strip())
        return {"ok": True}


# ---------------------------------------------------------------- mode application (fenêtre à part)

IS_WIN = sys.platform == "win32"
QUIT = threading.Event()
APP_DIR = Path(os.environ.get("LOCALAPPDATA") or BASE) / "gameLauncher"
ICON = BASE / "gamelauncher.ico"


def app_browser():
    """Edge (toujours présent sur Windows 10/11) ou Chrome, pour ouvrir une fenêtre d'appli sans barre d'adresse."""
    cands = []
    if IS_WIN:
        for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            root = os.environ.get(var)
            if root:
                cands += [os.path.join(root, r"Microsoft\Edge\Application\msedge.exe"),
                          os.path.join(root, r"Google\Chrome\Application\chrome.exe")]
    elif sys.platform == "darwin":
        cands += ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    else:
        import shutil
        cands += [shutil.which(n) or "" for n in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def open_window(url):
    exe = app_browser()
    if not exe:
        webbrowser.open(url)
        return
    profile = APP_DIR / "fenetre"
    profile.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1440,920",
                      "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=0x08000000 if IS_WIN else 0)


def launch_command():
    """Commande qui relance gameLauncher (pour les raccourcis et le démarrage de Windows)."""
    exe = os.environ.get("GAMELAUNCHER_EXE")
    if exe and os.path.isfile(exe):
        return exe, []
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return (str(pyw) if pyw.exists() else sys.executable), [str(Path(__file__).resolve())]


def autostart_enabled():
    if not IS_WIN:
        return False
    import winreg
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run")
        winreg.QueryValueEx(k, "gameLauncher")
        return True
    except OSError:
        return False


def set_autostart(on):
    if not IS_WIN:
        raise ValueError("Disponible seulement sous Windows.")
    import winreg
    k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                       winreg.KEY_SET_VALUE)
    if on:
        exe, args = launch_command()
        cmd = " ".join(f'"{a}"' for a in [exe, *args]) + " --background"
        winreg.SetValueEx(k, "gameLauncher", 0, winreg.REG_SZ, cmd)
    else:
        try:
            winreg.DeleteValue(k, "gameLauncher")
        except OSError:
            pass


def create_shortcuts():
    """Raccourcis gameLauncher sur le Bureau et dans le menu Démarrer."""
    if not IS_WIN:
        raise ValueError("Disponible seulement sous Windows.")
    exe, args = launch_command()
    q = lambda v: "'" + str(v).replace("'", "''") + "'"
    ps = f"""
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {{
  $l = $sh.CreateShortcut((Join-Path $dir 'gameLauncher.lnk'))
  $l.TargetPath = {q(exe)}
  $l.Arguments = {q(" ".join(f'"{a}"' for a in args))}
  $l.WorkingDirectory = {q(BASE)}
  $l.IconLocation = {q(str(ICON) + ",0" if ICON.exists() else exe + ",0")}
  $l.Description = 'gameLauncher : ta ludothèque'
  $l.Save()
}}"""
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       capture_output=True, text=True, timeout=30, creationflags=0x08000000)
    if r.returncode != 0:
        raise ValueError("Impossible de créer les raccourcis : " + (r.stderr or "").strip()[:200])
    return {"ok": True}


def system_info():
    return {"windows": IS_WIN, "autostart": autostart_enabled(), "window": bool(app_browser())}


def finalize_sessions():
    with watcher.lock, conn() as con:
        for a in watcher.active.values():
            mins = int((datetime.now() - a["start"]).total_seconds() // 60)
            if mins < MIN_SESSION_MIN:
                con.execute("DELETE FROM sessions WHERE id=?", (a["sid"],))
            else:
                con.execute("UPDATE sessions SET end=?, minutes=? WHERE id=?", (now(), mins, a["sid"]))
        watcher.active.clear()


def quit_app():
    """Ferme proprement : les sessions en cours sont enregistrées, puis le programme s'arrête."""
    finalize_sessions()
    threading.Timer(0.3, QUIT.set).start()
    return {"ok": True}


# ---------------------------------------------------------------- mises à jour automatiques

REPO = "uknw-4/gameLauncher"
UPDATABLE = {"gamelauncher.py", "index.html", "LISEZMOI.txt", "gamelauncher.ico", "icon.png", "VERSION", "gameLauncher.exe"}
SERVER = None
UPDATE = {"current": None, "latest": None, "available": False, "notes": "", "url": None, "checked_at": None,
          "state": "idle", "error": None}


def local_version():
    try:
        return (BASE / "VERSION").read_text(encoding="utf-8").strip() or "0"
    except OSError:
        return "0"


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")) or (0,)


def check_update():
    UPDATE["current"] = local_version()
    data = http_json(f"https://api.github.com/repos/{REPO}/releases/latest", 20)
    latest = (data.get("tag_name") or "").lstrip("vV")
    asset = next((a for a in data.get("assets", []) if a["name"].lower().endswith(".zip")), None)
    UPDATE.update(latest=latest, url=asset["browser_download_url"] if asset else None,
                  notes=(data.get("body") or "").split("\n---")[0].strip(), checked_at=now(),
                  available=bool(asset) and vtuple(latest) > vtuple(UPDATE["current"]))
    return dict(UPDATE)


def restart_app():
    """Relance gameLauncher (après une mise à jour) sans rouvrir de fenêtre."""
    def go():
        time.sleep(0.5)
        finalize_sessions()
        if SERVER:
            SERVER.shutdown()
            SERVER.server_close()
        exe, args = launch_command()
        subprocess.Popen([exe, *args, "--background"], cwd=str(BASE),
                         creationflags=0x08000000 if IS_WIN else 0, close_fds=True)
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()


def apply_update():
    """Télécharge la dernière version et remplace uniquement les fichiers de l'appli.
    Ta base de données, tes images et ton avatar ne sont jamais touchés."""
    import io, zipfile
    if not UPDATE.get("url"):
        check_update()
    if not UPDATE.get("available"):
        return {"ok": False, "message": "Tu as déjà la dernière version."}
    UPDATE["state"] = "downloading"
    try:
        data = http_get(UPDATE["url"], 120)
        z = zipfile.ZipFile(io.BytesIO(data))
        if "gamelauncher.py" not in {os.path.basename(n) for n in z.namelist()}:
            raise ValueError("Archive de mise à jour invalide.")
        for n in z.namelist():
            name = os.path.basename(n)
            if name not in UPDATABLE or n.endswith("/"):
                continue
            target, tmp = BASE / name, BASE / (name + ".new")
            tmp.write_bytes(z.read(n))
            try:
                os.replace(tmp, target)
            except OSError:
                pass  # fichier verrouillé (rare) : il sera remplacé au prochain démarrage
        UPDATE["state"] = "restarting"
        print(f"[{now()}] Mise à jour {UPDATE['current']} → {UPDATE['latest']}")
        restart_app()
        return {"ok": True}
    except Exception as e:
        UPDATE.update(state="error", error=str(e))
        raise ValueError(f"Mise à jour impossible : {e}")


def finish_pending_files():
    for f in BASE.glob("*.new"):
        try:
            os.replace(f, BASE / f.name[:-4])
        except OSError:
            pass


class Updater(threading.Thread):
    """Vérifie les mises à jour au démarrage puis toutes les 6 h, et les installe si l'option est active."""
    daemon = True

    def run(self):
        time.sleep(8)
        while True:
            try:
                check_update()
                if UPDATE["available"] and get_setting("auto_update", "1") == "1" and not watcher.active:
                    apply_update()
            except Exception as e:
                print("Mises à jour :", e)
            time.sleep(6 * 3600)


def server_running(url):
    try:
        urllib.request.urlopen(url + "/api/live", timeout=2).read()
        return True
    except Exception:
        return False


def main():
    background = "--background" in sys.argv          # démarrage avec Windows : pas de fenêtre
    no_window = background or "--no-browser" in sys.argv
    if sys.stdout is None:                             # lancé sans console (pythonw) : journal dans un fichier
        log = open(BASE / "gamelauncher.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    url = f"http://127.0.0.1:{PORT}"
    if server_running(url):                            # déjà lancé : on rouvre juste la fenêtre
        if not no_window:
            open_window(url)
        return
    finish_pending_files()
    init_db()
    global SERVER
    try:
        server = SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Le port {PORT} est déjà utilisé par un autre programme.")
        return
    watcher.start()
    covers_worker.start()
    covers_worker.event.set()
    ach_worker.start()
    ttb_worker.start()
    queue_missing_ttb()
    SteamSync().start()
    Updater().start()
    NewsSync().start()
    ach_list_worker.start()
    cardset_worker.start()
    queue_card_sets()
    queue_achievement_lists()
    if ach_auto():  # au démarrage : succès des jeux jamais synchronisés
        with conn() as con:
            ach_worker.add([r["id"] for r in con.execute(
                "SELECT id FROM games WHERE platform='PC' AND steam_appid IS NOT NULL AND ach_synced_at IS NULL "
                "AND (source='steam' OR steam_minutes>0 OR installed=1)").fetchall()])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[{now()}] gameLauncher lancé → {url}")
    if not no_window:
        open_window(url)
    if IS_WIN and not get_setting("shortcuts_done"):  # premier lancement : raccourcis Bureau + menu Démarrer
        try:
            create_shortcuts()
            set_setting("shortcuts_done", "1")
        except Exception as e:
            print("Raccourcis :", e)
    try:
        QUIT.wait()
    except KeyboardInterrupt:
        quit_app()
    server.shutdown()
    print(f"[{now()}] gameLauncher fermé")


if __name__ == "__main__":
    main()
