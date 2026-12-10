"""Duels en ligne entre amis : chacun sur son téléphone, un code de partie à partager.

Le serveur garde les mains secrètes et décide des manches : on ne voit la carte de l'autre
qu'une fois les deux choix faits. La plus grande puissance gagne, le premier à 4 manches l'emporte.
"""
import asyncio, json, random, secrets, time
from aiohttp import web, WSMsgType

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
HAND = 7
WIN = 4
MAX_ROOMS = 300
PICK_SECONDS = 60     # un joueur qui ne choisit pas : carte tirée au sort
AWAY_SECONDS = 90     # téléphone verrouillé ou connexion perdue : forfait après ce délai
WAIT_SECONDS = 600    # partie sans adversaire
RARITIES = ("Rare", "Super Rare", "Epic", "Legendair")
ROOMS = {}
SOCKETS = {}


def _text(v, n):
    return "".join(ch for ch in str(v or "") if ch.isprintable() and ch not in "<>&`\x22\x27\\").strip()[:n]


def _deck(v):
    if not isinstance(v, list) or len(v) != HAND:
        return None
    out = []
    for c in v:
        if not isinstance(c, dict) or not isinstance(c.get("power"), (int, float)) or not _text(c.get("name"), 60):
            return None
        out.append({"name": _text(c.get("name"), 60), "emoji": _text(c.get("emoji"), 8) or "⭐",
                    "rarity": c.get("rarity") if c.get("rarity") in RARITIES else "Rare",
                    "power": max(1, min(100, int(c["power"])))})
    return out


def _player(data, ws):
    deck = _deck(data.get("deck"))
    if deck is None:
        return None
    return {"ws": ws, "name": _text(data.get("name"), 18) or "Joueur", "key": secrets.token_urlsafe(12), "deck": deck,
            "used": [], "pick": None, "score": 0, "gone": None}


def _view(room, seat):
    me = room["players"][seat]
    other = room["players"][1 - seat] if len(room["players"]) > 1 else None
    last = None
    if room["last"]:
        cards = room["last"]["cards"]
        win = room["last"]["winner"]
        last = {"mine": cards[seat], "theirs": cards[1 - seat], "result": "draw" if win is None else "win" if win == seat else "lose"}
    winner = room["winner"]
    return {"t": "state", "code": room["code"], "key": me["key"], "round": room["round"], "over": room["over"],
            "result": None if not room["over"] else "draw" if winner is None else "win" if winner == seat else "lose",
            "forfeit": room["forfeit"], "last": last, "left": max(0, int(room["deadline"] - time.time())) if room["deadline"] else None,
            "me": {"name": me["name"], "score": me["score"], "used": me["used"], "pick": me["pick"]},
            "opp": None if other is None else {"name": other["name"], "score": other["score"], "picked": other["pick"] is not None, "online": other["gone"] is None}}


async def _send(ws, msg):
    if ws is not None and not ws.closed:
        try:
            await ws.send_str(json.dumps(msg))
        except Exception:
            pass


async def _update(room):
    for seat, p in enumerate(room["players"]):
        await _send(p["ws"], _view(room, seat))


def _finish(room, winner, forfeit=False):
    room.update(over=True, winner=winner, forfeit=forfeit, deadline=None, at=time.time())


def _resolve(room):
    a, b = room["players"]
    cards = [a["deck"][a["pick"]], b["deck"][b["pick"]]]
    winner = None if cards[0]["power"] == cards[1]["power"] else 0 if cards[0]["power"] > cards[1]["power"] else 1
    for p in room["players"]:
        p["used"].append(p["pick"])
        p["pick"] = None
    if winner is not None:
        room["players"][winner]["score"] += 1
    room["last"] = {"cards": cards, "winner": winner}
    room["round"] += 1
    room["deadline"] = None
    if a["score"] >= WIN or b["score"] >= WIN or room["round"] > HAND:
        _finish(room, None if a["score"] == b["score"] else 0 if a["score"] > b["score"] else 1)


def _pick(room, seat, i):
    p = room["players"][seat]
    if room["over"] or len(room["players"]) < 2 or p["pick"] is not None:
        return False
    if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < HAND or i in p["used"]:
        return False
    p["pick"] = i
    if room["players"][1 - seat]["pick"] is not None:
        _resolve(room)
    else:
        room["deadline"] = time.time() + PICK_SECONDS
    return True


async def tick():
    now = time.time()
    for code, room in list(ROOMS.items()):
        if room["over"]:
            if now - room["at"] > 300:
                ROOMS.pop(code, None)
            continue
        if len(room["players"]) < 2:
            if now - room["at"] > WAIT_SECONDS or (room["players"][0]["gone"] and now - room["players"][0]["gone"] > AWAY_SECONDS):
                await _send(room["players"][0]["ws"], {"t": "error", "error": "expired"})
                ROOMS.pop(code, None)
            continue
        away = [s for s, p in enumerate(room["players"]) if p["gone"] and now - p["gone"] > AWAY_SECONDS]
        if away:
            _finish(room, None if len(away) == 2 else 1 - away[0], True)
            await _update(room)
            continue
        if room["deadline"] and now >= room["deadline"]:
            for seat, p in enumerate(room["players"]):
                if p["pick"] is None and not room["over"]:
                    _pick(room, seat, random.choice([i for i in range(HAND) if i not in p["used"]]))
            await _update(room)


async def _loop(app):
    task = asyncio.create_task(_run())
    yield
    task.cancel()


async def _run():
    while True:
        await asyncio.sleep(2)
        try:
            await tick()
        except Exception:
            pass


def setup(app, rate_ok, client_ip):
    async def handler(request):
        ip = client_ip(request)
        if SOCKETS.get(ip, 0) >= 20:
            return web.Response(status=429, text="429")
        ws = web.WebSocketResponse(max_msg_size=8000, heartbeat=20)
        await ws.prepare(request)
        SOCKETS[ip] = SOCKETS.get(ip, 0) + 1
        room, seat = None, None

        async def fail(code):
            await _send(ws, {"t": "error", "error": code})

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                    t = data.get("t")
                except (ValueError, AttributeError):
                    continue
                if t in ("create", "join", "back") and room is None:
                    if not rate_ok(request, "duel"):
                        await fail("slow")
                        continue
                    code = str(data.get("code") or "").upper().strip()[:8]
                    if t == "create":
                        me = _player(data, ws)
                        if me is None:
                            await fail("deck")
                        elif len(ROOMS) >= MAX_ROOMS:
                            await fail("full")
                        else:
                            code = "".join(secrets.choice(ALPHABET) for _ in range(5))
                            room = ROOMS[code] = {"code": code, "players": [me], "round": 1, "over": False, "winner": None,
                                                  "forfeit": False, "last": None, "deadline": None, "at": time.time()}
                            seat = 0
                            await _update(room)
                    elif t == "join":
                        found, me = ROOMS.get(code), _player(data, ws)
                        if not found or found["over"]:
                            await fail("unknown")
                        elif len(found["players"]) > 1:
                            await fail("taken")
                        elif me is None:
                            await fail("deck")
                        else:
                            room, seat = found, 1
                            room["players"].append(me)
                            await _update(room)
                    else:
                        found = ROOMS.get(code)
                        mine = [s for s, p in enumerate(found["players"]) if secrets.compare_digest(p["key"].encode(), str(data.get("key") or "")[:40].encode("utf8", "replace"))] if found else []
                        if not mine:
                            await fail("expired")
                        else:
                            room, seat = found, mine[0]
                            old = room["players"][seat]["ws"]
                            room["players"][seat].update(ws=ws, gone=None)
                            if old is not ws and old is not None and not old.closed:
                                await old.close()
                            await _update(room)
                elif t == "pick" and room is not None:
                    if _pick(room, seat, data.get("i")):
                        await _update(room)
                elif t == "leave" and room is not None:
                    if len(room["players"]) < 2:
                        ROOMS.pop(room["code"], None)
                    elif not room["over"]:
                        _finish(room, 1 - seat, True)
                        await _update(room)
                    room, seat = None, None
        finally:
            SOCKETS[ip] -= 1
            if SOCKETS[ip] <= 0:
                SOCKETS.pop(ip, None)
            if room is not None and room["players"][seat]["ws"] is ws:
                room["players"][seat]["gone"] = time.time()
                if not room["over"]:
                    await _update(room)
        return ws

    app.router.add_get("/duel", handler)
    app.cleanup_ctx.append(_loop)
