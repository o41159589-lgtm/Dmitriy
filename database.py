"""database.py — SQLite через aiosqlite.
Баланс хранится как TEXT, в Python — int произвольной длины (бесконечность).
"""
import aiosqlite, time, os, json, asyncio
from contextlib import asynccontextmanager

DB_PATH = os.environ.get("DB_PATH", "casino.db")


# ── BIG INT helpers (баланс = TEXT, в Python = бесконечный int) ──────────
def _to_int(v, default: int = 0) -> int:
    """Безопасно приводит значение к int произвольной длины."""
    if v is None or v == "":
        return default
    try:
        if isinstance(v, float):
            if not (v == v) or v in (float("inf"), float("-inf")):
                return default
            v = int(v)
        else:
            v = int(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return v


def _clamp(v: int) -> int:
    """Только нижняя граница: баланс не может быть < 0.
    Сверху — бесконечность."""
    return v if v >= 0 else 0


# ── ОБЩЕЕ СОЕДИНЕНИЕ + WAL ───────────────────────────────────────────────
_db: aiosqlite.Connection | None = None
_db_lock = asyncio.Lock()
_init_lock = asyncio.Lock()


async def _get_conn() -> aiosqlite.Connection:
    """Одно общее соединение на весь процесс. WAL + busy_timeout."""
    global _db
    if _db is None:
        async with _init_lock:
            if _db is None:
                conn = await aiosqlite.connect(DB_PATH, timeout=30.0)
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA synchronous=NORMAL")
                await conn.execute("PRAGMA busy_timeout=30000")
                await conn.execute("PRAGMA foreign_keys=ON")
                await conn.execute("PRAGMA cache_size=-32000")      # ~32 МБ кеша страниц
                await conn.execute("PRAGMA temp_store=MEMORY")
                await conn.commit()
                _db = conn
    return _db


@asynccontextmanager
async def _conn():
    """Контекст: НЕ закрывает общее соединение. Без блокировки — для чтений."""
    db = await _get_conn()
    yield db


@asynccontextmanager
async def _tx():
    """Контекст с asyncio.Lock — для read-modify-write операций."""
    db = await _get_conn()
    async with _db_lock:
        yield db


async def close_db():
    """Вызвать при остановке бота."""
    global _db
    if _db is not None:
        await _db.close()
        _db = None


# ── INIT ─────────────────────────────────────────────────────────────────
async def init_db():
    db = await _get_conn()
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id    INTEGER PRIMARY KEY,
            username   TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            balance    TEXT DEFAULT '10',
            luck_pct   INTEGER DEFAULT -1,
            spins      INTEGER DEFAULT 0,
            wins       INTEGER DEFAULT 0,
            total_won  INTEGER DEFAULT 0,
            total_lost INTEGER DEFAULT 0,
            banned     INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS history (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            type       TEXT NOT NULL,
            amount     INTEGER NOT NULL,
            detail     TEXT DEFAULT '',
            created_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS nft_gallery (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL,
            sticker_file_id TEXT NOT NULL,
            file_unique_id TEXT DEFAULT '',
            is_video      INTEGER DEFAULT 0,
            is_animated   INTEGER DEFAULT 0,
            source        TEXT DEFAULT 'manual',
            added_by      INTEGER DEFAULT 0,
            created_at    REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS glogs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            thread      INTEGER NOT NULL,
            category    TEXT NOT NULL,
            text        TEXT NOT NULL,
            created_at  REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS gta_lobbies (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            status     TEXT DEFAULT 'open',
            winner_id  INTEGER DEFAULT NULL,
            pot        INTEGER DEFAULT 0,
            commission INTEGER DEFAULT 0,
            deadline   REAL DEFAULT 0,
            created_at REAL DEFAULT 0,
            closed_at  REAL DEFAULT NULL
        );
        CREATE TABLE IF NOT EXISTS gta_bets (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lobby_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            amount     INTEGER NOT NULL,
            created_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        );
        INSERT OR IGNORE INTO settings(key,value) VALUES ('global_luck_coeff','1.0');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('euro_luck_coeff','1.0');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('mines_luck_coeff','1.0');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('tower_luck_coeff','1.0');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('mines_max_mult','25.0');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('tower_max_floors','10');
        INSERT OR IGNORE INTO settings(key,value) VALUES ('blackjack_luck_coeff','1.0');
        CREATE TABLE IF NOT EXISTS tasks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            type        TEXT NOT NULL,
            title       TEXT NOT NULL,
            description TEXT DEFAULT '',
            reward      INTEGER NOT NULL,
            target      TEXT DEFAULT '',
            target_count INTEGER DEFAULT 1,
            active      INTEGER DEFAULT 1,
            created_at  REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS user_tasks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            task_id     INTEGER NOT NULL,
            completed_at REAL DEFAULT 0,
            UNIQUE(user_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS promo_codes (
            code        TEXT PRIMARY KEY,
            reward      INTEGER DEFAULT 0,
            uses_left   INTEGER DEFAULT NULL,
            expires_at  REAL    DEFAULT NULL,
            total_activations INTEGER DEFAULT 0,
            created_at  REAL    DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS promo_activations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            code            TEXT    NOT NULL,
            user_id         INTEGER NOT NULL,
            amount_received INTEGER NOT NULL,
            activated_at    REAL    DEFAULT 0,
            UNIQUE(code, user_id)
        );
    """)
    # Миграции колонок
    for stmt in [
        'ALTER TABLE users ADD COLUMN banned INTEGER DEFAULT 0',
        "ALTER TABLE users ADD COLUMN ban_reason TEXT DEFAULT ''",
        "ALTER TABLE nft_gallery ADD COLUMN file_unique_id TEXT DEFAULT ''",
        "ALTER TABLE nft_gallery ADD COLUMN source TEXT DEFAULT 'manual'",
        'ALTER TABLE users ADD COLUMN referrer_id INTEGER DEFAULT NULL',
        'ALTER TABLE users ADD COLUMN xp INTEGER DEFAULT 0',
        'ALTER TABLE users ADD COLUMN level INTEGER DEFAULT 0',
    ]:
        try:
            await db.execute(stmt)
        except Exception:
            pass

    # ── МИГРАЦИЯ: balance INTEGER -> TEXT ──────────────────────────────
    # Приводим все существующие балансы к строке, чтобы единообразно читать.
    try:
        await db.execute(
            "UPDATE users SET balance = CAST(balance AS TEXT) "
            "WHERE balance IS NOT NULL AND typeof(balance) != 'text'"
        )
    except Exception:
        pass

    for key, default in [
        ('euro_luck_coeff',  '1.0'),
        ('mines_luck_coeff', '1.0'),
    ]:
        await db.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, default))
    # Индексы: без них история игрока, лента активности и логи делали полный перебор таблиц (растут с каждой игрой)
    for stmt in (
        "CREATE INDEX IF NOT EXISTS idx_history_user    ON history(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_history_created ON history(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_glogs_cat       ON glogs(category, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_glogs_created   ON glogs(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_gta_bets_lobby  ON gta_bets(lobby_id)",
        "CREATE INDEX IF NOT EXISTS idx_gta_lobby_state ON gta_lobbies(status, closed_at)",
        "CREATE INDEX IF NOT EXISTS idx_users_created   ON users(created_at)",
    ):
        try: await db.execute(stmt)
        except Exception: pass
    await db.commit()


async def _row(db, sql, params=()):
    db.row_factory = aiosqlite.Row
    async with db.execute(sql, params) as cur:
        r = await cur.fetchone()
        return dict(r) if r else None


async def _rows(db, sql, params=()):
    db.row_factory = aiosqlite.Row
    async with db.execute(sql, params) as cur:
        return [dict(r) for r in await cur.fetchall()]


# ── USERS ────────────────────────────────────────────────────────────────
async def get_user(uid: int):
    db = await _get_conn()
    row = await _row(db, "SELECT * FROM users WHERE user_id=?", (uid,))
    if row and "balance" in row:
        row["balance"] = _to_int(row["balance"])
    return row


async def ensure_user(uid: int, username="", first_name=""):
    async with _tx() as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id,username,first_name,balance,created_at) "
            "VALUES (?,?,?,?,?)",
            (uid, username, first_name, "10", time.time()))
        await db.execute(
            "UPDATE users SET username=?,first_name=? WHERE user_id=?",
            (username, first_name, uid))
        await db.commit()
    return await get_user(uid)


async def get_all_users():
    db = await _get_conn()
    rows = await _rows(db, "SELECT * FROM users", ())
    for r in rows:
        r["balance"] = _to_int(r.get("balance"))
    rows.sort(key=lambda r: r["balance"], reverse=True)
    return rows


async def get_all_users_by_join():
    db = await _get_conn()
    rows = await _rows(db, "SELECT * FROM users ORDER BY created_at ASC", ())
    for r in rows:
        r["balance"] = _to_int(r.get("balance"))
    return rows


async def set_balance(uid: int, val) -> int:
    """Устанавливает баланс и возвращает ПРЕДЫДУЩЕЕ значение (читается под тем же локом)."""
    val = _clamp(_to_int(val))
    async with _tx() as db:
        async with db.execute("SELECT balance FROM users WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
        old = _to_int(row[0]) if row else 0
        await db.execute(
            "UPDATE users SET balance=? WHERE user_id=?",
            (str(val), uid))
        await db.commit()
        return old


async def add_to_balance(uid: int, delta) -> int:
    """Атомарный read-modify-write под локом. Без верхнего потолка."""
    delta = _to_int(delta)
    async with _tx() as db:
        async with db.execute(
            "SELECT balance FROM users WHERE user_id=?", (uid,)
        ) as cur:
            row = await cur.fetchone()
        cur_bal = _to_int(row[0]) if row else 0
        new_bal = _clamp(cur_bal + delta)
        await db.execute(
            "UPDATE users SET balance=? WHERE user_id=?",
            (str(new_bal), uid))
        await db.commit()
        return new_bal


async def try_debit(uid: int, amount) -> int | None:
    """Атомарно списывает amount. Возвращает новый баланс или None, если средств не хватает.
    Защищает от гонки «проверил баланс -> параллельные запросы -> ставка из воздуха»."""
    amount = _to_int(amount)
    if amount <= 0:
        return None
    async with _tx() as db:
        async with db.execute("SELECT balance FROM users WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        cur_bal = _to_int(row[0])
        if cur_bal < amount:
            return None
        new_bal = cur_bal - amount
        await db.execute("UPDATE users SET balance=? WHERE user_id=?", (str(new_bal), uid))
        await db.commit()
        return new_bal


async def set_luck(uid: int, luck: int):
    async with _tx() as db:
        await db.execute("UPDATE users SET luck_pct=? WHERE user_id=?", (luck, uid))
        await db.commit()


async def get_luck(uid: int) -> int:
    db = await _get_conn()
    async with db.execute("SELECT luck_pct FROM users WHERE user_id=?", (uid,)) as cur:
        row = await cur.fetchone()
        return row[0] if row else -1


async def update_spin_stats(uid: int, won: bool, won_amt: int, lost_amt: int):
    async with _tx() as db:
        await db.execute(
            "UPDATE users SET spins=spins+1,wins=wins+?,total_won=total_won+?,total_lost=total_lost+? WHERE user_id=?",
            (1 if won else 0, won_amt, lost_amt, uid))
        await db.commit()


# ── GROUP LOGS ───────────────────────────────────────────────────────────
async def add_glog(thread: int, category: str, text: str):
    async with _tx() as db:
        await db.execute(
            "INSERT INTO glogs (thread,category,text,created_at) VALUES (?,?,?,?)",
            (thread, category, text, time.time()))
        await db.commit()


async def get_glogs(category: str = None, limit: int = 300):
    db = await _get_conn()
    if category and category != "all":
        return await _rows(db,
            "SELECT * FROM glogs WHERE category=? ORDER BY created_at DESC LIMIT ?",
            (category, limit))
    return await _rows(db,
        "SELECT * FROM glogs ORDER BY created_at DESC LIMIT ?", (limit,))


async def get_glog_counts():
    db = await _get_conn()
    rows = await _rows(db, "SELECT category, COUNT(*) as c FROM glogs GROUP BY category", ())
    return {r["category"]: r["c"] for r in rows}


# ── NFT GALLERY ──────────────────────────────────────────────────────────
async def add_nft(name: str, sticker_file_id: str, is_video: bool, is_animated: bool,
                   added_by: int, file_unique_id: str = "", source: str = "manual"):
    async with _tx() as db:
        if file_unique_id:
            async with db.execute(
                "SELECT id FROM nft_gallery WHERE file_unique_id=?", (file_unique_id,)
            ) as cur:
                if await cur.fetchone():
                    return False
        await db.execute(
            "INSERT INTO nft_gallery (name,sticker_file_id,file_unique_id,is_video,is_animated,source,added_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (name, sticker_file_id, file_unique_id,
             1 if is_video else 0, 1 if is_animated else 0, source, added_by, time.time()))
        await db.commit()
        return True


async def get_nfts():
    db = await _get_conn()
    return await _rows(db, "SELECT * FROM nft_gallery ORDER BY created_at DESC", ())


async def delete_nft(nft_id: int):
    async with _tx() as db:
        await db.execute("DELETE FROM nft_gallery WHERE id=?", (nft_id,))
        await db.commit()


async def clear_nfts_by_source(source: str):
    async with _tx() as db:
        await db.execute("DELETE FROM nft_gallery WHERE source=?", (source,))
        await db.commit()


# ── HISTORY ──────────────────────────────────────────────────────────────
async def add_history(uid: int, type_: str, amount: int, detail=""):
    async with _tx() as db:
        await db.execute(
            "INSERT INTO history (user_id,type,amount,detail,created_at) VALUES (?,?,?,?,?)",
            (uid, type_, amount, detail, time.time()))
        await db.commit()


async def get_history(uid: int, limit=None):
    db = await _get_conn()
    if limit:
        return await _rows(db,
            "SELECT * FROM history WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (uid, limit))
    return await _rows(db,
        "SELECT * FROM history WHERE user_id=? ORDER BY created_at DESC",
        (uid,))


# ── GTA LOBBIES ──────────────────────────────────────────────────────────
async def create_lobby() -> int:
    async with _tx() as db:
        cur = await db.execute(
            "INSERT INTO gta_lobbies (status,created_at) VALUES ('open',?)", (time.time(),))
        await db.commit()
        return cur.lastrowid


async def get_open_lobby():
    db = await _get_conn()
    return await _row(db, "SELECT * FROM gta_lobbies WHERE status='open' ORDER BY id DESC LIMIT 1")


async def get_lobby(lid: int):
    db = await _get_conn()
    return await _row(db, "SELECT * FROM gta_lobbies WHERE id=?", (lid,))


async def get_lobby_bets(lid: int):
    db = await _get_conn()
    return await _rows(db, "SELECT * FROM gta_bets WHERE lobby_id=? ORDER BY id ASC", (lid,))


async def place_gta_bet(lid: int, uid: int, amount: int) -> bool:
    """Ставка в PVP-лобби. False — лобби уже не принимает ставки (началось вращение/закрыто):
    тогда вызывающий обязан вернуть монеты игроку."""
    async with _tx() as db:
        async with db.execute("SELECT status FROM gta_lobbies WHERE id=?", (lid,)) as cur:
            st = await cur.fetchone()
        if not st or st[0] != "open":
            return False
        async with db.execute(
            "SELECT id,amount FROM gta_bets WHERE lobby_id=? AND user_id=?", (lid, uid)
        ) as cur:
            ex = await cur.fetchone()
        if ex:
            await db.execute("UPDATE gta_bets SET amount=amount+? WHERE id=?", (amount, ex[0]))
        else:
            await db.execute(
                "INSERT INTO gta_bets (lobby_id,user_id,amount,created_at) VALUES (?,?,?,?)",
                (lid, uid, amount, time.time()))
        await db.execute("UPDATE gta_lobbies SET pot=pot+? WHERE id=?", (amount, lid))
        await db.commit()
        return True


async def set_lobby_deadline(lid: int, deadline: float):
    async with _tx() as db:
        await db.execute("UPDATE gta_lobbies SET deadline=? WHERE id=?", (deadline, lid))
        await db.commit()


async def set_lobby_spinning(lid: int):
    async with _tx() as db:
        await db.execute("UPDATE gta_lobbies SET status='spinning' WHERE id=?", (lid,))
        await db.commit()


async def begin_spin(lid: int) -> bool:
    """open -> spinning одной атомарной операцией. После этого place_gta_bet ставки уже не принимает,
    значит набор ставок и банк финальные. False — лобби уже взял другой запуск."""
    async with _tx() as db:
        cur = await db.execute("UPDATE gta_lobbies SET status='spinning' WHERE id=? AND status='open'", (lid,))
        await db.commit()
        return cur.rowcount > 0


async def settle_lobby(lid: int, wid: int, payout: int, commission: int) -> bool:
    """Закрытие лобби + выплата победителю в ОДНОЙ транзакции: нельзя выплатить дважды или закрыть без выплаты."""
    async with _tx() as db:
        cur = await db.execute(
            "UPDATE gta_lobbies SET status='done',winner_id=?,commission=?,closed_at=? WHERE id=? AND status='spinning'",
            (wid, commission, time.time(), lid))
        if cur.rowcount == 0:
            return False
        async with db.execute("SELECT balance FROM users WHERE user_id=?", (wid,)) as c:
            row = await c.fetchone()
        nb = _clamp(_to_int(row[0] if row else 0) + int(payout))
        await db.execute("UPDATE users SET balance=? WHERE user_id=?", (str(nb), wid))
        await db.commit()
        return True


async def cancel_lobby(lid: int):
    """Отмена лобби с возвратом всех ставок (одна транзакция). [(uid, amount)] или None, если лобби уже закрыто."""
    async with _tx() as db:
        cur = await db.execute(
            "UPDATE gta_lobbies SET status='cancelled',winner_id=NULL,commission=0,closed_at=? "
            "WHERE id=? AND status IN ('open','spinning')", (time.time(), lid))
        if cur.rowcount == 0:
            return None
        async with db.execute("SELECT user_id, SUM(amount) FROM gta_bets WHERE lobby_id=? GROUP BY user_id", (lid,)) as c:
            rows = await c.fetchall()
        out = []
        for u_, amt in rows:
            async with db.execute("SELECT balance FROM users WHERE user_id=?", (u_,)) as c2:
                r = await c2.fetchone()
            nb = _clamp(_to_int(r[0] if r else 0) + int(amt))
            await db.execute("UPDATE users SET balance=? WHERE user_id=?", (str(nb), u_))
            out.append((int(u_), int(amt)))
        await db.commit()
        return out


async def get_unfinished_lobbies():
    db = await _get_conn()
    return await _rows(db, "SELECT * FROM gta_lobbies WHERE status IN ('open','spinning') ORDER BY id ASC", ())


async def close_lobby(lid: int, winner_id: int, commission: int):
    async with _tx() as db:
        await db.execute(
            "UPDATE gta_lobbies SET status='done',winner_id=?,commission=?,closed_at=? WHERE id=?",
            (winner_id, commission, time.time(), lid))
        await db.commit()


async def get_revenue(from_ts: float = 0, to_ts: float = 9999999999):
    """Доходность казино за период. Считается в Python для больших чисел."""
    db = await _get_conn()

    async with db.execute(
        "SELECT COALESCE(SUM(commission),0) FROM gta_lobbies "
        "WHERE status='done' AND closed_at>=? AND closed_at<=?",
        (from_ts, to_ts)
    ) as cur:
        gta_commission = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='lose' AND detail LIKE '%Европ%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        euro_losses = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='win' AND detail LIKE '%Европ%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        euro_wins = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='deposit' AND detail LIKE 'Пополнение через Stars%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        deposits = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='lose' AND detail LIKE '%Мины%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        mines_losses = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='win' AND detail LIKE '%Мины%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        mines_wins = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='lose' AND detail LIKE '%Башня%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        tower_losses = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='win' AND detail LIKE '%Башня%' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        tower_wins = (await cur.fetchone())[0] or 0

    async with db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM history "
        "WHERE type='gift_sent' AND created_at>=? AND created_at<=?",
        (from_ts, to_ts)
    ) as cur:
        withdrawals = (await cur.fetchone())[0] or 0

    # блэкджек / plinko / ракета (серверные игры)
    async def _sum(kind):
        async with db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM history WHERE type=? AND created_at>=? AND created_at<=? "
            "AND (detail LIKE '%Блэкджек%' OR detail LIKE '%Plinko%' OR detail LIKE '%Ракета%')",
            (kind, from_ts, to_ts)) as cur:
            return (await cur.fetchone())[0] or 0
    other_losses = await _sum('lose')
    other_wins   = await _sum('win')
    async with db.execute("SELECT COUNT(*) FROM users") as cur:
        players = (await cur.fetchone())[0] or 0

    total_revenue = deposits - withdrawals

    return {
        "gta_commission": gta_commission,
        "euro_losses":    euro_losses,
        "euro_wins":      euro_wins,
        "euro_profit":    euro_losses - euro_wins,
        "mines_losses":   mines_losses,
        "mines_wins":     mines_wins,
        "mines_profit":   mines_losses - mines_wins,
        "tower_losses":   tower_losses,
        "tower_wins":     tower_wins,
        "tower_profit":   tower_losses - tower_wins,
        "deposits":       deposits,
        "other_losses":   other_losses,
        "other_wins":     other_wins,
        "players":        players,
        "withdrawals":    withdrawals,
        "total_revenue":  total_revenue,
        "from_ts": from_ts,
        "to_ts":   to_ts,
    }


# ── SETTINGS HELPERS ─────────────────────────────────────────────────────
async def _get_setting_float(key: str, default: float) -> float:
    db = await _get_conn()
    async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
        row = await cur.fetchone()
        try:
            return float(row[0]) if row else default
        except Exception:
            return default


async def _set_setting(key: str, value: str):
    async with _tx() as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, value))
        await db.commit()


async def get_global_luck_coeff() -> float:
    return await _get_setting_float('global_luck_coeff', 1.0)


async def set_global_luck_coeff(coeff: float):
    coeff = max(0.0, min(2.0, coeff))
    await _set_setting('global_luck_coeff', str(coeff))


async def get_tower_luck_coeff() -> float:
    return await _get_setting_float('tower_luck_coeff', 1.0)


async def set_tower_luck_coeff(coeff: float):
    coeff = max(0.0, min(2.0, coeff))
    await _set_setting('tower_luck_coeff', str(coeff))


# ── BAN ──────────────────────────────────────────────────────────────────
async def is_banned(uid: int) -> bool:
    db = await _get_conn()
    async with db.execute("SELECT banned FROM users WHERE user_id=?", (uid,)) as cur:
        row = await cur.fetchone()
        return bool(row[0]) if row else False


async def get_ban_reason(uid: int) -> str:
    db = await _get_conn()
    async with db.execute("SELECT ban_reason FROM users WHERE user_id=?", (uid,)) as cur:
        row = await cur.fetchone()
        return (row[0] or "") if row else ""


async def set_banned(uid: int, banned: bool, reason: str = ""):
    async with _tx() as db:
        await db.execute(
            "UPDATE users SET banned=?, ban_reason=? WHERE user_id=?",
            (1 if banned else 0, reason if banned else "", uid))
        await db.commit()


async def get_mines_max_mult() -> float:
    return await _get_setting_float('mines_max_mult', 7.0)


async def set_mines_max_mult(val: float):
    val = max(1.0, min(1000.0, val))
    await _set_setting('mines_max_mult', str(val))


async def get_tower_max_floors() -> int:
    db = await _get_conn()
    async with db.execute("SELECT value FROM settings WHERE key='tower_max_floors'") as cur:
        row = await cur.fetchone()
        try:
            return int(row[0]) if row else 10
        except Exception:
            return 10


async def set_tower_max_floors(val: int):
    val = max(1, min(50, val))
    await _set_setting('tower_max_floors', str(val))


# ── EURO / MINES / BLACKJACK LUCK ────────────────────────────────────────
async def get_euro_luck_coeff() -> float:
    return await _get_setting_float('euro_luck_coeff', 1.0)


async def set_euro_luck_coeff(coeff: float):
    coeff = max(0.0, min(2.0, coeff))
    await _set_setting('euro_luck_coeff', str(coeff))


async def get_mines_luck_coeff() -> float:
    return await _get_setting_float('mines_luck_coeff', 1.0)


async def set_mines_luck_coeff(coeff: float):
    coeff = max(0.0, min(2.0, coeff))
    await _set_setting('mines_luck_coeff', str(coeff))


async def get_blackjack_luck_coeff() -> float:
    return await _get_setting_float('blackjack_luck_coeff', 1.0)


async def set_blackjack_luck_coeff(coeff: float):
    coeff = max(0.0, min(2.0, coeff))
    await _set_setting('blackjack_luck_coeff', str(coeff))


# ── PLINKO MULTIPLIERS ───────────────────────────────────────────────────
DEFAULT_PLINKO_MULTS = [20, 10, 5, 2.5, 2, 1.5, 1.2, 0, 1.2, 1.5, 2, 2.5, 5, 10, 20]


async def get_plinko_mults() -> list:
    db = await _get_conn()
    async with db.execute("SELECT value FROM settings WHERE key='plinko_mults'") as cur:
        row = await cur.fetchone()
        if not row:
            return list(DEFAULT_PLINKO_MULTS)
        try:
            vals = json.loads(row[0])
            if isinstance(vals, list) and len(vals) == 15:
                return [float(v) for v in vals]
        except Exception:
            pass
        return list(DEFAULT_PLINKO_MULTS)


async def set_plinko_mults(vals: list):
    vals = [max(0.0, min(1000.0, float(v))) for v in vals][:15]
    while len(vals) < 15:
        vals.append(0.0)
    await _set_setting('plinko_mults', json.dumps(vals))


# ── PROMO CODES ──────────────────────────────────────────────────────────
async def get_promo(code: str):
    db = await _get_conn()
    return await _row(db, "SELECT * FROM promo_codes WHERE code=?", (code,))


async def get_all_promos():
    db = await _get_conn()
    return await _rows(db, "SELECT * FROM promo_codes ORDER BY created_at DESC")


async def create_promo(code: str, reward: int, uses_left, expires_at):
    async with _tx() as db:
        await db.execute(
            "INSERT INTO promo_codes(code,reward,uses_left,expires_at,total_activations,created_at)"
            " VALUES(?,?,?,?,0,?)",
            (code, reward, uses_left, expires_at, time.time()))
        await db.commit()


async def update_promo(code: str, **fields):
    if not fields:
        return
    parts = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [code]
    async with _tx() as db:
        await db.execute(f"UPDATE promo_codes SET {parts} WHERE code=?", vals)
        await db.commit()


async def delete_promo(code: str):
    async with _tx() as db:
        await db.execute("DELETE FROM promo_codes WHERE code=?", (code,))
        await db.execute("DELETE FROM promo_activations WHERE code=?", (code,))
        await db.commit()


async def has_activated_promo(uid: int, code: str) -> bool:
    db = await _get_conn()
    async with db.execute(
        "SELECT id FROM promo_activations WHERE code=? AND user_id=?", (code, uid)
    ) as cur:
        return (await cur.fetchone()) is not None


async def activate_promo(uid: int, code: str, reward: int) -> str:
    """Атомарная активация промокода (одна на игрока, лимит использований не превышается даже при
    параллельных запросах). Возвращает: ok | missing | expired | exhausted | used."""
    async with _tx() as db:
        async with db.execute("SELECT uses_left, expires_at FROM promo_codes WHERE code=?", (code,)) as cur:
            p = await cur.fetchone()
        if not p: return "missing"
        if p[1] is not None and p[1] < time.time(): return "expired"
        if p[0] is not None and p[0] <= 0: return "exhausted"
        cur = await db.execute(
            "INSERT OR IGNORE INTO promo_activations(code,user_id,amount_received,activated_at) VALUES(?,?,?,?)",
            (code, uid, reward, time.time()))
        if cur.rowcount == 0:
            return "used"
        await db.execute(
            "UPDATE promo_codes SET total_activations=total_activations+1,"
            " uses_left=CASE WHEN uses_left IS NOT NULL THEN uses_left-1 ELSE NULL END WHERE code=?", (code,))
        await db.commit()
        return "ok"


async def get_promo_activations(code: str):
    db = await _get_conn()
    return await _rows(db,
        "SELECT * FROM promo_activations WHERE code=? ORDER BY activated_at DESC", (code,))


# ── XP / LEVELS ──────────────────────────────────────────────────────────
def xp_for_level(level: int) -> int:
    """XP required to REACH this level from 0. Progressive like Telegram."""
    return level * (level + 1) * 50


def calc_level(xp: int) -> int:
    """Return level for given XP amount."""
    lvl = 0
    while xp_for_level(lvl + 1) <= xp:
        lvl += 1
    return lvl


async def add_xp(uid: int, xp_gain: int):
    """Add XP and update level if changed."""
    if xp_gain <= 0:
        return
    async with _tx() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT xp, level FROM users WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
        if not row:
            return
        new_xp = (row['xp'] or 0) + xp_gain
        new_lvl = calc_level(new_xp)
        await db.execute(
            "UPDATE users SET xp=?, level=? WHERE user_id=?",
            (new_xp, new_lvl, uid))
        await db.commit()
        return new_lvl


async def set_level(uid: int, level: int):
    xp = xp_for_level(level)
    async with _tx() as db:
        await db.execute(
            "UPDATE users SET level=?, xp=? WHERE user_id=?", (level, xp, uid))
        await db.commit()


# ── REFERRER ─────────────────────────────────────────────────────────────
async def set_referrer(uid: int, referrer_id: int):
    async with _tx() as db:
        await db.execute(
            "UPDATE users SET referrer_id=? WHERE user_id=? AND referrer_id IS NULL",
            (referrer_id, uid))
        await db.commit()


async def get_referrer(uid: int):
    db = await _get_conn()
    db.row_factory = aiosqlite.Row
    async with db.execute(
        "SELECT referrer_id FROM users WHERE user_id=?", (uid,)
    ) as cur:
        row = await cur.fetchone()
        return row['referrer_id'] if row else None


# ── TASKS ────────────────────────────────────────────────────────────────
async def get_tasks(active_only=True):
    db = await _get_conn()
    sql = "SELECT * FROM tasks"
    if active_only:
        sql += " WHERE active=1"
    sql += " ORDER BY created_at DESC"
    return await _rows(db, sql)


async def get_task(task_id: int):
    db = await _get_conn()
    return await _row(db, "SELECT * FROM tasks WHERE id=?", (task_id,))


async def create_task(type_: str, title: str, description: str, reward: int,
                       target: str, target_count: int):
    async with _tx() as db:
        cur = await db.execute(
            "INSERT INTO tasks(type,title,description,reward,target,target_count,active,created_at)"
            " VALUES(?,?,?,?,?,?,1,?)",
            (type_, title, description, reward, target, target_count, time.time()))
        await db.commit()
        return cur.lastrowid


async def update_task(task_id: int, **fields):
    if not fields:
        return
    parts = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [task_id]
    async with _tx() as db:
        await db.execute(f"UPDATE tasks SET {parts} WHERE id=?", vals)
        await db.commit()


async def delete_task(task_id: int):
    async with _tx() as db:
        await db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        await db.execute("DELETE FROM user_tasks WHERE task_id=?", (task_id,))
        await db.commit()


async def get_user_tasks(uid: int):
    db = await _get_conn()
    rows = await _rows(db, "SELECT task_id FROM user_tasks WHERE user_id=?", (uid,))
    return [r['task_id'] for r in rows]


async def complete_task(uid: int, task_id: int) -> bool:
    async with _tx() as db:
        try:
            await db.execute(
                "INSERT INTO user_tasks(user_id,task_id,completed_at) VALUES(?,?,?)",
                (uid, task_id, time.time()))
            await db.commit()
            return True
        except Exception:
            return False


async def get_tower_max_mult() -> float:
    return await _get_setting_float('tower_max_mult', 5.0)


async def set_tower_max_mult(val: float):
    val = max(1.1, min(100.0, val))
    await _set_setting('tower_max_mult', str(val))


# ── MAINTENANCE / GAME SWITCHES ──────────────────────────────────────────
GAME_KEYS = ["european_roulette", "gta_roulette", "mines", "tower",
             "blackjack", "plinko", "rocket", "cases"]


async def _get_setting_str(key: str, default: str = "") -> str:
    db = await _get_conn()
    async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
        row = await cur.fetchone()
        return str(row[0]) if row and row[0] is not None else default


_site_cache = {"ts": 0.0, "v": None}

async def get_site_status() -> dict:
    """{'maintenance': bool, 'message': str, 'disabled_games': [keys]}. Кеш 2 с: функция вызывается на КАЖДЫЙ запрос."""
    c = _site_cache
    if c["v"] is not None and time.monotonic() - c["ts"] < 2.0:
        return {**c["v"], "disabled_games": list(c["v"]["disabled_games"])}
    v = await _get_site_status_uncached()
    c["v"], c["ts"] = v, time.monotonic()
    return {**v, "disabled_games": list(v["disabled_games"])}

async def _get_site_status_uncached() -> dict:
    maint = (await _get_setting_str("maintenance", "0")) == "1"
    msg = await _get_setting_str("maintenance_msg", "")
    try:
        disabled = json.loads(await _get_setting_str("disabled_games", "[]"))
        if not isinstance(disabled, list):
            disabled = []
    except Exception:
        disabled = []
    return {"maintenance": maint, "message": msg,
            "disabled_games": [g for g in disabled if g in GAME_KEYS]}


async def set_site_status(maintenance=None, message=None, disabled_games=None):
    _site_cache["v"] = None          # сброс кеша — изменение видно сразу
    if maintenance is not None:
        await _set_setting("maintenance", "1" if maintenance else "0")
    if message is not None:
        await _set_setting("maintenance_msg", str(message)[:300])
    if disabled_games is not None:
        clean = [g for g in dict.fromkeys(disabled_games) if g in GAME_KEYS]
        await _set_setting("disabled_games", json.dumps(clean))


async def get_recent_activity(limit: int = 100) -> list:
    db = await _get_conn()
    db.row_factory = aiosqlite.Row
    async with db.execute(
        """SELECT h.id, h.user_id, h.type, h.amount, h.detail, h.created_at,
                  u.first_name, u.username
           FROM history h LEFT JOIN users u ON u.user_id = h.user_id
           ORDER BY h.created_at DESC LIMIT ?""", (limit,)) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── УДАЧА ПО РЕЖИМАМ ─────────────────────────────────────────────────────
LUCK_KEYS = {   # отдельный коэффициент режима поверх глобального. У GTA рулетки его нет: там глобальный + личная удача игроков
    "european_roulette": "euro_luck_coeff", "mines": "mines_luck_coeff", "tower": "tower_luck_coeff",
    "blackjack": "blackjack_luck_coeff", "plinko": "plinko_luck_coeff", "rocket": "rocket_luck_coeff",
}


async def get_game_luck_coeff(game: str) -> float:
    return await _get_setting_float(LUCK_KEYS[game], 1.0)


async def set_game_luck_coeff(game: str, coeff: float):
    coeff = max(0.0, min(2.0, float(coeff)))
    await _set_setting(LUCK_KEYS[game], str(coeff))


# ── СТАТИСТИКА ПО РЕЖИМАМ (точные ставки/выплаты каждой партии) ───────────
STAT_GAMES = ["european_roulette", "mines", "tower", "gta_roulette", "blackjack", "plinko", "rocket", "cases"]


async def _ensure_game_stats():
    db = await _get_conn()
    await db.execute("""CREATE TABLE IF NOT EXISTS game_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, user_id INTEGER NOT NULL,
        bet INTEGER NOT NULL, payout INTEGER NOT NULL, created_at REAL NOT NULL)""")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_game_stats ON game_stats(game, created_at)")
    await db.commit()


_game_stats_ready = False


async def log_game_result(game: str, uid: int, bet, payout):
    """Одна сыгранная партия: ставка и выплата (0 = проигрыш). Нужна для точной статистики дохода."""
    global _game_stats_ready
    try:
        if not _game_stats_ready:
            await _ensure_game_stats(); _game_stats_ready = True
        db = await _get_conn()
        await db.execute("INSERT INTO game_stats (game,user_id,bet,payout,created_at) VALUES (?,?,?,?,?)",
                         (game, uid, _to_int(bet), _to_int(payout), time.time()))
        await db.commit()
    except Exception:
        pass


async def get_game_stats(from_ts: float, to_ts: float) -> dict:
    global _game_stats_ready
    if not _game_stats_ready:
        await _ensure_game_stats(); _game_stats_ready = True
    db = await _get_conn()
    out = {g: {"games": 0, "players": 0, "wagered": 0, "paid": 0, "profit": 0, "avg": 0.0, "rtp": 0.0, "wins": 0}
           for g in STAT_GAMES}
    async with db.execute(
        """SELECT game, COUNT(*), COALESCE(SUM(bet),0), COALESCE(SUM(payout),0),
                  COALESCE(SUM(CASE WHEN payout>bet THEN 1 ELSE 0 END),0), COUNT(DISTINCT user_id)
           FROM game_stats WHERE created_at>=? AND created_at<=? GROUP BY game""", (from_ts, to_ts)) as cur:
        for g, n, bet, paid, wins, pl in await cur.fetchall():
            if g in out:
                o = out[g]; o.update(games=n, players=pl, wagered=bet, paid=paid, wins=wins, profit=bet - paid,
                                     avg=round((bet - paid) / n, 2) if n else 0.0,
                                     rtp=round(paid * 100 / bet, 1) if bet else 0.0)
    return out


async def get_user_activity(uid: int, from_ts: float, tz_min: int = 0) -> list:
    """Итог по дням для игрока: games = число партий, net = сумма (выплата - ставка) с точки зрения игрока."""
    global _game_stats_ready
    if not _game_stats_ready:
        await _ensure_game_stats(); _game_stats_ready = True
    db = await _get_conn()
    async with db.execute(
        """SELECT strftime('%Y-%m-%d', created_at + ?*60, 'unixepoch') AS d, COUNT(*), COALESCE(SUM(payout-bet),0)
           FROM game_stats WHERE user_id=? AND created_at>=? GROUP BY d ORDER BY d""",
        (int(tz_min), int(uid), from_ts)) as cur:
        return [{"day": r[0], "games": r[1], "net": r[2]} for r in await cur.fetchall()]


# ── АВАТАРКИ (photo_url из подписанных данных Telegram) ──────────────────
_photo_col_ready = False


async def _ensure_photo_col():
    global _photo_col_ready
    if _photo_col_ready: return
    db = await _get_conn()
    try:
        await db.execute("ALTER TABLE users ADD COLUMN photo_url TEXT")
        await db.commit()
    except Exception:
        pass            # колонка уже есть
    _photo_col_ready = True


async def set_photo_url(uid: int, url: str):
    try:
        await _ensure_photo_col()
        db = await _get_conn()
        await db.execute("UPDATE users SET photo_url=? WHERE user_id=?", (url, int(uid)))
        await db.commit()
    except Exception:
        pass


async def get_photo_url(uid: int):
    await _ensure_photo_col()
    db = await _get_conn()
    async with db.execute("SELECT photo_url FROM users WHERE user_id=?", (int(uid),)) as cur:
        row = await cur.fetchone()
    return row[0] if row and row[0] else None


# ── СЕРИЯ ЗАХОДОВ (ежедневный бонус) ─────────────────────────────────────
_daily_cols_ready = False


async def _ensure_daily_cols():
    global _daily_cols_ready
    if _daily_cols_ready: return
    db = await _get_conn()
    for ddl in ("ALTER TABLE users ADD COLUMN streak INTEGER DEFAULT 0",
                "ALTER TABLE users ADD COLUMN best_streak INTEGER DEFAULT 0",
                "ALTER TABLE users ADD COLUMN last_daily TEXT",
                "ALTER TABLE users ADD COLUMN case_keys INTEGER DEFAULT 0"):
        try: await db.execute(ddl)
        except Exception: pass          # колонка уже есть
    await db.commit()
    _daily_cols_ready = True


CASE_KEYS_CAP = 100          # больше 100 ключей накопить нельзя


def _daily_view(streak, last, best, today, yesterday, rewards, claimed_now=False, reward=0, keys=0, key_given=0):
    alive = last in (today, yesterday)
    eff = int(streak or 0) if alive else 0
    claimed_today = (last == today)
    ns = eff + 1                                          # номер дня серии при следующем получении
    return {"streak": eff, "best": int(best or 0), "claimed_today": claimed_today, "claimed_now": claimed_now,
            "reward": reward, "rewards": rewards,
            "cycle_day": ((eff - 1) % len(rewards)) + 1 if eff else 0,
            "next_reward": rewards[(ns - 1) % len(rewards)],
            "keys": int(keys or 0), "keys_cap": CASE_KEYS_CAP, "key_given": int(key_given)}


async def get_daily(uid: int, today: str, yesterday: str, rewards: list):
    await _ensure_daily_cols()
    db = await _get_conn()
    async with db.execute("SELECT streak,last_daily,best_streak,case_keys FROM users WHERE user_id=?", (int(uid),)) as cur:
        row = await cur.fetchone()
    if not row: return None
    return _daily_view(row[0], row[1], row[2], today, yesterday, rewards, keys=row[3])


async def claim_daily(uid: int, today: str, yesterday: str, rewards: list):
    """Один раз в сутки: продлевает серию, начисляет монеты и 1 ключ от кейса. Повторный вызов в тот же день ничего не даёт."""
    await _ensure_daily_cols()
    async with _tx() as db:
        async with db.execute("SELECT streak,last_daily,best_streak,balance,case_keys FROM users WHERE user_id=?", (int(uid),)) as cur:
            row = await cur.fetchone()
        if not row: return None
        streak, last, best, bal = int(row[0] or 0), row[1], int(row[2] or 0), _to_int(row[3])
        keys = int(row[4] or 0)
        if last == today:
            return _daily_view(streak, last, best, today, yesterday, rewards, keys=keys)
        streak = streak + 1 if last == yesterday else 1
        best = max(best, streak)
        reward = int(rewards[(streak - 1) % len(rewards)])
        new_keys = min(CASE_KEYS_CAP, keys + 1)           # каждый день серии — по ключу
        await db.execute("UPDATE users SET streak=?, best_streak=?, last_daily=?, balance=?, case_keys=? WHERE user_id=?",
                         (streak, best, today, str(bal + reward), new_keys, int(uid)))
        await db.commit()
        v = _daily_view(streak, today, best, today, yesterday, rewards, claimed_now=True, reward=reward,
                        keys=new_keys, key_given=new_keys - keys)
        v["balance"] = bal + reward
        return v


# ── КЕЙСЫ: ключи ─────────────────────────────────────────────────────────
async def get_case_keys(uid: int) -> int:
    await _ensure_daily_cols()
    db = await _get_conn()
    async with db.execute("SELECT case_keys FROM users WHERE user_id=?", (int(uid),)) as cur:
        row = await cur.fetchone()
    return int(row[0] or 0) if row else 0


async def try_spend_keys(uid: int, n: int):
    """Атомарно списывает n ключей. Возвращает остаток или None, если ключей не хватает."""
    await _ensure_daily_cols()
    n = int(n)
    if n <= 0: return None
    async with _tx() as db:
        async with db.execute("SELECT case_keys FROM users WHERE user_id=?", (int(uid),)) as cur:
            row = await cur.fetchone()
        if not row: return None
        cur_keys = int(row[0] or 0)
        if cur_keys < n: return None
        await db.execute("UPDATE users SET case_keys=? WHERE user_id=?", (cur_keys - n, int(uid)))
        await db.commit()
        return cur_keys - n


async def add_case_keys(uid: int, n: int) -> int:
    """Вернуть/выдать ключи (с учётом потолка). Возвращает новое число ключей."""
    await _ensure_daily_cols()
    async with _tx() as db:
        async with db.execute("SELECT case_keys FROM users WHERE user_id=?", (int(uid),)) as cur:
            row = await cur.fetchone()
        if not row: return 0
        new_keys = max(0, min(CASE_KEYS_CAP, int(row[0] or 0) + int(n)))
        await db.execute("UPDATE users SET case_keys=? WHERE user_id=?", (new_keys, int(uid)))
        await db.commit()
        return new_keys


async def migrate_mines_cap():
    """Однократно: максимальный коэффициент мин теперь x7 (а не x25). Дальше его можно менять в админке."""
    if await _get_setting_str("mines_cap_v7", "") == "1":
        return
    await _set_setting("mines_max_mult", "7.0")
    await _set_setting("mines_cap_v7", "1")


# ── Платежи Stars: защита от повторного начисления ──────────────────────
_payments_ready = False
async def register_payment(charge_id: str) -> bool:
    """True — платёж новый (можно начислять). False — этот charge_id уже обработан."""
    global _payments_ready
    async with _tx() as db:
        if not _payments_ready:
            await db.execute("CREATE TABLE IF NOT EXISTS processed_payments (charge_id TEXT PRIMARY KEY, created_at REAL)")
            _payments_ready = True
        if not charge_id: return True
        cur = await db.execute("INSERT OR IGNORE INTO processed_payments(charge_id,created_at) VALUES(?,?)", (charge_id, time.time()))
        await db.commit()
        return cur.rowcount > 0


async def prune_glogs(days: int = 30) -> int:
    """Удаляет технические логи старше N дней (история игр НЕ трогается — по ней считается статистика)."""
    async with _tx() as db:
        cur = await db.execute("DELETE FROM glogs WHERE created_at < ?", (time.time() - days * 86400,))
        await db.commit()
        n = cur.rowcount
        try: await db.execute("PRAGMA optimize")
        except Exception: pass
        return n


async def snapshot(dst: str):
    """Согласованный снимок БД (VACUUM INTO) — копирование файла при WAL могло дать неполный/битый бэкап."""
    async with _tx() as db:
        await db.commit()
        await db.execute("VACUUM INTO ?", (dst,))
