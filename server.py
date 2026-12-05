"""Serveur Cart Boosted : sert le jeu + reçoit, avec l'accord des joueurs, leur état en direct.
Les administrateurs (mot de passe dans la variable ADMIN_PASSWORD) voient la liste des joueurs en ligne.
Lancement : python server.py   (variable PORT fournie par Render)
"""
import asyncio, hmac, json, os, random, re, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from aiohttp import web, WSMsgType

HERE = os.path.dirname(os.path.abspath(__file__))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
STATIC = {"/": "index.html", "/index.html": "index.html", "/manifest.webmanifest": "manifest.webmanifest",
          "/sw.js": "sw.js", "/signed.json": "signed.json", "/icon-192.png": "icon-192.png", "/icon-512.png": "icon-512.png"}
TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript", ".png": "image/png",
         ".webmanifest": "application/manifest+json"}
DATA_FILE = os.environ.get("DATA_FILE") or os.path.join(HERE, "published.json")  # éditions signées publiées (sauvegarde au mieux : le disque gratuit de Render est temporaire)
PUBLISHED = []  # {id, idx, sig, copies, claims: {pid: n}, at}
try:
    with open(DATA_FILE, encoding="utf8") as _f:
        PUBLISHED = json.load(_f)
except Exception:
    PUBLISHED = []


def save_published():
    try:
        with open(DATA_FILE, "w", encoding="utf8") as f:
            json.dump(PUBLISHED, f)
    except Exception:
        pass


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
    return re.sub(r"[^A-Za-z0-9_-]", "", str(v or ""))[:40]


async def api_raffle_enter(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    rf_check_due()
    pid, day, tickets = _pid(data.get("pid")), str(data.get("day") or ""), data.get("tickets")
    cur = rf_current_day()
    if not pid or not isinstance(tickets, int) or isinstance(tickets, bool) or not (1 <= tickets <= 500):
        return web.json_response({"error": "invalid", "day": cur}, status=400)
    if day != cur:
        return web.json_response({"error": "day", "day": cur}, status=400)
    if day in RAFFLE["results"]:
        return web.json_response({"error": "drawn", "day": cur}, status=409)
    name = re.sub(r"[<>&\"']", "", str(data.get("name") or "Joueur"))[:24] or "Joueur"
    e = RAFFLE["entries"].setdefault(day, {})
    if pid not in e and len(e) >= 5000:
        return web.json_response({"error": "full"}, status=400)
    old = e.get(pid, {}).get("tickets", 0)
    e[pid] = {"name": name, "tickets": max(old, tickets)}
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
    try:
        data = await request.json()
    except Exception:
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
    try:
        data = await request.json()
    except Exception:
        data = {}
    ok = bool(ADMIN_PASSWORD) and hmac.compare_digest(str(data.get("pw", "")).encode(), ADMIN_PASSWORD.encode())
    if not ok:
        await asyncio.sleep(1)
        return web.json_response({"error": "denied"}, status=403)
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
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    au_settle()
    pid = _pid(d.get("pid")); card = d.get("card") or {}
    idx, start, secs = card.get("idx"), d.get("start"), d.get("secs")
    sig = str(card.get("sig") or "")[:16]
    ok = pid and isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < 5000 and isinstance(start, int) and not isinstance(start, bool) and 10 <= start <= 1000000 and isinstance(secs, int) and AUCTION_MIN_SECONDS <= secs <= AUCTION_MAX_SECONDS
    if not ok:
        return web.json_response({"error": "invalid"}, status=400)
    if sum(1 for a in AU["auctions"] if a["status"] == "open" and a["seller_pid"] == pid) >= AUCTION_MAX_ACTIVE:
        return web.json_response({"error": "toomany"}, status=409)
    AU["seq"] += 1
    name = re.sub(r"[<>&\"']", "", str(d.get("name") or "Joueur"))[:24] or "Joueur"
    c = {"idx": idx}
    if len(sig) >= 2:
        c["sig"] = sig; c["ed"] = str(card.get("ed") or "")[:12]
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
    try:
        d = await request.json()
    except Exception:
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
    a["bidder"] = re.sub(r"[<>&\"']", "", str(d.get("name") or "Joueur"))[:24] or "Joueur"
    if a["ends"] - time.time() < AUCTION_SNIPE:
        a["ends"] = time.time() + AUCTION_SNIPE
    save_auctions()
    return web.json_response({"ok": True, "auction": au_view(a, pid)})


async def api_au_cancel(request):
    try:
        d = await request.json()
    except Exception:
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
    try:
        d = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    au_settle()
    pid = _pid(d.get("pid"))
    p = AU["pending"].pop(pid, None) or {"berries": 0, "cards": [], "notes": []}
    if p["berries"] or p["cards"]:
        save_auctions()
    return web.json_response({"ok": True, "berries": p["berries"], "cards": p["cards"], "notes": p["notes"]})


PLAYERS = {}   # id -> dict (état public)
ADMINS = set() # sockets admin
MAX_SHOT = 120_000


def clean(data, ws_id):
    shot = data.get("shot")
    if not (isinstance(shot, str) and shot.startswith("data:image/jpeg;base64,") and len(shot) <= MAX_SHOT):
        shot = None
    sc = data.get("score")
    return {
        "id": ws_id,
        "name": str(data.get("name") or "?")[:24],
        "page": str(data.get("page") or "")[:20],
        "berries": str(data.get("berries"))[:12],
        "cards": int(data.get("cards") or 0) if str(data.get("cards") or 0).lstrip("-").isdigit() else 0,
        "battles": int(data.get("battles") or 0) if str(data.get("battles") or 0).lstrip("-").isdigit() else 0,
        "wins": int(data.get("wins") or 0) if str(data.get("wins") or 0).lstrip("-").isdigit() else 0,
        "mode": str(data.get("mode"))[:10] if data.get("mode") else None,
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
    ws = web.WebSocketResponse(max_msg_size=300_000, heartbeat=25)
    await ws.prepare(request)
    pid = None
    is_admin = False
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            t = data.get("t")
            if t == "admin":
                ok = bool(ADMIN_PASSWORD) and hmac.compare_digest(str(data.get("pw", "")).encode(), ADMIN_PASSWORD.encode())
                if ok:
                    is_admin = True
                    ADMINS.add(ws)
                    await ws.send_str(json.dumps({"t": "players", "list": list(PLAYERS.values())}))
                else:
                    await asyncio.sleep(1)  # freine les essais de mot de passe
                    await ws.send_str(json.dumps({"t": "denied"}))
            elif t == "state" and data.get("share") is True:  # uniquement avec l'accord du joueur
                pid = str(data.get("id") or "")[:40]
                if not pid:
                    continue
                PLAYERS[pid] = clean(data, pid)
                await broadcast({"t": "player", "p": PLAYERS[pid]})
    finally:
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
    if name in ("sw.js", "index.html"):
        headers["Cache-Control"] = "no-cache"
    return web.FileResponse(path, headers=headers)


def pub_view(p):
    return {"id": p["id"], "idx": p["idx"], "sig": p["sig"], "copies": p["copies"], "left": max(0, p["copies"] - len(p["claims"])), "at": p["at"]}


async def api_publish(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    ok = bool(ADMIN_PASSWORD) and hmac.compare_digest(str(data.get("pw", "")).encode(), ADMIN_PASSWORD.encode())
    if not ok:
        await asyncio.sleep(1)
        return web.json_response({"error": "denied"}, status=403)
    idx, sig, copies = data.get("idx"), str(data.get("sig") or "").strip(), data.get("copies")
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
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    pid = str(data.get("pid") or "")[:40]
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
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "json"}, status=400)
    pid = str(data.get("pid") or "")[:40]
    if not pid:
        return web.json_response({"error": "pid"}, status=400)
    import random
    ok = [p for p in PUBLISHED if len(p["claims"]) < p["copies"] and pid not in p["claims"]]
    if not ok:
        return web.json_response({"ok": False, "none": True})
    p = random.choice(ok)
    p["claims"][pid] = len(p["claims"]) + 1
    save_published()
    return web.json_response({"ok": True, "idx": p["idx"], "sig": p["sig"], "n": p["claims"][pid], "copies": p["copies"]})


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
    return web.json_response({"live": True, "players": len(PLAYERS), "published": len(PUBLISHED)}, headers={"Cache-Control": "no-store"})


def make_app():
    app = web.Application()
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/healthz", health)
    app.router.add_post("/api/publish", api_publish)
    app.router.add_get("/api/published", api_published)
    app.router.add_post("/api/claim", api_claim)
    app.router.add_post("/api/pull", api_pull)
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
