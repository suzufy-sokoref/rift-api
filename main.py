import os
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional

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
                    CREATE TABLE IF NOT EXISTS tournaments (
                        id SERIAL PRIMARY KEY,
                        title TEXT NOT NULL,
                        entry_fee INT NOT NULL DEFAULT 100,
                        prize_pool INT NOT NULL DEFAULT 720,
                        commission_percent INT NOT NULL DEFAULT 20,
                        status TEXT NOT NULL DEFAULT 'open',
                        created_at TIMESTAMP DEFAULT NOW(),
                        finished_at TIMESTAMP
                    );
                """)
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
                cur.execute("CREATE INDEX IF NOT EXISTS idx_tp_tournament ON tournament_participants(tournament_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_tp_telegram ON tournament_participants(telegram_id);")
            conn.commit()
    except Exception as e:
        print("DB init error:", e)


init_db()


class RegisterData(BaseModel):
    telegram_id: int
    username: Optional[str] = None
    first_name: Optional[str] = None
    bs_nick: str
    bs_tag: str


class JoinData(BaseModel):
    telegram_id: int
    payment_sender_name: Optional[str] = None


class CreateTournamentData(BaseModel):
    admin_id: int
    title: str
    entry_fee: int = 100
    prize_pool: int = 720
    commission_percent: int = 20


class ParticipantAction(BaseModel):
    admin_id: int
    participant_id: int


class ResultItem(BaseModel):
    telegram_id: int
    place: int
    prize: int = 0


class ResultData(BaseModel):
    admin_id: int
    results: List[ResultItem]


def _check_admin(admin_id: int):
    if ADMIN_ID == 0:
        return False, "ADMIN_ID не настроен"
    if admin_id != ADMIN_ID:
        return False, "Нет прав"
    return True, None


@app.get("/api/hello")
def hello():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"message": "RIFT API работает", "version": "1.0", "db": True}
    except Exception as e:
        return {"message": "RIFT API работает", "version": "1.0", "db": False, "error": str(e)}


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


@app.get("/api/player/{telegram_id}")
def get_player(telegram_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (telegram_id,))
            player = cur.fetchone()
            if not player:
                return {"status": "not_found"}
            stats = _player_stats(cur, telegram_id)
    return {"status": "ok", "player": player, "stats": stats}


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
                SELECT t.*,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'paid') AS paid_count,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'pending_payment') AS pending_count
                FROM tournaments t
                ORDER BY
                    CASE WHEN t.status = 'open' THEN 0 ELSE 1 END,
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
                SELECT tp.*, p.bs_nick, p.bs_tag
                FROM tournament_participants tp
                JOIN players p ON p.telegram_id = tp.telegram_id
                WHERE tp.tournament_id = %s
                ORDER BY tp.place NULLS LAST, tp.prize DESC, tp.joined_at ASC
            """, (tournament_id,))
            participants = cur.fetchall()
    return {"status": "ok", "tournament": tournament, "participants": participants}


@app.post("/api/tournaments/{tournament_id}/join")
def join_tournament(tournament_id: int, data: JoinData):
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
            if paid_count >= 10:
                return {"status": "error", "message": "Турнир заполнен"}

            cur.execute("SELECT * FROM players WHERE telegram_id = %s", (data.telegram_id,))
            if not cur.fetchone():
                return {"status": "error", "message": "Сначала зарегистрируйся"}

            cur.execute("SELECT * FROM tournament_participants WHERE tournament_id = %s AND telegram_id = %s", (tournament_id, data.telegram_id))
            if cur.fetchone():
                return {"status": "error", "message": "Ты уже записан на этот турнир"}

            is_admin = (data.telegram_id == ADMIN_ID)

            if is_admin:
                cur.execute("""
                    INSERT INTO tournament_participants
                        (tournament_id, telegram_id, status, is_admin, paid_at)
                    VALUES (%s, %s, 'paid', TRUE, NOW())
                    RETURNING *;
                """, (tournament_id, data.telegram_id))
            else:
                if not data.payment_sender_name or len(data.payment_sender_name.strip()) < 2:
                    return {"status": "error", "message": "Укажи имя и первую букву фамилии отправителя перевода"}
                cur.execute("""
                    INSERT INTO tournament_participants
                        (tournament_id, telegram_id, status, payment_sender_name)
                    VALUES (%s, %s, 'pending_payment', %s)
                    RETURNING *;
                """, (tournament_id, data.telegram_id, data.payment_sender_name.strip()))

            participant = cur.fetchone()
        conn.commit()
    return {"status": "ok", "participant": participant}


@app.post("/api/admin/tournaments/create")
def admin_create_tournament(data: CreateTournamentData):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO tournaments (title, entry_fee, prize_pool, commission_percent, status)
                VALUES (%s, %s, %s, %s, 'open')
                RETURNING *;
            """, (data.title.strip(), data.entry_fee, data.prize_pool, data.commission_percent))
            tournament = cur.fetchone()
        conn.commit()
    return {"status": "ok", "tournament": tournament}


@app.get("/api/admin/tournaments")
def admin_list_tournaments(admin_id: int):
    ok, err = _check_admin(admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT t.*,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'paid') AS paid_count,
                       (SELECT COUNT(*) FROM tournament_participants tp
                        WHERE tp.tournament_id = t.id AND tp.status = 'pending_payment') AS pending_count
                FROM tournaments t
                ORDER BY CASE WHEN t.status = 'open' THEN 0 ELSE 1 END, t.created_at DESC
                LIMIT 30
            """)
            rows = cur.fetchall()
    return {"status": "ok", "tournaments": rows}


@app.get("/api/admin/tournaments/{tournament_id}/participants")
def admin_tournament_participants(tournament_id: int, admin_id: int):
    ok, err = _check_admin(admin_id)
    if not ok:
        return {"status": "error", "message": err}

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
def admin_approve(data: ParticipantAction):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournament_participants WHERE id = %s AND status = 'pending_payment'", (data.participant_id,))
            participant = cur.fetchone()
            if not participant:
                return {"status": "error", "message": "Заявка не найдена или уже оплачена"}

            cur.execute("SELECT COUNT(*) AS cnt FROM tournament_participants WHERE tournament_id = %s AND status = 'paid'", (participant["tournament_id"],))
            paid_count = cur.fetchone()["cnt"]
            if paid_count >= 10:
                return {"status": "error", "message": "Турнир заполнен (10 участников)"}

            cur.execute("UPDATE tournament_participants SET status = 'paid', paid_at = NOW() WHERE id = %s RETURNING *", (data.participant_id,))
            row = cur.fetchone()
        conn.commit()
    return {"status": "ok", "participant": row}


@app.post("/api/admin/tournaments/reject")
def admin_reject(data: ParticipantAction):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tournament_participants WHERE id = %s AND status = 'pending_payment' RETURNING id", (data.participant_id,))
            row = cur.fetchone()
            if not row:
                return {"status": "error", "message": "Заявка не найдена или уже оплачена"}
        conn.commit()
    return {"status": "ok"}


@app.post("/api/admin/tournaments/{tournament_id}/result")
def admin_set_result(tournament_id: int, data: ResultData):
    ok, err = _check_admin(data.admin_id)
    if not ok:
        return {"status": "error", "message": err}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tournaments WHERE id = %s", (tournament_id,))
            tournament = cur.fetchone()
            if not tournament:
                return {"status": "error", "message": "Турнир не найден"}
            if tournament["status"] == "finished":
                return {"status": "error", "message": "Турнир уже завершён"}

            for item in data.results:
                if item.place < 1 or item.place > 10:
                    return {"status": "error", "message": f"Место должно быть 1-10 (получено {item.place})"}
                cur.execute("""
                    UPDATE tournament_participants
                    SET place = %s, prize = %s
                    WHERE tournament_id = %s AND telegram_id = %s AND status = 'paid'
                """, (item.place, item.prize, tournament_id, item.telegram_id))

            cur.execute("UPDATE tournaments SET status = 'finished', finished_at = NOW() WHERE id = %s", (tournament_id,))
        conn.commit()
    return {"status": "ok", "message": "Результаты сохранены, турнир завершён"}
