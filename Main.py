"""
main.py  -  SKORBORD: bagimsiz istatistik sitesi (FastAPI)
----------------------------------------------------------
Worker (sports_bot.py) ile AYNI Postgres'i okur. Veri toplamaz, gosterir.

Uc noktalar:
  GET /                -> index.html
  GET /api/summary     -> ozet sayilar
  GET /api/results     -> biten maclar (min_goals, limit ile filtre)
  GET /api/upcoming    -> yaklasan maclar + her oran icin tarihsel tutma %

Calistirma (Render web service):
  build:  pip install -r requirements.txt
  start:  uvicorn main:app --host 0.0.0.0 --port $PORT
Env:    DATABASE_URL  (worker'inkiyle ayni)
"""

import os
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

DATABASE_URL = os.environ["DATABASE_URL"]
BASE = Path(__file__).resolve().parent

app = FastAPI(title="SKORBORD")


def db():
    return psycopg2.connect(DATABASE_URL)


def query(sql, params=()):
    with db() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def init_db():
    """Tablolar yoksa olustur; toplayici henuz calismadan da site ayakta dursun."""
    try:
        with db() as conn, conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sb_matches (
                    id SERIAL PRIMARY KEY, source TEXT NOT NULL, ext_id TEXT NOT NULL,
                    league TEXT, home TEXT, away TEXT,
                    home_goals INT, away_goals INT, total_goals INT,
                    played_at TIMESTAMPTZ, notified BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMPTZ DEFAULT NOW(), UNIQUE (source, ext_id)
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sb_odds (
                    id SERIAL PRIMARY KEY, fixture_ext_id TEXT NOT NULL, market TEXT NOT NULL,
                    odd NUMERIC(6,2), bookmaker TEXT, home TEXT, away TEXT,
                    kickoff TIMESTAMPTZ, captured_at TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE (fixture_ext_id, market)
                );
            """)
            conn.commit()
    except Exception as e:
        print("init_db uyari:", e)


init_db()


# Her market icin "tuttu mu" kurali (biten macin sonucuna gore)
def is_hit(market, total, hg, ag):
    rules = {
        "OU2.5:Over":  total >= 3,
        "OU2.5:Under": total <= 2,
        "OU3.5:Over":  total >= 4,
        "OU3.5:Under": total <= 3,
        "1X2:Home":    hg > ag,
        "1X2:Draw":    hg == ag,
        "1X2:Away":    ag > hg,
    }
    return rules.get(market)


def hit_rate(market, odd):
    """Bu market+oran TAM olarak gecmiste hangi biten maclarda vardi, kaci tuttu."""
    rows = query("""
        SELECT m.total_goals, m.home_goals, m.away_goals
        FROM sb_odds o
        JOIN sb_matches m
          ON m.ext_id = o.fixture_ext_id AND m.source = 'api-football'
        WHERE o.market = %s AND o.odd = %s
    """, (market, odd))
    total = len(rows)
    if total == 0:
        return {"sample": 0, "hits": 0, "rate": None}
    hits = sum(1 for r in rows
               if is_hit(market, r["total_goals"], r["home_goals"], r["away_goals"]))
    return {"sample": total, "hits": hits, "rate": round(hits * 100 / total)}


MARKET_LABELS = {
    "1X2:Home": "MS 1", "1X2:Draw": "MS X", "1X2:Away": "MS 2",
    "OU2.5:Over": "2.5 Üst", "OU2.5:Under": "2.5 Alt",
    "OU3.5:Over": "3.5 Üst", "OU3.5:Under": "3.5 Alt",
}
MARKET_ORDER = ["1X2:Home", "1X2:Draw", "1X2:Away",
                "OU2.5:Over", "OU2.5:Under", "OU3.5:Over", "OU3.5:Under"]


@app.get("/", response_class=HTMLResponse)
def index():
    return (BASE / "index.html").read_text(encoding="utf-8")


@app.get("/api/summary")
def summary():
    s = query("""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE total_goals >= 4) AS high,
               ROUND(AVG(total_goals), 2) AS avg_goals
        FROM sb_matches
    """)[0]
    odds = query("SELECT COUNT(DISTINCT fixture_ext_id) AS n FROM sb_odds")[0]
    return JSONResponse({
        "total": s["total"] or 0,
        "high": s["high"] or 0,
        "avg_goals": float(s["avg_goals"]) if s["avg_goals"] is not None else 0.0,
        "odds_fixtures": odds["n"] or 0,
    })


@app.get("/api/results")
def results(min_goals: int = 0, limit: int = 60):
    limit = max(1, min(limit, 200))
    rows = query("""
        SELECT league, home, away, home_goals, away_goals, total_goals,
               played_at, source
        FROM sb_matches
        WHERE total_goals >= %s
        ORDER BY played_at DESC NULLS LAST, id DESC
        LIMIT %s
    """, (min_goals, limit))
    for r in rows:
        r["played_at"] = r["played_at"].isoformat() if r["played_at"] else None
    return JSONResponse(rows)


@app.get("/api/upcoming")
def upcoming():
    fixtures = query("""
        SELECT DISTINCT fixture_ext_id, home, away, kickoff
        FROM sb_odds
        WHERE kickoff > NOW()
        ORDER BY kickoff ASC
        LIMIT 30
    """)
    out = []
    for fx in fixtures:
        odds_rows = query("""
            SELECT market, odd, bookmaker
            FROM sb_odds
            WHERE fixture_ext_id = %s
        """, (fx["fixture_ext_id"],))
        by_market = {r["market"]: r for r in odds_rows}
        markets = []
        for mk in MARKET_ORDER:
            if mk not in by_market:
                continue
            odd = float(by_market[mk]["odd"]) if by_market[mk]["odd"] is not None else None
            stat = hit_rate(mk, by_market[mk]["odd"])
            markets.append({
                "market": mk,
                "label": MARKET_LABELS.get(mk, mk),
                "odd": odd,
                "sample": stat["sample"],
                "rate": stat["rate"],
            })
        out.append({
            "home": fx["home"],
            "away": fx["away"],
            "kickoff": fx["kickoff"].isoformat() if fx["kickoff"] else None,
            "bookmaker": odds_rows[0]["bookmaker"] if odds_rows else None,
            "markets": markets,
        })
    return JSONResponse(out)


@app.get("/api/scan")
def scan(odd: str, market: str = "ou"):
    """Verilen orana TAM esit, yaklasan maclari tara. Her biri icin tarihsel tutma %."""
    if market == "1x2":
        markets = ["1X2:Home", "1X2:Draw", "1X2:Away"]
    elif market == "all":
        markets = MARKET_ORDER
    else:  # 'ou' -> ust/alt
        markets = ["OU2.5:Over", "OU2.5:Under", "OU3.5:Over", "OU3.5:Under"]

    rows = query("""
        SELECT fixture_ext_id, home, away, kickoff, market, odd
        FROM sb_odds
        WHERE kickoff > NOW()
          AND odd = %s::numeric
          AND market = ANY(%s)
        ORDER BY kickoff ASC
    """, (odd, markets))

    out = []
    for r in rows:
        stat = hit_rate(r["market"], r["odd"])
        out.append({
            "home": r["home"], "away": r["away"],
            "kickoff": r["kickoff"].isoformat() if r["kickoff"] else None,
            "market": r["market"],
            "label": MARKET_LABELS.get(r["market"], r["market"]),
            "odd": float(r["odd"]) if r["odd"] is not None else None,
            "sample": stat["sample"],
            "rate": stat["rate"],
        })
    return JSONResponse(out)
