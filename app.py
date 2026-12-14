#!/usr/bin/env python3
"""TestLab — MVP программы компьютерного тестирования по дисциплине.

Веб-приложение на стандартной библиотеке Python:
- регистрация и авторизация студентов;
- роли «студент» и «преподаватель»;
- тест из случайных вопросов банка, таймер и автоматическая проверка;
- конструктор вопросов, журнал результатов и экспорт CSV;
- SQLite для хранения данных.

Запуск: python app.py
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import html
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DB_PATH = Path(os.environ.get("TESTLAB_DB", BASE_DIR / "testlab.db"))
QUESTIONS_FILE = BASE_DIR / "seed_questions.json"

TEST_SIZE = 10
TEST_MINUTES = 15
PASS_PERCENT = 70
SUBJECT = "Основы программирования"
PRODUCT = "TestLab"
DEMO_MODE = os.environ.get("TESTLAB_DEMO", "1") != "0"
SID_COOKIE = "testlab_sid"
PBKDF2_ITERATIONS = 210_000

SESSIONS: dict[str, dict] = {}
SESSIONS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Общие вспомогательные функции
# ---------------------------------------------------------------------------

def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def dt_db(value: datetime | None = None) -> str:
    return (value or now()).strftime("%Y-%m-%d %H:%M:%S")


def parse_dt(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def fmt_date(value: str | None, with_time: bool = True) -> str:
    if not value:
        return "—"
    try:
        d = parse_dt(value)
    except (ValueError, TypeError):
        return value
    return d.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def e(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    if not parts:
        return "TL"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def password_ok(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_hex, digest_hex = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# База данных
# ---------------------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db() -> None:
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('student', 'teacher')),
            group_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT NOT NULL,
            text TEXT NOT NULL,
            option_a TEXT NOT NULL,
            option_b TEXT NOT NULL,
            option_c TEXT NOT NULL,
            option_d TEXT NOT NULL,
            correct_option INTEGER NOT NULL CHECK(correct_option BETWEEN 0 AND 3),
            explanation TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            started_at TEXT NOT NULL,
            deadline_at TEXT NOT NULL,
            completed_at TEXT,
            total INTEGER NOT NULL,
            score INTEGER,
            percent INTEGER,
            passed INTEGER,
            status TEXT NOT NULL DEFAULT 'in_progress' CHECK(status IN ('in_progress', 'completed'))
        );

        CREATE TABLE IF NOT EXISTS attempt_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
            question_id INTEGER NOT NULL REFERENCES questions(id),
            position INTEGER NOT NULL,
            selected_option INTEGER,
            is_correct INTEGER,
            UNIQUE(attempt_id, question_id)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS one_active_attempt
            ON attempts(user_id) WHERE status = 'in_progress';
        CREATE INDEX IF NOT EXISTS idx_attempts_user ON attempts(user_id);
        CREATE INDEX IF NOT EXISTS idx_attempt_questions_attempt ON attempt_questions(attempt_id);
        """
    )
    conn.commit()
    conn.close()


def seed_if_empty() -> None:
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    if count:
        return

    with open(QUESTIONS_FILE, encoding="utf-8") as fh:
        questions = json.load(fh)

    conn = get_db()
    cur = conn.cursor()
    for q in questions:
        cur.execute(
            """INSERT INTO questions
               (topic, text, option_a, option_b, option_c, option_d,
                correct_option, explanation, active, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (
                q["topic"], q["text"], *q["options"], q["correct"],
                q.get("explanation", ""), dt_db(),
            ),
        )

    demo_users = [
        ("Семён Мигаль", "teacher@testlab.ru", "Teacher123!", "teacher", ""),
        ("Алексей Смирнов", "student@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Мария Иванова", "maria@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Никита Петров", "nikita@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Анна Сидорова", "anna@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Дмитрий Козлов", "dmitry@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Елизавета Орлова", "elizaveta@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("Илья Новиков", "ilya@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
        ("София Волкова", "sofia@testlab.ru", "Student123!", "student", "9/4-РПО-23/1"),
    ]
    for full_name, email, password, role, group_name in demo_users:
        cur.execute(
            "INSERT INTO users (full_name, email, password_hash, role, group_name, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (full_name, email, password_hash(password), role, group_name, dt_db()),
        )
    conn.commit()

    # Демонстрационная история: разные результаты и даты для наглядной аналитики.
    student_ids = {
        row["email"]: row["id"]
        for row in conn.execute("SELECT id, email FROM users WHERE role='student'")
    }
    history = [
        ("student@testlab.ru", 8, "2026-12-14 10:20:00"),
        ("maria@testlab.ru", 10, "2026-12-14 09:40:00"),
        ("maria@testlab.ru", 9, "2026-12-11 14:15:00"),
        ("maria@testlab.ru", 8, "2026-12-09 11:30:00"),
        ("nikita@testlab.ru", 7, "2026-12-13 16:05:00"),
        ("nikita@testlab.ru", 6, "2026-12-10 12:40:00"),
        ("anna@testlab.ru", 9, "2026-12-12 10:10:00"),
        ("anna@testlab.ru", 7, "2026-12-08 15:25:00"),
        ("dmitry@testlab.ru", 5, "2026-12-12 17:45:00"),
        ("elizaveta@testlab.ru", 9, "2026-12-13 12:20:00"),
        ("elizaveta@testlab.ru", 8, "2026-12-10 09:55:00"),
        ("elizaveta@testlab.ru", 10, "2026-12-07 13:10:00"),
        ("ilya@testlab.ru", 4, "2026-12-11 16:50:00"),
        ("sofia@testlab.ru", 7, "2026-12-13 11:35:00"),
    ]
    active_ids = [r[0] for r in conn.execute("SELECT id FROM questions WHERE active=1").fetchall()]
    for email, score, finished in history:
        user_id = student_ids[email]
        selected = list(conn.execute(
            "SELECT id FROM questions WHERE active=1 ORDER BY RANDOM() LIMIT ?", (TEST_SIZE,)
        ))
        finished_dt = datetime.strptime(finished, "%Y-%m-%d %H:%M:%S")
        started_dt = finished_dt - timedelta(minutes=TEST_MINUTES)
        cur.execute(
            """INSERT INTO attempts
               (user_id, started_at, deadline_at, completed_at, total, score, percent, passed, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completed')""",
            (
                user_id, dt_db(started_dt), dt_db(finished_dt), dt_db(finished_dt),
                TEST_SIZE, score, score * 10, int(score * 100 / TEST_SIZE >= PASS_PERCENT),
            ),
        )
        attempt_id = cur.lastrowid
        for position, (qid,) in enumerate(selected, 1):
            q = conn.execute(
                "SELECT correct_option FROM questions WHERE id=?", (qid,)
            ).fetchone()
            correct = 1 if position <= score else 0
            selected_option = q["correct_option"] if correct else (q["correct_option"] + 1) % 4
            cur.execute(
                """INSERT INTO attempt_questions
                   (attempt_id, question_id, position, selected_option, is_correct)
                   VALUES (?, ?, ?, ?, ?)""",
                (attempt_id, qid, position, selected_option, correct),
            )
    conn.commit()
    conn.close()


def create_student(full_name: str, email: str, password: str, group_name: str) -> int:
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO users (full_name, email, password_hash, role, group_name, created_at) "
            "VALUES (?, ?, ?, 'student', ?, ?)",
            (full_name, email.lower(), password_hash(password), group_name, dt_db()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def get_user_by_email(email: str) -> sqlite3.Row | None:
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM users WHERE lower(email)=?", (email.lower(),)
        ).fetchone()
    finally:
        conn.close()


def start_attempt(user_id: int) -> tuple[int, bool]:
    """Создаёт попытку. Возвращает (id, is_new)."""
    conn = get_db()
    try:
        existing = conn.execute(
            "SELECT id FROM attempts WHERE user_id=? AND status='in_progress'", (user_id,)
        ).fetchone()
        if existing:
            return int(existing["id"]), False
        available = conn.execute(
            "SELECT id FROM questions WHERE active=1 ORDER BY RANDOM() LIMIT ?", (TEST_SIZE,)
        ).fetchall()
        if not available:
            raise RuntimeError("В банке нет активных вопросов")
        total = len(available)
        started = now()
        deadline = started + timedelta(minutes=TEST_MINUTES)
        cur = conn.execute(
            """INSERT INTO attempts
               (user_id, started_at, deadline_at, total, status)
               VALUES (?, ?, ?, ?, 'in_progress')""",
            (user_id, dt_db(started), dt_db(deadline), total),
        )
        attempt_id = int(cur.lastrowid)
        for position, row in enumerate(available, 1):
            conn.execute(
                "INSERT INTO attempt_questions (attempt_id, question_id, position) "
                "VALUES (?, ?, ?)",
                (attempt_id, row["id"], position),
            )
        conn.commit()
        return attempt_id, True
    except sqlite3.IntegrityError:
        conn.rollback()
        existing = conn.execute(
            "SELECT id FROM attempts WHERE user_id=? AND status='in_progress'", (user_id,)
        ).fetchone()
        if existing:
            return int(existing["id"]), False
        raise
    finally:
        conn.close()


def fetch_attempt(attempt_id: int) -> sqlite3.Row | None:
    conn = get_db()
    try:
        return conn.execute(
            """SELECT a.*, u.full_name, u.email, u.group_name
               FROM attempts a JOIN users u ON u.id=a.user_id
               WHERE a.id=?""",
            (attempt_id,),
        ).fetchone()
    finally:
        conn.close()


def finish_attempt(attempt_id: int, answers: dict[int, int]) -> None:
    conn = get_db()
    try:
        attempt = conn.execute(
            "SELECT * FROM attempts WHERE id=?", (attempt_id,)
        ).fetchone()
        if not attempt or attempt["status"] == "completed":
            return
        rows = conn.execute(
            """SELECT aq.id, aq.question_id, q.correct_option
               FROM attempt_questions aq
               JOIN questions q ON q.id=aq.question_id
               WHERE aq.attempt_id=?""",
            (attempt_id,),
        ).fetchall()
        score = 0
        for row in rows:
            selected = answers.get(int(row["question_id"]))
            if selected not in (0, 1, 2, 3):
                selected = None
            is_correct = 1 if selected is not None and selected == row["correct_option"] else 0
            score += is_correct
            conn.execute(
                "UPDATE attempt_questions SET selected_option=?, is_correct=? WHERE id=?",
                (selected, is_correct, row["id"]),
            )
        total = attempt["total"]
        percent = round(score * 100 / total) if total else 0
        conn.execute(
            """UPDATE attempts
               SET completed_at=?, score=?, percent=?, passed=?, status='completed'
               WHERE id=?""",
            (
                dt_db(), score, percent, int(percent >= PASS_PERCENT), attempt_id
            ),
        )
        conn.commit()
    finally:
        conn.close()


def attempt_review(attempt_id: int) -> list[sqlite3.Row]:
    conn = get_db()
    try:
        return conn.execute(
            """SELECT aq.position, aq.question_id, aq.selected_option, aq.is_correct,
                      q.text, q.option_a, q.option_b, q.option_c, q.option_d,
                      q.correct_option, q.explanation, q.topic
               FROM attempt_questions aq
               JOIN questions q ON q.id=aq.question_id
               WHERE aq.attempt_id=?
               ORDER BY aq.position""",
            (attempt_id,),
        ).fetchall()
    finally:
        conn.close()


def student_stats(user_id: int) -> dict:
    conn = get_db()
    try:
        completed = conn.execute(
            "SELECT COUNT(*) n, COALESCE(AVG(percent), 0) avg, COALESCE(MAX(percent), 0) best "
            "FROM attempts WHERE user_id=? AND status='completed'",
            (user_id,),
        ).fetchone()
        questions = conn.execute("SELECT COUNT(*) n FROM questions WHERE active=1").fetchone()["n"]
        last = conn.execute(
            "SELECT * FROM attempts WHERE user_id=? ORDER BY started_at DESC LIMIT 5",
            (user_id,),
        ).fetchall()
        topics = conn.execute(
            """SELECT q.topic, SUM(aq.is_correct) correct, COUNT(*) total
               FROM attempt_questions aq
               JOIN questions q ON q.id=aq.question_id
               JOIN attempts a ON a.id=aq.attempt_id
               WHERE a.user_id=? AND a.status='completed'
               GROUP BY q.topic ORDER BY q.topic""",
            (user_id,),
        ).fetchall()
        return {
            "completed": completed["n"],
            "avg": round(completed["avg"]),
            "best": completed["best"],
            "questions": questions,
            "last": last,
            "topics": topics,
        }
    finally:
        conn.close()


def teacher_stats() -> dict:
    conn = get_db()
    try:
        students = conn.execute(
            "SELECT COUNT(*) n FROM users WHERE role='student'"
        ).fetchone()["n"]
        questions = conn.execute(
            "SELECT COUNT(*) n FROM questions WHERE active=1"
        ).fetchone()["n"]
        agg = conn.execute(
            "SELECT COUNT(*) n, COALESCE(AVG(percent), 0) avg, "
            "COALESCE(SUM(passed), 0) passed FROM attempts WHERE status='completed'"
        ).fetchone()
        recent = conn.execute(
            """SELECT a.*, u.full_name, u.email, u.group_name
               FROM attempts a JOIN users u ON u.id=a.user_id
               WHERE a.status='completed'
               ORDER BY a.completed_at DESC LIMIT 6"""
        ).fetchall()
        topics = conn.execute(
            """SELECT q.topic, SUM(aq.is_correct) correct, COUNT(*) total
               FROM attempt_questions aq
               JOIN questions q ON q.id=aq.question_id
               JOIN attempts a ON a.id=aq.attempt_id
               WHERE a.status='completed'
               GROUP BY q.topic ORDER BY (1.0*SUM(aq.is_correct)/COUNT(*)) ASC"""
        ).fetchall()
        grades = {"5": 0, "4": 0, "3": 0, "2": 0}
        for row in conn.execute(
            "SELECT percent FROM attempts WHERE status='completed'"
        ).fetchall():
            p = row["percent"] or 0
            if p >= 90:
                grades["5"] += 1
            elif p >= 70:
                grades["4"] += 1
            elif p >= 50:
                grades["3"] += 1
            else:
                grades["2"] += 1
        return {
            "students": students,
            "questions": questions,
            "attempts": agg["n"],
            "avg": round(agg["avg"]),
            "passed": agg["passed"],
            "pass_rate": round(agg["passed"] * 100 / agg["n"]) if agg["n"] else 0,
            "recent": recent,
            "topics": topics,
            "grades": grades,
        }
    finally:
        conn.close()


def all_results() -> list[sqlite3.Row]:
    conn = get_db()
    try:
        return conn.execute(
            """SELECT a.*, u.full_name, u.email, u.group_name
               FROM attempts a JOIN users u ON u.id=a.user_id
               WHERE a.status='completed'
               ORDER BY a.completed_at DESC"""
        ).fetchall()
    finally:
        conn.close()


def question_list() -> list[sqlite3.Row]:
    conn = get_db()
    try:
        return conn.execute(
            """SELECT q.*,
                      (SELECT COUNT(*) FROM attempt_questions aq WHERE aq.question_id=q.id) used
               FROM questions q ORDER BY q.id DESC"""
        ).fetchall()
    finally:
        conn.close()


def get_question(question_id: int) -> sqlite3.Row | None:
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
    finally:
        conn.close()


def save_question(question_id: int | None, data: dict) -> int:
    conn = get_db()
    try:
        if question_id:
            conn.execute(
                """UPDATE questions SET topic=?, text=?, option_a=?, option_b=?,
                   option_c=?, option_d=?, correct_option=?, explanation=? WHERE id=?""",
                (
                    data["topic"], data["text"], data["option_a"], data["option_b"],
                    data["option_c"], data["option_d"], data["correct_option"],
                    data["explanation"], question_id,
                ),
            )
            conn.commit()
            return question_id
        cur = conn.execute(
            """INSERT INTO questions
               (topic, text, option_a, option_b, option_c, option_d,
                correct_option, explanation, active, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (
                data["topic"], data["text"], data["option_a"], data["option_b"],
                data["option_c"], data["option_d"], data["correct_option"],
                data["explanation"], dt_db(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def delete_question(question_id: int) -> bool:
    conn = get_db()
    try:
        used = conn.execute(
            "SELECT COUNT(*) FROM attempt_questions WHERE question_id=?", (question_id,)
        ).fetchone()[0]
        if used:
            conn.execute("UPDATE questions SET active=0 WHERE id=?", (question_id,))
        else:
            conn.execute("DELETE FROM questions WHERE id=?", (question_id,))
        conn.commit()
        return not bool(used)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Сессии, CSRF, шаблоны
# ---------------------------------------------------------------------------

def new_session(user_id: int | None = None) -> tuple[str, dict]:
    sid = secrets.token_urlsafe(32)
    session = {
        "user_id": user_id,
        "csrf": secrets.token_urlsafe(32),
        "flashes": [],
        "created": time.time(),
    }
    with SESSIONS_LOCK:
        SESSIONS[sid] = session
    return sid, session


def get_session(sid: str | None) -> dict | None:
    if not sid:
        return None
    with SESSIONS_LOCK:
        return SESSIONS.get(sid)


def drop_session(sid: str | None) -> None:
    if sid:
        with SESSIONS_LOCK:
            SESSIONS.pop(sid, None)


def flash(session: dict, kind: str, message: str) -> None:
    session.setdefault("flashes", []).append((kind, message))


ICONS = {
    "home": '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M9 21v-7h6v7"/>',
    "questions": '<path d="M4 5h16v14H4z"/><path d="M8 9h8M8 13h5"/>',
    "results": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "logout": '<path d="M9 5H4v14h5"/><path d="M14 8l4 4-4 4M18 12H8"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "check": '<path d="m5 12 4 4L19 6"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "award": '<circle cx="12" cy="8" r="5"/><path d="m8 12-1 9 5-3 5 3-1-9"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    "target": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
    "download": '<path d="M12 3v12M7 11l5 5 5-5M5 21h14"/>',
    "edit": '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4Z"/>',
    "trash": '<path d="M3 6h18M8 6V4h8v2M6 6l1 15h10l1-15M10 11v6M14 11v6"/>',
    "play": '<path d="M6 4l14 8-14 8Z"/>',
    "shield": '<path d="M12 3 5 6v6c0 4 3 7 7 9 4-2 7-5 7-9V6Z"/><path d="m9 12 2 2 4-4"/>',
    "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "code": '<path d="m8 9-4 3 4 3M16 9l4 3-4 3M14 5l-4 14"/>',
    "mail": '<path d="M3 5h18v14H3z"/><path d="m3 7 9 6 9-6"/>',
    "lock": '<path d="M6 11h12v10H6z"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    "eye": '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
    "eyeoff": '<path d="m3 3 18 18M10.6 5.1A10 10 0 0 1 12 5c6 0 10 7 10 7a17 17 0 0 1-3 4M6 7a17 17 0 0 0-4 5s4 7 10 7c1.6 0 3-.3 4.3-.9"/>',
    "back": '<path d="M19 12H5M11 18l-6-6 6-6"/>',
    "chevron": '<path d="m9 6 6 6-6 6"/>',
    "calendar": '<path d="M4 6h16v14H4zM8 3v4M16 3v4M4 10h16"/>',
    "sparkles": '<path d="m12 3 1.5 4.5L18 9l-4.5 1.5L12 15l-1.5-4.5L6 9l4.5-1.5ZM19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8Z"/>',
    "book": '<path d="M4 5a3 3 0 0 1 3-3h13v18H7a3 3 0 0 0-3 3Z"/><path d="M4 5v16"/>',
}


def icon(name: str, size: int = 18, cls: str = "") -> str:
    paths = ICONS.get(name, ICONS["sparkles"])
    return (
        f'<svg class="icon {cls}" width="{size}" height="{size}" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{paths}</svg>'
    )


def flash_html(session: dict | None) -> str:
    if not session:
        return ""
    items = session.get("flashes") or []
    session["flashes"] = []
    out = []
    for kind, msg in items:
        icon_name = "check" if kind == "success" else "shield"
        out.append(
            f'<div class="flash flash--{e(kind)}">{icon(icon_name)}<span>{e(msg)}</span>'
            f'<button type="button" class="flash__close" data-dismiss aria-label="Закрыть">×</button></div>'
        )
    return "".join(out)


def document(title: str, body: str, extra_class: str = "") -> bytes:
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#0b1220">
  <title>{e(title)} — {PRODUCT}</title>
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
  <link rel="stylesheet" href="/static/css/app.css">
</head>
<body class="{e(extra_class)}">
{body}
<script src="/static/js/app.js"></script>
</body>
</html>""".encode("utf-8")


def brand_mark(size: str = "") -> str:
    return (
        f'<span class="brand-mark {size}" aria-hidden="true">'
        '<svg viewBox="0 0 40 40" fill="none">'
        '<rect x="1" y="1" width="38" height="38" rx="12" fill="url(#g)"/>'
        '<path d="M11 13.5h18M20 13.5V29" stroke="white" stroke-width="3" stroke-linecap="round"/>'
        '<circle cx="28.5" cy="27.5" r="3.5" fill="#0b1220" stroke="#68efc8" stroke-width="1.8"/>'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="40" y2="40">'
        '<stop stop-color="#69e9c7"/><stop offset="1" stop-color="#5f8fff"/></linearGradient></defs>'
        '</svg></span>'
    )


def sidebar(user: sqlite3.Row, active: str) -> str:
    if user["role"] == "teacher":
        items = [
            ("teacher", "Обзор", "home", "/teacher"),
            ("questions", "Банк вопросов", "questions", "/teacher/questions"),
            ("results", "Результаты", "results", "/teacher/results"),
        ]
        role_label = "Преподаватель"
    else:
        items = [
            ("student", "Главная", "home", "/student"),
            ("history", "Мои попытки", "results", "/student#history"),
        ]
        role_label = "Студент"
    nav = "".join(
        f'<a class="nav-link {"is-active" if active == key else ""}" href="{href}">'
        f'{icon(ic)}<span>{label}</span></a>'
        for key, label, ic, href in items
    )
    test_button = ""
    if user["role"] == "student":
        test_button = (
            f'<form method="post" action="/test/start" class="sidebar-action">'
            f'<input type="hidden" name="csrf" value="{e(current_csrf_token())}">'
            f'<button class="btn btn--mint btn--block" type="submit">{icon("play", 16)} Начать тест</button>'
            f'</form>'
        )
    return f"""
    <aside class="sidebar" id="sidebar">
      <a class="brand" href="/">{brand_mark()}<span class="brand-text">{PRODUCT}<small>testing platform</small></span></a>
      <div class="sidebar__label">Навигация</div>
      <nav class="nav">{nav}</nav>
      {test_button}
      <div class="sidebar__bottom">
        <div class="userbox">
          <div class="avatar">{e(initials(user["full_name"]))}</div>
          <div class="userbox__meta">
            <strong>{e(user["full_name"])}</strong>
            <span>{role_label}</span>
          </div>
          <form method="post" action="/logout" class="logout-form">
            <input type="hidden" name="csrf" value="{e(current_csrf_token())}">
            <button type="submit" class="icon-btn" title="Выйти" aria-label="Выйти">{icon("logout", 18)}</button>
          </form>
        </div>
        <p class="sidebar__note">Дисциплина<br><strong>{e(SUBJECT)}</strong></p>
      </div>
    </aside>
    """


def app_layout(title: str, body: str, user: sqlite3.Row, active: str, session: dict | None = None) -> bytes:
    page = f"""
    <div class="app-shell">
      {sidebar(user, active)}
      <div class="sidebar-overlay" data-sidebar-close></div>
      <div class="app-main">
        <header class="topbar">
          <button class="icon-btn topbar__menu" type="button" data-sidebar-open aria-label="Открыть меню">{icon("menu", 22)}</button>
          <div class="topbar__title">{e(title)}</div>
          <div class="topbar__right">
            <span class="pill pill--soft">{icon("code", 15)} {e(SUBJECT)}</span>
            <span class="topbar__date">{now().strftime("%d.%m.%Y")}</span>
          </div>
        </header>
        <main class="content">
          {flash_html(session)}
          {body}
        </main>
      </div>
    </div>
    """
    return document(title, page, "app-body")


def auth_layout(title: str, form_html: str, side: str = "login") -> bytes:
    feature_list = (
        '<li><span>' + icon("check", 16) + '</span>10 вопросов из банка по 5 темам</li>'
        '<li><span>' + icon("check", 16) + '</span>Автоматическая проверка и разбор ошибок</li>'
        '<li><span>' + icon("check", 16) + '</span>Понятная аналитика для преподавателя</li>'
    )
    side_visual = f"""
      <div class="auth-side__glow"></div>
      <div class="auth-side__top">
        <a class="brand brand--light" href="/">{brand_mark()}<span class="brand-text">{PRODUCT}<small>testing platform</small></span></a>
        <span class="pill pill--glass">Учебная практика · ПМ.01</span>
      </div>
      <div class="auth-side__content">
        <div class="eyebrow eyebrow--mint">Компьютерное тестирование</div>
        <h1>Проверяйте знания.<br><span>Видьте прогресс.</span></h1>
        <p class="auth-side__lead">Минимальный рабочий продукт для проведения итогового теста по дисциплине «{e(SUBJECT)}».</p>
        <ul class="auth-features">{feature_list}</ul>
        <div class="demo-card">
          <div class="demo-card__bar"><span></span><span></span><span></span><em>test_session.py</em></div>
          <div class="demo-card__body">
            <div class="code-line"><b>01</b><span><i>def</i> <em>check_answer</em>(question, answer):</span></div>
            <div class="code-line"><b>02</b><span>&nbsp;&nbsp;&nbsp;&nbsp;<i>return</i> answer == question.correct</span></div>
            <div class="code-line"><b>03</b><span>&nbsp;&nbsp;</span></div>
            <div class="score-float"><span>Результат</span><strong>80%</strong><small>тест пройден</small></div>
          </div>
        </div>
      </div>
      <p class="auth-side__foot">TestLab · {e(SUBJECT)} · 2026</p>
    """
    page = f"""
    <div class="auth-page">
      <section class="auth-side">{side_visual}</section>
      <section class="auth-main">
        <div class="auth-main__inner">
          {form_html}
        </div>
      </section>
    </div>
    """
    return document(title, page, "auth-body")


def login_page(csrf: str, message: str = "", session: dict | None = None) -> bytes:
    demo = ""
    if DEMO_MODE:
        demo = f"""
        <div class="demo-access">
          <div class="demo-access__title">{icon("sparkles", 16)} Демо-доступ</div>
          <p>Можно посмотреть обе роли без регистрации.</p>
          <div class="demo-access__buttons">
            <button type="button" class="btn btn--soft btn--sm" data-fill-login="student@testlab.ru" data-password="Student123!">Студент</button>
            <button type="button" class="btn btn--soft btn--sm" data-fill-login="teacher@testlab.ru" data-password="Teacher123!">Преподаватель</button>
          </div>
        </div>
        """
    form = f"""
      <div class="auth-form">
        <div class="auth-form__head">
          <div class="eyebrow">Вход в систему</div>
          <h2>С возвращением</h2>
          <p>Введите данные аккаунта, чтобы продолжить обучение.</p>
        </div>
        {f'<div class="flash flash--danger">{icon("shield")}<span>{e(message)}</span></div>' if message else ''}
        {flash_html(session)}
        {demo}
        <form method="post" action="/login" class="form-stack" autocomplete="on">
          <input type="hidden" name="csrf" value="{e(csrf)}">
          <label class="field">
            <span>Email</span>
            <div class="field__control">{icon("mail", 18)}<input type="email" name="email" id="loginEmail" placeholder="student@testlab.ru" required autocomplete="email"></div>
          </label>
          <label class="field">
            <span>Пароль</span>
            <div class="field__control">{icon("lock", 18)}<input type="password" name="password" placeholder="Введите пароль" required autocomplete="current-password" data-password-input></div>
            <button type="button" class="field__eye" data-toggle-password aria-label="Показать пароль">{icon("eye", 18)}</button>
          </label>
          <button class="btn btn--primary btn--block btn--lg" type="submit">Войти в систему {icon("arrow", 18)}</button>
        </form>
        <p class="auth-switch">Ещё нет аккаунта? <a href="/register">Зарегистрироваться</a></p>
        <p class="auth-note">Регистрация доступна только студентам. Преподавательские аккаунты создаёт администратор.</p>
      </div>
    """
    return auth_layout("Вход", form, "login")


def register_page(csrf: str, values: dict | None = None, errors: list[str] | None = None) -> bytes:
    values = values or {}
    errors = errors or []
    error_html = ""
    if errors:
        error_html = '<div class="form-errors">' + "".join(
            f'<div class="form-error">{icon("shield", 16)}<span>{e(err)}</span></div>' for err in errors
        ) + "</div>"
    form = f"""
      <div class="auth-form">
        <div class="auth-form__head">
          <div class="eyebrow">Новый аккаунт</div>
          <h2>Начните обучение</h2>
          <p>Создайте профиль студента — тест и история результатов сохранятся автоматически.</p>
        </div>
        {error_html}
        <form method="post" action="/register" class="form-stack" autocomplete="off">
          <input type="hidden" name="csrf" value="{e(csrf)}">
          <label class="field">
            <span>ФИО</span>
            <div class="field__control">{icon("user", 18)}<input type="text" name="full_name" value="{e(values.get('full_name',''))}" placeholder="Иванов Иван Иванович" required></div>
          </label>
          <div class="form-grid">
            <label class="field">
              <span>Email</span>
              <div class="field__control">{icon("mail", 18)}<input type="email" name="email" value="{e(values.get('email',''))}" placeholder="name@example.ru" required></div>
            </label>
            <label class="field">
              <span>Группа</span>
              <div class="field__control">{icon("book", 18)}<input type="text" name="group_name" value="{e(values.get('group_name',''))}" placeholder="9/4-РПО-23/1"></div>
            </label>
          </div>
          <div class="form-grid">
            <label class="field">
              <span>Пароль</span>
              <div class="field__control">{icon("lock", 18)}<input type="password" name="password" placeholder="Не менее 8 символов" required minlength="8" data-password-input></div>
              <button type="button" class="field__eye" data-toggle-password aria-label="Показать пароль">{icon("eye", 18)}</button>
            </label>
            <label class="field">
              <span>Повторите пароль</span>
              <div class="field__control">{icon("lock", 18)}<input type="password" name="password2" placeholder="Ещё раз" required minlength="8"></div>
            </label>
          </div>
          <button class="btn btn--primary btn--block btn--lg" type="submit">Создать аккаунт {icon("arrow", 18)}</button>
        </form>
        <p class="auth-switch">Уже есть аккаунт? <a href="/login">Войти</a></p>
      </div>
    """
    return auth_layout("Регистрация", form, "register")


# ---------------------------------------------------------------------------
# Страницы
# ---------------------------------------------------------------------------

def page_student_dashboard(user: sqlite3.Row, stats: dict, session: dict | None) -> bytes:
    greeting = "Добрый день" if 5 <= now().hour < 12 else ("Добрый вечер" if now().hour >= 18 else "Здравствуйте")
    last_attempt = stats["last"][0] if stats["last"] else None
    best = stats["best"]
    recent_rows = ""
    if stats["last"]:
        for attempt in stats["last"][:4]:
            status = attempt["status"]
            if status == "completed":
                badge = (
                    '<span class="badge badge--success">Пройден</span>'
                    if attempt["passed"]
                    else '<span class="badge badge--danger">Не пройден</span>'
                )
                score = f'{attempt["score"]} / {attempt["total"]}'
                date = fmt_date(attempt["completed_at"])
                href = f'/attempt/{attempt["id"]}'
            else:
                badge = '<span class="badge badge--warn">В процессе</span>'
                score = "—"
                date = fmt_date(attempt["started_at"])
                href = f'/test/{attempt["id"]}'
            recent_rows += (
                f'<tr><td>{date}</td><td><span class="score-cell">{score}</span></td>'
                f'<td>{badge}</td><td class="text-right"><a class="link-arrow" href="{href}">Открыть {icon("chevron", 14)}</a></td></tr>'
            )
    else:
        recent_rows = '<tr><td colspan="4" class="empty-row">Попыток пока нет — начните первый тест.</td></tr>'

    topic_rows = ""
    for topic in stats["topics"][:5]:
        pct = round(topic["correct"] * 100 / topic["total"]) if topic["total"] else 0
        topic_rows += f"""
          <div class="progress-row">
            <div class="progress-row__head"><span>{e(topic["topic"])}</span><strong>{pct}%</strong></div>
            <div class="progress"><span style="width:{pct}%"></span></div>
          </div>"""
    if not topic_rows:
        topic_rows = '<p class="muted">Прохождение теста откроет статистику по темам.</p>'

    body = f"""
      <section class="welcome">
        <div>
          <div class="eyebrow">{greeting}, {e(user["full_name"].split()[0])}</div>
          <h1>Готовы проверить знания?</h1>
          <p>Итоговый тест по дисциплине «{e(SUBJECT)}»: {TEST_SIZE} случайных вопросов из {stats["questions"]}, {TEST_MINUTES} минут и мгновенный результат.</p>
        </div>
        <div class="welcome__badge"><span>Порог</span><strong>{PASS_PERCENT}%</strong><small>для зачёта</small></div>
      </section>

      <section class="hero-card">
        <div class="hero-card__glow"></div>
        <div class="hero-card__content">
          <span class="pill pill--glass">{icon("sparkles", 15)} Итоговое тестирование</span>
          <h2>{e(SUBJECT)}</h2>
          <div class="hero-meta">
            <span>{icon("questions", 17)} {TEST_SIZE} вопросов</span>
            <span>{icon("clock", 17)} {TEST_MINUTES} минут</span>
            <span>{icon("target", 17)} проходной балл {PASS_PERCENT}%</span>
          </div>
          <form method="post" action="/test/start">
            <input type="hidden" name="csrf" value="{{csrf}}">
            <button type="submit" class="btn btn--mint btn--lg">Начать тест {icon("arrow", 18)}</button>
          </form>
        </div>
        <div class="hero-card__visual" aria-hidden="true">
          <div class="hero-ring"><span>{best}%</span><small>лучший<br>результат</small></div>
          <div class="hero-dots"></div>
        </div>
      </section>

      <section class="stat-grid">
        <article class="stat-card">
          <div class="stat-card__icon stat-card__icon--blue">{icon("results", 21)}</div>
          <div class="stat-card__label">Попыток</div>
          <div class="stat-card__value">{stats["completed"]}</div>
          <div class="stat-card__hint">завершённых тестов</div>
        </article>
        <article class="stat-card">
          <div class="stat-card__icon stat-card__icon--mint">{icon("target", 21)}</div>
          <div class="stat-card__label">Средний результат</div>
          <div class="stat-card__value">{stats["avg"]}<small>%</small></div>
          <div class="stat-card__hint">по всем попыткам</div>
        </article>
        <article class="stat-card">
          <div class="stat-card__icon stat-card__icon--violet">{icon("award", 21)}</div>
          <div class="stat-card__label">Лучший результат</div>
          <div class="stat-card__value">{best}<small>%</small></div>
          <div class="stat-card__hint">личный максимум</div>
        </article>
        <article class="stat-card">
          <div class="stat-card__icon stat-card__icon--amber">{icon("book", 21)}</div>
          <div class="stat-card__label">Вопросов в банке</div>
          <div class="stat-card__value">{stats["questions"]}</div>
          <div class="stat-card__hint">по пяти темам</div>
        </article>
      </section>

      <section class="dashboard-grid">
        <article class="card">
          <div class="card__head">
            <div><div class="eyebrow">История</div><h3>Мои попытки</h3></div>
            <a class="link-arrow" href="#history">Все результаты {icon("chevron", 14)}</a>
          </div>
          <div class="table-wrap">
            <table class="table" id="history">
              <thead><tr><th>Дата</th><th>Результат</th><th>Статус</th><th class="text-right">Действие</th></tr></thead>
              <tbody>{recent_rows}</tbody>
            </table>
          </div>
        </article>
        <article class="card">
          <div class="card__head">
            <div><div class="eyebrow">Прогресс</div><h3>Сильные и слабые темы</h3></div>
            <span class="badge badge--neutral">по ответам</span>
          </div>
          <div class="progress-list">{topic_rows}</div>
          <div class="card__foot">
            <div class="tip">{icon("sparkles", 17)}<span>Тема с наименьшей точностью — отличный план для повторения перед следующим тестом.</span></div>
          </div>
        </article>
      </section>

      <section class="steps-card card">
        <div class="card__head"><div><div class="eyebrow">Как это работает</div><h3>Три шага до результата</h3></div></div>
        <div class="steps">
          <div class="step"><span class="step__num">01</span><div><strong>Начните тест</strong><p>Система случайно выберет {TEST_SIZE} вопросов из банка.</p></div></div>
          <div class="step"><span class="step__num">02</span><div><strong>Ответьте на вопросы</strong><p>На выполнение отведено {TEST_MINUTES} минут, таймер виден на экране.</p></div></div>
          <div class="step"><span class="step__num">03</span><div><strong>Получите разбор</strong><p>Система посчитает балл и покажет, где были ошибки.</p></div></div>
        </div>
      </section>
    """.replace("{csrf}", e(current_csrf_token()))
    return app_layout("Главная", body, user, "student", session)


def page_test(user: sqlite3.Row, attempt: sqlite3.Row, rows: list[sqlite3.Row], session: dict | None) -> bytes:
    cards = ""
    for idx, row in enumerate(rows, 1):
        options = [row["option_a"], row["option_b"], row["option_c"], row["option_d"]]
        labels = []
        for oi, opt in enumerate(options):
            labels.append(
                f'<label class="answer">'
                f'<input type="radio" name="q_{row["question_id"]}" value="{oi}">'
                f'<span class="answer__marker"></span>'
                f'<span class="answer__letter">{"ABCD"[oi]}</span>'
                f'<span class="answer__text">{e(opt)}</span>'
                f'</label>'
            )
        cards += f"""
        <article class="question-card" id="q-{idx}" data-question-id="{row["question_id"]}">
          <div class="question-card__head">
            <span class="q-number">{idx:02d}</span>
            <span class="badge badge--neutral">{e(row["topic"])}</span>
          </div>
          <h3>{e(row["text"])}</h3>
          <div class="answers">{''.join(labels)}</div>
        </article>
        """
    nav_items = "".join(
        f'<a href="#q-{i}" class="test-nav__item" data-nav-index="{i}">{i}</a>' for i in range(1, len(rows) + 1)
    )
    deadline_epoch = int(parse_dt(attempt["deadline_at"]).timestamp())
    body = f"""
      <form id="testForm" method="post" action="/test/{attempt["id"]}/submit" class="test-layout" data-total="{len(rows)}">
        <input type="hidden" name="csrf" value="{e(current_csrf_token())}">
        <section class="test-main">
          <div class="test-head">
            <div>
              <div class="eyebrow">Итоговый тест</div>
              <h1>{e(SUBJECT)}</h1>
              <p class="muted">Ответьте на все вопросы. До отправки можно изменить выбранный вариант.</p>
            </div>
            <div class="timer" id="timer" data-deadline="{deadline_epoch}">
              <span class="timer__icon">{icon("clock", 20)}</span>
              <div><small>Осталось</small><strong id="timerValue">--:--</strong></div>
            </div>
          </div>
          <div class="test-instruction">
            {icon("shield", 18)}
            <span>Тест считается завершённым после отправки. Ответы проверяются автоматически, результат появится сразу.</span>
          </div>
          <div class="questions-list" id="questions">{cards}</div>
          <div class="test-footer">
            <div class="test-progress"><span id="answeredCount">0</span> из {len(rows)} вопросов отвечено</div>
            <button type="submit" class="btn btn--primary btn--lg">Завершить тест {icon("check", 18)}</button>
          </div>
        </section>
        <aside class="test-aside">
          <div class="test-aside__card">
            <div class="eyebrow">Навигация</div>
            <h3>Вопросы</h3>
            <div class="test-nav">{nav_items}</div>
            <div class="legend">
              <span><i class="legend__dot legend__dot--done"></i> отвечен</span>
              <span><i class="legend__dot"></i> остался</span>
            </div>
          </div>
          <div class="test-aside__card test-aside__card--dark">
            <div class="eyebrow eyebrow--mint">Памятка</div>
            <ul>
              <li>Следите за таймером.</li>
              <li>Один вопрос — один правильный ответ.</li>
              <li>Не закрывайте страницу до отправки.</li>
            </ul>
          </div>
        </aside>
      </form>

      <div class="modal" id="submitModal" hidden>
        <div class="modal__backdrop" data-modal-close></div>
        <div class="modal__card" role="dialog" aria-modal="true" aria-labelledby="modalTitle">
          <div class="modal__icon">{icon("shield", 24)}</div>
          <h3 id="modalTitle">Завершить тест?</h3>
          <p id="modalText">Вы ответили не на все вопросы. Неотвеченные вопросы будут засчитаны как ошибки.</p>
          <div class="modal__actions">
            <button type="button" class="btn btn--soft" data-modal-close>Вернуться</button>
            <button type="button" class="btn btn--primary" id="confirmSubmit">Завершить</button>
          </div>
        </div>
      </div>
    """
    return app_layout("Прохождение теста", body, user, "student", session)


def page_result(user: sqlite3.Row, attempt: sqlite3.Row, rows: list[sqlite3.Row], session: dict | None) -> bytes:
    passed = bool(attempt["passed"])
    percent = attempt["percent"] or 0
    status_class = "success" if passed else "danger"
    status_text = "Тест пройден" if passed else "Тест не пройден"
    review = ""
    for idx, row in enumerate(rows, 1):
        options = [row["option_a"], row["option_b"], row["option_c"], row["option_d"]]
        options_html = ""
        for oi, opt in enumerate(options):
            classes = "review-answer"
            mark = ""
            if oi == row["correct_option"]:
                classes += " is-correct"
                mark = icon("check", 16)
            if row["selected_option"] == oi and oi != row["correct_option"]:
                classes += " is-wrong"
                mark = icon("close", 16)
            if row["selected_option"] == oi:
                classes += " is-selected"
            selected_label = "ваш ответ" if row["selected_option"] == oi else ""
            correct_label = "правильный ответ" if oi == row["correct_option"] else ""
            tag = selected_label or correct_label
            options_html += (
                f'<div class="{classes}"><span class="review-answer__letter">{"ABCD"[oi]}</span>'
                f'<span>{e(opt)}</span>'
                f'{f"<em>{tag}</em>" if tag else ""}{mark}</div>'
            )
        selected_text = "Нет ответа" if row["selected_option"] is None else "ABCD"[row["selected_option"]]
        state = "is-correct" if row["is_correct"] else "is-wrong"
        review += f"""
        <article class="review-card">
          <div class="review-card__head">
            <div class="review-card__number {state}">{idx:02d}</div>
            <div><span class="badge badge--neutral">{e(row["topic"])}</span><h3>{e(row["text"])}</h3></div>
          </div>
          <div class="review-options">{options_html}</div>
          <div class="review-meta">
            <span>Ваш ответ: <strong>{selected_text}</strong></span>
            <span>Правильный ответ: <strong>{"ABCD"[row["correct_option"]]}</strong></span>
          </div>
          {f'<div class="explanation">{icon("sparkles", 17)}<span><strong>Пояснение.</strong> {e(row["explanation"])}</span></div>' if row["explanation"] else ""}
        </article>
        """
    retry = ""
    if user["role"] == "student" and attempt["user_id"] == user["id"]:
        retry = (
            f'<form method="post" action="/test/start">'
            f'<input type="hidden" name="csrf" value="{e(current_csrf_token())}">'
            f'<button class="btn btn--primary" type="submit">{icon("play", 16)} Пройти ещё раз</button></form>'
        )
    body = f"""
      <div class="page-head">
        <div>
          <div class="eyebrow">Результат</div>
          <h1>Тест завершён</h1>
          <p class="muted">{e(attempt["full_name"])} · {e(SUBJECT)} · {fmt_date(attempt["completed_at"])}</p>
        </div>
        <div class="page-head__actions">
          {retry}
          {('<a class="btn btn--soft" href="/teacher/results">' + icon("back", 16) + ' К результатам</a>') if user["role"] == "teacher" else ''}
        </div>
      </div>

      <section class="result-hero card">
        <div class="result-ring" style="--percent:{percent}">
          <div class="result-ring__inner"><strong>{percent}%</strong><span>{attempt["score"]} из {attempt["total"]}</span></div>
        </div>
        <div class="result-summary">
          <span class="badge badge--{status_class}">{icon("check" if passed else "shield", 14)} {status_text}</span>
          <h2>{'Отличная работа!' if percent >= 90 else ('Хороший результат' if passed else 'Есть над чем поработать')}</h2>
          <p>Правильных ответов: <strong>{attempt["score"]}</strong> из <strong>{attempt["total"]}</strong>. Проходной балл — {PASS_PERCENT}%.</p>
          <div class="result-actions">
            {'<a class="btn btn--soft" href="/student">' + icon("back", 16) + ' На главную</a>' if user["role"] == "student" else ''}
            {retry if user["role"] == "teacher" else ''}
          </div>
        </div>
        <div class="result-decor" aria-hidden="true"></div>
      </section>

      <div class="section-title">
        <div><div class="eyebrow">Разбор</div><h2>Проверка ответов</h2></div>
        <span class="pill pill--soft">{len(rows)} {plural(len(rows), "вопрос", "вопроса", "вопросов")}</span>
      </div>
      <div class="review-list">{review}</div>
    """
    active = "results" if user["role"] == "teacher" else "student"
    return app_layout("Результат теста", body, user, active, session)


def page_teacher_dashboard(user: sqlite3.Row, stats: dict, session: dict | None) -> bytes:
    max_grade = max(stats["grades"].values()) or 1
    grade_labels = {"5": "Отлично", "4": "Хорошо", "3": "Удовл.", "2": "Неудовл."}
    bars = ""
    for key in ["5", "4", "3", "2"]:
        value = stats["grades"][key]
        height = max(8, round(value * 100 / max_grade))
        bars += (
            f'<div class="bar-col"><span class="bar-col__value">{value}</span>'
            f'<div class="bar" style="height:{height}%"></div>'
            f'<span class="bar-col__label">{key}<small>{grade_labels[key]}</small></span></div>'
        )
    topics = ""
    for topic in stats["topics"]:
        pct = round(topic["correct"] * 100 / topic["total"]) if topic["total"] else 0
        cls = "mint" if pct >= 80 else ("amber" if pct >= 60 else "coral")
        topics += f"""
        <div class="progress-row">
          <div class="progress-row__head"><span>{e(topic["topic"])}</span><strong>{pct}%</strong></div>
          <div class="progress progress--{cls}"><span style="width:{pct}%"></span></div>
        </div>"""
    recent = ""
    for a in stats["recent"]:
        badge = '<span class="badge badge--success">Сдан</span>' if a["passed"] else '<span class="badge badge--danger">Не сдан</span>'
        recent += (
            f'<tr><td><div class="person"><span class="avatar avatar--sm">{e(initials(a["full_name"]))}</span>'
            f'<div><strong>{e(a["full_name"])}</strong><small>{e(a["group_name"])}</small></div></div></td>'
            f'<td>{fmt_date(a["completed_at"])}</td><td><span class="score-cell">{a["score"]}/{a["total"]}</span></td>'
            f'<td>{badge}</td><td class="text-right"><a class="icon-btn" href="/attempt/{a["id"]}" title="Открыть">{icon("chevron", 18)}</a></td></tr>'
        )
    body = f"""
      <section class="page-head">
        <div>
          <div class="eyebrow">Панель преподавателя</div>
          <h1>Учебная аналитика</h1>
          <p class="muted">Обзор успеваемости группы {e(now().strftime("%d.%m.%Y"))} по дисциплине «{e(SUBJECT)}».</p>
        </div>
        <a class="btn btn--primary" href="/teacher/questions/new">{icon("plus", 18)} Добавить вопрос</a>
      </section>

      <section class="stat-grid stat-grid--teacher">
        <article class="stat-card"><div class="stat-card__icon stat-card__icon--blue">{icon("users", 21)}</div><div class="stat-card__label">Студентов</div><div class="stat-card__value">{stats["students"]}</div><div class="stat-card__hint">в группе</div></article>
        <article class="stat-card"><div class="stat-card__icon stat-card__icon--mint">{icon("results", 21)}</div><div class="stat-card__label">Попыток</div><div class="stat-card__value">{stats["attempts"]}</div><div class="stat-card__hint">завершено</div></article>
        <article class="stat-card"><div class="stat-card__icon stat-card__icon--violet">{icon("target", 21)}</div><div class="stat-card__label">Средний балл</div><div class="stat-card__value">{stats["avg"]}<small>%</small></div><div class="stat-card__hint">по группе</div></article>
        <article class="stat-card"><div class="stat-card__icon stat-card__icon--amber">{icon("award", 21)}</div><div class="stat-card__label">Успеваемость</div><div class="stat-card__value">{stats["pass_rate"]}<small>%</small></div><div class="stat-card__hint">преодолели порог</div></article>
      </section>

      <section class="teacher-grid">
        <article class="card">
          <div class="card__head"><div><div class="eyebrow">Успеваемость</div><h3>Распределение оценок</h3></div><span class="pill pill--soft">{stats["attempts"]} попыток</span></div>
          <div class="bar-chart">{bars}</div>
          <div class="chart-note"><span class="legend__dot legend__dot--done"></span> 5 — от 90%, 4 — от 70%, 3 — от 50%, 2 — ниже 50%</div>
        </article>
        <article class="card">
          <div class="card__head"><div><div class="eyebrow">Сложность</div><h3>Точность по темам</h3></div><span class="badge badge--neutral">среднее</span></div>
          <div class="progress-list">{topics}</div>
          <div class="card__foot"><div class="tip">{icon("sparkles", 17)}<span>Темы с точностью ниже 70% стоит разобрать на следующем занятии.</span></div></div>
        </article>
      </section>

      <section class="card">
        <div class="card__head">
          <div><div class="eyebrow">Активность</div><h3>Последние результаты</h3></div>
          <a class="link-arrow" href="/teacher/results">Все результаты {icon("chevron", 14)}</a>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>Студент</th><th>Дата</th><th>Балл</th><th>Статус</th><th></th></tr></thead>
            <tbody>{recent}</tbody>
          </table>
        </div>
      </section>
    """
    return app_layout("Обзор", body, user, "teacher", session)


def page_questions(user: sqlite3.Row, rows: list[sqlite3.Row], session: dict | None) -> bytes:
    table_rows = ""
    for idx, q in enumerate(rows, 1):
        options = [q["option_a"], q["option_b"], q["option_c"], q["option_d"]]
        table_rows += f"""
        <tr>
          <td class="muted">{idx:02d}</td>
          <td><div class="question-cell"><strong>{e(q["text"])}</strong><small>{e(options[q["correct_option"]])}</small></div></td>
          <td><span class="badge badge--neutral">{e(q["topic"])}</span></td>
          <td>{'<span class="badge badge--success">Активен</span>' if q["active"] else '<span class="badge badge--muted">В архиве</span>'}</td>
          <td class="muted">{q["used"]}</td>
          <td class="text-right nowrap">
            <a class="icon-btn" href="/teacher/questions/{q["id"]}/edit" title="Редактировать">{icon("edit", 17)}</a>
            <form method="post" action="/teacher/questions/{q["id"]}/delete" class="inline-form" data-confirm="Удалить вопрос? Если он уже используется в тестах, он будет перемещён в архив.">
              <input type="hidden" name="csrf" value="{e(current_csrf_token())}">
              <button type="submit" class="icon-btn icon-btn--danger" title="Удалить">{icon("trash", 17)}</button>
            </form>
          </td>
        </tr>"""
    body = f"""
      <div class="page-head">
        <div><div class="eyebrow">Конструктор</div><h1>Банк вопросов</h1><p class="muted">{len(rows)} {plural(len(rows), "вопрос", "вопроса", "вопросов")} · дисциплина «{e(SUBJECT)}»</p></div>
        <a class="btn btn--primary" href="/teacher/questions/new">{icon("plus", 18)} Новый вопрос</a>
      </div>
      <section class="card">
        <div class="card__head"><div><h3>Все вопросы</h3><span class="muted small">Из активных вопросов случайно формируется тест из {TEST_SIZE} заданий.</span></div><a class="btn btn--soft btn--sm" href="/teacher/questions/new">{icon("plus", 15)} Добавить</a></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>№</th><th>Вопрос и правильный ответ</th><th>Тема</th><th>Статус</th><th>Использован</th><th></th></tr></thead>
            <tbody>{table_rows or '<tr><td colspan="6" class="empty-row">Вопросов пока нет.</td></tr>'}</tbody>
          </table>
        </div>
      </section>
    """
    return app_layout("Банк вопросов", body, user, "questions", session)


def page_question_form(user: sqlite3.Row, q: sqlite3.Row | None, session: dict | None, errors: list[str] | None = None, values: dict | None = None) -> bytes:
    values = values or {}
    if q is not None and not values:
        values = {
            "topic": q["topic"], "text": q["text"], "option_a": q["option_a"],
            "option_b": q["option_b"], "option_c": q["option_c"], "option_d": q["option_d"],
            "correct_option": q["correct_option"], "explanation": q["explanation"],
        }
    else:
        values.setdefault("correct_option", 0)
    topics = ["Алгоритмы", "Типы данных", "Ветвления и циклы", "Функции", "Списки и строки"]
    selected_topic = values.get("topic", "")
    topic_opts = "".join(
        f'<option value="{e(t)}" {"selected" if selected_topic == t else ""}>{e(t)}</option>' for t in topics
    )
    if selected_topic and selected_topic not in topics:
        topic_opts += f'<option value="{e(selected_topic)}" selected>{e(selected_topic)}</option>'
    option_fields = ""
    for key, letter in zip(["option_a", "option_b", "option_c", "option_d"], "ABCD"):
        checked = "checked" if int(values.get("correct_option", 0)) == "ABCD".index(letter) else ""
        option_fields += f"""
          <label class="field option-field">
            <span><b>{letter}</b> Вариант ответа</span>
            <div class="field__control"><span class="option-letter">{letter}</span><input type="text" name="{key}" value="{e(values.get(key, ''))}" placeholder="Текст варианта" required></div>
            <span class="correct-pick"><input type="radio" name="correct_option" value="{"ABCD".index(letter)}" {checked}> Правильный</span>
          </label>"""
    error_html = ""
    if errors:
        error_html = '<div class="form-errors">' + "".join(
            f'<div class="form-error">{icon("shield", 16)}<span>{e(err)}</span></div>' for err in errors
        ) + "</div>"
    title = "Редактирование вопроса" if q else "Новый вопрос"
    body = f"""
      <div class="page-head">
        <div><div class="eyebrow">Банк вопросов</div><h1>{title}</h1><p class="muted">Все поля, кроме пояснения, обязательны. Правильный ответ отмечается справа от варианта.</p></div>
        <a class="btn btn--soft" href="/teacher/questions">{icon("back", 16)} К списку</a>
      </div>
      <section class="card form-card">
        {error_html}
        <form method="post" action="/teacher/questions/save" class="form-stack">
          <input type="hidden" name="csrf" value="{e(current_csrf_token())}">
          <input type="hidden" name="question_id" value="{q["id"] if q else ''}">
          <div class="form-grid form-grid--wide">
            <label class="field"><span>Тема</span><div class="field__control">{icon("book", 18)}<select name="topic" required><option value="" disabled {'selected' if not selected_topic else ''}>Выберите тему</option>{topic_opts}</select></div></label>
            <label class="field"><span>Формулировка вопроса</span><div class="field__control">{icon("questions", 18)}<input type="text" name="text" value="{e(values.get('text',''))}" placeholder="Что такое алгоритм?" required></div></label>
          </div>
          <div class="options-grid">{option_fields}</div>
          <label class="field"><span>Пояснение к ответу</span><textarea name="explanation" rows="3" placeholder="Коротко объясните, почему вариант правильный">{e(values.get("explanation", ""))}</textarea></label>
          <div class="form-actions">
            <a class="btn btn--soft" href="/teacher/questions">Отмена</a>
            <button type="submit" class="btn btn--primary">{icon("check", 17)} {'Сохранить изменения' if q else 'Добавить вопрос'}</button>
          </div>
        </form>
      </section>
    """
    return app_layout(title, body, user, "questions", session)


def page_results(user: sqlite3.Row, rows: list[sqlite3.Row], session: dict | None) -> bytes:
    passed = sum(1 for r in rows if r["passed"])
    avg = round(sum(r["percent"] for r in rows) / len(rows)) if rows else 0
    table_rows = ""
    for r in rows:
        table_rows += f"""
        <tr>
          <td><div class="person"><span class="avatar avatar--sm">{e(initials(r["full_name"]))}</span><div><strong>{e(r["full_name"])}</strong><small>{e(r["email"])}</small></div></div></td>
          <td>{e(r["group_name"] or "—")}</td>
          <td>{fmt_date(r["completed_at"])}</td>
          <td><span class="score-cell">{r["score"]} / {r["total"]}</span></td>
          <td><strong>{r["percent"]}%</strong></td>
          <td>{'<span class="badge badge--success">Сдан</span>' if r["passed"] else '<span class="badge badge--danger">Не сдан</span>'}</td>
          <td class="text-right"><a class="icon-btn" href="/attempt/{r["id"]}" title="Подробнее">{icon("chevron", 18)}</a></td>
        </tr>"""
    body = f"""
      <div class="page-head">
        <div><div class="eyebrow">Журнал</div><h1>Результаты тестирования</h1><p class="muted">Все завершённые попытки по дисциплине «{e(SUBJECT)}».</p></div>
        <a class="btn btn--primary" href="/teacher/export.csv">{icon("download", 18)} Экспорт CSV</a>
      </div>
      <section class="stat-grid stat-grid--compact">
        <article class="mini-stat"><span>Попыток</span><strong>{len(rows)}</strong></article>
        <article class="mini-stat"><span>Средний результат</span><strong>{avg}%</strong></article>
        <article class="mini-stat"><span>Сдали</span><strong>{passed}</strong></article>
        <article class="mini-stat"><span>Не сдали</span><strong>{len(rows) - passed}</strong></article>
      </section>
      <section class="card">
        <div class="card__head"><div><h3>Журнал попыток</h3><span class="muted small">Откройте строку, чтобы увидеть разбор ответов студента.</span></div></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>Студент</th><th>Группа</th><th>Завершён</th><th>Балл</th><th>Процент</th><th>Статус</th><th></th></tr></thead>
            <tbody>{table_rows or '<tr><td colspan="7" class="empty-row">Попыток пока нет.</td></tr>'}</tbody>
          </table>
        </div>
      </section>
    """
    return app_layout("Результаты", body, user, "results", session)


def page_error(title: str, message: str, user: sqlite3.Row | None = None, session: dict | None = None) -> bytes:
    body = f"""
      <div class="error-page">
        <div class="error-page__code">404</div>
        <div class="eyebrow">Страница недоступна</div>
        <h1>{e(title)}</h1>
        <p>{e(message)}</p>
        <a class="btn btn--primary" href="/">{icon("back", 16)} На главную</a>
      </div>
    """
    if user:
        return app_layout(title, body, user, "", session)
    return document(title, f'<main class="content content--single">{flash_html(session)}{body}</main>', "app-body")


# ---------------------------------------------------------------------------
# HTTP-обработчик
# ---------------------------------------------------------------------------

_current_csrf = threading.local()


def current_csrf_token() -> str:
    return getattr(_current_csrf, "token", "")


class Handler(BaseHTTPRequestHandler):
    server_version = "TestLab/1.0"
    protocol_version = "HTTP/1.1"

    # -- инфраструктура ----------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if os.environ.get("TESTLAB_QUIET") != "1":
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _parse(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        return parsed, query

    def _cookies(self) -> dict[str, str]:
        jar: dict[str, str] = {}
        for chunk in (self.headers.get("Cookie") or "").split(";"):
            if "=" in chunk:
                k, v = chunk.strip().split("=", 1)
                jar[k] = v
        return jar

    def _session(self) -> tuple[str | None, dict | None]:
        sid = self._cookies().get(SID_COOKIE)
        return sid, get_session(sid)

    def _ensure_session(self) -> tuple[str, dict, bool]:
        sid, session = self._session()
        if session:
            return sid, session, False
        sid, session = new_session()
        return sid, session, True

    def _current_user(self) -> sqlite3.Row | None:
        _, session = self._session()
        if not session or not session.get("user_id"):
            return None
        conn = get_db()
        try:
            return conn.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()
        finally:
            conn.close()

    @staticmethod
    def _csrf_ok(form: dict, session: dict | None) -> bool:
        if not session:
            return False
        token = (form.get("csrf") or [""])[0]
        return bool(token) and hmac.compare_digest(token, session.get("csrf", ""))

    def _read_form(self) -> dict[str, list[str]]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        return parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)

    @staticmethod
    def _form_one(form: dict, key: str, default: str = "") -> str:
        return (form.get(key) or [default])[0]

    def _respond(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8", headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _html(self, body: bytes, status: int = 200, headers: dict | None = None) -> None:
        self._respond(status, body, headers=headers)

    def _redirect(self, location: str, sid: str | None = None, status: int = 303) -> None:
        headers = {"Location": location}
        if sid:
            headers["Set-Cookie"] = f"{SID_COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400"
        self._respond(status, b"", headers=headers)

    def _set_cookie_header(self, sid: str) -> dict:
        return {"Set-Cookie": f"{SID_COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400"}

    def _static(self, path: str) -> None:
        rel = path[len("/static/"):]
        if not rel or ".." in Path(rel).parts:
            self._html(b"Not found", status=404)
            return
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._html(b"Not found", status=404)
            return
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json", "image/svg+xml"):
            mime += "; charset=utf-8"
        self._respond(200, target.read_bytes(), mime, {"Cache-Control": "no-cache"})

    # -- GET ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._handle_get()
        except Exception:
            traceback.print_exc()
            self._html(page_error("Внутренняя ошибка", "Не удалось обработать запрос. Попробуйте обновить страницу."), 500)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def _handle_get(self) -> None:
        parsed, query = self._parse()
        path = parsed.path
        if path.startswith("/static/"):
            self._static(path)
            return
        sid, session = self._session()
        _current_csrf.token = session.get("csrf", "") if session else ""
        user = self._current_user()

        if path == "/login":
            if user:
                self._redirect("/")
                return
            sid, session, created = self._ensure_session()
            headers = self._set_cookie_header(sid) if created else {}
            message = (query.get("msg") or [""])[0]
            self._html(login_page(session["csrf"], message, session), headers=headers)
            return
        if path == "/register":
            if user:
                self._redirect("/")
                return
            sid, session, created = self._ensure_session()
            headers = self._set_cookie_header(sid) if created else {}
            self._html(register_page(session["csrf"]), headers=headers)
            return

        if not user:
            self._redirect("/login")
            return

        if path == "/":
            self._redirect("/teacher" if user["role"] == "teacher" else "/student")
            return
        if path == "/student":
            if user["role"] != "student":
                self._redirect("/teacher")
                return
            stats = student_stats(user["id"])
            self._html(page_student_dashboard(user, stats, session))
            return
        if path == "/teacher":
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            self._html(page_teacher_dashboard(user, teacher_stats(), session))
            return
        if path == "/teacher/questions":
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            self._html(page_questions(user, question_list(), session))
            return
        if path == "/teacher/questions/new":
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            self._html(page_question_form(user, None, session))
            return
        m = re.fullmatch(r"/teacher/questions/(\d+)/edit", path)
        if m:
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            q = get_question(int(m.group(1)))
            if not q:
                self._html(page_error("Вопрос не найден", "Возможно, он был удалён."), 404, )
                return
            self._html(page_question_form(user, q, session))
            return
        if path == "/teacher/results":
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            self._html(page_results(user, all_results(), session))
            return
        if path == "/teacher/export.csv":
            if user["role"] != "teacher":
                self._redirect("/student")
                return
            self._export_csv()
            return
        m = re.fullmatch(r"/test/(\d+)", path)
        if m:
            attempt_id = int(m.group(1))
            attempt = fetch_attempt(attempt_id)
            if not attempt:
                self._html(page_error("Попытка не найдена", "Проверьте ссылку и попробуйте снова.", user, session), 404)
                return
            if user["role"] != "student" or attempt["user_id"] != user["id"]:
                self._html(page_error("Нет доступа", "Эта попытка принадлежит другому студенту.", user, session), 403)
                return
            if attempt["status"] == "completed":
                self._redirect(f"/attempt/{attempt_id}")
                return
            rows = attempt_review(attempt_id)
            self._html(page_test(user, attempt, rows, session))
            return
        m = re.fullmatch(r"/attempt/(\d+)", path)
        if m:
            attempt_id = int(m.group(1))
            attempt = fetch_attempt(attempt_id)
            if not attempt:
                self._html(page_error("Попытка не найдена", "Проверьте ссылку и попробуйте снова.", user, session), 404)
                return
            if attempt["user_id"] != user["id"] and user["role"] != "teacher":
                self._html(page_error("Нет доступа", "Результат доступен только автору попытки и преподавателю.", user, session), 403)
                return
            if attempt["status"] != "completed":
                self._redirect(f"/test/{attempt_id}")
                return
            self._html(page_result(user, attempt, attempt_review(attempt_id), session))
            return
        self._html(page_error("Страница не найдена", "Проверьте адрес или вернитесь на главную.", user, session), 404)

    # -- POST --------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        try:
            self._handle_post()
        except Exception:
            traceback.print_exc()
            self._html(page_error("Внутренняя ошибка", "Не удалось обработать запрос. Попробуйте ещё раз."), 500)

    def _handle_post(self) -> None:
        parsed, _ = self._parse()
        path = parsed.path
        form = self._read_form()
        sid, session = self._session()
        _current_csrf.token = session.get("csrf", "") if session else ""

        if not self._csrf_ok(form, session):
            self._html(page_error("Сессия истекла", "Обновите страницу и повторите действие."), 400)
            return

        if path == "/login":
            email = self._form_one(form, "email").strip().lower()
            password = self._form_one(form, "password")
            user = get_user_by_email(email)
            if not user or not password_ok(password, user["password_hash"]):
                current_session = SESSIONS.get(sid) if sid else None
                if current_session:
                    csrf = current_session["csrf"]
                else:
                    sid, current_session = new_session()
                    csrf = current_session["csrf"]
                self._html(login_page(csrf, "Неверный email или пароль.", current_session), 401, self._set_cookie_header(sid))
                return
            drop_session(sid)
            new_sid, new_sess = new_session(user["id"])
            flash(new_sess, "success", f"Добро пожаловать, {user['full_name'].split()[0]}!")
            self._redirect("/teacher" if user["role"] == "teacher" else "/student", sid=new_sid)
            return

        user = self._current_user()
        if not user and path != "/register":
            self._redirect("/login")
            return

        if path == "/register":
            full_name = " ".join(self._form_one(form, "full_name").split())
            email = self._form_one(form, "email").strip().lower()
            group_name = self._form_one(form, "group_name").strip()
            password = self._form_one(form, "password")
            password2 = self._form_one(form, "password2")
            errors = []
            if len(full_name.split()) < 2:
                errors.append("Укажите фамилию и имя полностью.")
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                errors.append("Введите корректный email.")
            if len(password) < 8:
                errors.append("Пароль должен содержать не менее 8 символов.")
            if password != password2:
                errors.append("Пароли не совпадают.")
            if get_user_by_email(email):
                errors.append("Пользователь с таким email уже зарегистрирован.")
            if errors:
                self._html(register_page(session["csrf"], {
                    "full_name": full_name, "email": email, "group_name": group_name,
                }, errors), 422)
                return
            create_student(full_name, email, password, group_name)
            drop_session(sid)
            new_sid, new_sess = new_session()
            flash(new_sess, "success", "Аккаунт создан. Войдите, чтобы начать тест.")
            self._redirect("/login", sid=new_sid)
            return

        if path == "/logout":
            drop_session(sid)
            new_sid, _ = new_session()
            self._redirect("/login", sid=new_sid)
            return

        if user["role"] == "student":
            if path == "/test/start":
                attempt_id, _ = start_attempt(user["id"])
                self._redirect(f"/test/{attempt_id}")
                return
            m = re.fullmatch(r"/test/(\d+)/submit", path)
            if m:
                attempt_id = int(m.group(1))
                attempt = fetch_attempt(attempt_id)
                if not attempt or attempt["user_id"] != user["id"]:
                    self._html(page_error("Попытка не найдена", "Не удалось завершить тест.", user, session), 404)
                    return
                answers: dict[int, int] = {}
                for key, vals in form.items():
                    if key.startswith("q_"):
                        try:
                            answers[int(key[2:])] = int(vals[0])
                        except (ValueError, IndexError):
                            pass
                finish_attempt(attempt_id, answers)
                self._redirect(f"/attempt/{attempt_id}")
                return

        if user["role"] == "teacher":
            if path == "/teacher/questions/save":
                question_id_raw = self._form_one(form, "question_id").strip()
                question_id = int(question_id_raw) if question_id_raw.isdigit() else None
                data = {
                    "topic": self._form_one(form, "topic").strip(),
                    "text": self._form_one(form, "text").strip(),
                    "option_a": self._form_one(form, "option_a").strip(),
                    "option_b": self._form_one(form, "option_b").strip(),
                    "option_c": self._form_one(form, "option_c").strip(),
                    "option_d": self._form_one(form, "option_d").strip(),
                    "correct_option": int(self._form_one(form, "correct_option", "0") or 0),
                    "explanation": self._form_one(form, "explanation").strip(),
                }
                errors = []
                if not data["topic"]:
                    errors.append("Выберите тему.")
                if len(data["text"]) < 8:
                    errors.append("Формулировка вопроса слишком короткая.")
                for key in ("option_a", "option_b", "option_c", "option_d"):
                    if not data[key]:
                        errors.append("Заполните все четыре варианта ответа.")
                        break
                if data["correct_option"] not in (0, 1, 2, 3):
                    errors.append("Отметьте правильный вариант.")
                if errors:
                    existing = get_question(question_id) if question_id else None
                    self._html(page_question_form(user, existing, session, errors, data), 422)
                    return
                save_question(question_id, data)
                current_session = SESSIONS.get(sid)
                if current_session:
                    flash(current_session, "success", "Вопрос сохранён.")
                self._redirect("/teacher/questions")
                return
            m = re.fullmatch(r"/teacher/questions/(\d+)/delete", path)
            if m:
                qid = int(m.group(1))
                archived = not delete_question(qid)
                current_session = SESSIONS.get(sid)
                if current_session:
                    flash(current_session, "success", "Вопрос перемещён в архив, так как уже используется в попытках." if archived else "Вопрос удалён.")
                self._redirect("/teacher/questions")
                return

        self._html(page_error("Действие не найдено", "Метод или адрес не поддерживаются.", user, session), 404)

    # -- экспорт -----------------------------------------------------------
    def _export_csv(self) -> None:
        rows = all_results()
        output = io.StringIO(newline="")
        output.write("\ufeff")
        writer = csv.writer(output, delimiter=";")
        writer.writerow([
            "Студент", "Email", "Группа", "Начало", "Завершение",
            "Балл", "Всего", "Процент", "Статус",
        ])
        for r in rows:
            writer.writerow([
                r["full_name"], r["email"], r["group_name"], r["started_at"],
                r["completed_at"], r["score"], r["total"], r["percent"],
                "Сдан" if r["passed"] else "Не сдан",
            ])
        body = output.getvalue().encode("utf-8")
        headers = {
            "Content-Disposition": 'attachment; filename="testlab_results.csv"',
            "Cache-Control": "no-store",
        }
        self._respond(200, body, "text/csv; charset=utf-8", headers)


class TestLabServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser(description="TestLab — MVP компьютерного тестирования")
    parser.add_argument("--host", default="127.0.0.1", help="адрес сервера (по умолчанию только локально)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reset-db", action="store_true", help="удалить базу и создать демо-данные заново")
    args = parser.parse_args()

    if args.reset_db and DB_PATH.exists():
        DB_PATH.unlink()
    init_db()
    seed_if_empty()
    server = TestLabServer((args.host, args.port), Handler)
    print(f"{PRODUCT} запущен: http://{args.host}:{args.port}")
    print(f"База данных: {DB_PATH}")
    if DEMO_MODE:
        print("Демо-доступ: student@testlab.ru / Student123!  |  teacher@testlab.ru / Teacher123!")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
