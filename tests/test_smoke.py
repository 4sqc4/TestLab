#!/usr/bin/env python3
"""Интеграционный smoke-тест TestLab по HTTP.

Запуск при поднятом сервере:
    python tests/test_smoke.py http://127.0.0.1:8000 testlab.db
"""

from __future__ import annotations

import http.cookiejar
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
DB = Path(sys.argv[2] if len(sys.argv) > 2 else "testlab.db")


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def request(self, method: str, path: str, data: dict | None = None):
        url = self.base + path
        payload = urllib.parse.urlencode(data, doseq=True).encode() if data is not None else None
        req = urllib.request.Request(url, data=payload, method=method)
        try:
            with self.opener.open(req, timeout=15) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return response.status, response.geturl(), raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, exc.geturl(), raw

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, data: dict):
        return self.request("POST", path, data)


def csrf(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "CSRF-токен не найден"
    return match.group(1)


def check(condition: bool, message: str):
    if not condition:
        raise AssertionError(message)
    print("OK:", message)


def main():
    suffix = f"smoke_{int(time.time())}@example.ru"
    full_name = "Тестовый Студент"
    client = Client(BASE)

    # Главная перенаправляет на вход
    status, url, html = client.get("/")
    check("/login" in url and "Вход" in html, "гость перенаправляется на страницу входа")

    # Статические файлы
    status, _, css = client.get("/static/css/app.css")
    check(status == 200 and "--mint" in css, "CSS загружается")
    status, _, js = client.get("/static/js/app.js")
    check(status == 200 and "testForm" in js, "JavaScript загружается")

    # Регистрация студента
    _, _, html = client.get("/register")
    token = csrf(html)
    status, url, html = client.post("/register", {
        "csrf": token,
        "full_name": full_name,
        "email": suffix,
        "group_name": "9/4-РПО-23/1",
        "password": "Qwerty123!",
        "password2": "Qwerty123!",
    })
    check("/login" in url and "Аккаунт создан" in html, "регистрация студента")

    # Вход
    token = csrf(html)
    status, url, html = client.post("/login", {
        "csrf": token, "email": suffix, "password": "Qwerty123!",
    })
    check("/student" in url and "Готовы проверить знания" in html, "вход студента")

    # Старт теста
    token = csrf(html)
    status, url, html = client.post("/test/start", {"csrf": token})
    check("/test/" in url, "старт теста")
    match = re.search(r"/test/(\d+)", url)
    assert match, "Не удалось определить ID попытки"
    attempt_id = int(match.group(1))
    check("q-" in html and "Осталось" in html, "страница теста с таймером")

    # Получаем правильные ответы из БД и завершаем тест на 100%
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    questions = conn.execute(
        """SELECT q.id, q.correct_option
           FROM attempt_questions aq JOIN questions q ON q.id=aq.question_id
           WHERE aq.attempt_id=? ORDER BY aq.position""",
        (attempt_id,),
    ).fetchall()
    conn.close()
    check(len(questions) == 10, "в тесте 10 вопросов")
    token = csrf(html)
    answers = {"csrf": token}
    for q in questions:
        answers[f"q_{q['id']}"] = str(q["correct_option"])
    status, url, html = client.post(f"/test/{attempt_id}/submit", answers)
    check("100%" in html and "Тест пройден" in html, "автопроверка и результат 100%")

    # История и повторный просмотр результата
    status, _, html = client.get("/student")
    check("100%" in html and "Пройден" in html, "результат виден в истории студента")
    status, _, html = client.get(f"/attempt/{attempt_id}")
    check("Проверка ответов" in html, "разбор ответов доступен")
    status, _, html = client.get("/attempt/999999")
    check("404" in html or "Попытка не найдена" in html, "несуществующая попытка обрабатывается")

    # Преподаватель
    teacher = Client(BASE)
    _, _, html = teacher.get("/login")
    token = csrf(html)
    _, url, html = teacher.post("/login", {
        "csrf": token, "email": "teacher@testlab.ru", "password": "Teacher123!",
    })
    check("/teacher" in url and "Учебная аналитика" in html, "вход преподавателя")
    for path, needle in [
        ("/teacher", "Банк вопросов"),
        ("/teacher/questions", "Все вопросы"),
        ("/teacher/questions/new", "Новый вопрос"),
        ("/teacher/results", "Журнал попыток"),
        ("/teacher/export.csv", "Студент;Email"),
    ]:
        status, _, html = teacher.get(path)
        check(status == 200 and needle in html, f"страница {path}")

    # Конструктор: создание, редактирование, удаление
    _, _, html = teacher.get("/teacher/questions/new")
    token = csrf(html)
    marker = "Что проверяет smoke-тест?"
    data = {
        "csrf": token, "question_id": "", "topic": "Алгоритмы",
        "text": marker, "option_a": "Вариант A", "option_b": "Вариант B",
        "option_c": "Вариант C", "option_d": "Вариант D",
        "correct_option": "2", "explanation": "Проверка CRUD.",
    }
    status, url, html = teacher.post("/teacher/questions/save", data)
    check("/teacher/questions" in url and "Вопрос сохранён" in html, "создание вопроса")
    conn = sqlite3.connect(DB)
    qid = conn.execute("SELECT id FROM questions WHERE text=?", (marker,)).fetchone()[0]
    conn.close()
    status, _, html = teacher.get(f"/teacher/questions/{qid}/edit")
    check("Редактирование вопроса" in html, "открытие формы редактирования")
    token = csrf(html)
    data.update({"csrf": token, "question_id": str(qid), "text": marker + " (изменено)"})
    status, url, html = teacher.post("/teacher/questions/save", data)
    check("/teacher/questions" in url, "сохранение изменений вопроса")
    token = csrf(html)
    status, url, html = teacher.post(f"/teacher/questions/{qid}/delete", {"csrf": token})
    check("/teacher/questions" in url, "удаление вопроса")

    # Защита: студент не попадает к преподавателю
    status, url, html = client.get("/teacher")
    check("/student" in url, "студент не может открыть панель преподавателя")

    print("\nВсе smoke-проверки пройдены.")


if __name__ == "__main__":
    main()
