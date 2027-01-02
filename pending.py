"""
Команды бота в Telegram: подсчёт заказов GGSel в статусе доставки «ожидает».

    /pending            — кнопки выбора периода (сегодня, вчера, 7/30 дней, всё время, календарь)
    /pending 01.12      — за один день
    /pending 01.12-05.12 (или 01.12.2026-05.12.2026, 7, 30, сегодня, вчера, все)
    /order 12345678     — статус одного заказа

Команды принимаются из группы заказов (TG_CHAT_ID) и в личке от участников этой группы.

У GGSel нет запроса «все продажи за период», поэтому бот сам ведёт журнал заказов с датами
(orders_log.json в STATE_DIR) и для каждого заказа из периода спрашивает у GGSel его статус.
Заказы, которые уже доставлены / подтверждены / возвращены, запоминаются и повторно не проверяются.

Переменные окружения (необязательные):
    REPORT_TZ_HOURS  - часовой пояс дат в отчёте, по умолчанию 4 (UTC+4: так кабинет GGSel показывает
                       даты в браузере продавца). 3 — Москва.
    GGSEL_CABINET_COOKIES - куки кабинета (см. ggsel_cabinet.py): /pending берёт статус «Доставка»
                       из кабинета. Без них подсчёт невозможен — обычный API статус не отдаёт.
    HISTORY_TOP      - сколько последних продаж запрашивать у GGSel при подсчёте (по умолчанию 500)
    PENDING_MAX      - максимум заказов, проверяемых за один подсчёт (по умолчанию 800)
"""

import calendar
import functools
import html
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests

print = functools.partial(print, flush=True)

STATE_DIR = os.getenv("STATE_DIR", ".").strip() or "."
LOG_FILE = os.path.join(STATE_DIR, "orders_log.json")
CACHE_FILE = os.path.join(STATE_DIR, "order_status.json")
TZ_HOURS = float(os.getenv("REPORT_TZ_HOURS", "4") or 4)
TZ = timezone(timedelta(hours=TZ_HOURS))
TZ_LABEL = "МСК" if TZ_HOURS == 3 else f"UTC{TZ_HOURS:+g}"
HISTORY_TOP = int(os.getenv("HISTORY_TOP", "500") or 500)
MAX_CHECK = int(os.getenv("PENDING_MAX", "800") or 800)
LOG_LIMIT = 20000
RULE_VERSION = 1           # поменять, если меняется правило статусов: кэш сбросится
REQUEST_PAUSE = 0.3        # пауза между запросами к GGSel при подсчёте, сек
BACKFILL_PAUSE = 1.0       # пауза при фоновой подгрузке старых заказов, сек
LIST_LIMIT = 30            # сколько заказов «ожидает» показывать списком

INVOICE_STATES = {1: "создан", 2: "отменён", 3: "оплачен", 4: "выполнен", 5: "возвращён"}
MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
          "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
COMMANDS_PENDING = ("pending", "ozhidaet", "ожидает", "ожидают", "wait")
COMMANDS_ORDER = ("order", "заказ")
COMMANDS_FRAGMENT = ("fragment", "фрагмент")
COMMANDS_STARS = ("stars", "звезды", "звёзды")
COMMANDS_EPIN = ("epin", "епин")
COMMANDS_PRODUCT = ("product", "карточка")
COMMANDS_CODE = ("code", "код")
COMMANDS_CHAT = ("chat", "чат")
COMMANDS_PUP = ("pup", "packetup")
COMMANDS_FNCHECK = ("fncheck", "keycheck")
COMMANDS_EPORDER = ("epinorder", "eporder")
COMMANDS_STOCK = ("stock", "запас")
COMMANDS_STOCKADD = ("stockadd", "взапас")
COMMANDS_STOCKDEL = ("stockdel",)
COMMANDS_TOSTOCK = ("tostock",)
COMMANDS_ADDKEY = ("addkey", "ключ", "key")
COMMANDS_PROMO = ("promo", "промо")
COMMANDS_CREW = ("crew", "крю", "отряд")
COMMANDS_CREWTEST = ("crewtest", "крютест")
COMMANDS_G2 = ("g2", "g2bulk")
COMMANDS_G2GAME = ("g2game",)
COMMANDS_BPA = ("bpa", "byprice")
COMMANDS_STATS = ("stats", "stat", "стат", "статистика")
COMMANDS_AUTO = ("auto", "авто")
COMMANDS_RETRY = ("retry", "повтор", "repeat")
COMMANDS_PREMIUM = ("premium", "премиум")
COMMANDS_CREWLOGIN = ("crewlogin", "relogin", "вход")
COMMANDS_EPICAGAIN = ("epicagain", "crewagain", "заново")
COMMANDS_STUCK = ("stuck", "невыданные")
COMMANDS_STARSCHECK = ("starscheck", "проверказвезд")
COMMANDS_OR = ("or", "openrouter")


def _mask_secrets(text):
    """Для вывода переписки в группу: почта, пароли, коды Epic и ключи не показываются целиком."""
    t = str(text or "")
    t = re.sub(r"\b[0-9a-fA-F]{32}\b", "[код Epic скрыт]", t)
    t = re.sub(r"([\w.+-]{1,2})[\w.+-]*@([\w-]+(?:\.[\w-]+)+)", r"\1***@\2", t)
    one = t.strip()
    # одно «слово» с цифрами и буквами/символами (пароль, ключ) — скрываем; номера заказов и обычные слова — нет
    if " " not in one and 6 <= len(one) <= 64 and "***@" not in one and not one.isdigit() \
            and re.search(r"\d", one) and re.search(r"[^\d]", one) and not one.startswith(("@", "http")):
        t = one[:2] + "•" * 6 + " [скрыто]"
    return t


def _chat_text(inv):
    """Что бот видит в чате заказа и в каком состоянии автовыдача — для разбора задержек."""
    import autodelivery
    rec = autodelivery._get_record(inv) or {}
    lines = [f"💬 Заказ {inv}"]
    if rec:
        fields = {k: rec.get(k) for k in ("status", "amount", "plan", "baseline_id", "seen_id", "reminders",
                                          "chat_fails", "error") if rec.get(k) not in (None, "", [])}
        lines.append("Автовыдача: " + ", ".join(f"{k}={v}" for k, v in fields.items()))
    else:
        lines.append("Автовыдача: заказа нет в журнале")
    fn = autodelivery._hooks.get("read_chat")
    msgs = fn(inv) if fn else None
    if msgs is None:
        err = (autodelivery._hooks.get("read_chat_error") or {}).get(str(inv), "нет функции чтения")
        lines.append(f"Чат: не прочитан — {err}")
        return "\n".join(lines)
    lines.append(f"Чат: {len(msgs)} сообщ." + (f", поля: {', '.join(sorted(msgs[0].keys()))}" if msgs else ""))
    for m in msgs[-6:]:
        who = "покупатель" if autodelivery._is_buyer(m) else "продавец/бот"
        text = _mask_secrets(str(m.get("message") or "")).replace("\n", " ")[:40]
        ready = " ✅«Готов»" if autodelivery._is_buyer(m) and autodelivery._READY_RE.search(text) else ""
        lines.append(f"• id {m.get('id')} · {who} (buyer={m.get('buyer')}, seller={m.get('seller')}) · {text}{ready}")
    return "\n".join(lines)


def _product_text(card_id):
    """Карточка GGSel: название, опции и варианты; для карточек с кодами — проверка номиналов в EpinBy."""
    import autodelivery
    fn = autodelivery._hooks.get("product_data")
    data = fn(card_id) if fn else None
    if not data:
        return f"❗ Карточку {card_id} не удалось прочитать через API GGSel."
    lines = [f"🗂 Карточка {card_id}: {data.get('name')}", f"Цена: {data.get('price')} {data.get('currency') or ''}"]
    for opt in data.get("options") or []:
        label = opt.get("label") or opt.get("name")
        variants = [str(v.get("text") or v.get("value")) for v in opt.get("variants") or []
                    if str(v.get("visible", 1)) != "0"]
        lines.append(f"• {label} ({opt.get('type')})" + (": " + " / ".join(variants) if variants else ""))
    if not data.get("options"):
        lines.append("Опций нет.")
    cfg = (autodelivery._config or {}).get("ggsel_products", {}).get(str(card_id))
    if cfg and cfg.get("kind") == "epinby_voucher":
        lines.append(autodelivery.voucher_card_check(str(card_id), cfg).strip())
    elif cfg:
        lines.append(f"Автовыдача: {cfg.get('title')} ({cfg.get('kind')})")
    else:
        lines.append("Автовыдача для этой карточки не настроена.")
    return "\n".join(lines)

_h = {}                    # функции из main.py
_file_lock = threading.Lock()
_busy = threading.Lock()   # одновременно идёт только один подсчёт
_cal_start = {}            # (chat_id, message_id) -> выбранная начальная дата
_member_cache = {}         # user_id -> (разрешено, время проверки)
_bot_username = ""
_backfill_left = 0
_history_top = None


# ---------------------------------------------------------------- журнал заказов

def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print("Команды: не удалось сохранить", os.path.basename(path), e)


def _load_log():
    data = _read_json(LOG_FILE, {})
    return data if isinstance(data, dict) else {}


def _save_log(log):
    if len(log) > LOG_LIMIT:
        items = sorted(log.items(), key=lambda kv: kv[1].get("added", 0))[-LOG_LIMIT:]
        log = dict(items)
    _write_json(LOG_FILE, log)


def record_sales(sales):
    """Запоминает заказы из списка продаж GGSel (номер, дата, товар). Вызывается из main.py."""
    try:
        changed = False
        with _file_lock:
            log = _load_log()
            for sale in sales or []:
                inv = str(sale.get("invoice_id") or sale.get("id") or sale.get("inv") or "")
                if not inv:
                    continue
                product = sale.get("product") or {}
                rec = log.get(inv) or {"added": time.time()}
                new = {
                    "d": sale.get("date") or rec.get("d"),
                    "n": product.get("name") or sale.get("name") or rec.get("n"),
                    "p": str(product.get("id") or sale.get("product_id") or rec.get("p") or ""),
                }
                if any(rec.get(k) != v for k, v in new.items()) or inv not in log:
                    rec.update(new)
                    log[inv] = rec
                    changed = True
            if changed:
                _save_log(log)
    except Exception as e:
        print("Команды: не удалось записать заказы в журнал:", _hide(e)[:200])


def _fill_log_fields(inv, **fields):
    """Дописывает в журнал только недостающие поля заказа."""
    with _file_lock:
        log = _load_log()
        rec = log.get(inv) or {"added": time.time()}
        for k, v in fields.items():
            if v and not rec.get(k):
                rec[k] = v
        log[inv] = rec
        _save_log(log)


def _num(value):
    try:
        value = float(str(value).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        return None
    return value if value == value else None


def store_infos(infos, failed=()):
    """Записывает в журнал суммы заказов из подробностей GGSel — для /stats.
    infos: {номер: подробности заказа}; failed: номера, по которым GGSel подробности не отдал."""
    if not infos and not failed:
        return
    try:
        with _file_lock:
            log = _load_log()
            for inv, info in (infos or {}).items():
                if not isinstance(info, dict):
                    continue
                inv = str(inv)
                rec = log.get(inv) or {"added": time.time()}
                rec.update(a=_num(info.get("amount")), pp=_num(info.get("profit")),
                           c=str(info.get("currency_type") or "RUB"), s=info.get("invoice_state"), ft=time.time())
                rec.pop("mf", None)
                for key, value in (("d", info.get("date_pay") or info.get("purchase_date")), ("n", info.get("name")),
                                   ("p", info.get("item_id") or info.get("product_id"))):
                    if value and not rec.get(key):
                        rec[key] = str(value)
                log[inv] = rec
            for inv in failed or ():
                rec = log.get(str(inv))
                if rec is not None:
                    rec["mf"] = int(rec.get("mf") or 0) + 1
            _save_log(log)
    except Exception as e:
        print("Команды: не удалось записать суммы заказов:", _hide(e)[:200])


def record_info(inv, info):
    """Суммы нового заказа — в журнал (вызывается из main.py)."""
    if info:
        store_infos({str(inv): info})


def _load_cache():
    data = _read_json(CACHE_FILE, {})
    if not isinstance(data, dict) or data.get("v") != RULE_VERSION:
        return {"v": RULE_VERSION, "orders": {}}
    data.setdefault("orders", {})
    return data


def _cache_final(results):
    """results: {inv: raw}. Сохраняет только окончательные статусы."""
    if not results:
        return
    with _file_lock:
        cache = _load_cache()
        for inv, raw in results.items():
            cache["orders"][inv] = raw
        if len(cache["orders"]) > LOG_LIMIT:
            items = sorted(cache["orders"].items(), key=lambda kv: kv[1].get("t", 0))[-LOG_LIMIT:]
            cache["orders"] = dict(items)
        _write_json(CACHE_FILE, cache)


# ---------------------------------------------------------------- статус заказа

def _raw_status(info):
    ucs = info.get("unique_code_state")
    ucs = ucs if isinstance(ucs, dict) else {}
    return {
        "s": info.get("invoice_state"),
        "u": {k: ucs.get(k) for k in ("state", "date_delivery", "date_confirmed", "date_refuted")},
        "t": time.time(),
    }


def classify(raw):
    """Статус доставки заказа по данным GGSel.
    pending   — оплачен, но не отмечен доставленным («ожидает»)
    delivered — доставлен, ждёт подтверждения покупателя
    confirmed — покупатель подтвердил получение
    completed — выполнен
    refuted   — покупатель оспорил получение
    refunded / cancelled / unpaid
    """
    try:
        state = int(raw.get("s"))
    except (TypeError, ValueError):
        state = None
    u = raw.get("u") or {}
    if state == 2:
        return "cancelled"
    if state == 5:
        return "refunded"
    if state == 1:
        return "unpaid"
    if u.get("date_refuted"):
        return "refuted"
    if u.get("date_confirmed"):
        return "confirmed"
    if u.get("date_delivery"):
        return "delivered"
    if state == 4:
        return "completed"
    return "pending"


FINAL = {"delivered", "confirmed", "completed", "refunded", "cancelled"}
STATUS_NAMES = {
    "pending": "ожидает", "delivered": "доставлен", "confirmed": "подтверждён",
    "completed": "выполнен", "refuted": "оспорен покупателем", "refunded": "возврат",
    "cancelled": "отменён", "unpaid": "не оплачен",
}


# ---------------------------------------------------------------- даты

def parse_dt(value):
    """Дата из GGSel -> datetime без пояса в часовом поясе отчёта. None, если не разобрать."""
    s = str(value or "").strip()
    if not s:
        return None
    t = re.sub(r"\.\d+", "", s.replace("Z", "+00:00"))
    dt = None
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M",
                    "%d/%m/%Y %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(TZ).replace(tzinfo=None)
    return dt


def _today():
    return datetime.now(TZ).date()


def _d(day):
    return day.strftime("%d.%m")


def period_label(start, end):
    if start is None and end is None:
        return "всё время"
    today = _today()
    if start == end:
        if start == today:
            return f"сегодня ({_d(start)})"
        if start == today - timedelta(days=1):
            return f"вчера ({_d(start)})"
        return start.strftime("%d.%m.%Y") if start.year != today.year else _d(start)
    fmt = "%d.%m.%Y" if start.year != today.year or end.year != today.year else "%d.%m"
    return f"{start.strftime(fmt)}–{end.strftime(fmt)}"


def preset_period(key):
    today = _today()
    if key == "today":
        return today, today
    if key == "yday":
        y = today - timedelta(days=1)
        return y, y
    if key.isdigit():
        return today - timedelta(days=int(key) - 1), today
    if key == "all":
        return None, None
    raise ValueError(key)


def _parse_day(text, today):
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", text.strip())
    if not m:
        raise ValueError(text)
    day, month = int(m.group(1)), int(m.group(2))
    if m.group(3):
        year = int(m.group(3))
        year += 2000 if year < 100 else 0
        return date(year, month, day)
    result = date(today.year, month, day)
    if result > today:                       # 31.12 в январе — это прошлый год
        result = date(today.year - 1, month, day)
    return result


def parse_period(args):
    """Текст после команды -> (start, end). Пустой текст -> None (показать кнопки)."""
    a = (args or "").strip().lower()
    if not a:
        return None
    today = _today()
    words = {"сегодня": "today", "today": "today", "вчера": "yday", "yesterday": "yday",
             "все": "all", "всё": "all", "all": "all", "неделя": "7", "месяц": "30"}
    if a in words:
        return preset_period(words[a])
    if a.isdigit() and 1 <= int(a) <= 366:
        return preset_period(a)
    parts = [p for p in re.split(r"\s*(?:—|–|\.\.|\s-\s|\s+по\s+|\s+)\s*", a) if p and p not in ("с", "по")]
    if len(parts) == 1 and parts[0].count("-") == 1 and "." in parts[0]:
        parts = parts[0].split("-")
    if len(parts) == 1:
        d1 = _parse_day(parts[0], today)
        return d1, d1
    if len(parts) == 2:
        d1, d2 = _parse_day(parts[0], today), _parse_day(parts[1], today)
        return (d1, d2) if d1 <= d2 else (d2, d1)
    raise ValueError(args)


# ---------------------------------------------------------------- Telegram

def _hide(text):
    fn = _h.get("hide")
    return fn(str(text)) if fn else str(text)


def tg(method, **payload):
    r = requests.post(f"https://api.telegram.org/bot{_h['tg_token']}/{method}", json=payload, timeout=30)
    try:
        data = r.json()
    except Exception:
        data = {}
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {r.status_code} {str(data.get('description') or r.text)[:200]}")
    return data.get("result")


def _send(chat_id, text, markup=None, reply_to=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        return tg("sendMessage", **payload)
    except Exception as e:
        print("Команды:", _hide(e)[:300])
        return None


def _edit(chat_id, message_id, text, markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text,
               "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    try:
        tg("editMessageText", **payload)
        return True
    except Exception as e:
        if "not modified" not in str(e):
            print("Команды:", _hide(e)[:300])
        return False


def _btn(text, data):
    return {"text": text, "callback_data": data}


def period_menu():
    return {"inline_keyboard": [
        [_btn("Сегодня", "pd:p:today"), _btn("Вчера", "pd:p:yday")],
        [_btn("7 дней", "pd:p:7"), _btn("30 дней", "pd:p:30")],
        [_btn("Всё время", "pd:p:all")],
        [_btn("📅 Выбрать даты в календаре", f"pd:cal:{_today().strftime('%Y%m')}")],
    ]}


def calendar_markup(year, month, start=None):
    today = _today()
    prev_m = (date(year, month, 1) - timedelta(days=1)).strftime("%Y%m")
    next_first = date(year + (month == 12), month % 12 + 1, 1)
    rows = [[
        _btn("◀️", f"pd:cal:{prev_m}"),
        _btn(f"{MONTHS[month - 1]} {year}", "pd:noop"),
        _btn("▶️", f"pd:cal:{next_first.strftime('%Y%m')}") if next_first <= today else _btn(" ", "pd:noop"),
    ], [_btn(w, "pd:noop") for w in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")]]
    for week in calendar.Calendar(firstweekday=0).monthdayscalendar(year, month):
        row = []
        for day in week:
            if not day:
                row.append(_btn(" ", "pd:noop"))
                continue
            d = date(year, month, day)
            if d > today:
                row.append(_btn("·", "pd:noop"))
            elif start and d == start:
                row.append(_btn(f"[{day}]", f"pd:d:{d.strftime('%Y%m%d')}"))
            else:
                row.append(_btn(str(day), f"pd:d:{d.strftime('%Y%m%d')}"))
        rows.append(row)
    bottom = []
    if start:
        bottom.append(_btn(f"Только {_d(start)}", f"pd:r:{start.strftime('%Y%m%d')}:{start.strftime('%Y%m%d')}"))
    bottom.append(_btn("↩️ Назад", "pd:menu"))
    rows.append(bottom)
    return {"inline_keyboard": rows}


def _report_markup(start, end, preset=None):
    if preset:
        again = f"pd:p:{preset}"
    else:
        again = f"pd:r:{start.strftime('%Y%m%d')}:{end.strftime('%Y%m%d')}"
    return {"inline_keyboard": [[_btn("🔄 Обновить", again), _btn("📅 Другой период", "pd:menu")]]}


# ---------------------------------------------------------------- доступ

def _allowed(chat, user):
    if str(chat.get("id")) == str(_h["chat_id"]):
        return True
    if chat.get("type") != "private" or not user:
        return False
    uid = user.get("id")
    cached = _member_cache.get(uid)
    if cached and time.time() - cached[1] < 600:
        return cached[0]
    ok = False
    try:
        member = tg("getChatMember", chat_id=_h["chat_id"], user_id=uid)
        status = member.get("status")
        ok = status in ("creator", "administrator", "member") or (status == "restricted" and member.get("is_member"))
    except Exception as e:
        print("Команды: не удалось проверить участника группы:", _hide(e)[:200])
    _member_cache[uid] = (ok, time.time())
    return ok


# ---------------------------------------------------------------- подсчёт

def _fetch_history():
    """Последние продажи из GGSel в журнал (большой top, если GGSel разрешает)."""
    global _history_top
    tops = [_history_top] if _history_top else [HISTORY_TOP, 100]
    for top in tops:
        try:
            sales = _h["get_last_sales"](top)
            record_sales(sales)
            _history_top = top
            return
        except Exception as e:
            print(f"Команды: продажи (top={top}) не получены:", _hide(e)[:200])
    _history_top = None


def _money(value, currency):
    fn = _h.get("money")
    return fn(value, currency) if fn else f"{value} {currency or ''}".strip()


def count_pending(start, end, progress=None):
    """Считает заказы за период. Возвращает словарь с итогами."""
    _fetch_history()
    log = _load_log()
    cache = _load_cache()["orders"]
    in_range, earliest, undated = [], None, 0
    for inv, rec in log.items():
        dt = parse_dt(rec.get("d"))
        if dt is None:
            undated += 1
            continue
        if earliest is None or dt < earliest:
            earliest = dt
        if (start is None or dt.date() >= start) and (end is None or dt.date() <= end):
            in_range.append((dt, inv, rec))
    in_range.sort()
    skipped = 0
    to_check = [x for x in in_range if x[1] not in cache]
    if len(to_check) > MAX_CHECK:
        skipped = len(to_check) - MAX_CHECK
        keep = {inv for _, inv, _ in to_check[-MAX_CHECK:]}
        in_range = [x for x in in_range if x[1] in cache or x[1] in keep]
        to_check = to_check[-MAX_CHECK:]

    counts, pending, failed, final_new, infos = {}, [], [], {}, {}
    checked = 0
    errors_in_row = 0
    for dt, inv, rec in in_range:
        raw = cache.get(inv)
        info = None
        if raw is None:
            checked += 1
            if progress:
                progress(checked, len(to_check))
            info = _h["get_order_info"](inv)
            time.sleep(REQUEST_PAUSE)
            if info is None:
                failed.append(inv)
                errors_in_row += 1
                if errors_in_row >= 5:
                    time.sleep(5)
                if errors_in_row >= 25:
                    raise RuntimeError("GGSel не отдаёт подробности заказов, попробуйте позже")
                continue
            errors_in_row = 0
            infos[inv] = info                # суммы заказа — для /stats
            if len(infos) >= 50:
                store_infos(infos)
                infos = {}
            raw = _raw_status(info)
            if classify(raw) in FINAL:
                final_new[inv] = raw
            if len(final_new) >= 50:
                _cache_final(final_new)
                final_new = {}
        status = classify(raw)
        counts[status] = counts.get(status, 0) + 1
        if status in ("pending", "refuted"):
            pending.append({
                "inv": inv, "dt": dt, "status": status,
                "name": rec.get("n") or (info or {}).get("name") or "Товар",
                "amount": (info or {}).get("amount"), "currency": (info or {}).get("currency_type"),
            })
    _cache_final(final_new)
    store_infos(infos)
    return {"counts": counts, "pending": pending, "failed": failed, "total": len(in_range),
            "earliest": earliest, "skipped": skipped, "undated": undated}


def count_pending_cabinet(start, end, progress=None):
    """Подсчёт по кабинету GGSel: там есть настоящий статус доставки (Ожидает / Авто / Доставлен)."""
    import ggsel_cabinet as cab
    since = datetime.combine(start, datetime.min.time()) if start else None
    counts, pend, total, earliest = {}, [], 0, None
    for order in cab.iter_orders(since, parse_dt, progress):
        dt = cab.order_date(order, parse_dt)
        if dt is None:
            continue
        if earliest is None or dt < earliest:
            earliest = dt
        if (start and dt.date() < start) or (end and dt.date() > end):
            continue
        total += 1
        status = str(order.get("status") or "").lower()
        delivery = str(order.get("delivery_status") or "").lower()
        if status in cab.NOT_PAID:
            key = "refunded" if status in ("refunded", "returned") else (
                "unpaid" if status in ("created", "new", "unpaid") else "cancelled")
        else:
            key = {"pending": "pending", "auto": "auto", "shipped": "delivered"}.get(delivery, delivery or "other")
        counts[key] = counts.get(key, 0) + 1
        if key == "pending":
            pend.append({"inv": str(order.get("number") or order.get("id")), "dt": dt, "status": "pending",
                         "name": order.get("offer_title") or "Товар",
                         "amount": order.get("full_amount") or order.get("amount"),
                         "currency": order.get("currency")})
    pend.sort(key=lambda p: p["dt"])
    return {"counts": counts, "pending": pend, "failed": [], "total": total, "earliest": earliest,
            "skipped": 0, "undated": 0, "cabinet": True}


def format_report(start, end, res):
    limit = LIST_LIMIT
    while True:
        text = _format_report(start, end, res, limit)
        if len(text) <= 4000 or limit <= 5:
            return text[:4090]
        limit -= 5


def _format_report(start, end, res, list_limit):
    pend = [p for p in res["pending"] if p["status"] == "pending"]
    refuted = [p for p in res["pending"] if p["status"] == "refuted"]
    label = period_label(start, end)
    lines = []
    if pend:
        lines.append(f"⏳ <b>Ожидают доставки: {len(pend)}</b>")
    else:
        lines.append("✅ <b>Заказов в статусе «ожидает» нет</b>")
    lines.append(f"Период: {html.escape(label)} ({TZ_LABEL})")

    def row(p):
        name = str(p["name"])
        name = name if len(name) <= 45 else name[:44] + "…"
        s = f"• <code>{p['inv']}</code> · {p['dt'].strftime('%d.%m %H:%M')} · {html.escape(name)}"
        if p.get("amount") is not None:
            s += f" · {html.escape(_money(p['amount'], p.get('currency')))}"
        return s

    if pend:
        lines.append("")
        lines.extend(row(p) for p in pend[:list_limit])
        if len(pend) > list_limit:
            lines.append(f"…и ещё {len(pend) - list_limit}")
        sums = {}
        for p in pend:
            if p.get("amount") is not None:
                try:
                    cur = p.get("currency") or ""
                    sums[cur] = sums.get(cur, 0) + float(p["amount"])
                except (TypeError, ValueError):
                    pass
        if sums:
            total = ", ".join(_money(round(v, 2), c) for c, v in sums.items())
            lines.append(f"Сумма: {html.escape(total)}")
    if refuted:
        lines.append("")
        lines.append(f"⚠️ <b>Покупатель оспорил получение: {len(refuted)}</b>")
        lines.extend(row(p) for p in refuted[:10])

    c = res["counts"]
    parts = []
    for key, name in (("auto", "авто"), ("delivered", "доставлено"), ("confirmed", "подтверждено"),
                      ("completed", "выполнено"), ("refunded", "возвратов"),
                      ("cancelled", "отменено"), ("unpaid", "не оплачено"), ("other", "другие")):
        if c.get(key):
            parts.append(f"{name} {c[key]}")
    lines.append("")
    lines.append(f"Всего заказов за период: {res['total']}" + (f" — {', '.join(parts)}" if parts else ""))
    if res["failed"]:
        shown = ", ".join(res["failed"][:5]) + (" …" if len(res["failed"]) > 5 else "")
        lines.append(f"❗ Не удалось проверить: {len(res['failed'])} ({shown})")
    if res["skipped"]:
        lines.append(f"ℹ️ Слишком много заказов: самые старые {res['skipped']} не проверены, выберите период короче.")
    earliest = res["earliest"]
    if res.get("cabinet"):
        if earliest and start is not None and earliest.date() > start:
            lines.append(f"ℹ️ Кабинет отдал заказы только с {earliest.strftime('%d.%m.%Y')}.")
        lines.append("<i>Статусы — из кабинета GGSel, как в колонке «Доставка».</i>")
        return "\n".join(lines)
    if earliest and (start is None or earliest.date() > start):
        lines.append(f"ℹ️ Бот знает заказы с {earliest.strftime('%d.%m.%Y')}, более ранние не учтены.")
    if _backfill_left:
        lines.append(f"ℹ️ Подгружаю старые заказы (осталось {_backfill_left}), итог может быть неполным.")
    return "\n".join(lines)


def _run_count(chat_id, message_id, start, end, preset=None):
    if not _busy.acquire(blocking=False):
        _send(chat_id, "⏳ Уже считаю, подождите пару минут.")
        return
    label = period_label(start, end)
    text = f"⏳ Считаю заказы «ожидает» за {html.escape(label)}…"
    if message_id:
        _edit(chat_id, message_id, text)
    else:
        msg = _send(chat_id, text)
        message_id = msg and msg.get("message_id")

    def work():
        import ggsel_cabinet
        try:
            last = [0.0]

            def progress(done, total):
                if message_id and time.time() - last[0] > 3:
                    last[0] = time.time()
                    _edit(chat_id, message_id, f"{text}\nПроверяю заказы в GGSel: {done} из {total}")

            def progress_cab(page, seen):
                if message_id and time.time() - last[0] > 3:
                    last[0] = time.time()
                    _edit(chat_id, message_id, f"{text}\nЗагружаю заказы из кабинета: {seen}")

            if ggsel_cabinet.configured():
                res = count_pending_cabinet(start, end, progress_cab)
            else:
                # без кабинета API GGSel не видит статус «Доставка» — честно говорим об этом
                msg_text = ("❗ Чтобы считать «Ожидает» как в кабинете, нужен доступ к кабинету: "
                            "добавьте в Railway переменную GGSEL_CABINET_COOKIES (cookie запроса orders "
                            "из DevTools кабинета). Обычный API GGSel статус доставки не отдаёт.")
                if not (message_id and _edit(chat_id, message_id, msg_text)):
                    _send(chat_id, msg_text)
                return
            report = format_report(start, end, res)
            markup = _report_markup(start, end, preset) if (preset or start) else _report_markup(start, end, "all")
            if not (message_id and _edit(chat_id, message_id, report, markup)):
                _send(chat_id, report, markup)
        except Exception as e:
            print("Команды: подсчёт не удался:", _hide(e)[:300])
            err = f"❗ Не удалось посчитать: {html.escape(_hide(e)[:200])}"
            if not (message_id and _edit(chat_id, message_id, err, period_menu())):
                _send(chat_id, err)
        finally:
            _busy.release()

    threading.Thread(target=work, daemon=True).start()


def _order_raw_text(inv, info):
    """Все поля ответа GGSel по заказу, кроме данных покупателя и опций (для сверки статусов)."""
    hidden = {"buyer_info", "query_string"}
    lines = [f"🔎 <b>Заказ {html.escape(inv)} — все поля GGSel</b>"]
    for key in sorted(info):
        if key in hidden:
            lines.append(f"{html.escape(key)}: (скрыто)")
            continue
        value = json.dumps(info[key], ensure_ascii=False, default=str)
        lines.append(f"{html.escape(key)}: {html.escape(value[:300])}")
    return "\n".join(lines)[:4000]


def _order_text(inv, raw_mode=False):
    info = _h["get_order_info"](inv)
    if info is None:
        return f"❗ Заказ {html.escape(inv)}: GGSel не отдал подробности (проверьте номер)."
    if raw_mode:
        return _order_raw_text(inv, info)
    cab_line = None
    try:
        import ggsel_cabinet
        if ggsel_cabinet.configured():
            order = ggsel_cabinet.find_order(inv)
            if order:
                ds = str(order.get("delivery_status") or "")
                cab_line = f"Доставка (кабинет): <b>{html.escape(ggsel_cabinet.DELIVERY_NAMES.get(ds, ds or '—'))}</b>"
            else:
                cab_line = "Доставка (кабинет): заказ не найден поиском"
    except Exception as e:
        cab_line = f"Доставка (кабинет): не получено — {html.escape(_hide(e)[:120])}"
    raw = _raw_status(info)
    rec = _load_log().get(inv) or {}
    u = raw["u"]
    try:
        state = int(raw["s"])
    except (TypeError, ValueError):
        state = raw["s"]
    name = rec.get("n") or info.get("name") or "—"
    lines = [
        f"📦 <b>Заказ {html.escape(inv)}</b>",
        f"Товар: {html.escape(str(name))}",
        cab_line or f"Статус доставки: <b>{STATUS_NAMES.get(classify(raw), classify(raw))}</b>",
        f"Счёт: {html.escape(str(INVOICE_STATES.get(state, state)))}",
        f"Дата: {html.escape(str(rec.get('d') or info.get('date_pay') or info.get('purchase_date') or '—'))}",
    ]
    if info.get("amount") is not None:
        lines.append(f"Сумма: {html.escape(_money(info['amount'], info.get('currency_type')))}")
    for key, title in (("date_delivery", "Доставлен"), ("date_confirmed", "Подтверждён"),
                       ("date_refuted", "Оспорен")):
        if u.get(key):
            lines.append(f"{title}: {html.escape(str(u[key]))}")
    ucs = info.get("unique_code_state")
    ucs = ucs if isinstance(ucs, dict) else {}
    debug = (f"invoice_state={raw['s']}, code_state={u.get('state')}, "
             f"date_check={ucs.get('date_check')}, date_delivery={ucs.get('date_delivery')}, "
             f"lock_state={info.get('lock_state')}, day_lock={info.get('day_lock')}, "
             f"item_id={info.get('item_id')}, ucs={'есть' if info.get('unique_code_state') is not None else 'нет'}")
    lines.append(f"<i>GGSel: {html.escape(debug)}</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------- обработка сообщений

HELP = (
    "<b>Команды</b>\n"
    "/pending — заказы GGSel в статусе «ожидает» (выбор периода кнопками)\n"
    "/pending 05.12 — за один день\n"
    "/pending 01.12-05.12 — за период\n"
    "/pending 7 — за последние 7 дней\n"
    "/order 12345678 — статус одного заказа\n"
    "/auto 12345678 — запустить автовыдачу по заказу, если она не запустилась (повторно не выдаёт)\n"
    "/stuck — невыданные заказы автовыдачи за сутки и причина (/stuck 48 — за 48 ч)\n"
    "/stuck fix — то же и повторная выдача звёзд через Fragment, где это безопасно\n"
    "/or — кошелёк OpenRouter (адрес и баланс); /or <ссылка Coinbase> — проверить ссылку; /or test <ссылка> — пройти всё до оплаты (ничего не платит); /or retry <заказ> — повторить оплату, если деньги не уходили\n"
    "/starscheck — невыданные заказы звёзд: уходила ли оплата и есть ли покупка в истории Fragment (ничего не покупает)\n"
    "/starscheck fix — сверить оплаченные заказы с историей Fragment сейчас и написать покупателям «готово» (ничего не покупает)\n"
    "/stats — статистика продаж: выбор товара и периода (3 дня, неделя, 2 недели, месяц) кнопками\n"
    "/stats 105391677 7 — товар по номеру карточки за 7 дней; /stats crew — поиск по названию; "
    "/stats все 30 — все товары за месяц\n"
    "/crewlogin 12345678 — Fortnite: сайт просит повторный вход в Epic — попросить покупателя и продолжить тот же заказ\n"
    "/epicagain 12345678 — Fortnite: активация сорвалась из-за сайта — проверить ключ, попросить у покупателя новый код и активировать тот же ключ заново\n"
    "/premium 12345678 @username — подарить Telegram Premium по заказу на присланный покупателем ник\n"
    "/retry 12345678 — повторить заказ, где поставщик отказал (не хватило баланса, нет товара), если ничего не куплено\n"
    "/crewtest — проверить активацию Crew через чат (с текстом страницы Epic — шаг с ником, без покупки)\n"
    "/stats вчера, /stats сегодня, /stats 105391677 27.12 — за одни сутки (00:00–24:00 по Ижевску), по часам\n"
    "/fragment — проверить Fragment: кошелёк, баланс, вход\n"
    "/fragment @username 50 — тест покупки звёзд без оплаты (счёт создаётся, но не оплачивается)\n"
    "/stars 12345678 — выдать звёзды по заказу через Fragment, если автовыдача не прошла (с оплатой!)\n"
    "/epin playstation turkey — поиск товаров в каталоге EpinBy (коды и пополнения), без покупки\n"
    "/product 105388305 — карточка GGSel: опции, варианты и проверка автовыдачи\n"
    "/code 12345678 — выдать код (PSN и т.п.), не дожидаясь «Готов»; если код уже куплен, но не распознан — дослать его\n"
    "/chat 12345678 — что бот видит в чате заказа и статус автовыдачи\n"
    "/crew 12345678 — выдать набор Fortnite Crew по заказу с любой карточки: бот купит ключ в PacketUP и отправит "
    "покупателю инструкцию (/crew 12345678 2 — два ключа). Нет в наличии — бот пробует снова до часа; "
    "/crew 12345678 стоп — остановить\n"
    "/pup fortnite crew — поиск в каталоге PacketUP HUB, без покупки\n"
    "/g2 playstation turkey — поиск кодов в G2Bulk (запасной поставщик PSN и App Store), без покупки\n"
    "/g2game petit_planet_un 812345678 — что G2Bulk требует для игры (поля, серверы) и на каком сервере игрок\n"
    "/bpa crew — товары ByPrice (bypriceactivate.pro): цена, наличие, какой берёт бот для Crew; баланс\n"
    "/fncheck FNCREW-XXXX-XXXX-XXXX — статус ключа на bypriceactivate.pro (зачислен или нет)\n"
    "/epinorder 145018 — заказ EpinBy: статус и что бот видит в поле с кодом\n"
    "/stock — запас кодов: купленные, но не отправленные (новые заказы берут код отсюда)\n"
    "/tostock 12345678 — переложить в запас коды заказа, которые покупателю не ушли\n"
    "/addkey 12345678 или /addkey VB800-XXXX-XXXX — ключ Fortnite в запас: по номеру заказа (GGSel или ByPrice) или сам ключ; «!» в конце — ключ отправлялся покупателю, но деньги вернули\n"
    "/stockadd psn 2000 XXXX-XXXX-XXXX — добавить код в запас вручную (группа psn или appstore, номинал, код)\n"
    "/stockdel ABCD — убрать код из запаса (код или последние 4 символа)\n"
    "/promo — промокоды за отзывы 5⭐: как работают и последние выданные\n"
    "/promo 12345678 — создать промокод и отправить покупателю этого заказа вручную"
)


def _bpa_text(args):
    """/bpa [слово]: товары ByPrice (bypriceactivate.pro) с ценой и наличием, баланс. Ничего не покупает."""
    import byprice
    import autodelivery
    if not byprice.configured():
        return "ByPrice не подключён: в Railway нет BPA_API_KEY (токен stk_…)."
    lines = [byprice.status_line() or "ByPrice"]
    items = byprice.products(fresh=True)
    word = args.strip().lower()
    shown = [it for it in items if not word or word in f"{it.get('display_name')} {it.get('product_key')}".lower()]
    for it in shown[:40]:
        stock = (f"в наличии {it.get('available_quantity')}" if it.get("availability") == "in_stock"
                 else str(it.get("availability")))
        lines.append(f"• {it.get('display_name')} — {(byprice.price(it) or 0):.2f} USDT, {stock} "
                     f"[{it.get('product_key')}]" + ("" if it.get("active") is not False else " (выключен)"))
    if not shown:
        lines.append("Подходящих товаров нет" + (f" по слову «{word}»" if word else ""))
    crew = (autodelivery._config or {}).get("ggsel_products", {}).get(autodelivery.CREW_CARD)
    if crew and (crew.get("bpa_match") or crew.get("bpa_product_key")):
        item, err = autodelivery._bpa_pick(crew, 1)
        lines.append("Для Crew бот берёт: " + (f"«{item.get('display_name')}»" if item else err))
    return "\n".join(lines)


def _g2game_text(args):
    """/g2game игра [UID]: что G2Bulk требует для игры (поля, серверы) и где находит игрока. Ничего не покупает."""
    import g2bulk
    import autodelivery
    parts = args.split()
    if not parts:
        return ("Пример: /g2game petit_planet_un 812345678 — поля и серверы игры G2Bulk, поиск игрока по UID "
                "(UID может быть и выдуманным: по ответам G2Bulk видно, какие названия серверов он понимает)")
    game, uid = parts[0], (parts[1] if len(parts) > 1 else None)
    lines = [f"🎮 G2Bulk: {game}"]
    try:
        flds, notes = g2bulk.fields_info(game)
        lines.append(f"Поля: {', '.join(flds) or '—'}" + (f"\nПодсказка: {notes}" if notes else ""))
    except Exception as e:
        lines.append(f"Поля: ошибка {str(e)[:150]}")
    code, raw = g2bulk.servers_raw(game)
    lines.append(f"Серверы (ответ {code}): {str(raw)[:600]}")
    try:
        cat = g2bulk.catalogue(game, fresh=True)
        lines.append("Каталог: " + ", ".join(f"{i.get('name')} ${float(i.get('amount') or 0):.2f}" for i in cat[:20]))
    except Exception as e:
        lines.append(f"Каталог: ошибка {str(e)[:150]}")
    if uid:
        cands = []
        for k, p in (autodelivery._config or {}).get("ggsel_products", {}).items():
            if isinstance(p, dict) and p.get("game") == game and (p.get("server_candidates") or p.get("server_from_uid")):
                cands = autodelivery._server_candidates(p, uid) or sorted(set((p.get("server_from_uid") or {}).values()))
                break
        try:
            srv = list(g2bulk.servers(game))
        except Exception:
            srv = []
        lines.append(f"Поиск игрока {uid} (ответ G2Bulk как есть — по нему видно, какие названия серверов он понимает):")
        for s in [None] + (srv or cands):
            code, raw = g2bulk.check_player_raw(game, uid, s)
            lines.append(f"• {s or 'без сервера'}: [{code}] {str(raw)[:160]}")
    return "\n".join(lines)


def _stock_command(cmd, args):
    """/stock, /tostock, /stockadd, /stockdel — запас купленных, но не отправленных кодов."""
    import autodelivery
    if cmd in COMMANDS_STOCK:
        return autodelivery.stock_summary()
    if cmd in COMMANDS_STOCKDEL:
        return autodelivery.stock_del(args.strip().split()[0] if args.strip() else "")
    if cmd in COMMANDS_ADDKEY:
        return autodelivery.add_key(args)
    if cmd in COMMANDS_TOSTOCK:
        invs = re.findall(r"\d{5,}", args)[:5]
        if not invs:
            return "Напишите номер заказа GGSel: /tostock 12345678"
        force = "!" in args or "force" in args.lower()
        return "\n\n".join(autodelivery.stock_from_order(inv, force)[1] for inv in invs)
    # /stockadd [группа] <номинал> <код> [код ...]
    parts = args.split()
    keys = sorted({autodelivery._stock_key(p) for k, p in (autodelivery._config or {}).get("ggsel_products", {}).items()
                   if not k.startswith("_") and p.get("kind") == "epinby_voucher"})
    skey = keys[0] if len(keys) == 1 else None
    if parts and not parts[0].isdigit():
        word = parts.pop(0).lower()
        # «psn_us», «psnus», «psn us», «psn сша», «appstore»: точное имя, имя без «_», регион вторым словом
        alias = {"сша": "us", "usa": "us", "америка": "us", "турция": "tr", "turkey": "tr", "индия": "in",
                 "india": "in", "россия": "ru", "рф": "ru", "russia": "ru"}
        if parts and not parts[0].isdigit():
            word = word + "_" + alias.get(parts[0].lower(), parts[0].lower())
            parts.pop(0)
        flat = word.replace("_", "")
        found = ([k for k in keys if k.lower() == word] or [k for k in keys if k.lower().replace("_", "") == flat]
                 or [k for k in keys if k.lower().startswith(word)])
        skey = found[0] if len(found) == 1 else None
        if not skey:
            what = "Уточните группу" if len(found) > 1 else f"Не знаю группу «{word}»"
            return f"{what}. Группы кодов: {', '.join(found or keys)}"
    if not skey or len(parts) < 2 or not parts[0].isdigit():
        if len(keys) > 1:
            return ("Укажите группу, номинал и код: " + ", ".join(f"/stockadd {k} 500 КОД" for k in keys)
                    + f"\nГруппы кодов: {', '.join(keys)}")
        return "Пример: /stockadd 2000 XXXX-XXXX-XXXX — номинал и код (можно несколько кодов одного номинала)"
    value, out = int(parts[0]), []
    for code in parts[1:]:
        ok, text = autodelivery.stock_add(skey, value, code, src="вручную")
        out.append(("✅ " if ok else "❌ ") + text)
    return "📦 Запас кодов:\n" + "\n".join(out)


def _fragment_command(chat_id, args, reply_to):
    """Проверка Fragment из группы. Ничего не оплачивает."""
    import autodelivery
    import fragment_stars

    def send(text):
        _send(chat_id, html.escape(text), reply_to=reply_to)

    if not fragment_stars.configured():
        send("⭐ Fragment не подключён — не хватает: " + ", ".join(fragment_stars.missing()))
        return
    parts = args.split()
    if not parts:
        send("⏳ Проверяю Fragment…")
        send(fragment_stars.startup_report(autodelivery.DRY_RUN) or "Fragment не настроен")
        return
    username = autodelivery.parse_username(parts[0])
    amount = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 50
    if not username or not 50 <= amount <= 1_000_000:
        send("Пример: /fragment @username 50 (от 50 звёзд)")
        return
    send(f"⏳ Тест без оплаты: {amount} ⭐ → {username}…")
    q = fragment_stars.quote(username, amount)
    if not q.get("ok"):
        send(f"❌ Тест Fragment не прошёл: {q.get('error')}")
        return
    cost = q.get("to_pay") or q.get("gram")
    lines = [f"✅ Тест Fragment прошёл: {amount} ⭐ → {username}",
             "Получатель найден, счёт на Fragment создан (не оплачен, истечёт сам).",
             f"К оплате: {cost:.4f} GRAM" if cost is not None else "К оплате: ?"]
    if q.get("usd") is not None:
        lines[-1] += f" ≈ ${q['usd']}"
    epin = autodelivery._epinby_stars_price(amount)
    if epin is not None:
        lines.append(f"EpinBy за то же: ${epin}")
    lines.append(f"Баланс кошелька: {q.get('gram_balance', 0):.2f} GRAM")
    if q.get("short"):
        lines.append(f"⚠️ Не хватит денег: {q['short']}")
    mode = autodelivery.DRY_RUN or fragment_stars.DRY_RUN
    lines.append("Режим: 🧪 тест (FRAGMENT_DRY_RUN=1)" if mode else "Режим: 🟢 боевой (этот тест ничего не оплачивал)")
    send("\n".join(lines))


def _handle_message(msg):
    if time.time() - msg.get("date", 0) > 600:      # старые команды после простоя не выполняем
        return
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    head, _, args = text.partition(" ")
    cmd, _, mention = head[1:].partition("@")
    if mention and _bot_username and mention.lower() != _bot_username.lower():
        return
    cmd = cmd.lower()
    chat, user = msg.get("chat") or {}, msg.get("from")
    known = (cmd in COMMANDS_PENDING or cmd in COMMANDS_ORDER or cmd in COMMANDS_FRAGMENT
             or cmd in COMMANDS_STARS or cmd in COMMANDS_EPIN or cmd in COMMANDS_PRODUCT
             or cmd in COMMANDS_CODE or cmd in COMMANDS_CHAT or cmd in COMMANDS_PUP or cmd in COMMANDS_FNCHECK
             or cmd in COMMANDS_EPORDER or cmd in COMMANDS_STOCK or cmd in COMMANDS_STOCKADD
             or cmd in COMMANDS_STOCKDEL or cmd in COMMANDS_TOSTOCK or cmd in COMMANDS_ADDKEY or cmd in COMMANDS_PROMO or cmd in COMMANDS_CREW
             or cmd in COMMANDS_G2 or cmd in COMMANDS_G2GAME or cmd in COMMANDS_BPA
             or cmd in COMMANDS_STATS or cmd in COMMANDS_CREWTEST or cmd in COMMANDS_AUTO or cmd in COMMANDS_RETRY or cmd in COMMANDS_PREMIUM or cmd in COMMANDS_CREWLOGIN or cmd in COMMANDS_EPICAGAIN or cmd in COMMANDS_STUCK or cmd in COMMANDS_STARSCHECK or cmd in COMMANDS_OR
             or cmd in ("start", "help"))
    if not known:
        return
    if not _allowed(chat, user):
        if chat.get("type") == "private":
            _send(chat["id"], "Нет доступа: команды доступны только участникам группы заказов.")
        return
    chat_id = chat["id"]
    if cmd in ("start", "help"):
        _send(chat_id, HELP)
        return
    if cmd in COMMANDS_CREWTEST:
        def crewtest():
            import autodelivery
            try:
                _send(chat_id, html.escape(autodelivery.crew_test(args)))
            except Exception as e:
                _send(chat_id, f"❗ Проверка не удалась: {html.escape(_hide(e)[:200])}")
        threading.Thread(target=crewtest, daemon=True).start()
        if "authorizationcode" in (args or "").lower() or re.search(r"\b[0-9a-f]{32}\b", args or "", re.I):
            try:   # в сообщении код Epic (доступ к аккаунту) — убираем его из группы
                tg("deleteMessage", chat_id=chat_id, message_id=msg.get("message_id"))
            except Exception:
                pass
        return
    if cmd in COMMANDS_STATS:
        import stats
        threading.Thread(target=stats.handle_command, args=(chat_id, args, msg.get("message_id")),
                         daemon=True).start()
        return
    if cmd in COMMANDS_ORDER:
        invs = re.findall(r"\d{5,}", args)[:5]   # можно несколько номеров через пробел
        if not invs:
            _send(chat_id, "Напишите номер заказа: /order 12345678", reply_to=msg.get("message_id"))
            return
        raw_mode = bool(re.search(r"\b(raw|все|full)\b", args.lower()))
        for inv in invs:
            _send(chat_id, _order_text(inv, raw_mode), reply_to=msg.get("message_id"))
        return
    if cmd in COMMANDS_EPORDER:
        oid = re.sub(r"\D", "", args)
        if not oid:
            _send(chat_id, "Напишите номер заказа EpinBy: /epinorder 145018", reply_to=msg.get("message_id"))
            return

        def work_ep():
            import autodelivery
            try:
                data = autodelivery.epinby_get(f"/order/{oid}") or {}
                codes = autodelivery._voucher_codes(data)
                text = (f"🧾 EpinBy #{oid}: статус {data.get('status')}, {data.get('product_name') or ''}\n"
                        f"Бот видит коды: {', '.join(codes) if codes else 'нет'}\n"
                        f"Поля с кодом: {autodelivery._voucher_raw(data)}")
            except Exception as e:
                text = f"❌ /epinorder: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_ep, daemon=True).start()
        return
    if cmd in COMMANDS_PROMO:
        def work_promo():
            import review_promo
            try:
                invs = re.findall(r"\d{5,}", args)[:5]
                text = "\n".join(review_promo.force(inv) for inv in invs) if invs else review_promo.status()
            except Exception as e:
                text = f"❌ /promo: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_promo, daemon=True).start()
        return
    if (cmd in COMMANDS_STOCK or cmd in COMMANDS_STOCKADD or cmd in COMMANDS_STOCKDEL or cmd in COMMANDS_TOSTOCK
            or cmd in COMMANDS_ADDKEY):
        def work_stock():
            import autodelivery
            try:
                text = _stock_command(cmd, args)
            except Exception as e:
                text = f"❌ /{cmd}: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_stock, daemon=True).start()
        return
    if cmd in COMMANDS_FNCHECK:
        key = args.strip().split()[0] if args.strip() else ""
        if not key:
            _send(chat_id, "Напишите ключ: /fncheck FNCREW-XXXX-XXXX-XXXX", reply_to=msg.get("message_id"))
            return

        def work_fn():
            import bypriceactivate
            try:
                r = bypriceactivate.check_key(key)
                if r.get("ok") and r.get("parsed") is False:
                    text = (f"🔑 {key}: ❓ не удалось прочитать статус — сайт bypriceactivate.pro, похоже, "
                            f"поменял страницу. Проверьте ключ вручную на сайте (раздел «Проверка кода»).\n"
                            f"Текст страницы: {r.get('snippet') or '—'}")
                elif r.get("ok"):
                    text = (f"🔑 {key}: {'✅ зачислено' if r.get('done') else '⏳ ещё не зачислено'}\n"
                            f"Статус на сайте: {r.get('snippet') or '—'}"
                            + (f"\nНик игрока: {r['nick']}" if r.get("nick") else "")
                            + f"\n(поле формы: {r.get('field')})")
                else:
                    text = f"❌ Не удалось проверить {key}: {r.get('error')}"
            except Exception as e:
                text = f"❌ /fncheck: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_fn, daemon=True).start()
        return
    if cmd in COMMANDS_BPA:
        def work_bpa():
            try:
                text = _bpa_text(args)
            except Exception as e:
                text = f"❌ /bpa: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_bpa, daemon=True).start()
        return
    if cmd in COMMANDS_G2GAME:
        def work_g2game():
            try:
                text = _g2game_text(args)
            except Exception as e:
                text = f"❌ /g2game: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_g2game, daemon=True).start()
        return
    if cmd in COMMANDS_G2:
        def work_g2():
            import g2bulk
            try:
                text = g2bulk.search_products(args)
            except Exception as e:
                text = f"❌ /g2: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_g2, daemon=True).start()
        return
    if cmd in COMMANDS_PUP:
        def work_pup():
            import packetup
            try:
                text = packetup.search(args)
            except Exception as e:
                text = f"❌ /pup: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_pup, daemon=True).start()
        return
    if cmd in COMMANDS_CHAT:
        inv = re.sub(r"\D", "", args)
        if not inv:
            _send(chat_id, "Напишите номер заказа: /chat 12345678", reply_to=msg.get("message_id"))
            return

        def work_chat():
            try:
                text = _chat_text(inv)
            except Exception as e:
                text = f"❌ /chat: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_chat, daemon=True).start()
        return
    if cmd in COMMANDS_CODE:
        inv = re.sub(r"\D", "", args)
        if not inv:
            _send(chat_id, "Напишите номер заказа: /code 12345678", reply_to=msg.get("message_id"))
            return
        import autodelivery
        try:
            text = autodelivery.confirm_voucher(inv, "менеджер скомандовал /code")
        except Exception as e:
            text = f"❌ /code: ошибка {_hide(e)[:200]}"
        _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        return
    if cmd in COMMANDS_PRODUCT:
        card = re.sub(r"\D", "", args)
        if not card:
            _send(chat_id, "Напишите номер карточки: /product 105388305", reply_to=msg.get("message_id"))
            return

        def work_product():
            try:
                text = _product_text(card)
            except Exception as e:
                text = f"❌ /product: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_product, daemon=True).start()
        return
    if cmd in COMMANDS_EPIN:
        def work_epin():
            import autodelivery
            try:
                text = autodelivery.epinby_search(args)
            except Exception as e:
                text = f"❌ /epin: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text)[:4000], reply_to=msg.get("message_id"))
        threading.Thread(target=work_epin, daemon=True).start()
        return
    if cmd in COMMANDS_CREW:
        m = re.search(r"\d{5,}", args)
        if not m:
            _send(chat_id, "Напишите номер заказа: /crew 12345678 (или /crew 12345678 2 — два ключа)",
                  reply_to=msg.get("message_id"))
            return
        inv = m.group(0)
        rest = args[:m.start()] + " " + args[m.end():]
        q = re.search(r"(?<!\d)([1-9])(?!\d)", rest)
        force = bool(re.search(r"!|\b(да|force|точно)\b", rest.lower()))

        stop = bool(re.search(r"\b(стоп|stop|отмена|cancel)\b", rest.lower()))

        def work_crew():
            import autodelivery
            try:
                if stop:
                    _send(chat_id, html.escape(autodelivery.crew_stop(inv)), reply_to=msg.get("message_id"))
                    return
                info = _h["get_order_info"](inv)
                text = autodelivery.crew_manual(inv, info, int(q.group(1)) if q else None, force=force)
            except Exception as e:
                text = f"❌ /crew: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_crew, daemon=True).start()
        return
    if cmd in COMMANDS_OR:
        def work_or():
            import autodelivery
            try:
                text = autodelivery.openrouter_check(args.strip())
            except Exception as e:
                text = f"❌ /or: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_or, daemon=True).start()
        return
    if cmd in COMMANDS_STARSCHECK:
        def work_sc():
            import autodelivery
            m = re.search(r"\d+", args)
            try:
                if "fix" in args.lower() or "закрыть" in args.lower():
                    text = autodelivery.frag_watch_once(report=True)
                else:
                    text = autodelivery.stars_check(min(int(m.group(0)), 168) if m else 24)
            except Exception as e:
                text = f"❌ /starscheck: ошибка {_hide(e)[:200]}"
            for i in range(0, len(text), 3800):
                _send(chat_id, html.escape(text[i:i + 3800]), reply_to=msg.get("message_id"))
        threading.Thread(target=work_sc, daemon=True).start()
        return
    if cmd in COMMANDS_STUCK:
        def work_stuck():
            import autodelivery
            a = args.lower()
            hours = int(re.search(r"\d+", a).group(0)) if re.search(r"\d+", a) else 24
            try:
                text = autodelivery.stuck_report(min(hours, 168), fix=("fix" in a or "выдать" in a))
            except Exception as e:
                text = f"❌ /stuck: ошибка {_hide(e)[:200]}"
            for i in range(0, len(text), 3800):
                _send(chat_id, html.escape(text[i:i + 3800]), reply_to=msg.get("message_id"))
        threading.Thread(target=work_stuck, daemon=True).start()
        return
    if cmd in COMMANDS_EPICAGAIN:
        def work_again():
            import autodelivery
            m = re.search(r"\d{5,}", args or "")
            try:
                text = autodelivery.epic_again(m.group(0)) if m else "Напишите номер заказа: /epicagain 12345678"
            except Exception as e:
                text = f"❌ /epicagain: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_again, daemon=True).start()
        return
    if cmd in COMMANDS_CREWLOGIN:
        def work_relogin():
            import autodelivery
            m = re.search(r"\d{5,}", args or "")
            try:
                text = autodelivery.crew_relogin(m.group(0)) if m else "Напишите номер заказа: /crewlogin 12345678"
            except Exception as e:
                text = f"❌ /crewlogin: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_relogin, daemon=True).start()
        return
    if cmd in COMMANDS_PREMIUM:
        def work_premium():
            import autodelivery
            m = re.search(r"\d{5,}", args or "")
            rest = (args[:m.start()] + " " + args[m.end():]) if m else ""
            mm = re.search(r"(?<![\w@])(3|6|12)(?!\w)", rest)
            name = re.sub(r"(?<![\w@])(3|6|12)(?:\s*мес\w*)?(?!\w)", " ", rest).strip()
            try:
                text = (autodelivery.premium_for_order(m.group(0), name, int(mm.group(1)) if mm else None) if m
                        else "Напишите: /premium 12345678 @username (можно срок: 3, 6 или 12)")
            except Exception as e:
                text = f"❌ /premium: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_premium, daemon=True).start()
        return
    if cmd in COMMANDS_AUTO or cmd in COMMANDS_RETRY:
        def work_auto():
            try:
                if not _h.get("run_auto"):
                    text = "команда не настроена"
                elif cmd in COMMANDS_RETRY:
                    text = _h["run_auto"](args, retry=True)
                else:
                    text = _h["run_auto"](args)
            except Exception as e:
                text = f"❌ /auto: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_auto, daemon=True).start()
        return
    if cmd in COMMANDS_STARS:
        inv = re.sub(r"\D", "", args)
        if not inv:
            _send(chat_id, "Напишите номер заказа: /stars 12345678", reply_to=msg.get("message_id"))
            return

        def work_stars():
            import autodelivery
            try:
                text = autodelivery.retry_stars(inv)
            except Exception as e:
                text = f"❌ /stars: ошибка {_hide(e)[:200]}"
            _send(chat_id, html.escape(text), reply_to=msg.get("message_id"))
        threading.Thread(target=work_stars, daemon=True).start()
        return
    if cmd in COMMANDS_FRAGMENT:
        def work():
            try:
                _fragment_command(chat_id, args, msg.get("message_id"))
            except Exception as e:
                _send(chat_id, html.escape(f"❌ /fragment: ошибка {_hide(e)[:200]}"))
        threading.Thread(target=work, daemon=True).start()
        return
    try:
        period = parse_period(args)
    except Exception:
        _send(chat_id, "Не понял даты. Примеры:\n/pending 05.12\n/pending 01.12-05.12\n/pending 7",
              reply_to=msg.get("message_id"))
        return
    if period is None:
        _send(chat_id, "За какой период посчитать заказы в статусе «ожидает»?", period_menu())
        return
    _run_count(chat_id, None, period[0], period[1])


def _handle_callback(cb):
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    try:
        tg("answerCallbackQuery", callback_query_id=cb["id"])
    except Exception:
        pass
    if not (data.startswith("pd:") or data.startswith("st:")) or not chat:
        return
    if not _allowed(chat, cb.get("from")):
        return
    chat_id, mid = chat["id"], msg.get("message_id")
    parts = data.split(":")
    if data.startswith("st:"):
        import stats
        threading.Thread(target=stats.handle_callback, args=(chat_id, mid, parts), daemon=True).start()
        return
    kind = parts[1] if len(parts) > 1 else ""
    if kind == "noop":
        return
    if kind == "menu":
        _cal_start.pop((chat_id, mid), None)
        _edit(chat_id, mid, "За какой период посчитать заказы в статусе «ожидает»?", period_menu())
    elif kind == "p":
        start, end = preset_period(parts[2])
        _run_count(chat_id, mid, start, end, preset=parts[2])
    elif kind == "cal":
        ym = parts[2]
        start = _cal_start.get((chat_id, mid))
        hint = (f"Начало: <b>{_d(start)}</b>. Теперь выберите конечную дату." if start
                else "Выберите <b>начальную</b> дату периода.")
        _edit(chat_id, mid, hint, calendar_markup(int(ym[:4]), int(ym[4:6]), start))
    elif kind == "d":
        day = datetime.strptime(parts[2], "%Y%m%d").date()
        start = _cal_start.get((chat_id, mid))
        if start is None:
            _cal_start[(chat_id, mid)] = day
            _edit(chat_id, mid, f"Начало: <b>{_d(day)}</b>. Теперь выберите конечную дату.",
                  calendar_markup(day.year, day.month, day))
        else:
            _cal_start.pop((chat_id, mid), None)
            start, end = (start, day) if start <= day else (day, start)
            _run_count(chat_id, mid, start, end)
    elif kind == "r":
        _cal_start.pop((chat_id, mid), None)
        start = datetime.strptime(parts[2], "%Y%m%d").date()
        end = datetime.strptime(parts[3], "%Y%m%d").date()
        _run_count(chat_id, mid, start, end)


def _poll_loop():
    global _bot_username
    try:
        hook = tg("getWebhookInfo")
        if hook.get("url"):
            print("Команды: у бота настроен вебхук, команды выключены.")
            _h["notify"]("⚠️ Команды бота заказов выключены: у этого токена настроен вебхук другим сервисом.")
            return
    except Exception as e:
        print("Команды:", _hide(e)[:200])
    try:
        _bot_username = tg("getMe").get("username") or ""
    except Exception as e:
        print("Команды:", _hide(e)[:200])
    try:
        cmds = [{"command": "pending", "description": "Заказы в статусе «ожидает» за период"},
                {"command": "order", "description": "Статус заказа по номеру"},
                {"command": "stats", "description": "Статистика продаж товара за 3 дня, неделю, 2 недели, месяц"},
                {"command": "fragment", "description": "Проверка Fragment (звёзды), без оплаты"},
                {"command": "stars", "description": "Выдать звёзды по заказу через Fragment (с оплатой)"},
                {"command": "epin", "description": "Поиск в каталоге EpinBy, без покупки"},
                {"command": "product", "description": "Карточка GGSel: опции и проверка автовыдачи"},
                {"command": "code", "description": "Выдать код, не дожидаясь «Готов» покупателя"},
                {"command": "stock", "description": "Запас купленных, но не отправленных кодов"},
                {"command": "addkey", "description": "Ключ Fortnite в запас: номер заказа или сам ключ"},
                {"command": "promo", "description": "Промокоды за отзывы 5⭐"}]
        tg("setMyCommands", commands=cmds)
    except Exception as e:
        print("Команды:", _hide(e)[:200])
    print(f"Команды: жду команды в Telegram (@{_bot_username}).")

    offset, conflict_since, delay = None, None, 5
    while True:
        try:
            payload = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            r = requests.post(f"https://api.telegram.org/bot{_h['tg_token']}/getUpdates",
                              json=payload, timeout=65)
            if r.status_code == 409:
                # бывает пару секунд при перезапуске на Railway; если дольше — токен занят другим ботом
                conflict_since = conflict_since or time.time()
                if time.time() - conflict_since > 300:
                    print("Команды: токен бота уже принимает команды в другой программе, выключаю команды.")
                    _h["notify"]("⚠️ Команды бота заказов (/pending) выключены: этот токен бота уже "
                                 "получает сообщения в другой программе.")
                    return
                time.sleep(15)
                continue
            conflict_since = None
            data = r.json()
            if not data.get("ok"):
                print("Команды: getUpdates:", _hide(str(data))[:200])
                time.sleep(delay)
                delay = min(delay * 2, 300)
                continue
            delay = 5
            for upd in data.get("result") or []:
                offset = upd["update_id"] + 1
                try:
                    if "callback_query" in upd:
                        _handle_callback(upd["callback_query"])
                    elif "message" in upd:
                        _handle_message(upd["message"])
                except Exception as e:
                    print("Команды: ошибка обработки:", _hide(e)[:300])
        except Exception as e:
            print("Команды: нет связи с Telegram:", _hide(e)[:200])
            time.sleep(delay)
            delay = min(delay * 2, 300)


# ---------------------------------------------------------------- старые заказы

def _backfill(seen_ids):
    """Один раз подгружает даты заказов, о которых бот уже уведомлял, но которых нет в журнале."""
    global _backfill_left
    log = _load_log()
    todo = [str(i) for i in seen_ids if str(i) and str(i) not in log]
    if not todo:
        return
    _backfill_left = len(todo)
    print(f"Команды: подгружаю даты {len(todo)} старых заказов.")
    final = {}
    for inv in reversed(todo):          # сначала свежие
        info = _h["get_order_info"](inv)
        _backfill_left -= 1
        if info is not None:
            raw = _raw_status(info)
            when = info.get("date_pay") or info.get("purchase_date")
            _fill_log_fields(inv, d=when, n=info.get("name"), p=str(info.get("item_id") or ""))
            store_infos({inv: info})    # суммы заказа — для /stats
            if classify(raw) in FINAL:
                final[inv] = raw
            if len(final) >= 50:
                _cache_final(final)
                final = {}
        time.sleep(BACKFILL_PAUSE)
    _cache_final(final)
    _backfill_left = 0
    print("Команды: старые заказы подгружены.")


# ---------------------------------------------------------------- запуск

def setup(tg_token, chat_id, get_last_sales, get_order_info, notify, hide, money=None, seen_ids=None,
          run_auto=None):
    """Вызывается из main.py: запускает приём команд в отдельном потоке."""
    _h.update(tg_token=tg_token, chat_id=chat_id, get_last_sales=get_last_sales,
              get_order_info=get_order_info, notify=notify, hide=hide, money=money, run_auto=run_auto)
    threading.Thread(target=_poll_loop, daemon=True).start()
    if seen_ids:
        threading.Thread(target=_backfill, args=(list(seen_ids),), daemon=True).start()
