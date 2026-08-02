#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Мониторинг расписания врача Ковтик (specialist_id=1) в LuxEstetic MIS +
интерактивный календарь в Telegram.

Файлы:
  credentials.txt  - строка 1: логин, строка 2: пароль (в МИС)
  telegram.txt     - строка 1: токен бота, строки 2+: chat_id получателей
Состояние: /app/data/state.json (переживает перезапуски).

Защита от ложных срабатываний:
  Запись считается по-настоящему пропавшей/отменённой только если она
  отсутствует ДВА раза подряд (т.е. на двух проверках подряд, между которыми
  POLL_INTERVAL секунд). Один разовый сбой сайта (например пустая страница
  из-за слетевшей сессии) не вызовет ложное уведомление "все записи отменены".
"""

import os
import re
import sys
import json
import time
import threading
import traceback
from datetime import date, timedelta

import requests

BASE_URL = "https://luxestetic.mis.aibolit.by"
LOGIN_URL = f"{BASE_URL}/index.php"
SPECIALIST_ID = 1  # Ковтик
DAYS_AHEAD = 30
POLL_INTERVAL = 300  # секунд между проверками расписания (5 минут)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RESULT_PATH = os.path.join(SCRIPT_DIR, "result.txt")
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)
STATE_PATH = os.path.join(DATA_DIR, "state.json")
OFFSET_PATH = os.path.join(DATA_DIR, "tg_offset.txt")

output_lines = []
log_lock = threading.Lock()


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with log_lock:
        output_lines.append(line)
        print(line, flush=True)
        with open(RESULT_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(output_lines[-500:]))


def read_two_lines(candidates):
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                lines = [line.rstrip("\n") for line in f.readlines()]
            if len(lines) >= 2 and lines[0] and lines[1]:
                return lines[0], lines[1], path
    return None, None, None


def read_telegram_config(candidates):
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                lines = [line.strip() for line in f.readlines() if line.strip()]
            if len(lines) >= 2:
                token = lines[0]
                chat_ids = lines[1:]
                return token, chat_ids, path
    return None, [], None


CRED_CANDIDATES = [
    os.path.join(SCRIPT_DIR, "credentials.txt"),
    "/app/credentials.txt",
    "credentials.txt",
]
TG_CANDIDATES = [
    os.path.join(SCRIPT_DIR, "telegram.txt"),
    "/app/telegram.txt",
    "telegram.txt",
]

USERNAME, PASSWORD, cred_path = read_two_lines(CRED_CANDIDATES)
TG_TOKEN, TG_CHAT_IDS, tg_path = read_telegram_config(TG_CANDIDATES)

if not USERNAME or not PASSWORD:
    log("❌ Не найден credentials.txt (логин/пароль).")
    sys.exit(1)

if not TG_TOKEN or not TG_CHAT_IDS:
    log("❌ Не найден telegram.txt (токен/chat_id). Бот работать не будет.")
    sys.exit(1)

log(f"✅ Учётные данные МИС из: {cred_path}")
log(f"✅ Telegram-конфиг из: {tg_path}, получателей: {len(TG_CHAT_IDS)}")

TG_CHAT_IDS_SET = set(str(c) for c in TG_CHAT_IDS)
TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"

data_lock = threading.Lock()
latest_appointments = {}
appointments_ready = threading.Event()

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
})


# ---------- Telegram API ----------

def tg_call(method: str, payload: dict, timeout: int = 20):
    try:
        resp = requests.post(f"{TG_API}/{method}", json=payload, timeout=timeout)
        if resp.status_code != 200:
            log(f"⚠️ Telegram {method} вернул {resp.status_code}: {resp.text[:300]}")
            return None
        return resp.json()
    except Exception as e:
        log(f"⚠️ Ошибка вызова Telegram {method}: {e}")
        return None


def send_telegram(text: str, reply_markup: dict = None, chat_id=None):
    targets = [chat_id] if chat_id is not None else TG_CHAT_IDS
    for cid in targets:
        payload = {"chat_id": cid, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        tg_call("sendMessage", payload)


def answer_callback(callback_query_id, text: str = None):
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    tg_call("answerCallbackQuery", payload)


# ---------- Логин и парсинг МИС ----------

def login() -> bool:
    session.get(LOGIN_URL, timeout=20)
    resp = session.post(
        LOGIN_URL,
        data={"user": USERNAME, "pass": PASSWORD},
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=windows-1251"},
        allow_redirects=True,
        timeout=20,
    )
    resp.encoding = "windows-1251"
    return 'name="pass"' not in resp.text


BOOK_RE = re.compile(
    r"onclick='regManipul\(\"(?P<date>[\d-]+)\",\"(?P<time>[\d:]+)\",1\).*?"
    r"<b>(?P<name>[^<]+)</b>\s*\((?P<birth>[^,]*),\s*(?:тел\.(?P<phone>[^,]*),\s*)?\)"
    r"(?:\s*,\s*карта\s*(?P<card>\d+))?"
    r".*?</td>\s*<td[^>]*>(?P<services>.*?)</td>\s*<td[^>]*>(?P<note>.*?)</td>\s*<td class='link_td'>"
    r".*?visitedit\.php\?specialist_id=\d+&date=[\d.]+&id=(?P<id>\d+)&patient_id=(?P<pid>\d+)",
    re.S,
)

TAG_RE = re.compile(r"<[^>]+>")


def clean_html_text(s: str) -> str:
    return TAG_RE.sub(" ", s or "").strip()


class FetchFailure(Exception):
    """Страница не отдала ожидаемых данных - вероятно сбой сайта/сессии.
    Такие проверки НЕ засчитываются в подтверждение отмены записей."""
    pass


def fetch_appointments() -> dict:
    """Возвращает {record_id: {date, time, name, phone, card, note, cancelled}}"""
    today = date.today()
    end = today + timedelta(days=DAYS_AHEAD)
    d1 = today.strftime("%d.%m.%Y")
    d2 = end.strftime("%d.%m.%Y")

    url = (f"{BASE_URL}/engine/visit.php?date1={d1}&date2={d2}"
           f"&viewmethod=&specialist_id_list=&specialization=0"
           f"&specialist_id={SPECIALIST_ID}&status=0")

    resp = session.get(url, timeout=30)
    resp.encoding = "windows-1251"
    html = resp.text

    # ---- Sanity-проверки: убеждаемся, что это реально страница расписания,
    # а не форма логина / ошибка / пустышка из-за сбоя сайта или сессии ----
    if resp.status_code != 200:
        raise FetchFailure(f"HTTP статус {resp.status_code}")
    if 'name="pass"' in html:
        raise FetchFailure("Сессия слетела - показана форма логина вместо расписания")
    if "Услуги (кол" not in html and 'id="base"' not in html:
        raise FetchFailure("На странице не найдена ожидаемая структура таблицы расписания")
    if len(html) < 5000:
        raise FetchFailure(f"Подозрительно короткая страница ({len(html)} симв.)")

    tr_blocks = re.findall(r"<tr[^>]*>.*?</tr>", html, re.S)

    appointments = {}
    vcl_count = 0
    vcl_unmatched_samples = []
    for block in tr_blocks:
        is_vcl = ("class='vcl'" in block or 'class="vcl"' in block
                  or "class='vopen'" in block or 'class="vopen"' in block)
        m = BOOK_RE.search(block)
        if m:
            if is_vcl:
                vcl_count += 1
            rid = m.group("id")
            try:
                y, mo, d = m.group("date").split("-")
                date_human = f"{d}.{mo}.{y}"
            except Exception:
                date_human = m.group("date")
            note = clean_html_text(m.group("note"))
            cancelled = "отмен" in note.lower()
            appointments[rid] = {
                "date": date_human,
                "time": m.group("time"),
                "name": m.group("name").strip(),
                "phone": (m.group("phone") or "—").strip(),
                "card": m.group("card") or "—",
                "note": note,
                "cancelled": cancelled,
            }
        elif is_vcl:
            vcl_count += 1
            if len(vcl_unmatched_samples) < 5:
                vcl_unmatched_samples.append(block[:800])

    log(f"Диагностика: строк занятых слотов всего {vcl_count}, "
        f"успешно распознано {len(appointments)}.")
    if vcl_unmatched_samples:
        log(f"Не распознано {len(vcl_unmatched_samples)} примеров занятых строк:")
        for i, s in enumerate(vcl_unmatched_samples):
            log(f"--- НЕРАСПОЗНАННЫЙ ОБРАЗЕЦ {i + 1} ---")
            log(s)
            log("--- КОНЕЦ ОБРАЗЦА ---")

    return appointments


def load_state() -> dict:
    """Возвращает {'active': {...}, 'pending': {...}}"""
    if os.path.isfile(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "active" in data:
                return {"active": data.get("active", {}), "pending": data.get("pending", {})}
            # старый формат (плоский словарь) - считаем всё активным
            return {"active": data, "pending": {}}
        except Exception as e:
            log(f"⚠️ Не удалось прочитать state.json: {e}")
    return {"active": {}, "pending": {}}


def save_state(active: dict, pending: dict):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"active": active, "pending": pending}, f, ensure_ascii=False, indent=2)


def format_appt(a: dict) -> str:
    return f"{a['date']} {a['time']} — {a['name']} (тел. {a['phone']}, карта {a['card']})"


def parse_human_date(s: str):
    try:
        d, m, y = s.split(".")
        return date(int(y), int(m), int(d))
    except Exception:
        return None


# ---------- Календарь ----------

def build_calendar_keyboard():
    with data_lock:
        appts = dict(latest_appointments)

    dates_with_appts = {}
    for a in appts.values():
        dates_with_appts.setdefault(a["date"], 0)
        dates_with_appts[a["date"]] += 1

    today = date.today()
    rows = []
    row = []
    for i in range(DAYS_AHEAD):
        d = today + timedelta(days=i)
        d_human = d.strftime("%d.%m.%Y")
        d_iso = d.strftime("%Y-%m-%d")
        count = dates_with_appts.get(d_human, 0)
        if d.day == 1 or i == 0:
            label_num = f"{d.day}/{d.month}"
        else:
            label_num = str(d.day)
        label = f"✅{label_num}" if count > 0 else label_num
        row.append({"text": label, "callback_data": f"cal:{d_iso}"})
        if len(row) == 6:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    return {"inline_keyboard": rows}


def day_details_text(d_iso: str) -> str:
    y, mo, d = d_iso.split("-")
    d_human = f"{d}.{mo}.{y}"

    with data_lock:
        appts = dict(latest_appointments)

    day_appts = [a for a in appts.values() if a["date"] == d_human]
    day_appts.sort(key=lambda a: a["time"])

    if not day_appts:
        return f"📅 {d_human}\n\nЗаписей нет, день свободен."

    lines = [f"📅 {d_human} — записей: {len(day_appts)}\n"]
    for a in day_appts:
        lines.append(f"🕒 {a['time']} — {a['name']} (тел. {a['phone']}, карта {a['card']})")
    return "\n".join(lines)


# ---------- Основная логика сравнения (с защитой от ложных отмен) ----------

def run_check(first_run: bool):
    all_current = fetch_appointments()
    active_current = {rid: a for rid, a in all_current.items() if not a.get("cancelled")}
    cancelled_now = {rid: a for rid, a in all_current.items() if a.get("cancelled")}

    state = load_state()
    today = date.today()

    def drop_stale(d):
        result = {}
        for rid, a in d.items():
            dd = parse_human_date(a["date"])
            if dd is None or dd >= today:
                result[rid] = a
        return result

    prev_active = drop_stale(state.get("active", {}))
    prev_pending = drop_stale(state.get("pending", {}))

    if first_run:
        with data_lock:
            latest_appointments.clear()
            latest_appointments.update(active_current)
        appointments_ready.set()
        log(f"Первый запуск: сохраняю базовое состояние ({len(active_current)} активных записей) без уведомлений.")
        save_state(active_current, {})
        return

    # Новые записи: появились сейчас, не были ни активны, ни "под подозрением"
    new_ids = set(active_current) - set(prev_active) - set(prev_pending)

    # Записи, которые пропали из выдачи сейчас (и не отмечены explicit-отменой)
    missing_now = set(prev_active) - set(active_current) - set(cancelled_now)

    # Уже были "под подозрением" на прошлой проверке и пропали снова -> подтверждённая отмена
    confirmed_removed_ids = set(prev_pending) & missing_now
    # Пропали первый раз - пока не уведомляем, только берём "под подозрение"
    newly_pending_ids = missing_now - set(prev_pending)

    # Явная отмена по примечанию (текст "отмен...") - подтверждаем сразу, без debounce
    cancelled_by_note_ids = (set(prev_active) | set(prev_pending)) & set(cancelled_now)

    # Собираем новое состояние
    final_active = dict(active_current)
    final_pending = {rid: prev_active[rid] for rid in newly_pending_ids}

    # Для отображения в календаре - показываем активные + те, что под подозрением
    # (чтобы одиночный сбой сайта не "стёр" записи из календаря раньше времени)
    display_appointments = dict(final_pending)
    display_appointments.update(final_active)

    with data_lock:
        latest_appointments.clear()
        latest_appointments.update(display_appointments)
    appointments_ready.set()

    if newly_pending_ids:
        log(f"⚠️ {len(newly_pending_ids)} записей пропали из выдачи впервые - "
            f"жду подтверждения на следующей проверке, уведомление пока НЕ шлю.")

    log(f"Проверка: активных {len(final_active)}, под подозрением {len(final_pending)}, "
        f"новых {len(new_ids)}, подтверждённо пропавших {len(confirmed_removed_ids)}, "
        f"отменено по примечанию {len(cancelled_by_note_ids)}")

    for rid in sorted(new_ids, key=lambda r: (active_current[r]["date"], active_current[r]["time"])):
        a = active_current[rid]
        send_telegram(f"🆕 Новая запись к Ковтик А.С.:\n{format_appt(a)}")

    for rid in sorted(confirmed_removed_ids, key=lambda r: (prev_pending[r]["date"], prev_pending[r]["time"])):
        a = prev_pending[rid]
        send_telegram(f"❌ Запись отменена/удалена у Ковтик А.С.:\n{format_appt(a)}")

    for rid in sorted(cancelled_by_note_ids, key=lambda r: (cancelled_now[r]["date"], cancelled_now[r]["time"])):
        a = cancelled_now[rid]
        note = a.get("note") or ""
        send_telegram(
            f"🚫 Запись отменена (по примечанию) у Ковтик А.С.:\n"
            f"{format_appt(a)}\nПримечание: {note}"
        )

    save_state(final_active, final_pending)


def monitor_loop_after_first():
    time.sleep(POLL_INTERVAL)
    while True:
        try:
            run_check(first_run=False)
        except FetchFailure as e:
            log(f"⚠️ Сбой при загрузке расписания (не в счёт отмен): {e}. "
                f"Состояние не меняю, пробую перелогиниться.")
            try:
                login()
            except Exception:
                pass
        except requests.exceptions.RequestException as e:
            log(f"⚠️ Сетевая ошибка: {e}. Перелогиниваюсь через 30 сек.")
            time.sleep(30)
            try:
                login()
            except Exception:
                pass
        except Exception as e:
            log(f"⚠️ Неожиданная ошибка в мониторинге: {e}")
            log(traceback.format_exc()[-1500:])
        time.sleep(POLL_INTERVAL)


# ---------- Обработка команд Telegram ----------

def load_offset():
    if os.path.isfile(OFFSET_PATH):
        try:
            with open(OFFSET_PATH, "r") as f:
                return int(f.read().strip())
        except Exception:
            return None
    return None


def save_offset(offset):
    with open(OFFSET_PATH, "w") as f:
        f.write(str(offset))


def telegram_loop():
    offset = load_offset()
    log(f"✅ Запускаю обработку команд Telegram (offset={offset}).")
    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset
            resp = requests.get(f"{TG_API}/getUpdates", params=params, timeout=35)
            if resp.status_code != 200:
                log(f"⚠️ getUpdates вернул {resp.status_code}")
                time.sleep(5)
                continue
            data = resp.json()
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                save_offset(offset)
                handle_update(update)
        except requests.exceptions.RequestException as e:
            log(f"⚠️ Сетевая ошибка в telegram_loop: {e}")
            time.sleep(10)
        except Exception as e:
            log(f"⚠️ Неожиданная ошибка в telegram_loop: {e}")
            log(traceback.format_exc()[-1500:])
            time.sleep(5)


def handle_update(update: dict):
    if "message" in update:
        msg = update["message"]
        chat_id = str(msg["chat"]["id"])
        text = (msg.get("text") or "").strip()
        if chat_id not in TG_CHAT_IDS_SET:
            return
        if text in ("/calendar", "/start", "/календарь"):
            if not appointments_ready.is_set():
                send_telegram("⏳ Ещё загружаю данные из МИС, попробуйте через несколько секунд...", chat_id=chat_id)
                return
            keyboard = build_calendar_keyboard()
            send_telegram(
                "📅 Расписание Ковтик А.С. на 30 дней.\n"
                "✅ — есть записи, число — свободно.",
                reply_markup=keyboard,
                chat_id=chat_id,
            )
        else:
            send_telegram("Команды: /calendar — показать календарь записей.", chat_id=chat_id)

    elif "callback_query" in update:
        cq = update["callback_query"]
        callback_id = cq["id"]
        data_str = cq.get("data", "")
        chat_id = str(cq["message"]["chat"]["id"])

        if chat_id not in TG_CHAT_IDS_SET:
            answer_callback(callback_id)
            return

        if data_str.startswith("cal:"):
            d_iso = data_str.split(":", 1)[1]
            text = day_details_text(d_iso)
            answer_callback(callback_id)
            send_telegram(text, chat_id=chat_id)
        else:
            answer_callback(callback_id)


def main():
    if login():
        try:
            state = load_state()
            first_run = not (state.get("active") or state.get("pending"))
            run_check(first_run=first_run)
        except FetchFailure as e:
            log(f"⚠️ Сбой при первой загрузке расписания: {e}. Первая проверка повторится в фоновом цикле.")
        except Exception as e:
            log(f"⚠️ Ошибка первой загрузки: {e}")
            log(traceback.format_exc()[-1500:])
    else:
        log("❌ Логин не пройден при первом запуске.")

    t1 = threading.Thread(target=monitor_loop_after_first, daemon=True)
    t2 = threading.Thread(target=telegram_loop, daemon=True)
    t1.start()
    t2.start()

    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
