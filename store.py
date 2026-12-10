"""Stockage durable du serveur Cart Boosted.

Avec la variable DATABASE_URL (base PostgreSQL), tout survit aux redémarrages.
Sans elle, on écrit dans des fichiers (le disque gratuit de Render est temporaire).
"""
import asyncio, json, logging, os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HERE = os.path.dirname(os.path.abspath(__file__))
URL = os.environ.get("DATABASE_URL", "").strip()
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE") or os.path.join(HERE, "accounts.json")
log = logging.getLogger("store")

_pool = None
_dirty = {}   # clé -> objet vivant à réécrire dans la base
_local = None # mode fichiers : contenu de accounts.json


def online():
    return _pool is not None


def _clean_url(url):
    """asyncpg ne connaît pas « channel_binding » (ajouté par certains hébergeurs de bases)."""
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "channel_binding"]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


async def connect():
    """Ouvre la base. Si elle est demandée mais injoignable, le serveur s'arrête :
    mieux vaut un redémarrage qu'une partie des joueurs enregistrée au mauvais endroit."""
    global _pool
    if not URL:
        return
    import asyncpg
    _pool = await asyncpg.create_pool(_clean_url(URL), min_size=0, max_size=4, command_timeout=20)
    async with _pool.acquire() as c:
        await c.execute("CREATE TABLE IF NOT EXISTS cb_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    log.warning("Base de données connectée")


async def get(key):
    if _pool:
        row = await _pool.fetchrow("SELECT v FROM cb_kv WHERE k=$1", key)
        return json.loads(row["v"]) if row else None
    return _accounts().get(key)


async def put(key, value):
    if _pool:
        await _pool.execute("INSERT INTO cb_kv (k, v) VALUES ($1, $2) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v", key, json.dumps(value))
    else:
        _accounts()[key] = value
        _write_accounts()


async def delete(key):
    if _pool:
        await _pool.execute("DELETE FROM cb_kv WHERE k=$1", key)
    elif _accounts().pop(key, None) is not None:
        _write_accounts()


async def count(prefix):
    if _pool:
        row = await _pool.fetchrow("SELECT COUNT(*) AS n FROM cb_kv WHERE k LIKE $1", prefix + "%")
        return row["n"]
    return sum(1 for k in _accounts() if k.startswith(prefix))


def later(key, value):
    """Pour le code non asynchrone : l'objet sera écrit dans la base dans la seconde."""
    if _pool:
        _dirty[key] = value


async def flush():
    for key in list(_dirty):
        value = _dirty.pop(key)
        try:
            await put(key, value)
        except Exception:
            _dirty.setdefault(key, value)
            log.exception("Écriture impossible : %s", key)


async def loop():
    while True:
        await asyncio.sleep(1)
        await flush()


async def close():
    global _pool
    if _pool:
        await flush()
        await _pool.close()
        _pool = None


def _accounts():
    global _local
    if _local is None:
        try:
            with open(ACCOUNTS_FILE, encoding="utf8") as f:
                _local = json.load(f)
        except Exception:
            _local = {}
    return _local


def _write_accounts():
    try:
        tmp = ACCOUNTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(_local, f)
        os.replace(tmp, ACCOUNTS_FILE)
    except Exception:
        log.exception("Écriture des comptes impossible")
