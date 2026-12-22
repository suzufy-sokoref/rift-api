import os
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

DATABASE_URL = os.getenv("DATABASE_URL")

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


@app.get("/api/hello")
def hello():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"message": "RIFT API работает", "version": "0.2", "db": True}
    except Exception as e:
        return {"message": "RIFT API работает", "version": "0.2", "db": False, "error": str(e)}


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
