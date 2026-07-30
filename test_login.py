#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Мониторинг расписания врача Ковтик (specialist_id=1) в LuxEstetic MIS +
интерактивный календарь в Telegram.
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
POLL_INTERVAL = 90  # секунд между проверками расписания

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
    r"<b>(?P<name>[^<]+)</b>\s*\((?P<birth>[^,]*),\s*тел\.(?P<phone>[^,]*),\s*\)"
    r"(?:\s*,\s*карта\s*(?P<card>\d+))?"
    r".*?</td>\s*<td[^>]*>(?P<services>.*?)</td>\s*<td[^>]*>(?P<note>.*?)</td>\s*<td class='link_td'>"
    r".*?visitedit\.php\?specialist_id=\d+&date=[\d.]+&id=(?P<id>\d+)&patient_id=(?P<pid>\d+)",
    re.S,
)

TAG_RE = re.compile(r"<[^>]+>")


def clean_html_text(s: str) -> str:
    return TAG_RE.sub(" ", s or "").strip()


def fetch_appointments() -> dict:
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
                "phone": m.group("phone").strip(),
                "card": m.group("card") or "—",
                "note": note,
                "cancelled": cancelled,
            }
        elif is_vcl:
            vcl_count += 1
            if len(vcl_unmatched_samples) < 5:
                vcl_unmatched_samples.append(block[:800])

    log(f"Диагностика: строк class='vcl' (занятые слоты) всего {vcl_count}, "
        f"успешно распознано {len(appointments)}.")
    if vcl_unmatched_samples:
        log(f"Не распознано {len(vcl_unmatched_samples)} примеров занятых строк (покажу для разбора):")
        for i, s in enumerate(vcl_unmatched_samples):
            log(f"--- НЕРАСПОЗНАННЫЙ ОБРАЗЕЦ {i+1} ---")
            log(s)
            log("--- КОНЕЦ ОБРАЗЦА ---")

    return appointments


def load_state() -> dict:
    if os.path.isfile(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log(f"⚠️ Не удалось прочитать state.json: {e}")
    return {}


def save_state(state: dict):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def format_appt(a: dict) -> str:
    return f"{a['date']} {a['time']} — {a['name']} (тел. {a['phone']}, карта {a['card']})"


def parse_human_date(s: str):
    """dd.mm.yyyy -> date object, либо None если не смогли распарсить."""
    try:
        d, m, y = s.split(".")
        return date(int(y), int(m), int(d))
    except Exception:
        return None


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
        # компактный label: только число дня (+месяц мелко только 1 и 15 числа, чтобы не потеряться)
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


def run_check(first_run: bool):
    all_current = fetch_appointments()
    previous_raw = load_state()

    # Активные - это те, что реально показываются как актуальный приём
    # (без пометки "отмен..." в примечании).
    active_current = {rid: a for rid, a in all_current.items() if not a.get("cancelled")}
    cancelled_now = {rid: a for rid, a in all_current.items() if a.get("cancelled")}

    with data_lock:
        latest_appointments.clear()
        latest_appointments.update(active_current)
    appointments_ready.set()

    today = date.today()

    # Отбрасываем из "предыдущего" состояния записи, которые уже в прошлом -
    # они законно выпадают из окна date1=today..+30 при смене дня,
    # и это НЕ отмена записи, а естественное истечение даты.
    previous = {}
    for rid, a in previous_raw.items():
        d = parse_human_date(a["date"])
        if d is None or d >= today:
            previous[rid] = a

    new_ids = set(active_current) - set(previous)
    # физически пропавшие строки - но не те, что мы уже обработаем как "отменено по примечанию"
    removed_ids = set(previous) - set(active_current) - set(cancelled_now)
    # были активны раньше, сейчас помечены "отменено" в примечании
    cancelled_by_note_ids = set(previous) & set(cancelled_now)

    stale_count = len(previous_raw) - len(previous)
    if stale_count:
        log(f"Отброшено {stale_count} устаревших (прошедших) записей из старого состояния.")

    log(f"Проверка: активных сейчас {len(active_current)}, "
        f"новых {len(new_ids)}, пропавших {len(removed_ids)}, "
        f"отменено по примечанию {len(cancelled_by_note_ids)}")

    if not first_run:
        for rid in sorted(new_ids, key=lambda r: (active_current[r]["date"], active_current[r]["time"])):
            a = active_current[rid]
            send_telegram(f"🆕 Новая запись к Ковтик А.С.:\n{format_appt(a)}")
        for rid in sorted(removed_ids, key=lambda r: (previous[r]["date"], previous[r]["time"])):
            a = previous[rid]
            send_telegram(f"❌ Запись отменена/удалена у Ковтик А.С.:\n{format_appt(a)}")
        for rid in sorted(cancelled_by_note_ids, key=lambda r: (cancelled_now[r]["date"], cancelled_now[r]["time"])):
            a = cancelled_now[rid]
            note = a.get("note") or ""
            send_telegram(
                f"🚫 Запись отменена (по примечанию) у Ковтик А.С.:\n"
                f"{format_appt(a)}\nПримечание: {note}"
            )
    else:
        log(f"Первый запуск: сохраняю базовое состояние ({len(active_current)} активных записей) без уведомлений.")

    save_state(active_current)


def monitor_loop():
    if not login():
        log("❌ Логин не пройден, останавливаю мониторинг.")
        return

    log("✅ Логин пройден. Запускаю цикл мониторинга.")
    first_run = not os.path.isfile(STATE_PATH)

    while True:
        try:
            run_check(first_run)
            first_run = False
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
    # Первая загрузка расписания синхронно, чтобы календарь сразу был готов
    if login():
        try:
            run_check(first_run=not os.path.isfile(STATE_PATH))
        except Exception as e:
            log(f"⚠️ Ошибка первой загрузки: {e}")
    else:
        log("❌ Логин не пройден при первом запуске.")

    t1 = threading.Thread(target=monitor_loop_after_first, daemon=True)
    t2 = threading.Thread(target=telegram_loop, daemon=True)
    t1.start()
    t2.start()

    while True:
        time.sleep(3600)


def monitor_loop_after_first():
    # ждём POLL_INTERVAL перед следующей проверкой, т.к. первая уже сделана в main()
    time.sleep(POLL_INTERVAL)
    while True:
        try:
            run_check(first_run=False)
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


if __name__ == "__main__":
    main()
