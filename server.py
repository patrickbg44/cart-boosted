"""Serveur Cart Boosted : sert le jeu + reçoit, avec l'accord des joueurs, leur état en direct.
Les administrateurs (mot de passe dans la variable ADMIN_PASSWORD) voient la liste des joueurs en ligne.
Lancement : python server.py   (variable PORT fournie par Render)
"""
import asyncio, hmac, json, os, random, re, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from aiohttp import web, WSMsgType

import accounts, clubs, duel, store

HERE = os.path.dirname(os.path.abspath(__file__))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
STATIC = {"/": "Cart-Boosted.html", "/index.html": "Cart-Boosted.html", "/Cart-Boosted.html": "Cart-Boosted.html", "/manifest.webmanifest": "manifest.webmanifest",
          "/sw.js": "sw.js", "/three.min.js": "three.min.js", "/signed.json": "signed.json", "/cartes-perso.json": "cartes-perso.json", "/icon-192.png": "icon-192.png", "/logo.png": "logo.png", "/icon-512.png": "icon-512.png"}
STATIC.update({"/animaux/%02d.jpg" % i: "animaux/%02d.jpg" % i for i in range(48)})  # photos des cartes
TYPES = {".jpg": "image/jpeg", ".html": "text/html; charset=utf-8", ".js": "application/javascript", ".png": "image/png",
         ".webmanifest": "application/manifest+json", ".json": "application/json"}
DATA_FILE = os.environ.get("DATA_FILE") or os.path.join(HERE, "published.json")  # éditions signées publiées (sauvegarde au mieux : le disque gratuit de Render est temporaire)
PUBLISHED = []  # {id, idx, sig, copies, claims: {pid: n}, at}
try:
    with open(DATA_FILE, encoding="utf8") as _f:
        PUBLISHED = json.load(_f)
except Exception:
    PUBLISHED = []


# ---- Sécurité : limites de débit, verrouillage admin, alertes ----
HITS = {}        # (ip, groupe) -> [horodatages]
FAILS = {}       # ip -> [horodatages d'échecs de mot de passe admin]
IP_PIDS = {}     # ip -> {pid: dernier vu} : détecte les faux comptes en série
ALERTS = []      # alertes affichées dans l'admin (garde les 200 dernières)
ALERT_SEEN = {}  # (clé) -> heure : évite le spam d'alertes identiques
MAX_BODY = 64 * 1024
LIMITS = {"pull": (10, 60), "claim": (10, 60), "au_create": (10, 60), "bid": (40, 60), "enter": (20, 60), "cheat": (10, 60), "register": (5, 3600), "auth": (10, 60), "sync": (40, 60), "duel": (30, 60), "club": (60, 60), "chat": (12, 60), "club_new": (5, 3600), "other": (90, 60)}


def client_ip(request):
    """Adresse du visiteur. Derrière Render, la dernière valeur de X-Forwarded-For est ajoutée par Render (non falsifiable)."""
    xf = request.headers.get("X-Forwarded-For", "")
    ip = xf.split(",")[-1].strip() if xf else (request.remote or "?")
    return ip[:64] or "?"


def rate_ok(request, group="other"):
    n, per = LIMITS.get(group, LIMITS["other"])
    key, now = (client_ip(request), group), time.time()
    lst = [t for t in HITS.get(key, []) if now - t < per]
    if len(lst) >= n:
        HITS[key] = lst
        add_alert("debit", "Trop de requêtes « %s » depuis une même adresse" % group, ip=client_ip(request), dedupe=600)
        return False
    lst.append(now)
    HITS[key] = lst
    if len(HITS) > 20000:
        for k in [k for k, v in HITS.items() if not v or now - v[-1] > 300]:
            HITS.pop(k, None)
    return True


async def body(request):
    """Corps JSON de la requête, seulement si c'est un objet."""
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def too_many():
    return web.json_response({"error": "slow"}, status=429)


def locked(ip):
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 600]
    return len(FAILS[ip]) >= 5


def admin_ok(pw, request_or_ip):
    """Vérifie le mot de passe admin, avec verrouillage de 10 minutes après 5 échecs."""
    ip = request_or_ip if isinstance(request_or_ip, str) else client_ip(request_or_ip)
    if locked(ip):
        return False
    ok = bool(ADMIN_PASSWORD) and hmac.compare_digest(str(pw or "").strip().encode(), ADMIN_PASSWORD.encode())
    if not ok:
        FAILS.setdefault(ip, []).append(time.time())
        add_alert("admin", "Mauvais mot de passe admin" + (" : adresse verrouillée 10 min" if locked(ip) else ""), ip=ip, dedupe=60)
    return ok


async def denied(request):
    """Refus expliqué : pas de mot de passe réglé, adresse bloquée, ou mot de passe faux."""
    await asyncio.sleep(1)
    ip = client_ip(request)
    if not ADMIN_PASSWORD:
        return web.json_response({"error": "unset"}, status=403)
    if locked(ip):
        return web.json_response({"error": "locked", "wait": max(1, int((600 - (time.time() - FAILS[ip][-5])) // 60) + 1)}, status=403)
    return web.json_response({"error": "denied", "left": 5 - len(FAILS.get(ip, []))}, status=403)


def clean_text(v, n=24, default=""):
    """Texte sûr pour l'affichage : lettres, chiffres, espaces et ponctuation simple (pas de HTML)."""
    t = re.sub(r"[^\w \-_.!?'’éèêëàâäîïôöùûüçÉÈÀÇ]", "", str(v or ""), flags=re.UNICODE).strip()[:n]
    return t or default


def add_alert(kind, detail, pid="", name="", ip="", dedupe=3600):
    key = (kind, pid or ip, detail)
    now = time.time()
    if now - ALERT_SEEN.get(key, 0) < dedupe:
        return
    ALERT_SEEN[key] = now
    if len(ALERT_SEEN) > 5000:
        for k in [k for k, t in ALERT_SEEN.items() if now - t > 3600]:
            ALERT_SEEN.pop(k, None)
    a = {"kind": kind, "detail": str(detail)[:200], "pid": (pid or "")[:40], "name": clean_text(name, 24), "ip": (ip or "")[:3] + "…" if ip else "", "at": int(now)}
    ALERTS.append(a)
    del ALERTS[:-200]
    try:
        asyncio.get_event_loop().create_task(broadcast({"t": "alert", "a": a}))
    except RuntimeError:
        pass


def note_pid(request, pid):
    """Repère une même adresse qui crée beaucoup de joueurs différents (faux comptes pour piller les cartes signées)."""
    ip, now = client_ip(request), time.time()
    d = IP_PIDS.setdefault(ip, {})
    d[pid] = now
    for k in [k for k, t in d.items() if now - t > 3600]:
        d.pop(k, None)
    if len(d) >= 6:
        add_alert("multi", "%d joueurs différents depuis une même adresse en 1 h" % len(d), pid=pid, ip=ip, dedupe=1800)
    if len(IP_PIDS) > 5000:
        for k in [k for k, v in IP_PIDS.items() if not v]:
            IP_PIDS.pop(k, None)


def save_published():
    store.later("published", PUBLISHED)
    try:
        with open(DATA_FILE, "w", encoding="utf8") as f:
            json.dump(PUBLISHED, f)
    except Exception:
        pass


# ---- Saison choisie par l'administrateur pour tous les joueurs ----
SEASON_FILE = os.environ.get("SEASON_FILE") or os.path.join(HERE, "season.json")  # même limite que les autres : disque temporaire sur Render gratuit
SEASON = {"set": False, "season": None}  # set=False : le serveur ne sait rien (le jeu de l'admin renvoie alors son choix)
try:
    with open(SEASON_FILE, encoding="utf8") as _f:
        SEASON = json.load(_f)
except Exception:
    SEASON = {"set": False, "season": None}


def clean_label(v, n):
    return "".join(ch for ch in str(v or "") if ch.isprintable() and ch not in "<>&`\x22\x27").strip()[:n]


# ---- Cadeaux du calendrier de Noël choisis par l'administrateur ----
XMAS_FILE = os.environ.get("XMAS_FILE") or os.path.join(HERE, "noel.json")
XMAS = {"set": False, "gifts": {}}  # set=False : le serveur ne sait rien (le jeu de l'admin renvoie alors ses cadeaux)
try:
    with open(XMAS_FILE, encoding="utf8") as _f:
        XMAS = json.load(_f)
except Exception:
    XMAS = {"set": False, "gifts": {}}


def clean_gifts(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for day, g in raw.items():
        if not (isinstance(day, str) and day.isdigit() and 1 <= int(day) <= 25 and isinstance(g, dict)):
            continue
        t, val, n = g.get("t"), g.get("v"), g.get("n")
        num = isinstance(val, int) and not isinstance(val, bool)
        if t == "berry" and num and 1 <= val <= 100000:
            out[day] = {"t": t, "v": val}
        elif t == "potion" and val in ("force", "chance", "poison") and isinstance(n, int) and 1 <= n <= 99:
            out[day] = {"t": t, "v": val, "n": n}
        elif t == "pack" and num and 0 <= val < 50:
            out[day] = {"t": t, "v": val}
        elif t == "card" and num and 0 <= val < 5000:
            out[day] = {"t": t, "v": val}
    return out


async def api_xmas(request):
    return web.json_response(XMAS, headers={"Cache-Control": "no-store"})


async def api_xmas_set(request):
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    if not admin_ok(data.get("pw", ""), request):
        return await denied(request)
    XMAS.update({"set": True, "gifts": clean_gifts(data.get("gifts"))})
    store.later("xmas", XMAS)
    try:
        with open(XMAS_FILE, "w", encoding="utf8") as f:
            json.dump(XMAS, f)
    except Exception:
        pass
    return web.json_response(XMAS)


async def api_season(request):
    return web.json_response(SEASON, headers={"Cache-Control": "no-store"})


async def api_season_set(request):
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    if not admin_ok(data.get("pw", ""), request):
        return await denied(request)
    s = data.get("season")
    if s is not None:
        if not isinstance(s, dict) or not clean_label(s.get("n"), 40):
            return web.json_response({"error": "invalid"}, status=400)
        c, skin = str(s.get("c") or ""), str(s.get("skin") or "")
        s = {"n": clean_label(s.get("n"), 40), "e": clean_label(s.get("e"), 6), "t": clean_label(s.get("t"), 90),
             "c": c if re.fullmatch(r"#[0-9a-fA-F]{6}", c) else "#ffd86b", "skin": skin if re.fullmatch(r"[A-Za-z]{1,20}", skin) else ""}
    SEASON.update({"set": True, "season": s})
    store.later("season", SEASON)
    try:
        with open(SEASON_FILE, "w", encoding="utf8") as f:
            json.dump(SEASON, f)
    except Exception:
        pass
    return web.json_response(SEASON)


# ---- Tombola de fin de journée ----
RAFFLE_FILE = os.environ.get("RAFFLE_FILE") or os.path.join(HERE, "raffle.json")
RAFFLE_TZ = ZoneInfo(os.environ.get("RAFFLE_TZ", "Europe/Paris"))
RAFFLE_HOUR = int(os.environ.get("RAFFLE_HOUR", "23"))
RAFFLE_WINNERS = 3
RAFFLE_CLAIM_DAYS = 14
RAFFLE = {"entries": {}, "results": {}}  # entries[day][pid] = {name, tickets} ; results[day] = {winners, drawn, claims, players, total}
try:
    with open(RAFFLE_FILE, encoding="utf8") as _f:
        RAFFLE = json.load(_f)
except Exception:
    RAFFLE = {"entries": {}, "results": {}}


def save_raffle():
    store.later("raffle", RAFFLE)
    try:
        with open(RAFFLE_FILE, "w", encoding="utf8") as f:
            json.dump(RAFFLE, f)
    except Exception:
        pass


def rf_now():
    return datetime.now(RAFFLE_TZ)


def rf_draw_time(day):
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, RAFFLE_HOUR, 0, tzinfo=RAFFLE_TZ)


def rf_current_day(now=None):
    now = now or rf_now()
    t = now.replace(hour=RAFFLE_HOUR, minute=0, second=0, microsecond=0)
    return (now.date() + (timedelta(days=1) if now >= t else timedelta(0))).isoformat()


def rf_draw(day):
    """Tirage pondéré par les tickets, sans remise : 3 joueurs différents au maximum."""
    entries = RAFFLE["entries"].get(day, {})
    pool = [(pid, e) for pid, e in entries.items() if e.get("tickets", 0) > 0]
    total = sum(e["tickets"] for _, e in pool)
    winners = []
    for _ in range(RAFFLE_WINNERS):
        if not pool:
            break
        r = random.uniform(0, sum(e["tickets"] for _, e in pool))
        acc = 0
        for i, (pid, e) in enumerate(pool):
            acc += e["tickets"]
            if r <= acc or i == len(pool) - 1:
                winners.append({"pid": pid, "name": e["name"], "tickets": e["tickets"]})
                pool.pop(i)
                break
    RAFFLE["results"][day] = {"winners": winners, "drawn": time.time(), "claims": {}, "players": len(entries), "total": total}
    # ménage : on garde 30 jours
    for d in sorted(RAFFLE["entries"])[:-30]:
        RAFFLE["entries"].pop(d, None)
    for d in sorted(RAFFLE["results"])[:-30]:
        RAFFLE["results"].pop(d, None)
    save_raffle()
    return RAFFLE["results"][day]


def rf_check_due():
    for day in list(RAFFLE["entries"]):
        if day not in RAFFLE["results"] and rf_now() >= rf_draw_time(day):
            rf_draw(day)


async def raffle_loop(app):
    while True:
        try:
            rf_check_due()
        except Exception:
            pass
        await asyncio.sleep(15)


async def raffle_start(app):
    app["raffle_task"] = asyncio.create_task(raffle_loop(app))


async def raffle_stop(app):
    app["raffle_task"].cancel()


def _pid(v):
    p = re.sub(r"[^A-Za-z0-9_-]", "", str(v or ""))[:40]
    return p if len(p) >= 2 else ""


async def api_raffle_enter(request):
    if not rate_ok(request, "enter"):
        return too_many()
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    rf_check_due()
    pid, day, tickets = _pid(data.get("pid")), str(data.get("day") or ""), data.get("tickets")
    if pid:
        note_pid(request, pid)
    cur = rf_current_day()
    if not pid or not isinstance(tickets, int) or isinstance(tickets, bool) or not (1 <= tickets <= 500):
        return web.json_response({"error": "invalid", "day": cur}, status=400)
    if day != cur:
        return web.json_response({"error": "day", "day": cur}, status=400)
    if day in RAFFLE["results"]:
        return web.json_response({"error": "drawn", "day": cur}, status=409)
    name = clean_text(data.get("name"), 24, "Joueur")
    e = RAFFLE["entries"].setdefault(day, {})
    if pid not in e and len(e) >= 5000:
        return web.json_response({"error": "full"}, status=400)
    old = e.get(pid, {}).get("tickets", 0)
    e[pid] = {"name": name, "tickets": max(old, tickets)}
    if tickets >= 400:
        add_alert("tickets", "%d tickets de tombola d'un coup" % tickets, pid=pid, name=name)
    save_raffle()
    return web.json_response({"ok": True, "tickets": e[pid]["tickets"], "day": day})


async def api_raffle(request):
    rf_check_due()
    pid, cur = _pid(request.query.get("pid")), rf_current_day()
    e = RAFFLE["entries"].get(cur, {})
    last_day = max(RAFFLE["results"], default=None, key=lambda d: RAFFLE["results"][d]["drawn"])
    last = None
    if last_day:
        r = RAFFLE["results"][last_day]
        last = {"day": last_day, "winners": [w["name"] for w in r["winners"]], "players": r["players"], "total": r["total"], "drawn": r["drawn"]}
    now = rf_now()
    pending = [d for d, r in RAFFLE["results"].items() if pid and any(w["pid"] == pid for w in r["winners"]) and not r["claims"].get(pid) and (now.date() - datetime.strptime(d, "%Y-%m-%d").date()).days <= RAFFLE_CLAIM_DAYS]
    return web.json_response({"day": cur, "next_draw": int(rf_draw_time(cur).timestamp()), "players": len(e), "total": sum(x["tickets"] for x in e.values()), "mine": e.get(pid, {}).get("tickets", 0), "last": last, "pending": sorted(pending), "hour": RAFFLE_HOUR, "winners": RAFFLE_WINNERS}, headers={"Cache-Control": "no-store"})


async def api_raffle_claim(request):
    if not rate_ok(request):
        return too_many()
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    pid, day = _pid(data.get("pid")), str(data.get("day") or "")
    r = RAFFLE["results"].get(day)
    if not pid or not r or not any(w["pid"] == pid for w in r["winners"]):
        return web.json_response({"error": "notwinner"}, status=403)
    if r["claims"].get(pid):
        return web.json_response({"error": "already"}, status=409)
    r["claims"][pid] = int(time.time())
    save_raffle()
    return web.json_response({"ok": True, "day": day})


async def api_raffle_draw(request):
    """Tirage immédiat (administrateur) : sert aux essais ou à avancer un tirage."""
    data = await body(request) or {}
    ok = admin_ok(data.get("pw", ""), request)
    if not ok:
        return await denied(request)
    day = rf_current_day()
    if day in RAFFLE["results"]:
        return web.json_response({"error": "drawn"}, status=409)
    r = rf_draw(day)
    return web.json_response({"ok": True, "day": day, "winners": [w["name"] for w in r["winners"]]})


# ---- Hôtel des ventes (enchères entre joueurs) ----
AUCTION_FILE = os.environ.get("AUCTION_FILE") or os.path.join(HERE, "auctions.json")
AUCTION_MIN_SECONDS = int(os.environ.get("AUCTION_MIN_SECONDS", "300"))
AUCTION_MAX_SECONDS = 86400
AUCTION_FEE = 0.05
AUCTION_MAX_ACTIVE = 5
AUCTION_SNIPE = int(os.environ.get("AUCTION_SNIPE_SECONDS", "60"))
AU = {"auctions": [], "pending": {}, "seq": 0}  # pending[pid] = {berries, cards, notes}
try:
    with open(AUCTION_FILE, encoding="utf8") as _f:
        AU = json.load(_f)
except Exception:
    AU = {"auctions": [], "pending": {}, "seq": 0}


def save_auctions():
    store.later("auctions", AU)
    try:
        with open(AUCTION_FILE, "w", encoding="utf8") as f:
            json.dump(AU, f)
    except Exception:
        pass


def au_pend(pid):
    return AU["pending"].setdefault(pid, {"berries": 0, "cards": [], "notes": []})


def au_min_next(a):
    cur = a["current"]
    return a["start"] if a["bids"] == 0 else cur + max(5, -(-cur * 5 // 100))


def au_settle(now=None):
    now = now or time.time()
    changed = False
    for a in AU["auctions"]:
        if a["status"] != "open" or a["ends"] > now:
            continue
        changed = True
        if a["bids"] > 0:
            a["status"] = "sold"
            gain = int(a["current"] * (1 - AUCTION_FEE))
            p = au_pend(a["seller_pid"]); p["berries"] += gain; p["notes"].append("Vendue : %s pour %d Berrys (+%d après frais)" % ("carte", a["current"], gain))
            w = au_pend(a["bidder_pid"]); w["cards"].append(a["card"]); w["notes"].append("Enchère gagnée pour %d Berrys" % a["current"])
        else:
            a["status"] = "unsold"
            p = au_pend(a["seller_pid"]); p["cards"].append(a["card"]); p["notes"].append("Aucune enchère : ta carte te revient")
    # ménage : on garde 7 jours d'historique
    AU["auctions"] = [a for a in AU["auctions"] if a["status"] == "open" or now - a["ends"] < 7 * 86400]
    if changed:
        save_auctions()


async def auction_loop(app):
    while True:
        try:
            au_settle()
        except Exception:
            pass
        await asyncio.sleep(5)


async def auction_start(app):
    app["auction_task"] = asyncio.create_task(auction_loop(app))


async def auction_stop(app):
    app["auction_task"].cancel()


def au_view(a, pid=""):
    return {"id": a["id"], "seller": a["seller"], "mine": a["seller_pid"] == pid, "leading": bool(pid) and a["bidder_pid"] == pid, "card": a["card"], "start": a["start"], "current": a["current"], "bids": a["bids"], "bidder": a["bidder"], "ends": a["ends"], "next": au_min_next(a), "status": a["status"]}


async def api_au_create(request):
    if not rate_ok(request, "au_create"):
        return too_many()
    d = await body(request)
    if d is None:
        return web.json_response({"error": "json"}, status=400)
    au_settle()
    pid = _pid(d.get("pid")); card = d.get("card") if isinstance(d.get("card"), dict) else {}
    idx, start, secs = card.get("idx"), d.get("start"), d.get("secs")
    sig = clean_text(card.get("sig"), 16)
    ok = pid and isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < 5000 and isinstance(start, int) and not isinstance(start, bool) and 10 <= start <= 1000000 and isinstance(secs, int) and AUCTION_MIN_SECONDS <= secs <= AUCTION_MAX_SECONDS
    if not ok:
        return web.json_response({"error": "invalid"}, status=400)
    note_pid(request, pid)
    if sum(1 for a in AU["auctions"] if a["status"] == "open") >= 500:
        return web.json_response({"error": "full"}, status=409)
    if sum(1 for a in AU["auctions"] if a["status"] == "open" and a["seller_pid"] == pid) >= AUCTION_MAX_ACTIVE:
        return web.json_response({"error": "toomany"}, status=409)
    AU["seq"] += 1
    name = clean_text(d.get("name"), 24, "Joueur")
    c = {"idx": idx}
    if len(sig) >= 2:
        c["sig"] = sig; c["ed"] = clean_text(card.get("ed"), 12)
    a = {"id": "a%d" % AU["seq"], "seller_pid": pid, "seller": name, "card": c, "start": start, "current": start, "bids": 0, "bidder_pid": "", "bidder": "", "ends": time.time() + secs, "status": "open"}
    AU["auctions"].append(a)
    save_auctions()
    return web.json_response({"ok": True, "auction": au_view(a, pid)})


async def api_auctions(request):
    au_settle()
    pid = _pid(request.query.get("pid"))
    op = [au_view(a, pid) for a in AU["auctions"] if a["status"] == "open"]
    p = AU["pending"].get(pid, {"berries": 0, "cards": [], "notes": []})
    return web.json_response({"now": time.time(), "list": sorted(op, key=lambda x: x["ends"]), "pending": {"berries": p["berries"], "cards": len(p["cards"]), "notes": p["notes"][-5:]}, "fee": AUCTION_FEE, "max": AUCTION_MAX_ACTIVE}, headers={"Cache-Control": "no-store"})


async def api_au_bid(request):
    if not rate_ok(request, "bid"):
        return too_many()
    d = await body(request)
    if d is None:
        return web.json_response({"error": "json"}, status=400)
    au_settle()
    pid = _pid(d.get("pid")); amount = d.get("amount")
    a = next((x for x in AU["auctions"] if x["id"] == d.get("id")), None)
    if not pid or not a or a["status"] != "open":
        return web.json_response({"error": "closed"}, status=404)
    if a["seller_pid"] == pid:
        return web.json_response({"error": "own"}, status=403)
    if a["bidder_pid"] == pid:
        return web.json_response({"error": "leading"}, status=409)
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < au_min_next(a) or amount > 1000000:
        return web.json_response({"error": "low", "next": au_min_next(a)}, status=400)
    if a["bids"] > 0:
        old = au_pend(a["bidder_pid"]); old["berries"] += a["current"]; old["notes"].append("Tu as été dépassé(e) : %d Berrys remboursés" % a["current"])
    a["current"], a["bids"], a["bidder_pid"] = amount, a["bids"] + 1, pid
    a["bidder"] = clean_text(d.get("name"), 24, "Joueur")
    if a["ends"] - time.time() < AUCTION_SNIPE:
        a["ends"] = time.time() + AUCTION_SNIPE
    save_auctions()
    return web.json_response({"ok": True, "auction": au_view(a, pid)})


async def api_au_cancel(request):
    if not rate_ok(request):
        return too_many()
    d = await body(request)
    if d is None:
        return web.json_response({"error": "json"}, status=400)
    pid = _pid(d.get("pid"))
    a = next((x for x in AU["auctions"] if x["id"] == d.get("id")), None)
    if not a or a["seller_pid"] != pid or a["status"] != "open":
        return web.json_response({"error": "notfound"}, status=404)
    if a["bids"] > 0:
        return web.json_response({"error": "hasbids"}, status=409)
    a["status"] = "cancelled"
    au_pend(pid)["cards"].append(a["card"])
    save_auctions()
    return web.json_response({"ok": True})


async def api_au_collect(request):
    if not rate_ok(request):
        return too_many()
    d = await body(request)
    if d is None:
        return web.json_response({"error": "json"}, status=400)
    au_settle()
    pid = _pid(d.get("pid"))
    p = AU["pending"].pop(pid, None) or {"berries": 0, "cards": [], "notes": []}
    if p["berries"] or p["cards"]:
        save_auctions()
    return web.json_response({"ok": True, "berries": p["berries"], "cards": p["cards"], "notes": p["notes"]})


PLAYERS = {}   # id -> dict (état public)
ADMINS = set() # sockets admin
SOCKETS = {}   # ip -> nombre de connexions ouvertes
MAX_SOCKETS_PER_IP = 40
MAX_SHOT = 120_000


SHOT_RE = re.compile(r"data:image/jpeg;base64,[A-Za-z0-9+/]+={0,2}")


def _num(v):
    t = str(v)
    return int(t) if re.fullmatch(r"-?[0-9]{1,12}", t) else 0


def clean(data, ws_id):
    shot = data.get("shot")
    if not (isinstance(shot, str) and len(shot) <= MAX_SHOT and SHOT_RE.fullmatch(shot)):
        shot = None
    sc = data.get("score")
    return {
        "id": ws_id,
        "name": clean_text(data.get("name"), 24, "?"),
        "page": clean_text(data.get("page"), 20),
        "berries": clean_text(data.get("berries"), 12) if data.get("berries") != "∞" else "∞",
        "cards": _num(data.get("cards")),
        "battles": _num(data.get("battles")),
        "wins": _num(data.get("wins")),
        "mode": clean_text(data.get("mode"), 10) or None,
        "round": data.get("round") if isinstance(data.get("round"), int) else None,
        "score": sc if isinstance(sc, list) and len(sc) == 2 and all(isinstance(x, int) for x in sc) else None,
        "season": data.get("season") if isinstance(data.get("season"), int) else None,
        "shot": shot,
        "seen": time.time(),
    }


async def broadcast(msg):
    if not ADMINS:
        return
    txt = json.dumps(msg)
    for a in list(ADMINS):
        try:
            await a.send_str(txt)
        except Exception:
            ADMINS.discard(a)


async def ws_handler(request):
    if SOCKETS.get(client_ip(request), 0) >= MAX_SOCKETS_PER_IP:
        return web.Response(status=429, text="429")
    ws = web.WebSocketResponse(max_msg_size=300_000, heartbeat=25)
    await ws.prepare(request)
    pid = None
    is_admin = False
    ip = client_ip(request)
    last_msg = 0.0
    SOCKETS[ip] = SOCKETS.get(ip, 0) + 1
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            nowm = time.time()
            if nowm - last_msg < 0.3:  # trop de messages à la suite : on ignore
                continue
            last_msg = nowm
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            t = data.get("t")
            if t == "admin":
                if locked(ip):
                    await ws.send_str(json.dumps({"t": "denied", "locked": True}))
                    continue
                ok = admin_ok(data.get("pw", ""), ip)
                if ok:
                    is_admin = True
                    ADMINS.add(ws)
                    await ws.send_str(json.dumps({"t": "players", "list": list(PLAYERS.values())}))
                    await ws.send_str(json.dumps({"t": "alerts", "list": ALERTS[-100:]}))
                else:
                    await asyncio.sleep(1)  # freine les essais de mot de passe
                    await ws.send_str(json.dumps({"t": "denied"}))
            elif t == "state" and data.get("share") is True:  # uniquement avec l'accord du joueur
                new_pid = _pid(data.get("id"))
                if not new_pid or (pid and new_pid != pid):  # une connexion = un seul joueur
                    continue
                if new_pid not in PLAYERS and len(PLAYERS) >= 1000:
                    continue
                pid = new_pid
                note_pid(request, pid)
                PLAYERS[pid] = clean(data, pid)
                await broadcast({"t": "player", "p": PLAYERS[pid]})
    finally:
        SOCKETS[ip] -= 1
        if SOCKETS[ip] <= 0:
            SOCKETS.pop(ip, None)
        ADMINS.discard(ws)
        if pid and not is_admin:
            PLAYERS.pop(pid, None)
            await broadcast({"t": "gone", "id": pid})
    return ws


async def static(request):
    name = STATIC.get(request.path)
    if not name:
        return web.Response(status=404, text="404")
    path = os.path.join(HERE, name)
    if not os.path.isfile(path):
        return web.Response(status=404, text="404")
    headers = {"Content-Type": TYPES.get(os.path.splitext(name)[1], "application/octet-stream")}
    if name in ("sw.js", "Cart-Boosted.html"):
        headers["Cache-Control"] = "no-cache"
    return web.FileResponse(path, headers=headers)


def pub_view(p):
    return {"id": p["id"], "idx": p["idx"], "sig": p["sig"], "copies": p["copies"], "left": max(0, p["copies"] - len(p["claims"])), "at": p["at"]}


async def api_publish(request):
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    ok = admin_ok(data.get("pw", ""), request)
    if not ok:
        return await denied(request)
    idx, sig, copies = data.get("idx"), clean_text(data.get("sig"), 16), data.get("copies")
    if not (isinstance(idx, int) and 0 <= idx < 5000 and 2 <= len(sig) <= 16 and isinstance(copies, int) and 1 <= copies <= 500):
        return web.json_response({"error": "invalid"}, status=400)
    if len(PUBLISHED) >= 200:
        return web.json_response({"error": "full"}, status=400)
    p = {"id": "e" + format(int(time.time() * 1000), "x")[-8:] + format(len(PUBLISHED), "x"), "idx": idx, "sig": sig, "copies": copies, "claims": {}, "at": int(time.time())}
    PUBLISHED.append(p)
    save_published()
    return web.json_response(pub_view(p))


async def api_published(request):
    return web.json_response({"list": [pub_view(p) for p in reversed(PUBLISHED)]}, headers={"Cache-Control": "no-store"})


async def api_claim(request):
    if not rate_ok(request, "claim"):
        return too_many()
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    pid = _pid(data.get("pid"))
    if pid:
        note_pid(request, pid)
    p = next((x for x in PUBLISHED if x["id"] == data.get("id")), None)
    if not pid or not p:
        return web.json_response({"error": "unknown"}, status=404)
    if pid in p["claims"]:
        return web.json_response({"error": "already"}, status=409)
    if len(p["claims"]) >= p["copies"]:
        return web.json_response({"error": "soldout"}, status=410)
    p["claims"][pid] = len(p["claims"]) + 1
    save_published()
    return web.json_response({"ok": True, "idx": p["idx"], "sig": p["sig"], "n": p["claims"][pid], "copies": p["copies"]})


async def api_pull(request):
    """Tirage au sort d'une édition signée pour un joueur qui ouvre un paquet (une seule fois par édition et par joueur)."""
    if not rate_ok(request, "pull"):
        return too_many()
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    pid = _pid(data.get("pid"))
    if not pid:
        return web.json_response({"error": "pid"}, status=400)
    note_pid(request, pid)
    ok = [p for p in PUBLISHED if len(p["claims"]) < p["copies"] and pid not in p["claims"]]
    if not ok:
        return web.json_response({"ok": False, "none": True})
    p = random.choice(ok)
    p["claims"][pid] = len(p["claims"]) + 1
    save_published()
    return web.json_response({"ok": True, "idx": p["idx"], "sig": p["sig"], "n": p["claims"][pid], "copies": p["copies"]})


async def api_cheat(request):
    """Le jeu signale une sauvegarde suspecte (modifiée à la main, valeurs impossibles). Sert seulement à prévenir l'admin."""
    if not rate_ok(request, "cheat"):
        return too_many()
    data = await body(request)
    if data is None:
        return web.json_response({"error": "json"}, status=400)
    pid = _pid(data.get("pid"))
    reasons = data.get("reasons")
    if not pid or not isinstance(reasons, list):
        return web.json_response({"error": "invalid"}, status=400)
    for r in reasons[:5]:
        add_alert("triche", clean_text(r, 90), pid=pid, name=data.get("name"), ip=client_ip(request), dedupe=21600)
    return web.json_response({"ok": True})


async def images_file(request):
    name = request.match_info.get("name", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or name.startswith(".") or os.path.splitext(name)[1].lower() not in (".png", ".jpg", ".jpeg", ".webp", ".json"):
        return web.Response(status=404, text="404")
    path = os.path.join(HERE, "images", name)
    if not os.path.isfile(path):
        return web.Response(status=404, text="404")
    ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".json": "application/json"}[os.path.splitext(name)[1].lower()]
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "no-cache"})


async def health(request):
    return web.json_response({"live": True, "db": store.online(), "players": len(PLAYERS), "published": len(PUBLISHED)}, headers={"Cache-Control": "no-store"})


CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; media-src 'self' data: blob:; connect-src 'self' ws: wss:; worker-src 'self'; manifest-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


@web.middleware
async def secure_headers(request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = e
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    # GameHub (et lui seul) peut afficher la page du jeu dans sa fenêtre ; tout le reste reste interdit
    in_hub = request.path in ("/", "/Cart-Boosted.html")
    if not in_hub:
        h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    h.setdefault("Content-Security-Policy", CSP.replace("frame-ancestors 'none'", "frame-ancestors https://mon-gamehub.onrender.com") if in_hub else CSP)
    return resp


async def storage(app):
    """Au démarrage : relit la base. À l'arrêt : écrit ce qui reste."""
    await store.connect()
    if store.online():
        for key, target in (("published", PUBLISHED), ("raffle", RAFFLE), ("auctions", AU), ("season", SEASON), ("xmas", XMAS)):
            saved = await store.get(key)
            if saved is None:
                continue
            if isinstance(target, list):
                target[:] = saved
            else:
                target.clear()
                target.update(saved)
    task = asyncio.create_task(store.loop())
    yield
    task.cancel()
    await store.close()


@web.middleware
async def small_bodies(request, handler):
    """Seules les sauvegardes de partie ont le droit d'être grosses."""
    if (request.content_length or 0) > MAX_BODY and request.path not in ("/api/account/save", "/api/account/register"):
        return web.json_response({"error": "big"}, status=413)
    return await handler(request)


def make_app():
    app = web.Application(middlewares=[secure_headers, small_bodies], client_max_size=2_200_000)
    app.cleanup_ctx.append(storage)
    accounts.setup(app, rate_ok, body, too_many, client_ip, add_alert)
    duel.setup(app, rate_ok, client_ip)
    clubs.setup(app, rate_ok, body, too_many, admin_ok, denied)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/healthz", health)
    app.router.add_post("/api/publish", api_publish)
    app.router.add_get("/api/season", api_season)
    app.router.add_post("/api/season", api_season_set)
    app.router.add_get("/api/xmas", api_xmas)
    app.router.add_post("/api/xmas", api_xmas_set)
    app.router.add_get("/api/published", api_published)
    app.router.add_post("/api/claim", api_claim)
    app.router.add_post("/api/pull", api_pull)
    app.router.add_post("/api/cheat", api_cheat)
    app.router.add_post("/api/raffle/enter", api_raffle_enter)
    app.router.add_get("/api/raffle", api_raffle)
    app.router.add_post("/api/raffle/claim", api_raffle_claim)
    app.router.add_post("/api/raffle/draw", api_raffle_draw)
    app.router.add_post("/api/auction/create", api_au_create)
    app.router.add_get("/api/auctions", api_auctions)
    app.router.add_post("/api/auction/bid", api_au_bid)
    app.router.add_post("/api/auction/cancel", api_au_cancel)
    app.router.add_post("/api/auction/collect", api_au_collect)
    app.on_startup.append(auction_start)
    app.on_cleanup.append(auction_stop)
    app.on_startup.append(raffle_start)
    app.on_cleanup.append(raffle_stop)
    app.router.add_get("/images/{name}", images_file)
    for p in STATIC:
        app.router.add_get(p, static)
    return app


if __name__ == "__main__":
    if not ADMIN_PASSWORD:
        print("ATTENTION : ADMIN_PASSWORD n'est pas défini, l'écran admin sera inaccessible.")
    web.run_app(make_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
