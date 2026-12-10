"""Clubs de joueurs : créer, rejoindre, rôles, trophées et discussion.

Chaque joueur est reconnu par une clé secrète gardée dans sa partie ; les autres ne voient
que son empreinte. Aucun lien, adresse mail ou numéro n'est accepté dans la discussion.
"""
import hashlib, json, os, re, secrets, time
from aiohttp import web

import store

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = os.environ.get("CLUBS_FILE") or os.path.join(HERE, "clubs.json")
MAX_CLUBS, MAX_MEMBERS, MAX_CHAT = 500, 30, 60
RANK = {"membre": 0, "senior": 1, "vice": 2, "president": 3}
ROLES = ["membre", "senior", "vice", "president"]
BADGES = ["⚓", "☠️", "🐉", "🦈", "🔥", "⚡", "🌊", "👑", "🐙", "🦁", "🌟", "🗡️"]
BAD = re.compile(r"\b(con|conne|connard|connasse|pute|putain|salope|salaud|encul[ée]e?|merde|fdp|ntm|nique|bite|couille|batard|bâtard|p[ée]d[ée]|n[èe]gre|fuck|shit|bitch|asshole)s?\b", re.I)
PRIVATE = re.compile(r"https?:|www\.|\b[\w-]+\.(com|fr|net|org|gg|io|me|be|ly|tv)\b|@\w|(\d[ .\-]?){7,}", re.I)
CLUBS = {}  # id -> club
_rate_ok = _body = _too_many = _admin_ok = _denied = None


def _save():
    store.later("clubs", CLUBS)
    if store.URL:
        return
    try:
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(CLUBS, f)
        os.replace(tmp, FILE)
    except Exception:
        pass


async def _load(app):
    data = await store.get("clubs") if store.online() else None
    if data is None and not store.online():
        try:
            with open(FILE, encoding="utf8") as f:
                data = json.load(f)
        except Exception:
            data = None
    CLUBS.clear()
    CLUBS.update(data or {})


def _text(v, n):
    t = "".join(ch for ch in str(v or "") if ch.isprintable() and ch not in "<>&`\"")
    return " ".join(t.split())[:n]


def _clean(v, n):
    return BAD.sub(lambda m: "*" * len(m[0]), _text(v, n))


def _mid(key):
    key = str(key or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", key):
        return ""
    return hashlib.sha256(("club|" + key).encode()).hexdigest()[:16]


def _trophies(v):
    try:
        return max(0, min(int(v), 1_000_000))
    except Exception:
        return 0


def _find(mid):
    for c in CLUBS.values():
        if mid in c["members"]:
            return c
    return None


def _total(c):
    return sum(m["trophies"] for m in c["members"].values())


def _card(c):
    return {"id": c["id"], "name": c["name"], "badge": c["badge"], "desc": c["desc"], "type": c["type"], "min": c["min"],
            "count": len(c["members"]), "max": MAX_MEMBERS, "trophies": _total(c)}


def _full(c, mid):
    d = _card(c)
    d["members"] = sorted(({"id": i, "name": m["name"], "role": m["role"], "trophies": m["trophies"], "seen": m["seen"]} for i, m in c["members"].items()),
                          key=lambda m: (-m["trophies"], m["name"].lower()))
    d["chat"] = c["chat"]
    d["role"] = c["members"][mid]["role"]
    if c["type"] == "invite":
        d["code"] = c["code"]
    return d


def _note(c, text, mid="", name="", system=False):
    c["seq"] += 1
    c["chat"].append({"n": c["seq"], "mid": mid, "name": name, "text": text, "at": int(time.time()), "sys": system})
    del c["chat"][:-MAX_CHAT]


def _reply(mid):
    c = _find(mid)
    return web.json_response({"me": mid, "club": _full(c, mid) if c else None}, headers={"Cache-Control": "no-store"})


def _err(code, status=400):
    return web.json_response({"error": code}, status=status)


async def _player(request, group="club"):
    """Lit la requête : (données, identifiant, nom) ou une réponse d'erreur."""
    if not _rate_ok(request, group):
        return None, None, None, _too_many()
    data = await _body(request)
    if data is None:
        return None, None, None, _err("json")
    mid, name = _mid(data.get("key")), _clean(data.get("name"), 18)
    if not mid or len(name) < 3:
        return None, None, None, _err("player")
    return data, mid, name, None


def _member(name, trophies, role):
    return {"name": name, "trophies": trophies, "role": role, "joined": time.time(), "seen": int(time.time())}


def _settings(c, data):
    if data.get("badge") in BADGES:
        c["badge"] = data["badge"]
    if "desc" in data:
        c["desc"] = "" if PRIVATE.search(str(data["desc"])) else _clean(data["desc"], 100)
    if data.get("type") in ("open", "invite", "closed"):
        c["type"] = data["type"]
    if "min" in data:
        c["min"] = _trophies(data["min"])


async def api_list(request):
    if not _rate_ok(request, "club"):
        return _too_many()
    q = _text(request.query.get("q"), 20).casefold()
    rows = [_card(c) for c in CLUBS.values() if q in c["name"].casefold()]
    rows.sort(key=lambda c: (-c["trophies"], -c["count"], c["name"].lower()))
    return web.json_response({"list": rows[:50]}, headers={"Cache-Control": "no-store"})


async def api_me(request):
    data, mid, name, bad = await _player(request)
    if bad:
        return bad
    c = _find(mid)
    if c:
        m = c["members"][mid]
        trophies = _trophies(data.get("trophies"))
        changed = m["name"] != name or m["trophies"] != trophies or time.time() - m["seen"] > 300
        if changed:
            m.update(name=name, trophies=trophies, seen=int(time.time()))
            _save()
    return _reply(mid)


async def api_create(request):
    data, mid, name, bad = await _player(request, "club_new")
    if bad:
        return bad
    if _find(mid):
        return _err("already")
    wanted = data.get("club") if isinstance(data.get("club"), dict) else {}
    title = _text(wanted.get("name"), 20)
    if len(title) < 3 or BAD.search(title) or PRIVATE.search(title):
        return _err("name")
    if any(c["name"].casefold() == title.casefold() for c in CLUBS.values()):
        return _err("taken")
    if len(CLUBS) >= MAX_CLUBS:
        return _err("full")
    cid = secrets.token_hex(5)
    c = CLUBS[cid] = {"id": cid, "name": title, "badge": BADGES[0], "desc": "", "type": "open", "min": 0, "code": secrets.token_hex(3).upper(),
                      "members": {mid: _member(name, _trophies(data.get("trophies")), "president")}, "chat": [], "banned": [], "seq": 0}
    _settings(c, wanted)
    _note(c, name + " a créé le club", system=True)
    _save()
    return _reply(mid)


async def api_join(request):
    data, mid, name, bad = await _player(request)
    if bad:
        return bad
    if _find(mid):
        return _err("already")
    c = CLUBS.get(str(data.get("id") or ""))
    if not c:
        return _err("gone", 404)
    trophies = _trophies(data.get("trophies"))
    if mid in c["banned"]:
        return _err("banned")
    if c["type"] == "closed":
        return _err("closed")
    if c["type"] == "invite" and not secrets.compare_digest(str(data.get("code") or "").strip().upper().encode(), c["code"].encode()):
        return _err("code")
    if len(c["members"]) >= MAX_MEMBERS:
        return _err("full")
    if trophies < c["min"]:
        return _err("trophies")
    c["members"][mid] = _member(name, trophies, "membre")
    _note(c, name + " a rejoint le club", system=True)
    _save()
    return _reply(mid)


def _remove(c, mid):
    gone = c["members"].pop(mid)
    if not c["members"]:
        CLUBS.pop(c["id"], None)
    elif gone["role"] == "president":
        heir = max(c["members"].values(), key=lambda m: (RANK[m["role"]], -m["joined"]))
        heir["role"] = "president"
        _note(c, heir["name"] + " est le nouveau président", system=True)
    return gone


async def api_leave(request):
    data, mid, name, bad = await _player(request)
    if bad:
        return bad
    c = _find(mid)
    if c:
        _note(c, name + " a quitté le club", system=True)
        _remove(c, mid)
        _save()
    return _reply(mid)


async def api_say(request):
    data, mid, name, bad = await _player(request, "chat")
    if bad:
        return bad
    c = _find(mid)
    if not c:
        return _err("noclub", 404)
    raw = str(data.get("text") or "")
    if PRIVATE.search(raw):
        return _err("private")
    text = _clean(raw, 140)
    if not text:
        return _err("empty")
    _note(c, text, mid=mid, name=name)
    _save()
    return _reply(mid)


async def api_manage(request):
    data, mid, name, bad = await _player(request)
    if bad:
        return bad
    c = _find(mid)
    if not c:
        return _err("noclub", 404)
    me = c["members"][mid]
    mine, action = RANK[me["role"]], data.get("action")
    if action == "edit":
        if mine < RANK["vice"]:
            return _err("rights", 403)
        _settings(c, data.get("club") if isinstance(data.get("club"), dict) else {})
    elif action == "erase":  # effacer un message
        for m in c["chat"]:
            if m["n"] == data.get("n") and (m["mid"] == mid or mine >= RANK["senior"]):
                c["chat"].remove(m)
                break
    else:
        tid = str(data.get("target") or "")
        t = c["members"].get(tid)
        if not t or tid == mid or mine <= RANK[t["role"]] or mine < RANK["senior"]:
            return _err("rights", 403)
        if action == "kick":
            _remove(c, tid)
            c["banned"] = (c["banned"] + [tid])[-100:]
            _note(c, t["name"] + " a été exclu du club", system=True)
        elif action == "promote":
            new = ROLES[RANK[t["role"]] + 1]
            if RANK[new] > mine or (new != "president" and RANK[new] >= mine):
                return _err("rights", 403)
            if new == "president":
                me["role"] = "vice"
            t["role"] = new
            _note(c, t["name"] + " est maintenant " + {"senior": "senior", "vice": "vice-président", "president": "président"}[new], system=True)
        elif action == "demote" and RANK[t["role"]] > 0:
            t["role"] = ROLES[RANK[t["role"]] - 1]
        else:
            return _err("rights", 403)
    _save()
    return _reply(mid)


async def api_admin_delete(request):
    """L'administrateur du jeu peut supprimer n'importe quel club."""
    data = await _body(request)
    if data is None:
        return _err("json")
    if not _admin_ok(data.get("pw", ""), request):
        return await _denied(request)
    CLUBS.pop(str(data.get("id") or ""), None)
    _save()
    return web.json_response({"ok": True})


def setup(app, rate_ok, body, too_many, admin_ok, denied):
    global _rate_ok, _body, _too_many, _admin_ok, _denied
    _rate_ok, _body, _too_many, _admin_ok, _denied = rate_ok, body, too_many, admin_ok, denied
    app.on_startup.append(_load)
    app.router.add_get("/api/clubs", api_list)
    for name, fn in (("me", api_me), ("create", api_create), ("join", api_join), ("leave", api_leave), ("say", api_say), ("manage", api_manage), ("delete", api_admin_delete)):
        app.router.add_post("/api/club/" + name, fn)
