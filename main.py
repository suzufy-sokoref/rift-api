import os
import time
import json as _json
import hmac
import hashlib
import httpx
import psycopg
from urllib.parse import parse_qsl
from psycopg.rows import dict_row
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional

DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "RIFTBS")

if not BOT_TOKEN:
    print("WARNING: BOT_TOKEN not set, auth will fail")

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
                    CREATE TABLE IF NOT EXISTS tournaments (
                        id SERIAL PRIMARY KEY,
                        title TEXT NOT NULL,
                        entry_fee INT NOT NULL DEFAULT 100,
                        prize_pool INT NOT NULL DEFAULT 0,
                        commission_percent INT NOT NULL DEFAULT 0,
                        map_name TEXT,
                        map_image TEXT,
                        lobby_id TEXT,
                        lobby_link TEXT,
                        lobby_created_at TIMESTAMP,
                        start_at TIMESTAMP,
                        status TEXT NOT NULL DEFAULT 'open',
                        start_notified BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT NOW(),
                        finished_at TIMESTAMP
                    );
                """)
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS map_name TEXT;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS map_image TEXT;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS lobby_id TEXT;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS lobby_link TEXT;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS lobby_created_at TIMESTAMP;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS start_at TIMESTAMP;")
                cur.execute("ALTER TABLE tournaments ADD COLUMN IF NOT EXISTS start_notified BOOLEAN NOT NULL DEFAULT FALSE;")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS tournament_participants (
                        id SERIAL PRIMARY KEY,
                        tournament_id INT NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                        telegram_id BIGINT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending_payment',
                        payment_sender_name TEXT,
                        place INT,
                        prize INT NOT NULL DEFAULT 0,
                        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                        joined_at TIMESTAMP DEFAULT NOW(),
                        paid_at TIMESTAMP,
                        UNIQUE(tournament_id, telegram_id)
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS tournament_prizes (
                        tournament_id INT NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                        place INT NOT NULL,
                        prize INT NOT NULL DEFAULT 0,
                        PRIMARY KEY (tournament_id, place)
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    );
                """)
                cur.execute("ALTER TABLE players ADD COLUMN IF NOT EXISTS payout_details TEXT;")
                cur.execute("ALTER TABLE tournament_participants ADD COLUMN IF NOT EXISTS prize_paid BOOLEAN NOT NULL DEFAULT FALSE;")
                cur.execute("ALTER TABLE tournament_participants ADD COLUMN IF NOT EXISTS prize_paid_at TIMESTAMP;")
                cur.execute("""
                    INSERT INTO settings (key, value)
                    VALUES ('payment_details', 'СБП: укажи реквизиты через /setdetails')
                    ON CONFLICT (key) DO NOTHING;
                """)
                cur.execute("""
                    INSERT INTO tournament_prizes (tournament_id, place, prize)
                    SELECT t.id, p.place, 0
                    FROM tournaments t
                    CROSS JOIN (SELECT generate_series(1, 9) AS place) p
                    ON CONFLICT (tournament_id, place) DO NOTHING;
                """)
            conn.commit()
    except Exception as e:
        print("DB init error:", e)


init_db()


# ============ SUBSCRIPTION CHECK ============

async def check_subscription(telegram_id: int) -> bool:
    if not BOT_TOKEN or not CHANNEL_USERNAME:
        return True
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember",
                params={"chat_id": f"@{CHANNEL_USERNAME}", "user_id": telegram_id}
            )
            data = r.json()
            if not data.get("ok"):
                return True
            result = data.get("result") or {}
            status = result.get("status")
            if status in ("creator", "administrator", "member"):
                return True
            if status == "restricted":
                return bool(result.get("is_member", False))
            return False
    except Exception as e:
        print("check_subscription error:", e)
        return True


# ============ AUTH ============

def verify_init_data(init_data: str, max_age: int = 86400):
    if not init_data or not BOT_TOKEN:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None

    hash_value = parsed.pop("hash", None)
    if not hash_value:
        return None

    auth_date = parsed.get("auth_date")
    if not auth_date:
        return None
    try:
        auth_ts = int(auth_date)
    except ValueError:
        return None
    if time.time() - auth_ts > max_age:
        return None

    data_check_arr = sorted(f"{k}={v}" for k, v in parsed.items())
    data_check_string = "\n".join(data_check_arr)

    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, hash_value):
        return None

    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        return _json.loads(user_raw)
    except Exception:
        return None


def current_user(x_init_data: Optional[str] = Header(None, alias="X-Init-Data")):
    if not x_init_data:
        raise HTTPException(status_code=401, detail="Missing X-Init-Data header")
    user = verify_init_data(x_init_data)
    if not user or "id" not in user:
        raise HTTPException(status_code=401, detail="Invalid initData")
    return user


def require_admin(
    x_bot_token: Optional[str] = Header(None, alias="X-Bot-Token"),
    x_init_data: Optional[str] = Header(None, alias="X-Init-Data"),
):
    if x_bot_token and x_bot_token == BOT_TOKEN:
        return True
    if x_init_data:
        user = verify_init_data(x_init_data)
        if user and user.get("id") == ADMIN_ID:
            return True
    raise HTTPException(status_code=403, detail="Admin only")


# ============ MODELS ============

class RegisterData(BaseModel):
    bs_nick: str
    bs_tag: str


class PayoutData(BaseModel):
    payout_details: str


class JoinData(BaseModel):
    payment_sender_name: Optional[str] = None


class CreateTournamentData(BaseModel):
    title: str
    entry_fee: int = 100
    map_name: Optional[str] = None
    map_image: Optional[str] = None
    start_at: Optional[str] = None


class UpdateTournamentData(BaseModel):
    tournament_id: int
    title: Optional[str] = None
    entry_fee: Optional[int] = None
    map_name: Optional[str] = None
    map_image: Optional[str] = None
    start_at: Optional[str] = None


class DeleteTournamentData(BaseModel):
    tournament_id: int


class CancelTournamentData(BaseModel):
    tournament_id: int
    reason: Optional[str] = None


class PrizeItem(BaseModel):
    place: int
    prize: int


class SetPrizesData(BaseModel):
    tournament_id: int
    prizes: List[PrizeItem]


class SetSettingData(BaseModel):
    key: str
    value: str


class ParticipantAction(BaseModel):
    participant_id: int


class ResultItem(BaseModel):
    telegram_id: int
    place: int
    prize: Optional[int] = None


class ResultData(BaseModel):
    results: List[ResultItem]
    force: bool = False


class TemplateSaveData(BaseModel):
    template: Optional[dict]


class StartNotifiedData(BaseModel):
    tournament_id: int


class LobbyData(BaseModel):
    tournament_id: int
    lobby_id: Optional[str] = None
    lobby_link: Optional[str] = None


class MarkPaidData(BaseModel):
    tournament_id: int
    place: int
    paid: bool = True


# ============ PUBLIC ============

@app.get("/api/hello")
def hello():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"message": "RIFT API работает", "version": "2.6", "db": True}
    except Exception as e:
        return {"message": "RIFT API работает", "version": "2.6", "db": False, "error": str(e)}


@app.get("/api/settings")
def get_settings():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM settings")
            rows = cur.fetchall()
    result = {}
    for r in rows:
        result[r["key"]] = r["value"]
    return {"settings": result}


@app.get("/api/subscription")
async def subscription_status(user: dict = Depends(current_user)):
    subscribed = await check_subscription(user["id"])
    return {
        "subscribed": subscribed,
        "channel": CHANNEL_USERNAME,
        "channel_url": f"https://t.me/{CHANNEL_USERNAME}"
    }


def _player_stats(cur, telegram_id: int):
    cur.execute("""
        SELECT
            COUNT(*) FILTER (WHERE place IS NOT NULL) AS tournaments_played,
            COUNT(*) FILTER (WHERE place <= 3) AS top3_count,
            COALESCE(SUM(prize), 0) AS total_earned
        FROM tournament_participants
        WHERE telegram_id = %s AND status = 'paid'
    """, (telegram_id,))
    row = cur.fetchone()
    played = row["tournaments_played"] or 0
    top3 = row["top3_count"] or 0
    earned = int(row["total_earned"] or 0)
    top3_percent = round(top3 * 100.0 / played, 1) if played > 0 else 0
    return {
        "tournaments_played": played,
        "top3_count": top3,
        "top3_percent": top3_percent,
        "total_earned": earned,
    }


@app.get("/api/ranking")
def get_ranking():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.telegram_id, p.bs_nick, p.bs_tag,
                       COUNT(tp.id) FILTER (WHERE tp.place IS NOT NULL) AS tournaments_played,
                       COUNT(tp.id) FILTER (WHERE tp.place <= 3) AS top3_count,
                       COALESCE(SUM(tp.prize), 0) AS total_earned
                FROM players p
                LEFT JOIN tournament_participants tp
                    ON tp.telegram_id = p.telegram_id AND tp.status = 'paid'
                GROUP BY p.telegram_id, p.bs_nick, p.bs_tag
                HAVING COUNT(tp.id) FILTER (WHERE tp.place IS NOT NULL) > 0
                ORDER BY total_earned DESC, top3_count DESC
                LIMIT 50
            """)
            rows = cur.fetchall()
    result = []
    for i, r in enumerate(rows):
        played = r["tournaments_played"] or 0
        top3 = r["top3_count"] or 0
        top3_percent = round(top3 * 100.0 / played, 1) if played > 0 else 0
        result.append({
            "position": i + 1,
            "telegram_id": r["telegram_id"],
            "bs_nick": r["bs_nick"],
            "bs_tag": r["bs_tag"],
            "tournaments_played": played,
            "top3_count": top3,
            "top3_percent": top3_percent,
            "total_earned": int(r["total_earned"] or 0),
        })
    return {"ranking": result}


@app.get("/api/tournaments")
def list_tournaments():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT t.id, t.title, t.entry_fee, t.map_name, t.map_image,
                       t.lobby_id, t.status, t.start_at, t.created_at, t.finished_at,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'paid') AS paid_count,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'pending_payment') AS pending_count
                FROM tournaments t
                ORDER BY
                    CASE WHEN t.status = 'open' THEN 0 WHEN t.status = 'cancelled' THEN 2 ELSE 1 END,
                    t.created_at DESC
                LIMIT 20
            """)
            rows = cur.fetchall()
    return {"tournaments": rows}


@app.get("/api/tournaments/{tournament_id}")
def get_tournament(tournament_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (tournament_id,))
            tournament = cur.fetchone()
            if not tournament:
                return {"status": "error", "message": "Турнир не найден"}

            cur.execute("""
                SELECT tp.id, tp.tournament_id, tp.telegram_id, tp.status,
                       tp.payment_sender_name, tp.place, tp.prize,
                       tp.prize_paid, tp.prize_paid_at,
                       tp.is_admin, tp.joined_at, tp.paid_at,
                       p.bs_nick, p.bs_tag
                FROM tournament_participants tp
                JOIN players p ON p.telegram_id = tp.telegram_id
                WHERE tp.tournament_id = %s
                ORDER BY tp.place NULLS LAST, tp.prize DESC, tp.joined_at ASC
            """, (tournament_id,))
            participants = cur.fetchall()

            cur.execute("""
                SELECT place, prize FROM tournament_prizes
                WHERE tournament_id = %s ORDER BY place ASC
            """, (tournament_id,))
            prizes = cur.fetchall()

    return {
        "status": "ok",
        "tournament": tournament,
        "participants": participants,
        "prizes": prizes,
    }


@app.get("/api/player/{telegram_id}")
def get_player_public(telegram_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id, username, first_name, bs_nick, bs_tag, created_at
                FROM players WHERE telegram_id = %s
            """, (telegram_id,))
            player = cur.fetchone()
            if not player:
                return {"status": "not_found"}
            stats = _player_stats(cur, telegram_id)
    return {"status": "ok", "player": player, "stats": stats}


# ============ USER (X-Init-Data) ============

@app.get("/api/me")
def get_me(user: dict = Depends(current_user)):
    telegram_id = user["id"]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (telegram_id,))
            player = cur.fetchone()
            if not player:
                return {"status": "not_found"}
            stats = _player_stats(cur, telegram_id)
    return {"status": "ok", "player": player, "stats": stats}


@app.post("/api/register")
def register(data: RegisterData, user: dict = Depends(current_user)):
    telegram_id = user["id"]
    username = user.get("username")
    first_name = user.get("first_name")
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
            """, (telegram_id, username, first_name, data.bs_nick, data.bs_tag))
            player = cur.fetchone()
        conn.commit()
    return {"status": "ok", "player": player}


@app.post("/api/me/payout")
def save_payout(data: PayoutData, user: dict = Depends(current_user)):
    telegram_id = user["id"]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE players SET payout_details = %s
                WHERE telegram_id = %s
                RETURNING telegram_id;
            """, (data.payout_details.strip(), telegram_id))
            row = cur.fetchone()
            if not row:
                return {"status": "error", "message": "Игрок не найден"}
        conn.commit()
    return {"status": "ok"}


@app.post("/api/tournaments/{tournament_id}/join")
def join_tournament(tournament_id: int, data: JoinData, user: dict = Depends(current_user)):
    telegram_id = user["id"]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (tournament_id,))
            tournament = cur.fetchone()
            if not tournament:
                return {"status": "error", "message": "Турнир не найден"}
            if tournament["status"] != "open":
                return {"status": "error", "message": "Турнир уже не принимает заявки"}

            cur.execute("SELECT COUNT(*) AS cnt FROM tournament_participants WHERE tournament_id = %s AND status = 'paid'", (tournament_id,))
            paid_count = cur.fetchone()["cnt"]
            if paid_count >= 9:
                return {"status": "error", "message": "Турнир заполнен (9 участников)"}

            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (telegram_id,))
            if not cur.fetchone():
                return {"status": "error", "message": "Сначала зарегистрируйся"}

            cur.execute("SELECT * FROM tournament_participants WHERE tournament_id = %s AND telegram_id = %s", (tournament_id, telegram_id))
            if cur.fetchone():
                return {"status": "error", "message": "Ты уже записан на этот турнир"}

            is_admin = (telegram_id == ADMIN_ID)

            if is_admin:
                cur.execute("""
                    INSERT INTO tournament_participants
                        (tournament_id, telegram_id, status, is_admin, paid_at)
                    VALUES (%s, %s, 'paid', TRUE, NOW())
                    RETURNING id, tournament_id, telegram_id, status, payment_sender_name, place, prize, is_admin;
                """, (tournament_id, telegram_id))
            else:
                if not data.payment_sender_name or len(data.payment_sender_name.strip()) < 2:
                    return {"status": "error", "message": "Укажи имя и первую букву фамилии отправителя перевода"}
                cur.execute("""
                    INSERT INTO tournament_participants
                        (tournament_id, telegram_id, status, payment_sender_name)
                    VALUES (%s, %s, 'pending_payment', %s)
                    RETURNING id, tournament_id, telegram_id, status, payment_sender_name, place, prize, is_admin;
                """, (tournament_id, telegram_id, data.payment_sender_name.strip()))

            participant = cur.fetchone()
        conn.commit()
    return {"status": "ok", "participant": participant}


# ============ ADMIN (X-Bot-Token OR X-Init-Data от админа) ============

@app.get("/api/admin/me")
def admin_me(user: dict = Depends(current_user)):
    return {"is_admin": user.get("id") == ADMIN_ID}


@app.post("/api/admin/settings")
def admin_set_setting(data: SetSettingData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (data.key, data.value))
        conn.commit()
    return {"status": "ok"}


@app.post("/api/admin/tournaments/create")
def admin_create_tournament(data: CreateTournamentData, _: bool = Depends(require_admin)):
    start_at_val = data.start_at if data.start_at else None

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO tournaments (title, entry_fee, map_name, map_image, start_at, prize_pool, commission_percent, status)
                VALUES (%s, %s, %s, %s, %s, 0, 0, 'open')
                RETURNING *;
            """, (data.title.strip(), data.entry_fee, data.map_name, data.map_image, start_at_val))
            tournament = cur.fetchone()

            for place in range(1, 10):
                cur.execute("""
                    INSERT INTO tournament_prizes (tournament_id, place, prize)
                    VALUES (%s, %s, 0)
                """, (tournament["id"], place))
        conn.commit()
    tournament.pop("map_image", None)
    return {"status": "ok", "tournament": tournament}


@app.post("/api/admin/tournaments/update")
def admin_update_tournament(data: UpdateTournamentData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            tournament = cur.fetchone()
            if not tournament:
                return {"status": "error", "message": "Турнир не найден"}

            updates = []
            params = []
            if data.title is not None:
                updates.append("title = %s")
                params.append(data.title.strip())
            if data.entry_fee is not None:
                updates.append("entry_fee = %s")
                params.append(data.entry_fee)
            if data.map_name is not None:
                updates.append("map_name = %s")
                params.append(data.map_name)
            if data.map_image is not None:
                updates.append("map_image = %s")
                params.append(data.map_image)
            if data.start_at is not None:
                updates.append("start_at = %s")
                params.append(data.start_at if data.start_at != "" else None)

            if not updates:
                return {"status": "error", "message": "Нечего обновлять"}

            params.append(data.tournament_id)
            cur.execute(
                f"UPDATE tournaments SET {', '.join(updates)} WHERE id = %s RETURNING *",
                params
            )
            updated = cur.fetchone()
        conn.commit()
    updated.pop("map_image", None)
    return {"status": "ok", "tournament": updated}


@app.post("/api/admin/tournaments/delete")
def admin_delete_tournament(data: DeleteTournamentData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            t = cur.fetchone()
            if not t:
                return {"status": "error", "message": "Турнир не найден"}
            if t["status"] == "finished":
                return {"status": "error", "message": "Нельзя удалять завершённый турнир"}

            cur.execute("DELETE FROM tournaments WHERE id = %s RETURNING id, title", (data.tournament_id,))
            row = cur.fetchone()
        conn.commit()
    return {"status": "ok", "message": f"Турнир #{row['id']} «{row['title']}» удалён"}


@app.post("/api/admin/tournaments/cancel")
def admin_cancel_tournament(data: CancelTournamentData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            t = cur.fetchone()
            if not t:
                return {"status": "error", "message": "Турнир не найден"}
            if t["status"] == "finished":
                return {"status": "error", "message": "Нельзя отменить завершённый турнир"}
            if t["status"] == "cancelled":
                return {"status": "error", "message": "Турнир уже отменён"}

            cur.execute(
                "UPDATE tournaments SET status = 'cancelled', finished_at = NOW() WHERE id = %s RETURNING id, title",
                (data.tournament_id,)
            )
            row = cur.fetchone()

            cur.execute("""
                SELECT tp.telegram_id, p.bs_nick
                FROM tournament_participants tp
                JOIN players p ON p.telegram_id = tp.telegram_id
                WHERE tp.tournament_id = %s AND tp.status = 'paid'
            """, (data.tournament_id,))
            participants = cur.fetchall()
        conn.commit()

    return {
        "status": "ok",
        "tournament_id": row["id"],
        "title": row["title"],
        "reason": data.reason,
        "participants": [
            {"telegram_id": p["telegram_id"], "bs_nick": p["bs_nick"]}
            for p in participants
        ]
    }


@app.post("/api/admin/tournaments/prizes")
def admin_set_prizes(data: SetPrizesData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            if not cur.fetchone():
                return {"status": "error", "message": "Турнир не найден"}

            for p in data.prizes:
                if p.place < 1 or p.place > 9:
                    return {"status": "error", "message": "Место должно быть 1-9"}
                if p.prize < 0:
                    return {"status": "error", "message": "Приз не может быть отрицательным"}
                cur.execute("""
                    INSERT INTO tournament_prizes (tournament_id, place, prize)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (tournament_id, place) DO UPDATE SET prize = EXCLUDED.prize
                """, (data.tournament_id, p.place, p.prize))
        conn.commit()
    return {"status": "ok", "message": "Призы обновлены"}


@app.get("/api/admin/tournaments")
def admin_list_tournaments(_: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT t.id, t.title, t.entry_fee, t.map_name, t.status, t.start_notified,
                       t.lobby_id, t.lobby_created_at, t.start_at,
                       t.created_at, t.finished_at,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'paid') AS paid_count,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'pending_payment') AS pending_count
                FROM tournaments t
                ORDER BY
                    CASE WHEN t.status = 'open' THEN 0 WHEN t.status = 'cancelled' THEN 2 ELSE 1 END,
                    t.created_at DESC
                LIMIT 30
            """)
            rows = cur.fetchall()
    return {"status": "ok", "tournaments": rows}


@app.get("/api/admin/tournaments/{tournament_id}/participants")
def admin_tournament_participants(tournament_id: int, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT tp.*, p.bs_nick, p.bs_tag
                FROM tournament_participants tp
                JOIN players p ON p.telegram_id = tp.telegram_id
                WHERE tp.tournament_id = %s
                ORDER BY CASE WHEN tp.status = 'pending_payment' THEN 0 ELSE 1 END, tp.joined_at ASC
            """, (tournament_id,))
            rows = cur.fetchall()
    return {"status": "ok", "participants": rows}


@app.post("/api/admin/tournaments/approve")
def admin_approve(data: ParticipantAction, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournament_participants WHERE id = %s AND status = 'pending_payment'", (data.participant_id,))
            participant = cur.fetchone()
            if not participant:
                return {"status": "error", "message": "Заявка не найдена или уже оплачена"}

            cur.execute("SELECT COUNT(*) AS cnt FROM tournament_participants WHERE tournament_id = %s AND status = 'paid'", (participant["tournament_id"],))
            paid_count = cur.fetchone()["cnt"]
            if paid_count >= 9:
                return {"status": "error", "message": "Турнир заполнен (9 участников)"}

            cur.execute("UPDATE tournament_participants SET status = 'paid', paid_at = NOW() WHERE id = %s RETURNING *", (data.participant_id,))
            row = cur.fetchone()

            cur.execute("SELECT title FROM tournaments WHERE id = %s", (participant["tournament_id"],))
            t = cur.fetchone()
        conn.commit()
    row["tournament_title"] = t["title"] if t else ""
    return {"status": "ok", "participant": row}


@app.post("/api/admin/tournaments/reject")
def admin_reject(data: ParticipantAction, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tournament_participants WHERE id = %s AND status = 'pending_payment' RETURNING *", (data.participant_id,))
            row = cur.fetchone()
            if not row:
                return {"status": "error", "message": "Заявка не найдена или уже оплачена"}

            cur.execute("SELECT title FROM tournaments WHERE id = %s", (row["tournament_id"],))
            t = cur.fetchone()
        conn.commit()
    row["tournament_title"] = t["title"] if t else ""
    return {"status": "ok", "participant": row}


@app.post("/api/admin/tournaments/{tournament_id}/result")
def admin_set_result(tournament_id: int, data: ResultData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (tournament_id,))
            tournament = cur.fetchone()
            if not tournament:
                return {"status": "error", "message": "Турнир не найден"}
            if tournament["status"] == "cancelled":
                return {"status": "error", "message": "Турнир отменён — результаты ввести нельзя"}
            if tournament["status"] == "finished" and not data.force:
                return {"status": "error", "message": "Турнир уже завершён. Для изменения: force=true"}

            if data.force:
                cur.execute(
                    "UPDATE tournament_participants SET place = NULL, prize = 0 WHERE tournament_id = %s",
                    (tournament_id,)
                )

            for item in data.results:
                if item.place < 1 or item.place > 9:
                    return {"status": "error", "message": f"Место должно быть 1-9 (получено {item.place})"}

                prize_value = item.prize
                if prize_value is None:
                    cur.execute(
                        "SELECT prize FROM tournament_prizes WHERE tournament_id = %s AND place = %s",
                        (tournament_id, item.place)
                    )
                    pr = cur.fetchone()
                    prize_value = pr["prize"] if pr else 0

                cur.execute("""
                    UPDATE tournament_participants
                    SET place = %s, prize = %s
                    WHERE tournament_id = %s AND telegram_id = %s AND status = 'paid'
                """, (item.place, prize_value, tournament_id, item.telegram_id))

            cur.execute("UPDATE tournaments SET status = 'finished', finished_at = NOW() WHERE id = %s", (tournament_id,))
        conn.commit()
    return {"status": "ok", "message": "Результаты сохранены"}


@app.get("/api/admin/tournaments/{tournament_id}/payouts")
def admin_payouts(tournament_id: int, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT tp.telegram_id, tp.place, tp.prize, tp.prize_paid, tp.prize_paid_at,
                       p.bs_nick, p.bs_tag, p.payout_details
                FROM tournament_participants tp
                JOIN players p ON p.telegram_id = tp.telegram_id
                WHERE tp.tournament_id = %s AND tp.place IS NOT NULL AND tp.prize > 0
                ORDER BY tp.place ASC
            """, (tournament_id,))
            rows = cur.fetchall()
    return {"status": "ok", "payouts": rows}


@app.post("/api/admin/tournaments/mark_paid")
def admin_mark_paid(data: MarkPaidData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            if not cur.fetchone():
                return {"status": "error", "message": "Турнир не найден"}

            if data.paid:
                cur.execute("""
                    UPDATE tournament_participants
                    SET prize_paid = TRUE, prize_paid_at = NOW()
                    WHERE tournament_id = %s AND place = %s
                    RETURNING telegram_id, place, prize
                """, (data.tournament_id, data.place))
            else:
                cur.execute("""
                    UPDATE tournament_participants
                    SET prize_paid = FALSE, prize_paid_at = NULL
                    WHERE tournament_id = %s AND place = %s
                    RETURNING telegram_id, place, prize
                """, (data.tournament_id, data.place))

            row = cur.fetchone()
            if not row:
                return {"status": "error", "message": f"Участник с местом {data.place} не найден"}

            cur.execute("SELECT bs_nick FROM players WHERE telegram_id = %s", (row["telegram_id"],))
            p = cur.fetchone()
        conn.commit()

    return {
        "status": "ok",
        "telegram_id": row["telegram_id"],
        "place": row["place"],
        "prize": row["prize"],
        "bs_nick": p["bs_nick"] if p else "",
        "paid": data.paid,
    }


@app.post("/api/admin/tournaments/start_notified")
def admin_mark_started(data: StartNotifiedData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE tournaments SET start_notified = TRUE WHERE id = %s", (data.tournament_id,))
        conn.commit()
    return {"status": "ok"}


@app.post("/api/admin/tournaments/lobby")
def admin_set_lobby(data: LobbyData, _: bool = Depends(require_admin)):
    if not data.lobby_id and not data.lobby_link:
        return {"status": "error", "message": "Укажи хотя бы ID лобби или ссылку"}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (data.tournament_id,))
            t = cur.fetchone()
            if not t:
                return {"status": "error", "message": "Турнир не найден"}
            if t["status"] == "finished":
                return {"status": "error", "message": "Турнир уже завершён"}
            if t["status"] == "cancelled":
                return {"status": "error", "message": "Турнир отменён"}

            cur.execute("""
                UPDATE tournaments
                SET lobby_id = %s, lobby_link = %s, lobby_created_at = NOW()
                WHERE id = %s
                RETURNING id, title
            """, (data.lobby_id, data.lobby_link, data.tournament_id))
            t2 = cur.fetchone()

            cur.execute("""
                SELECT telegram_id FROM tournament_participants
                WHERE tournament_id = %s AND status = 'paid'
            """, (data.tournament_id,))
            participants = cur.fetchall()
        conn.commit()

    return {
        "status": "ok",
        "tournament_id": t2["id"],
        "title": t2["title"],
        "participants": [p["telegram_id"] for p in participants]
    }


@app.get("/api/admin/template")
def admin_get_template(_: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key = 'tournament_template'")
            row = cur.fetchone()
    if not row or not row["value"]:
        return {"status": "ok", "template": None}
    try:
        tmpl = _json.loads(row["value"])
        return {"status": "ok", "template": tmpl}
    except Exception as e:
        return {"status": "error", "message": f"Повреждённый шаблон: {e}"}


@app.post("/api/admin/template/save")
def admin_save_template(data: TemplateSaveData, _: bool = Depends(require_admin)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if not data.template:
                cur.execute("DELETE FROM settings WHERE key = 'tournament_template'")
            else:
                tmpl_json = _json.dumps(data.template, ensure_ascii=False)
                cur.execute("""
                    INSERT INTO settings (key, value) VALUES ('tournament_template', %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, (tmpl_json,))
        conn.commit()
    return {"status": "ok"}
