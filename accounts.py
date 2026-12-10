"""Comptes joueurs : pseudo + mot de passe, et la partie sauvegardée sur le serveur.

Aucune adresse mail ni information personnelle. Le mot de passe n'est jamais gardé en clair (scrypt),
et le jeu reçoit ensuite un jeton de connexion (on n'en garde que l'empreinte).
"""
import asyncio, base64, hashlib, hmac, json, re, secrets, time, zlib
from aiohttp import web

import store

NAME_RE = re.compile(r"[\w \-.*!?]{3,18}")
MAX_SAVE = 2_000_000          # taille maximale d'une partie (octets)
MAX_PACKED = 400_000          # une fois compressée
MAX_ACCOUNTS = 5000
MAX_SESSIONS = 5              # appareils connectés en même temps
FAILS = {}                    # (ip, compte) -> [horodatages]
LOCK = asyncio.Lock()         # une seule modification de compte à la fois


def _key(name):
    return "acct:" + name.casefold()


def _name(v):
    n = " ".join(str(v or "").split())
    return n if NAME_RE.fullmatch(n) else ""


def _password(v):
    return v if isinstance(v, str) and 6 <= len(v) <= 64 else ""


def _hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _pack(save):
    if not isinstance(save, dict) or not isinstance(save.get("owned"), list):
        return None
    raw = json.dumps(save, separators=(",", ":")).encode()
    if len(raw) > MAX_SAVE:
        return None
    packed = base64.b64encode(zlib.compress(raw, 6)).decode()
    return packed if len(packed) <= MAX_PACKED else None


def _unpack(packed):
    return json.loads(zlib.decompress(base64.b64decode(packed))) if packed else None


def _new_session(acct, name):
    token = secrets.token_urlsafe(24)
    acct["sessions"] = (acct.get("sessions", []) + [_digest(token)])[-MAX_SESSIONS:]
    return base64.urlsafe_b64encode(name.casefold().encode()).decode() + "." + token


async def _by_token(value):
    """Retrouve le compte d'un jeton. Renvoie (clé, compte, empreinte) ou None."""
    try:
        who, token = str(value or "")[:200].split(".", 1)
        key = _key(base64.urlsafe_b64decode(who.encode()).decode())
    except Exception:
        return None
    acct = await store.get(key)
    d = _digest(token)
    if not acct or not any(hmac.compare_digest(d, s) for s in acct.get("sessions", [])):
        return None
    return key, acct, d


def setup(app, rate_ok, body, too_many, client_ip, add_alert):
    def err(code, status):
        return web.json_response({"error": code}, status=status)

    def locked(k):
        FAILS[k] = [t for t in FAILS.get(k, []) if time.time() - t < 600]
        return len(FAILS[k]) >= 8

    async def check_password(request, name, password):
        """Compte si le mot de passe est bon, sinon None (et on compte l'échec)."""
        k = (client_ip(request), name.casefold())
        acct = await store.get(_key(name))
        salt = bytes.fromhex(acct["salt"]) if acct else b"0" * 16
        h = await asyncio.to_thread(_hash, password, salt)   # même durée que le compte existe ou non
        if acct and hmac.compare_digest(h, acct["hash"]):
            return acct
        FAILS.setdefault(k, []).append(time.time())
        if locked(k):
            add_alert("compte", "8 mauvais mots de passe sur le compte « %s »" % name, ip=client_ip(request), dedupe=600)
        await asyncio.sleep(1)
        return None

    async def register(request):
        data = await body(request)
        if data is None:
            return err("json", 400)
        name, password = _name(data.get("name")), _password(data.get("password"))
        if not name:
            return err("name", 400)
        if not password:
            return err("password", 400)
        packed = _pack(data.get("save"))
        if packed is None:
            return err("save", 400)
        if not rate_ok(request, "register"):
            return too_many()
        salt = secrets.token_bytes(16)
        h = await asyncio.to_thread(_hash, password, salt)
        async with LOCK:
            if await store.get(_key(name)):
                return err("taken", 409)
            if await store.count("acct:") >= MAX_ACCOUNTS:
                return err("full", 409)
            acct = {"name": name, "salt": salt.hex(), "hash": h, "save": packed, "rev": 1, "at": int(time.time())}
            token = _new_session(acct, name)
            await store.put(_key(name), acct)
        return web.json_response({"ok": True, "name": name, "token": token, "rev": 1})

    async def login(request):
        if not rate_ok(request, "auth"):
            return too_many()
        data = await body(request)
        if data is None:
            return err("json", 400)
        name, password = _name(data.get("name")), _password(data.get("password"))
        if not name or not password:
            return err("denied", 403)
        if locked((client_ip(request), name.casefold())):
            return too_many()
        if not await check_password(request, name, password):
            return err("denied", 403)
        async with LOCK:
            acct = await store.get(_key(name))
            if not acct:
                return err("denied", 403)
            token = _new_session(acct, acct["name"])
            await store.put(_key(name), acct)
        return web.json_response({"ok": True, "name": acct["name"], "token": token, "rev": acct["rev"], "save": _unpack(acct["save"])})

    async def load(request):
        if not rate_ok(request, "sync"):
            return too_many()
        data = await body(request)
        found = await _by_token((data or {}).get("token"))
        if not found:
            return err("session", 401)
        _, acct, _ = found
        known = data.get("rev")
        out = {"ok": True, "rev": acct["rev"]}
        if known != acct["rev"]:
            out["save"] = _unpack(acct["save"])
        return web.json_response(out)

    async def save(request):
        if not rate_ok(request, "sync"):
            return too_many()
        data = await body(request)
        if data is None:
            return err("json", 400)
        packed = _pack(data.get("save"))
        if packed is None:
            return err("save", 400)
        async with LOCK:
            found = await _by_token(data.get("token"))
            if not found:
                return err("session", 401)
            key, acct, _ = found
            if data.get("rev") != acct["rev"]:   # un autre appareil a joué entre-temps
                return web.json_response({"error": "conflict", "rev": acct["rev"]}, status=409)
            acct["save"], acct["rev"], acct["at"] = packed, acct["rev"] + 1, int(time.time())
            await store.put(key, acct)
        return web.json_response({"ok": True, "rev": acct["rev"]})

    async def logout(request):
        data = await body(request)
        async with LOCK:
            found = await _by_token((data or {}).get("token"))
            if found:
                key, acct, d = found
                acct["sessions"] = [s for s in acct["sessions"] if s != d]
                await store.put(key, acct)
        return web.json_response({"ok": True})

    async def remove(request):
        if not rate_ok(request, "auth"):
            return too_many()
        data = await body(request)
        if data is None:
            return err("json", 400)
        found = await _by_token(data.get("token"))
        password = _password(data.get("password"))
        if not found:
            return err("session", 401)
        key, acct, _ = found
        if locked((client_ip(request), acct["name"].casefold())):
            return too_many()
        if not password or not await check_password(request, acct["name"], password):
            return err("denied", 403)
        async with LOCK:
            await store.delete(key)
        return web.json_response({"ok": True})

    for path, handler in (("register", register), ("login", login), ("load", load), ("save", save), ("logout", logout), ("delete", remove)):
        app.router.add_post("/api/account/" + path, handler)
