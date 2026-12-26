import aiosqlite

DB_PATH = "bot.db"


async def init() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS warnings (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            count   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS violations (
            id         INTEGER PRIMARY KEY,
            chat_id    INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            score      REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await db.commit()
    return db


async def add_violation(db, chat_id: int, user_id: int, score: float,
                        max_warnings: int) -> int:
    """Записывает нарушение и возвращает номер предупреждения."""
    await db.execute(
        "INSERT INTO violations (chat_id, user_id, score) VALUES (?, ?, ?)",
        (chat_id, user_id, score))
    async with db.execute(
        """INSERT INTO warnings (chat_id, user_id, count) VALUES (?, ?, 1)
           ON CONFLICT (chat_id, user_id)
           DO UPDATE SET count = count % ? + 1
           RETURNING count""",
        (chat_id, user_id, max_warnings)) as cursor:
        (count,) = await cursor.fetchone()
    await db.commit()
    return count
