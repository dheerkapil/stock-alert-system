import os
import sqlite3
import threading
import time
import logging
import random
import hmac
import hashlib
import base64
import requests
import pandas as pd
import json
from io import StringIO
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify, redirect, make_response
import config
import stock_alert

logging.basicConfig(level="INFO", format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

SESSION_SECRET = os.environ.get("SESSION_SECRET_KEY", "change-me-please")
HEALTHCHECK_URL = os.environ.get("HEALTHCHECK_PING_URL", "")

GITHUB_TOKEN  = os.environ.get("GITHUB_BACKUP_TOKEN", "")
GITHUB_REPO   = os.environ.get("GITHUB_REPO", "dheerkapil/stock-alert-system")
GH_WATCHLIST  = "watchlist_backup.json"
GH_EOD        = "eod_backup.json"
GH_NSE        = "nse_symbols.json"
GH_CACHE      = "tv_cache.json"
GH_CACHE_BRANCH = "cache"
GH_API        = "https://api.github.com"

GAP_SCAN_INTERVAL = 1800
GAP_MAX_CALENDAR_DAYS = 4
CACHE_FRESH_SECONDS = 300
LEGACY_DAY_MIN_SYMBOLS = 1000

_last_eod_hash = None   # skip re-uploading an unchanged EOD table

# Bump when behaviour changes. Exposed publicly at /api/version so we can tell
# which build is actually running on the host.
CODE_VERSION = "2026-11-09"
_BOOT_TS = time.time()

# ------------------------------------------------------------------
#  AUTH
# ------------------------------------------------------------------
_OTP_FILE = os.path.join(os.path.dirname(os.path.abspath(config.DB_FILE)), "otp_state.json")
_OTP_LOCK = threading.Lock()

SESSIONS_DURATION = 30 * 24 * 3600
OTP_VALIDITY = 300
OTP_THROTTLE = 60
MAX_OTP_ATTEMPTS = 5

def _read_otp_file():
    try:
        if not os.path.exists(_OTP_FILE):
            return {}
        with _OTP_LOCK:
            with open(_OTP_FILE) as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"OTP read failed: {e}")
        return {}

def _write_otp_file(data):
    try:
        with _OTP_LOCK:
            tmp = _OTP_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, _OTP_FILE)
    except Exception as e:
        logger.error(f"OTP write failed: {e}")

def _ip():
    xff = request.headers.get('X-Forwarded-For', '')
    return xff.split(',')[0].strip() if xff else (request.remote_addr or 'unknown')

def _mk_session():
    expiry = int(time.time()) + SESSIONS_DURATION
    sig = hmac.new(SESSION_SECRET.encode(), str(expiry).encode(), hashlib.sha256).hexdigest()
    return f"{expiry}.{sig}"

def _valid_session(tok):
    try:
        exp, sig = tok.rsplit(".", 1)
        expected = hmac.new(SESSION_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected) and int(exp) > time.time()
    except Exception:
        return False

def _is_auth():
    sid = request.cookies.get('session_id')
    return bool(sid and _valid_session(sid))

def _is_worker():
    return bool(config.WORKER_API_KEY
                and request.headers.get('X-API-Key') == config.WORKER_API_KEY)

@app.before_request
def _gate():
    p = request.path
    if p in ('/login', '/api/send_otp', '/api/verify_otp', '/favicon.ico',
             '/api/health', '/api/version'):
        return None
    if p == '/api/alerts' or p.startswith('/api/mark_triggered'):
        if _is_worker():
            return None
    if not _is_auth():
        if p.startswith('/api/'):
            return jsonify({'error': 'Unauthorized'}), 401
        return redirect('/login')
    return None

@app.route('/login')
def login_page():
    return redirect('/') if _is_auth() else render_template('login.html')

@app.route('/api/send_otp', methods=['POST'])
def send_otp():
    ip = _ip()
    now = time.time()
    otp_state = _read_otp_file()
    existing = otp_state.get(ip)
    if existing and now - existing.get('sent_at', 0) < OTP_THROTTLE:
        wait = int(OTP_THROTTLE - (now - existing['sent_at']))
        return jsonify({'status': 'error', 'message': f'Wait {wait}s'}), 429

    code = f"{random.randint(0, 9999):04d}"
    otp_state[ip] = {'code': code, 'expiry': now + OTP_VALIDITY,
                     'sent_at': now, 'attempts': 0}
    _write_otp_file(otp_state)

    stock_alert.send_telegram(f"🔐 <b>Login OTP</b>\nCode: <b>{code}</b>\nValid 5 min.")
    return jsonify({'status': 'ok'})

@app.route('/api/verify_otp', methods=['POST'])
def verify_otp():
    code = str((request.json or {}).get('code', '')).strip()
    ip = _ip()
    now = time.time()
    otp_state = _read_otp_file()
    e = otp_state.get(ip)

    if not e or e['expiry'] < now:
        return jsonify({'status': 'error', 'message': 'No OTP or expired'}), 401

    e['attempts'] = e.get('attempts', 0) + 1
    if e['attempts'] > MAX_OTP_ATTEMPTS:
        otp_state.pop(ip, None)
        _write_otp_file(otp_state)
        return jsonify({'status': 'error', 'message': 'Too many attempts'}), 401

    if e['code'] != code:
        otp_state[ip] = e
        _write_otp_file(otp_state)
        return jsonify({'status': 'error', 'message': 'Invalid code'}), 401

    otp_state.pop(ip, None)
    _write_otp_file(otp_state)

    resp = make_response(jsonify({'status': 'ok'}))
    https = (request.headers.get('X-Forwarded-Proto') == 'https') or request.is_secure
    resp.set_cookie('session_id', _mk_session(), max_age=SESSIONS_DURATION,
                    httponly=True, samesite='Lax', secure=https, path='/')
    stock_alert.send_telegram(f"✅ Login from <code>{ip}</code>")
    return resp

@app.route('/api/logout', methods=['POST'])
def logout():
    resp = make_response(jsonify({'status': 'ok'}))
    resp.set_cookie('session_id', '', max_age=0, path='/')
    return resp

@app.route('/api/health')
def health():
    age = time.time() - stock_alert.get_last_tick()
    if age > 900:
        return jsonify({'status': 'error', 'age': int(age)}), 503
    return jsonify({'status': 'ok', 'age': int(age)}), 200


@app.route('/api/version')
def version():
    """Public build probe — proves which code is actually running."""
    return jsonify({
        'code': CODE_VERSION,
        'uptime_s': int(time.time() - _BOOT_TS),
        'pid': os.getpid(),
        # markers that only exist in the post-2026-11-06 code
        'single_commit_pushes': True,   # gh_put force-updates one commit
        'tv_cache_uploads': False,      # removed
        'eod_hash_skip': True,          # skip unchanged EOD uploads
        'bhav_status_split': True,      # missing vs error
    }), 200

# ------------------------------------------------------------------
#  DATABASE
# ------------------------------------------------------------------
def db():
    c = sqlite3.connect(config.DB_FILE)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    c = sqlite3.connect(config.DB_FILE)
    c.executescript('''
        CREATE TABLE IF NOT EXISTS watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            condition TEXT NOT NULL CHECK(condition IN ('>', '<')),
            trigger_price REAL NOT NULL,
            is_active INTEGER DEFAULT 1,
            is_triggered INTEGER DEFAULT 0,
            triggered_at TIMESTAMP,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            notes TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_symbol ON watchlist (symbol);

        CREATE TABLE IF NOT EXISTS eod_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            UNIQUE(symbol, trade_date)
        );
        CREATE INDEX IF NOT EXISTS idx_eod_symbol_date ON eod_snapshots (symbol, trade_date);
        CREATE INDEX IF NOT EXISTS idx_eod_date ON eod_snapshots (trade_date);
    ''')
    c.commit()
    c.close()
    logger.info("DB ready")

def migrate_triggered_at_column():
    try:
        c = sqlite3.connect(config.DB_FILE)
        cur = c.cursor()
        cur.execute("PRAGMA table_info(watchlist)")
        cols = [r[1] for r in cur.fetchall()]
        if 'triggered_at' not in cols:
            cur.execute("ALTER TABLE watchlist ADD COLUMN triggered_at TIMESTAMP")
            c.commit()
        c.close()
    except Exception as e:
        logger.error(f"triggered_at migration: {e}")

def migrate_updated_at_column():
    """Add watchlist.updated_at and keep it current on every MANUAL change.

    'Updated' means the last time a human changed the alert — price, condition,
    notes, activate/deactivate, or reactivating a fired alert. The automatic
    trigger (is_triggered 0 -> 1) deliberately does NOT move it, because the
    Triggered column already records that; otherwise the two columns repeat each
    other on every row whose last event was a trigger.

    A trigger maintains this rather than CURRENT_TIMESTAMP sprinkled through the
    manual routes, so a future route cannot forget it. SQLite has
    recursive_triggers off by default, so the trigger's own UPDATE does not
    re-fire it.
    """
    try:
        c = sqlite3.connect(config.DB_FILE)
        cur = c.cursor()
        cur.execute("PRAGMA table_info(watchlist)")
        cols = [r[1] for r in cur.fetchall()]
        if 'updated_at' not in cols:
            # ALTER cannot add a non-constant default, so backfill from added_at
            # and let the triggers keep it current from here on.
            cur.execute("ALTER TABLE watchlist ADD COLUMN updated_at TIMESTAMP")
            cur.execute("UPDATE watchlist SET updated_at = COALESCE(added_at, CURRENT_TIMESTAMP)")
            logger.info("Migration: added watchlist.updated_at")
        cur.executescript('''
            CREATE TRIGGER IF NOT EXISTS trg_watchlist_insert
            AFTER INSERT ON watchlist
            FOR EACH ROW
            WHEN NEW.updated_at IS NULL
            BEGIN
                UPDATE watchlist SET updated_at = COALESCE(NEW.added_at, CURRENT_TIMESTAMP)
                 WHERE id = NEW.id;
            END;

            -- Dropped and recreated so the WHEN clause below takes effect on
            -- databases that already have the earlier blanket version.
            DROP TRIGGER IF EXISTS trg_watchlist_updated;

            CREATE TRIGGER trg_watchlist_updated
            AFTER UPDATE ON watchlist
            FOR EACH ROW
            WHEN (
                   NEW.trigger_price IS NOT OLD.trigger_price
                OR NEW.condition     IS NOT OLD.condition
                OR NEW.notes         IS NOT OLD.notes
                OR NEW.is_active     IS NOT OLD.is_active
                OR (NEW.is_triggered IS NOT OLD.is_triggered AND NEW.is_triggered = 0)
            )
            BEGIN
                UPDATE watchlist SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
            END;
        ''')
        c.commit()
        c.close()
    except Exception as e:
        logger.error(f"updated_at migration: {e}")


def get_last_two_closes(symbols):
    if not symbols:
        return {}
    ph = ','.join('?' * len(symbols))
    c = sqlite3.connect(config.DB_FILE)
    rows = c.execute(f'''
        WITH r AS (
            SELECT symbol, trade_date, close,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS n
            FROM eod_snapshots WHERE symbol IN ({ph})
        )
        SELECT symbol, trade_date, close, n FROM r WHERE n <= 2
    ''', symbols).fetchall()
    c.close()

    out = {}
    for sym, d, cl, n in rows:
        e = out.setdefault(sym, {})
        if n == 1:
            e['last'] = cl
            e['last_date'] = d
        else:
            e['prior'] = cl
            e['prior_date'] = d
    return out

def get_eod_volume_stats(symbols):
    if not symbols:
        return {}
    ph = ','.join('?' * len(symbols))
    c = sqlite3.connect(config.DB_FILE)
    rows = c.execute(f'''
        WITH r AS (
            SELECT symbol, trade_date, volume,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS n
            FROM eod_snapshots
            WHERE symbol IN ({ph}) AND volume IS NOT NULL AND volume > 0
        )
        SELECT symbol,
               MAX(CASE WHEN n = 1 THEN volume END) AS last_vol,
               AVG(CASE WHEN n BETWEEN 2 AND 11 THEN volume END) AS avg_prior_10d
        FROM r WHERE n <= 11
        GROUP BY symbol
    ''', symbols).fetchall()
    c.close()
    return {r[0]: {"last_vol": r[1], "avg_prior_10d": r[2]} for r in rows}

def persist_bars(rows):
    if not rows:
        return 0
    c = sqlite3.connect(config.DB_FILE)
    c.executemany('''
        INSERT OR REPLACE INTO eod_snapshots
        (symbol, trade_date, open, high, low, close, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', rows)
    c.commit()
    c.close()
    return len(rows)

def _present_eod_dates(limit=None):
    """Trade dates that actually have rows, newest first."""
    c = sqlite3.connect(config.DB_FILE)
    q = 'SELECT DISTINCT trade_date FROM eod_snapshots ORDER BY trade_date DESC'
    if limit:
        q += f' LIMIT {int(limit)}'
    rows = [r[0] for r in c.execute(q)]
    c.close()
    return rows


def prune_eod():
    """Keep the BACKFILL_DAYS most recent days that actually HAVE data.

    The window is defined by the data, not by a calendar: a holiday has no rows,
    so it never occupies a slot and the window always holds BACKFILL_DAYS real
    trading days. repair_eod_gaps() derives its range from the same data, so it
    can never ask for a day this deletes a moment later — which is what produced
    the old fetch/prune/re-upload loop."""
    present = _present_eod_dates(config.BACKFILL_DAYS)
    if len(present) < config.BACKFILL_DAYS:
        return
    oldest_keep = present[-1]          # newest-first, so the last one is the Nth
    c = sqlite3.connect(config.DB_FILE)
    n = c.execute('DELETE FROM eod_snapshots WHERE trade_date < ?', (oldest_keep,)).rowcount
    c.commit()
    c.close()
    if n:
        logger.info(f"Pruned {n} rows (kept >= {oldest_keep})")

def _watchlist_symbols():
    try:
        c = sqlite3.connect(config.DB_FILE)
        syms = [r[0].upper() for r in c.execute('SELECT DISTINCT symbol FROM watchlist') if r[0]]
        c.close()
        return syms
    except Exception:
        return []

def _read_last_eod_date():
    try:
        c = sqlite3.connect(config.DB_FILE)
        row = c.execute('SELECT MAX(trade_date) FROM eod_snapshots').fetchone()
        c.close()
        if row and row[0]:
            return datetime.strptime(row[0], '%Y-%m-%d').date()
    except Exception:
        pass
    return None

def _prev_day_closes_all():
    try:
        c = sqlite3.connect(config.DB_FILE)
        max_d = c.execute('SELECT MAX(trade_date) FROM eod_snapshots').fetchone()
        if not max_d or not max_d[0]:
            c.close()
            return {}
        rows = c.execute('SELECT symbol, close FROM eod_snapshots WHERE trade_date = ?',
                         (max_d[0],)).fetchall()
        c.close()
        return {r[0]: r[1] for r in rows}
    except Exception:
        return {}


# ------------------------------------------------------------------
#  GITHUB
# ------------------------------------------------------------------
_gh_headers = lambda: {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "User-Agent": "stock-alert",
}

_gh_put_lock = threading.Lock()


def gh_put(filename, content, message, branch=None):
    """Write one file to the cache branch as a SINGLE force-updated commit.

    The contents API appends a commit per push, so the branch grew without
    bound (this repo went 9.8 MB -> 23.8 MB with 100+ commits). One orphan
    commit that the branch is force-pointed at keeps it flat forever.
    """
    with _gh_put_lock:
        return _gh_commit({filename: content}, [], message, branch or GH_CACHE_BRANCH)


def _gh_commit(files, deletes, message, branch=None):
    if not GITHUB_TOKEN:
        return False
    branch = branch or GH_CACHE_BRANCH
    repo = GITHUB_REPO

    base_tree = None
    try:
        r = requests.get(f"{GH_API}/repos/{repo}/git/ref/heads/{branch}",
                         headers=_gh_headers(), timeout=15)
        if r.status_code == 200:
            r2 = requests.get(f"{GH_API}/repos/{repo}/git/commits/{r.json()['object']['sha']}",
                              headers=_gh_headers(), timeout=15)
            if r2.status_code == 200:
                base_tree = r2.json()["tree"]["sha"]
    except Exception:
        pass

    entries = []
    for path, content in files.items():
        try:
            r = requests.post(f"{GH_API}/repos/{repo}/git/blobs", headers=_gh_headers(),
                              json={"content": content, "encoding": "utf-8"}, timeout=120)
        except Exception:
            return False
        if r.status_code != 201:
            logger.warning(f"gh_commit blob {path}: HTTP {r.status_code}")
            return False
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": r.json()["sha"]})

    for path in deletes:
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})

    tree_body = {"tree": entries}
    if base_tree:
        tree_body["base_tree"] = base_tree

    try:
        r = requests.post(f"{GH_API}/repos/{repo}/git/trees", headers=_gh_headers(),
                          json=tree_body, timeout=60)
        if r.status_code != 201:
            logger.warning(f"gh_commit tree: HTTP {r.status_code}")
            return False
        tree_sha = r.json()["sha"]

        r = requests.post(f"{GH_API}/repos/{repo}/git/commits", headers=_gh_headers(),
                          json={"message": message, "tree": tree_sha}, timeout=60)
        if r.status_code != 201:
            logger.warning(f"gh_commit commit: HTTP {r.status_code}")
            return False
        commit_sha = r.json()["sha"]

        r = requests.patch(f"{GH_API}/repos/{repo}/git/refs/heads/{branch}", headers=_gh_headers(),
                           json={"sha": commit_sha, "force": True}, timeout=30)
        if r.status_code in (200, 201):
            return True
        # branch may not exist yet
        r = requests.post(f"{GH_API}/repos/{repo}/git/refs", headers=_gh_headers(),
                          json={"ref": f"refs/heads/{branch}", "sha": commit_sha}, timeout=30)
        return r.status_code in (200, 201)
    except Exception as e:
        logger.warning(f"gh_commit: {e}")
        return False

def gh_get(filename, branch=None):
    """Fetch a file from GitHub. Uses the raw media type so files >1 MB work."""
    if not GITHUB_TOKEN:
        return None
    url = f"{GH_API}/repos/{GITHUB_REPO}/contents/{filename}"
    if branch:
        url += f"?ref={branch}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.raw",
        "User-Agent": "stock-alert",
    }
    try:
        r = requests.get(url, headers=headers, timeout=60)
        if r.status_code != 200:
            logger.warning(f"gh_get({filename}): HTTP {r.status_code}")
            return None
        return r.text
    except Exception as e:
        logger.warning(f"gh_get({filename}): {e}")
        return None

# ------------------------------------------------------------------
#  NSE SYMBOLS REFRESH
# ------------------------------------------------------------------
def refresh_nse():
    try:
        r = requests.get(
            "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
            headers={"User-Agent": config.USER_AGENT}, timeout=30)
        r.raise_for_status()
        df = pd.read_csv(StringIO(r.text))
        sym_col = next(c for c in df.columns if 'SYMBOL' in c.upper())
        name_col = next(c for c in df.columns if 'NAME' in c.upper())
        series_col = next((c for c in df.columns if 'SERIES' in c.upper()), None)
        if series_col:
            df = df[df[series_col].str.strip().isin(['EQ', 'BE'])]

        symbols = [{"symbol": row[sym_col].strip(), "name": row[name_col].strip()}
                   for _, row in df.iterrows()]
        if not symbols:
            return False

        old_content = gh_get(GH_NSE, branch=GH_CACHE_BRANCH)
        old_symbols = None
        if old_content:
            try:
                old_symbols = json.loads(old_content)
            except Exception:
                pass

        stock_alert.save_nse_symbols(symbols)
        if old_symbols != symbols:
            logger.info(f"NSE: {len(symbols)} symbols (changed, pushing)")
            threading.Thread(
                target=lambda: gh_put(GH_NSE, json.dumps(symbols),
                                      f"NSE symbols: {len(symbols)}", branch=GH_CACHE_BRANCH),
                daemon=True).start()
        return True
    except Exception as e:
        logger.error(f"NSE refresh failed: {e}")
        return False

# ------------------------------------------------------------------
#  RESTORE FROM GITHUB
# ------------------------------------------------------------------
def restore_nse():
    content = gh_get(GH_NSE, branch=GH_CACHE_BRANCH)
    if not content:
        return
    try:
        data = json.loads(content)
        if isinstance(data, list) and data:
            stock_alert.save_nse_symbols(data)
            logger.info(f"✅ Restored {len(data)} NSE symbols")
    except Exception as e:
        logger.error(f"NSE restore: {e}")

def restore_watchlist():
    c = sqlite3.connect(config.DB_FILE)
    count = c.execute('SELECT COUNT(*) FROM watchlist').fetchone()[0]
    c.close()
    if count > 0:
        logger.info(f"Watchlist has {count} rows, skip restore")
        return
    content = gh_get(GH_WATCHLIST, branch=GH_CACHE_BRANCH)
    if not content:
        logger.warning("Watchlist restore: no content from GitHub")
        return
    try:
        data = json.loads(content)
        c = sqlite3.connect(config.DB_FILE)
        n = 0
        for item in data:
            try:
                c.execute('''
                    INSERT INTO watchlist
                    (symbol, condition, trigger_price, is_active, is_triggered, triggered_at, added_at, updated_at, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    (item.get('symbol') or '').upper(),
                    item.get('condition', '>'),
                    float(item.get('trigger_price', 0)),
                    int(item.get('is_active', 1)),
                    int(item.get('is_triggered', 0)),
                    item.get('triggered_at'),
                    item.get('added_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    # Carry the stored modification time through a restore. Without
                    # this the column default stamps every row with 'now' on each
                    # restart, so the Updated column would read 'just now' for the
                    # whole list after every deploy.
                    item.get('updated_at') or item.get('added_at')
                        or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    item.get('notes') or '',
                ))
                n += 1
            except Exception:
                pass
        c.commit()
        c.close()
        logger.info(f"✅ Restored {n} alerts")
    except Exception as e:
        logger.error(f"Watchlist restore: {e}")

def restore_eod():
    content = gh_get(GH_EOD, branch=GH_CACHE_BRANCH)
    if not content:
        logger.warning("EOD restore: no content from GitHub")
        return
    try:
        data = json.loads(content)
        if not isinstance(data, list) or not data:
            logger.warning("EOD restore: empty or invalid payload")
            return
        rows = []
        for item in data:
            try:
                rows.append((item.get('symbol'), item.get('trade_date'),
                             item.get('open'), item.get('high'), item.get('low'),
                             item.get('close'), item.get('volume')))
            except Exception:
                pass
        if rows:
            n = persist_bars(rows)
            logger.info(f"✅ Restored {n} EOD rows")
        else:
            logger.warning("EOD restore: no rows parsed")
    except Exception as e:
        logger.error(f"EOD restore: {e}")

def restore_tv_cache():
    content = gh_get(GH_CACHE, branch=GH_CACHE_BRANCH)
    if not content:
        return
    try:
        data = json.loads(content)
        saved = data.get("saved_at", 0)
        if time.time() - saved > 1800:
            logger.info(f"TV cache too old ({int(time.time() - saved)}s), skipping")
            return
        n = stock_alert.cache_restore(data.get("entries", {}), max_age=1800)
        logger.info(f"✅ Restored {n} TV cache entries")
    except Exception as e:
        logger.error(f"TV cache restore: {e}")

# ------------------------------------------------------------------
#  PUSHERS
# ------------------------------------------------------------------
def push_watchlist():
    c = sqlite3.connect(config.DB_FILE)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute('SELECT * FROM watchlist ORDER BY id')]
    c.close()
    if gh_put(GH_WATCHLIST, json.dumps(rows, indent=2, default=str),
              f"Watchlist: {len(rows)} alerts", branch=GH_CACHE_BRANCH):
        logger.info(f"Backed up {len(rows)} alerts")

def push_eod():
    c = sqlite3.connect(config.DB_FILE)
    rows = c.execute('''
        SELECT DISTINCT trade_date FROM eod_snapshots
        ORDER BY trade_date DESC LIMIT ?
    ''', (config.BACKFILL_DAYS,)).fetchall()
    if not rows:
        c.close()
        return
    oldest = rows[-1][0]
    c.row_factory = sqlite3.Row
    data = [dict(r) for r in c.execute(
        'SELECT symbol, trade_date, open, high, low, close, volume '
        'FROM eod_snapshots WHERE trade_date >= ? ORDER BY symbol, trade_date',
        (oldest,))]
    c.close()
    if data:
        # Compact separators (smaller upload) and skip entirely when nothing
        # actually changed — the repair loop used to re-upload ~3 MB every cycle.
        payload = json.dumps(data, default=str, separators=(',', ':'))
        h = hashlib.sha1(payload.encode()).hexdigest()
        global _last_eod_hash
        if h == _last_eod_hash:
            return
        ok = gh_put(GH_EOD, payload,
                    f"EOD: {len(data)} rows ({len(rows)} days)", branch=GH_CACHE_BRANCH)
        if ok:
            _last_eod_hash = h
            logger.info(f"EOD → GitHub ({len(data)} rows)")

def push_tv_cache():
    entries = stock_alert.cache_snapshot()
    if not entries:
        return
    payload = json.dumps({"saved_at": time.time(), "entries": entries}, default=str)
    if gh_put(GH_CACHE, payload, f"TV cache: {len(entries)}", branch=GH_CACHE_BRANCH):
        logger.info(f"TV cache → GitHub ({len(entries)})")

# ------------------------------------------------------------------
#  API ROUTES
# ------------------------------------------------------------------
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/search')
def search():
    q = request.args.get('q', '').strip()
    return jsonify(stock_alert.get_search_results(q) if q else [])

@app.route('/api/debug/eod/<symbol>')
def api_debug_eod(symbol):
    c = sqlite3.connect(config.DB_FILE)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute(
        'SELECT trade_date, open, high, low, close, volume '
        'FROM eod_snapshots WHERE symbol = ? ORDER BY trade_date DESC LIMIT 20',
        (symbol.upper(),))]
    c.close()
    return jsonify(rows)

def _compute_alert_stats(sym):
    tv = stock_alert.get_cached([sym])
    cmp_price = tv.get(sym, {}).get('price')
    lt = get_last_two_closes([sym]).get(sym, {})
    last_c = lt.get('last')
    prior_c = lt.get('prior')

    pct = None
    if cmp_price is not None and last_c and last_c > 0:
        pct = round((cmp_price - last_c) / last_c * 100, 2)
    elif last_c and prior_c and prior_c > 0:
        pct = round((last_c - prior_c) / prior_c * 100, 2)

    e = tv.get(sym, {})
    ed = get_eod_volume_stats([sym]).get(sym, {})
    vol = e.get('volume') or ed.get('last_vol')
    avg = e.get('avg_vol_10d') or ed.get('avg_prior_10d')
    rvol = round(vol / avg, 2) if vol and avg and avg > 0 else None
    return pct, rvol

@app.route('/api/alerts')
def api_alerts():
    c = sqlite3.connect(config.DB_FILE)
    c.row_factory = sqlite3.Row
    alerts = [dict(r) for r in c.execute('SELECT * FROM watchlist ORDER BY symbol')]
    c.close()
    if not alerts:
        return jsonify([])

    symbols = list({a['symbol'] for a in alerts})
    tv = stock_alert.get_cached(symbols)
    last_two = get_last_two_closes(symbols)
    eod_vol = get_eod_volume_stats(symbols)
    company_names = stock_alert.get_company_names(symbols)

    now_ist = datetime.now(config.TIMEZONE)
    today_str = now_ist.strftime('%Y-%m-%d')
    # Weekday only — no holiday list. On a holiday there is simply no EOD for
    # that date, so the live TradingView price is still the right thing to show;
    # a wrong holiday entry here used to freeze this column on a real trading day.
    is_trading_day = now_ist.weekday() < 5

    no_data = []

    for a in alerts:
        sym = a['symbol']
        e = tv.get(sym, {})
        eod = eod_vol.get(sym, {})
        lt = last_two.get(sym, {})

        cmp_price = e.get('price') or lt.get('last')
        a['cmp'] = round(cmp_price, 2) if cmp_price is not None else None
        if a['cmp'] is None:
            no_data.append(sym)

        if a.get('trigger_price') is not None:
            a['trigger_price'] = round(a['trigger_price'], 2)

        last_c  = lt.get('last')
        prior_c = lt.get('prior')
        last_d  = lt.get('last_date')
        prior_d = lt.get('prior_date')

        def _gap_ok(d_last, d_prior):
            if not d_last or not d_prior:
                return False
            try:
                g = (datetime.strptime(d_last, '%Y-%m-%d')
                     - datetime.strptime(d_prior, '%Y-%m-%d')).days
                return 0 < g <= GAP_MAX_CALENDAR_DAYS
            except Exception:
                return False

        if last_c is None:
            a['pct_chg'] = None
        elif last_d == today_str and prior_c and prior_c > 0 and _gap_ok(last_d, prior_d):
            a['pct_chg'] = round((last_c - prior_c) / prior_c * 100, 2)
        elif is_trading_day and cmp_price is not None and last_c > 0 and last_d != today_str:
            a['pct_chg'] = round((cmp_price - last_c) / last_c * 100, 2)
        elif prior_c and prior_c > 0 and _gap_ok(last_d, prior_d):
            a['pct_chg'] = round((last_c - prior_c) / prior_c * 100, 2)
        else:
            a['pct_chg'] = None

        vol = e.get('volume') or eod.get('last_vol')
        avg = e.get('avg_vol_10d') or eod.get('avg_prior_10d')
        if vol and avg and avg > 0:
            ratio = vol / avg
            a['vol_pct'] = round(ratio * 100, 1)
            a['rvol'] = round(ratio, 2)
        else:
            a['vol_pct'] = None
            a['rvol'] = None

        a['company_name'] = company_names.get(sym.upper(), '')
        if a.get('notes') is None:
            a['notes'] = ''

    if no_data:
        logger.warning(f"No price data: {len(no_data)} symbols")

    return jsonify(alerts)

def _refresh_new_symbol(sym):
    try:
        stock_alert.refresh_tv_cache([sym])
    except Exception as e:
        logger.warning(f"TV warm {sym}: {e}")
    threading.Thread(target=repair_eod_gaps, daemon=True).start()

@app.route('/api/add', methods=['POST'])
def api_add():
    d = request.json
    sym = d.get('symbol', '').upper()
    cond = d.get('condition')
    price = d.get('price')
    notes = (d.get('notes') or '').strip()
    force_dup = d.get('force_duplicate', False)
    force_trig = d.get('force_trigger', False)

    if not sym or cond not in ('>', '<') or not price:
        return jsonify({'status': 'error', 'message': 'Invalid data'}), 400
    try:
        price = float(price)
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Invalid price'}), 400

    c = db()
    # No duplicate check any more. The dashboard now live-filters the alert list
    # as you type the symbol, so an existing alert is already visible — a
    # "duplicate" confirmation on top of that was just an extra click.

    live = stock_alert.get_cached([sym]).get(sym, {}).get('price')
    age = stock_alert.get_cache_age(sym)
    cache_fresh = age is not None and age < CACHE_FRESH_SECONDS

    if live is not None and cache_fresh and not force_trig:
        if (cond == '>' and live > price) or (cond == '<' and live < price):
            c.close()
            return jsonify({'status': 'warning',
                            'message': f'Current {round(live, 2)} already meets condition',
                            'current_price': round(live, 2)}), 200

    try:
        c.execute('INSERT INTO watchlist (symbol, condition, trigger_price, notes) VALUES (?, ?, ?, ?)',
                  (sym, cond, price, notes))
        c.commit()
        c.close()
        threading.Thread(target=_refresh_new_symbol, args=(sym,), daemon=True).start()
        threading.Thread(target=push_watchlist, daemon=True).start()
        return jsonify({'status': 'ok', 'symbol': sym, 'condition': cond, 'price': price})
    except Exception as e:
        c.close()
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/update/<int:aid>', methods=['POST'])
def api_update(aid):
    d = request.json
    c = db()
    row = c.execute('SELECT symbol, is_triggered FROM watchlist WHERE id = ?', (aid,)).fetchone()
    if not row:
        c.close()
        return jsonify({'status': 'error'}), 404
    sym = row['symbol']
    was_trig = (row['is_triggered'] == 1)

    if d.get('price') is not None:
        try:
            c.execute('UPDATE watchlist SET trigger_price = ? WHERE id = ?',
                      (float(d['price']), aid))
        except ValueError:
            c.close()
            return jsonify({'status': 'error', 'message': 'Bad price'}), 400
    if d.get('condition') in ('>', '<'):
        c.execute('UPDATE watchlist SET condition = ? WHERE id = ?', (d['condition'], aid))
    if d.get('notes') is not None:
        c.execute('UPDATE watchlist SET notes = ? WHERE id = ?', (d['notes'].strip(), aid))
    c.commit()

    final = c.execute('SELECT condition, trigger_price, notes FROM watchlist WHERE id = ?',
                      (aid,)).fetchone()
    c.close()

    triggered_now = False
    if was_trig:
        live = stock_alert.get_cached([sym]).get(sym, {}).get('price')
        cond_met = live is not None and (
            (final['condition'] == '>' and live > final['trigger_price']) or
            (final['condition'] == '<' and live < final['trigger_price']))
        c2 = db()
        if cond_met:
            c2.execute('UPDATE watchlist SET is_triggered = 1, is_active = 1 WHERE id = ?', (aid,))
            pct, rvol = _compute_alert_stats(sym)
            stock_alert.send_telegram(stock_alert.format_alert({
                'symbol': sym, 'condition': final['condition'],
                'trigger_price': final['trigger_price'], 'notes': final['notes'],
                'pct_chg': pct, 'rvol': rvol,
            }))
            triggered_now = True
        else:
            c2.execute('UPDATE watchlist SET is_triggered = 0, is_active = 1, triggered_at = NULL WHERE id = ?', (aid,))
        c2.commit()
        c2.close()

    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok', 'triggered_now': triggered_now, 'was_triggered': was_trig})

@app.route('/api/reactivate/<int:aid>', methods=['POST'])
def api_reactivate(aid):
    dry = (request.json or {}).get('dry_run', False)
    c = db()
    a = c.execute('SELECT symbol, condition, trigger_price, notes FROM watchlist WHERE id = ?',
                  (aid,)).fetchone()
    if not a:
        c.close()
        return jsonify({'status': 'error'}), 404

    live = stock_alert.get_cached([a['symbol']]).get(a['symbol'], {}).get('price')
    would = live is not None and (
        (a['condition'] == '>' and live > a['trigger_price']) or
        (a['condition'] == '<' and live < a['trigger_price']))

    if dry:
        c.close()
        return jsonify({'status': 'ok', 'would_trigger': would,
                        'symbol': a['symbol'], 'condition': a['condition'],
                        'trigger_price': a['trigger_price'],
                        'current_price': round(live, 2) if live is not None else None})

    c.execute('UPDATE watchlist SET is_triggered = 0, is_active = 1, triggered_at = NULL WHERE id = ?', (aid,))
    if would:
        c.execute('UPDATE watchlist SET is_triggered = 1, triggered_at = CURRENT_TIMESTAMP WHERE id = ?', (aid,))
    c.commit()
    c.close()

    if would:
        pct, rvol = _compute_alert_stats(a['symbol'])
        stock_alert.send_telegram(stock_alert.format_alert({
            'symbol': a['symbol'], 'condition': a['condition'],
            'trigger_price': a['trigger_price'], 'notes': a['notes'],
            'pct_chg': pct, 'rvol': rvol,
        }))
    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok', 'triggered': would})

@app.route('/api/toggle/<int:aid>', methods=['POST'])
def api_toggle(aid):
    c = db()
    row = c.execute('SELECT is_active FROM watchlist WHERE id = ?', (aid,)).fetchone()
    if not row:
        c.close()
        return jsonify({'status': 'error'}), 404
    v = 0 if row['is_active'] else 1
    c.execute('UPDATE watchlist SET is_active = ? WHERE id = ?', (v, aid))
    c.commit()
    c.close()
    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok', 'is_active': v})

@app.route('/api/delete/<int:aid>', methods=['DELETE'])
def api_delete(aid):
    c = db()
    c.execute('DELETE FROM watchlist WHERE id = ?', (aid,))
    c.commit()
    c.close()
    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok'})

@app.route('/api/mark_triggered/<int:aid>', methods=['POST'])
def api_mark_triggered(aid):
    c = db()
    c.execute('UPDATE watchlist SET is_triggered = 1, triggered_at = CURRENT_TIMESTAMP WHERE id = ?', (aid,))
    c.commit()
    c.close()
    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok'})

@app.route('/api/export')
def api_export():
    c = db()
    data = [dict(r) for r in c.execute('SELECT * FROM watchlist')]
    c.close()
    return jsonify(data)

@app.route('/api/import', methods=['POST'])
def api_import():
    data = request.json
    if not isinstance(data, list):
        return jsonify({'status': 'error'}), 400

    c = db()
    c.execute('DELETE FROM watchlist')
    for item in data:
        cond = item.get('condition', '>')
        cond = '>' if cond == '>=' else ('<' if cond == '<=' else cond)
        if cond not in ('>', '<'):
            cond = '>'
        try:
            c.execute('INSERT INTO watchlist (symbol, condition, trigger_price, is_active, is_triggered, triggered_at, notes) '
                      'VALUES (?, ?, ?, ?, ?, ?, ?)',
                      (item.get('symbol', '').upper(), cond, float(item.get('trigger_price', 0)),
                       int(item.get('is_active', 1)), int(item.get('is_triggered', 0)),
                       item.get('triggered_at'),
                       (item.get('notes') or '').strip()))
        except Exception:
            pass
    c.commit()
    c.close()
    threading.Thread(target=repair_eod_gaps, daemon=True).start()
    threading.Thread(target=push_watchlist, daemon=True).start()
    return jsonify({'status': 'ok', 'count': len(data)})

# ------------------------------------------------------------------
#  GAP REPAIR  (whole market, by day)
# ------------------------------------------------------------------
def prune_legacy_short_days():
    c = sqlite3.connect(config.DB_FILE)
    rows = c.execute('''
        SELECT trade_date, COUNT(DISTINCT symbol) AS n
        FROM eod_snapshots
        GROUP BY trade_date
    ''').fetchall()

    deleted_rows = 0
    deleted_days = 0
    for d, n in rows:
        if n < LEGACY_DAY_MIN_SYMBOLS:
            cur = c.execute('DELETE FROM eod_snapshots WHERE trade_date = ?', (d,))
            deleted_rows += cur.rowcount
            deleted_days += 1
            logger.info(f"Pruned legacy short day {d} ({n} symbols)")
    c.commit()
    c.close()

    if deleted_days:
        logger.info(f"Legacy prune: removed {deleted_rows} rows across {deleted_days} days")
    else:
        logger.info(f"Legacy prune: nothing to remove ({len(rows)} days scanned)")

def repair_eod_gaps():
    # Scan the weekdays INSIDE the retained window for days with no data. The
    # range comes from the data itself (oldest day we keep .. yesterday), so it
    # can never reach a day prune_eod() would delete — the old fetch/prune loop
    # came from mixing a calendar window with a data-present one. A holiday is
    # just a gap: the fetch returns "stale" and we skip it. No holiday list.
    present_list = _present_eod_dates(config.BACKFILL_DAYS)
    if not present_list:
        return
    have = set(present_list)
    oldest = datetime.strptime(present_list[-1], '%Y-%m-%d').date()
    yesterday = datetime.now(config.TIMEZONE).date() - timedelta(days=1)

    missing = []
    d = oldest
    while d <= yesterday:
        ds = d.strftime('%Y-%m-%d')
        if d.weekday() < 5 and ds not in have:
            missing.append(d)
        d += timedelta(days=1)
    if not missing:
        return

    logger.info(f"EOD repair: {len(missing)} days missing")

    prev_closes = _prev_day_closes_all()
    fetched_any = False

    for day in sorted(missing):
        day_str = day.strftime('%Y-%m-%d')
        status, rows = stock_alert.fetch_bhavcopy_for_date(
            day, symbols=None, compare_closes=prev_closes
        )
        if status == "ok" and rows:
            persist_bars(rows)
            prev_closes = {r[0]: r[5] for r in rows}
            fetched_any = True
        elif status == "stale":
            logger.info(f"EOD repair: {day_str} stale — skipping")
        elif status == "missing":
            # A 404 can mean a holiday, or a file NSE has not published yet / no
            # longer serves. Just retry on the next scan: no Telegram and no
            # "holiday" claim (that message used to fire on transient failures).
            logger.info(f"EOD repair: {day_str} no bhavcopy (404) — will retry next scan")
        else:
            # transient failure — say so plainly, never call it a holiday
            logger.warning(f"EOD repair: {day_str} fetch failed (transient) — retrying next scan")
        time.sleep(0.3)

    if fetched_any:
        prune_eod()
        threading.Thread(target=push_eod, daemon=True).start()

# ------------------------------------------------------------------
#  BACKGROUND THREADS
# ------------------------------------------------------------------
def startup_thread():
    time.sleep(2)
    restore_nse()
    restore_watchlist()
    restore_eod()
    restore_tv_cache()
    prune_legacy_short_days()
    repair_eod_gaps()
    logger.info("Startup restore complete")

def gap_scan_loop():
    time.sleep(180)
    while True:
        try:
            repair_eod_gaps()
        except Exception as e:
            logger.error(f"gap_scan_loop: {e}")
        time.sleep(GAP_SCAN_INTERVAL)

def market_loop():
    time.sleep(30)
    last_tv_push = 0
    last_nse_fetch = datetime.now(config.TIMEZONE).date()
    last_otp_cleanup = 0
    first_run_done = False

    while True:
        try:
            now = datetime.now(config.TIMEZONE)
            today = now.date()
            in_market = (now.weekday() < 5
                         and datetime.strptime(config.START_TIME, "%H:%M").time()
                             <= now.time()
                             <= datetime.strptime(config.STOP_TIME, "%H:%M").time())

            if (not first_run_done) or in_market:
                c = sqlite3.connect(config.DB_FILE)
                syms = [r[0].upper() for r in c.execute('SELECT DISTINCT symbol FROM watchlist')]
                c.close()
                if syms:
                    stock_alert.refresh_tv_cache(syms)
                first_run_done = True

            # The TV cache is live price data. It is refreshed from TradingView
            # on every start and is worthless once stale, so uploading it to
            # GitHub every 5-30 minutes was pure waste (and added a commit each
            # time, growing the repo). Deliberately not pushed any more.

            if last_nse_fetch != today:
                refresh_nse()
                last_nse_fetch = today

            if time.time() - last_otp_cleanup >= 300:
                now_t = time.time()
                otp_state = _read_otp_file()
                cleaned = {ip: e for ip, e in otp_state.items() if e.get('expiry', 0) >= now_t}
                if len(cleaned) != len(otp_state):
                    _write_otp_file(cleaned)
                last_otp_cleanup = now_t

            time.sleep(55 if in_market else 300)
        except Exception as e:
            logger.error(f"market_loop: {e}")
            time.sleep(60)

def eod_fetcher():
    last_completed_date = _read_last_eod_date()
    pending_date = None
    next_attempt_ts = None

    logger.info(f"eod_fetcher start, last_completed={last_completed_date}")

    while True:
        try:
            now = datetime.now(config.TIMEZONE)
            today = now.date()

            if pending_date is not None and today > pending_date:
                logger.info(f"eod_fetcher: midnight crossed, Yahoo rescue for {pending_date}")
                _eod_fallback_yahoo(pending_date)
                last_completed_date = pending_date
                pending_date = None
                next_attempt_ts = None
                time.sleep(60)
                continue

            if (pending_date is None
                    and now.weekday() < 5
                    and now.hour >= 19
                    and today != last_completed_date):
                # No NSE_HOLIDAYS check here, deliberately. The fetch validates
                # the file's own DATE1 and returns "stale" for a non-trading day,
                # which is authoritative. A hand-maintained holiday list in front
                # of it adds nothing except a way to silently drop a real trading
                # day — which is exactly how 2026-11-09 (a trading day) got
                # skipped and its EOD lost.
                today_str = today.strftime('%Y-%m-%d')
                logger.info(f"eod_fetcher: start fetch for {today_str}")
                pending_date = today
                next_attempt_ts = time.time()

            if pending_date is not None and time.time() >= (next_attempt_ts or 0):
                prev_closes = _prev_day_closes_all()
                status, rows = stock_alert.fetch_bhavcopy_for_date(
                    pending_date, symbols=None, compare_closes=prev_closes
                )
                if status in ("error", "missing"):
                    # A 404 at 19:00 usually just means NSE has not published the
                    # day's file yet — it often appears between 19:00 and 20:00.
                    # NEVER conclude "non-trading day" here and never mark the day
                    # complete: doing that threw away the whole day's EOD. Keep
                    # retrying and let the midnight Yahoo fallback decide.
                    next_attempt_ts = time.time() + 900
                    logger.info(f"eod_fetcher: {pending_date} {status} — retry in 15 min")
                elif status in ("empty", "stale"):
                    logger.info(f"eod_fetcher: {pending_date} {status}, skip")
                    last_completed_date = pending_date
                    pending_date = None
                    next_attempt_ts = None
                else:
                    n = persist_bars(rows)
                    prune_eod()
                    push_eod()
                    logger.info(f"eod_fetcher: {n} rows for {pending_date}")
                    stock_alert.send_telegram(
                        f"✅ EOD captured for {pending_date.strftime('%Y-%m-%d')} — {n} symbols"
                    )
                    last_completed_date = pending_date
                    pending_date = None
                    next_attempt_ts = None

            time.sleep(60)
        except Exception as e:
            logger.error(f"eod_fetcher: {e}")
            time.sleep(60)

def _eod_fallback_yahoo(target_date):
    date_str = target_date.strftime('%Y-%m-%d')
    try:
        syms = _watchlist_symbols()
        if not syms:
            return
        rows = stock_alert.batch_fetch_daily_bars_yahoo(syms, days=5, include_today=False)
        target_rows = [r for r in rows if r[1] == date_str]
        if target_rows:
            n = persist_bars(target_rows)
            push_eod()
            prune_eod()
            logger.info(f"Yahoo rescue: {n} rows for {date_str}")
            stock_alert.send_telegram(
                f"✅ EOD captured (Yahoo fallback) for {date_str} — {n} symbols (watchlist only)"
            )
        else:
            logger.warning(f"Yahoo returned no rows for {date_str}")
            stock_alert.send_telegram(
                f"⚠️ EOD missing for {date_str} — bhavcopy and Yahoo both failed"
            )
    except Exception as e:
        logger.error(f"Yahoo fallback failed: {e}")

def healthcheck_pinger():
    if not HEALTHCHECK_URL:
        return
    time.sleep(60)
    while True:
        try:
            if time.time() - stock_alert.get_last_tick() < 900:
                try:
                    requests.get(HEALTHCHECK_URL, timeout=10)
                except Exception:
                    pass
            time.sleep(300)
        except Exception:
            time.sleep(300)

def worker_thread():
    time.sleep(5)
    while True:
        try:
            stock_alert.worker_loop()
        except Exception as e:
            logger.exception(f"Worker crashed, restart in 30s: {e}")
            time.sleep(30)

# ------------------------------------------------------------------
#  INIT
# ------------------------------------------------------------------
init_db()
migrate_triggered_at_column()
migrate_updated_at_column()

# Restore the user-visible state at IMPORT time, i.e. before gunicorn starts
# answering (the container runs `gunicorn web_ui:app`, so __main__ never runs).
# These used to live in startup_thread, which meant that for the first few
# seconds after every restart /api/alerts was answered from an empty table and
# the dashboard showed "No alerts set." — indistinguishable from losing every
# alert, which is exactly what it looked like on 23 Nov.
#
# Only the two small ones block here (symbol list + watchlist, both well under a
# second on a warm cache). The EOD table is ~4 MB and stays in startup_thread so
# it never delays the port binding.
for _name, _fn in (('nse', restore_nse), ('watchlist', restore_watchlist)):
    try:
        _fn()
    except Exception as e:
        logger.exception(f"Startup: {_name} restore failed: {e}")

threading.Thread(target=startup_thread,      daemon=True).start()
threading.Thread(target=market_loop,         daemon=True).start()
threading.Thread(target=eod_fetcher,         daemon=True).start()
threading.Thread(target=gap_scan_loop,       daemon=True).start()
threading.Thread(target=worker_thread,       daemon=True).start()
threading.Thread(target=healthcheck_pinger,  daemon=True).start()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)