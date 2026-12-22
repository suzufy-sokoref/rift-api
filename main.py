import os
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

app = FastAPI(title="RIFT API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_conn():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS players (
                        id SERIAL PRIMARY KEY,
                        telegram_id BIGINT UNIQUE NOT NULL,
                        username TEXT,
                        first_name TEXT,
                        bs_nick TEXT,
                        bs_tag TEXT,
                        duel_elo INT NOT NULL DEFAULT 0,
                        showdown_elo INT NOT NULL DEFAULT 0,
                        wins_duel INT NOT NULL DEFAULT 0,
                        losses_duel INT NOT NULL DEFAULT 0,
                        matches_duel INT NOT NULL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT NOW()
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS matches (
                        id SERIAL PRIMARY KEY,
                        mode TEXT NOT NULL DEFAULT 'duel',
                        player1_id BIGINT NOT NULL,
                        player2_id BIGINT NOT NULL,
                        player1_result TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        elo_change_p1 INT,
                        elo_change_p2 INT,
                        created_at TIMESTAMP DEFAULT NOW(),
                        confirmed_at TIMESTAMP,
                        screenshot TEXT
                    );
                """)
                cur.execute("ALTER TABLE matches ADD COLUMN IF NOT EXISTS screenshot TEXT;")
            conn.commit()
    except Exception as e:
        print("DB init error:", e)


init_db()


class RegisterData(BaseModel):
    telegram_id: int
    username: str | None = None
    first_name: str | None = None
    bs_nick: str
    bs_tag: str


class MatchSubmit(BaseModel):
    player1_id: int
    player2_tag: str
    result: str
    screenshot: str | None = None


class AdminAction(BaseModel):
    match_id: int
    admin_id: int


def _normalize_tag(tag: str) -> str:
    tag = tag.strip().upper()
    if tag and not tag.startswith("#"):
        tag = "#" + tag
    return tag


@app.get("/api/hello")
def hello():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"message": "RIFT API работает", "version": "0.5", "db": True}
    except Exception as e:
        return {"message": "RIFT API работает", "version": "0.5", "db": False, "error": str(e)}


@app.post("/api/register")
def register(data: RegisterData):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO players (telegram_id, username, first_name, bs_nick, bs_tag)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (telegram_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name,
                    bs_nick = EXCLUDED.bs_nick,
                    bs_tag = EXCLUDED.bs_tag
                RETURNING *;
            """, (data.telegram_id, data.username, data.first_name, data.bs_nick, data.bs_tag))
            player = cur.fetchone()
        conn.commit()
    return {"status": "ok", "player": player}


@app.get("/api/player/{telegram_id}")
def get_player(telegram_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (telegram_id,))
            player = cur.fetchone()
    if not player:
        return {"status": "not_found"}
    return {"status": "ok", "player": player}


@app.get("/api/players")
def get_players():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM players ORDER BY duel_elo DESC LIMIT 20")
            players = cur.fetchall()
    return {"players": players}


@app.post("/api/match/submit")
def match_submit(data: MatchSubmit):
    if data.result not in ("win", "lose"):
        return {"status": "error", "message": "Результат должен быть win или lose"}

    if not data.screenshot or len(data.screenshot) < 100:
        return {"status": "error", "message": "Прикрепи скриншот результата"}

    tag = _normalize_tag(data.player2_tag)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (data.player1_id,))
            p1 = cur.fetchone()
            if not p1:
                return {"status": "error", "message": "Игрок не найден. Сначала зарегистрируйся."}

            cur.execute("SELECT * FROM players WHERE UPPER(bs_tag) = UPPER(%s)", (tag,))
            p2 = cur.fetchone()
            if not p2:
                return {"status": "error", "message": "Соперник с тегом " + tag + " не найден в RIFT"}
            if p2["telegram_id"] == data.player1_id:
                return {"status": "error", "message": "Нельзя подать матч против самого себя"}

            cur.execute("""
                INSERT INTO matches (mode, player1_id, player2_id, player1_result, status, screenshot)
                VALUES ('duel', %s, %s, %s, 'pending', %s)
                RETURNING *;
            """, (data.player1_id, p2["telegram_id"], data.result, data.screenshot))
            match = cur.fetchone()
        conn.commit()

    match.pop("screenshot", None)
    return {
        "status": "ok",
        "match": match,
        "player2": {"bs_nick": p2["bs_nick"], "bs_tag": p2["bs_tag"]}
    }


@app.get("/api/matches/{telegram_id}")
def player_matches(telegram_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT m.*,
                       p1.bs_nick AS p1_nick, p1.bs_tag AS p1_tag,
                       p2.bs_nick AS p2_nick, p2.bs_tag AS p2_tag
                FROM matches m
                JOIN players p1 ON p1.telegram_id = m.player1_id
                JOIN players p2 ON p2.telegram_id = m.player2_id
                WHERE m.player1_id = %s OR m.player2_id = %s
                ORDER BY m.created_at DESC
                LIMIT 30
            """, (telegram_id, telegram_id))
            rows = cur.fetchall()
    for r in rows:
        r.pop("screenshot", None)
    return {"matches": rows}


# ============ ADMIN ============

def _check_admin(admin_id: int):
    if ADMIN_ID == 0:
        return False, "ADMIN_ID не настроен на сервере"
    if admin_id != ADMIN_ID:
        return False, "Нет прав"
    return True, None


@app.get("/api/admin/pending")
def admin_pending(admin_id: int):
    ok, err = _check_admin(admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT m.id, m.mode, m.player1_id, m.player2_id, m.player1_result,
                       m.status, m.created_at, m.confirmed_at,
                       (m.screenshot IS NOT NULL) AS has_screenshot,
                       p1.bs_nick AS p1_nick, p1.bs_tag AS p1_tag,
                       p2.bs_nick AS p2_nick, p2.bs_tag AS p2_tag
                FROM matches m
                JOIN players p1 ON p1.telegram_id = m.player1_id
                JOIN players p2 ON p2.telegram_id = m.player2_id
                WHERE m.status = 'pending'
                ORDER BY m.created_at ASC
            """)
            rows = cur.fetchall()
    return {"status": "ok", "matches": rows}


@app.get("/api/admin/screenshot/{match_id}")
def admin_screenshot(match_id: int, admin_id: int):
    ok, err = _check_admin(admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT screenshot FROM matches WHERE id = %s", (match_id,))
            row = cur.fetchone()
    if not row or not row.get("screenshot"):
        return {"status": "error", "message": "Скриншот не найден"}
    return {"status": "ok", "screenshot": row["screenshot"]}


@app.post("/api/admin/confirm")
def admin_confirm(data: AdminAction):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM matches WHERE id = %s", (data.match_id,))
            match = cur.fetchone()
            if not match:
                return {"status": "error", "message": "Матч не найден"}
            if match["status"] != "pending":
                return {"status": "error", "message": "Матч уже обработан (" + match["status"] + ")"}

            p1_id = match["player1_id"]
            p2_id = match["player2_id"]
            p1_result = match["player1_result"]

            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (p1_id,))
            p1 = cur.fetchone()
            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (p2_id,))
            p2 = cur.fetchone()

            nominal_p1 = 10 if p1_result == "win" else -10
            nominal_p2 = -nominal_p1

            old_p1 = p1["duel_elo"]
            new_p1 = max(0, old_p1 + nominal_p1)
            actual_p1 = new_p1 - old_p1

            old_p2 = p2["duel_elo"]
            new_p2 = max(0, old_p2 + nominal_p2)
            actual_p2 = new_p2 - old_p2

            if p1_result == "win":
                p1_win, p1_loss = 1, 0
                p2_win, p2_loss = 0, 1
            else:
                p1_win, p1_loss = 0, 1
                p2_win, p2_loss = 1, 0

            cur.execute("""
                UPDATE players
                SET duel_elo = %s, wins_duel = wins_duel + %s, losses_duel = losses_duel + %s, matches_duel = matches_duel + 1
                WHERE telegram_id = %s
            """, (new_p1, p1_win, p1_loss, p1_id))
            cur.execute("""
                UPDATE players
                SET duel_elo = %s, wins_duel = wins_duel + %s, losses_duel = losses_duel + %s, matches_duel = matches_duel + 1
                WHERE telegram_id = %s
            """, (new_p2, p2_win, p2_loss, p2_id))

            cur.execute("""
                UPDATE matches
                SET status = 'confirmed', elo_change_p1 = %s, elo_change_p2 = %s, confirmed_at = NOW()
                WHERE id = %s
            """, (actual_p1, actual_p2, data.match_id))

        conn.commit()

    return {
        "status": "ok",
        "message": "Матч #" + str(data.match_id) + " подтверждён",
        "elo_change_p1": actual_p1,
        "elo_change_p2": actual_p2,
        "new_p1_elo": new_p1,
        "new_p2_elo": new_p2,
    }


@app.post("/api/admin/reject")
def admin_reject(data: AdminAction):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM matches WHERE id = %s", (data.match_id,))
            match = cur.fetchone()
            if not match:
                return {"status": "error", "message": "Матч не найден"}
            if match["status"] != "pending":
                return {"status": "error", "message": "Матч уже обработан (" + match["status"] + ")"}

            cur.execute("UPDATE matches SET status = 'rejected', confirmed_at = NOW() WHERE id = %s", (data.match_id,))
        conn.commit()

    return {"status": "ok", "message": "Матч #" + str(data.match_id) + " отклонён"}
