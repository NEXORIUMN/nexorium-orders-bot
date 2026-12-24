"""
Сообщение покупателю после выполнения заказа — для отдельных карточек (products.json → thank_you).

Как работает:
  * Автовыдача: вместо обычного «Ваш заказ готов!» уходит этот текст.
  * Ручная выдача: бот раз в минуту смотрит статус заказов этих карточек у GGSel
    и, как только заказ отмечен доставленным / подтверждён / выполнен, отправляет текст.
  * Каждому заказу — один раз (журнал thanks_sent.json в STATE_DIR).
  * Берутся только заказы, сделанные после включения функции, — старым покупателям не пишем.
  * Возврат или отмена — не пишем.

Настройка в products.json:
    "thank_you": {"enabled": true, "cards": ["102610137", ...], "text": [строки], "until": "2027-01-15"}
    until — необязательно: после этой даты (МСК) сообщение больше не отправляется.
"""

import functools
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

print = functools.partial(print, flush=True)

STATE_DIR = os.getenv("STATE_DIR", ".").strip() or "."
STATE_FILE = os.path.join(STATE_DIR, "thanks_sent.json")
MSK = timezone(timedelta(hours=3))
CHECK_EVERY = 60           # секунд между проходами
FRESH_AGE = 86400          # заказы моложе суток проверяем раз в минуту
FRESH_EVERY = 60
OLD_EVERY = 1800           # старше — раз в 30 минут
REQUEST_PAUSE = 2.0        # пауза между запросами к GGSel
MAX_PER_PASS = 8           # не больше 8 запросов за проход — основной бот важнее
MAX_AGE = 14 * 86400       # заказы старше — больше не проверяем
DONE = {"delivered", "confirmed", "completed"}
DEAD = {"refunded", "cancelled"}

_lock = threading.Lock()
_last_check = {}           # заказ -> когда последний раз спрашивали статус
_ctx = {"config": {}, "send_chat": None, "get_order_info": None, "load_log": None,
        "status_of": None, "hide": str, "started": False}


def _read():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write(data):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print("Благодарность: журнал не сохранён:", e)


def _cfg():
    return _ctx["config"] or {}


def active():
    cfg = _cfg()
    if cfg.get("enabled", True) is False or not cfg.get("cards") or not cfg.get("text"):
        return False
    until = str(cfg.get("until") or "").strip()
    if until:
        try:
            end = datetime.strptime(until, "%Y-%m-%d").replace(tzinfo=MSK) + timedelta(days=1)
            if datetime.now(MSK) >= end:
                return False
        except ValueError:
            pass
    return True


def is_card(product_id):
    return str(product_id or "") in {str(c) for c in _cfg().get("cards") or []}


def text(product_id=None):
    t = _cfg().get("text") or ""
    lines = list(t) if isinstance(t, list) else str(t).split("\n")
    # свои строки для отдельных карточек (например, ссылка на В-баксы только покупателям Fortnite)
    for ex in _cfg().get("extra") or []:
        if str(product_id or "") not in {str(c) for c in ex.get("cards") or []}:
            continue
        add = ex.get("text") or []
        add = list(add) if isinstance(add, list) else [str(add)]
        pos = next((i + 1 for i, ln in enumerate(lines) if ex.get("after") and str(ln).startswith(ex["after"])), len(lines))
        lines[pos:pos] = add
    return "\n".join(lines)


def _since():
    with _lock:
        data = _read()
        if not data.get("_since"):
            data["_since"] = time.time()
            _write(data)
        return float(data["_since"])


def already(inv):
    with _lock:
        return str(inv) in _read()


def mark(inv, **fields):
    with _lock:
        data = _read()
        data[str(inv)] = dict(fields, ts=time.time())
        _write(data)


def done_text(invoice_id, product_id):
    """
    Для автовыдачи, вместо «Ваш заказ готов!»:
      None — обычный текст; строка — этот текст; "" — уже отправлено, второй раз не писать.
    """
    if not (active() and is_card(product_id)):
        return None
    if already(invoice_id):
        return ""
    return text(product_id)


def _check_once():
    if not active():
        return
    since = _since()
    log = _ctx["load_log"]() or {}
    cards = {str(c) for c in _cfg().get("cards") or []}
    now = time.time()
    budget = MAX_PER_PASS
    with _lock:
        sent = _read()
    # свежие заказы — первыми
    for inv, rec in sorted(log.items(), key=lambda kv: -float(kv[1].get("added") or 0)):
        if str(rec.get("p") or "") not in cards or inv in sent:
            continue
        added = float(rec.get("added") or 0)
        if added < since or now - added > MAX_AGE:
            continue
        every = FRESH_EVERY if now - added < FRESH_AGE else OLD_EVERY
        if now - _last_check.get(inv, 0) < every:
            continue
        if budget <= 0:
            break
        budget -= 1
        _last_check[inv] = time.time()
        info = _ctx["get_order_info"](inv)
        time.sleep(REQUEST_PAUSE)
        if not info:
            break           # GGSel не ответил — не добиваем его запросами, продолжим в следующий раз
        status = _ctx["status_of"](info)
        if status in DEAD:
            mark(inv, skip=status)
        elif status in DONE:
            if already(inv):            # автовыдача успела раньше
                continue
            try:
                _ctx["send_chat"](inv, text(rec.get("p")))
                mark(inv, sent=status)
                print("Благодарность отправлена, заказ", inv)
            except Exception as e:
                print("Благодарность не отправилась, заказ", inv, _ctx["hide"](e)[:200])


def _loop():
    time.sleep(10)
    while True:
        try:
            _check_once()
        except Exception as e:
            print("Благодарность: ошибка проверки:", _ctx["hide"](e)[:200])
        time.sleep(CHECK_EVERY)


def setup(config, send_chat, get_order_info, load_log, status_of, hide=str):
    _ctx.update(config=config or {}, send_chat=send_chat, get_order_info=get_order_info,
                load_log=load_log, status_of=status_of, hide=hide)
    if not active():
        return
    _since()
    if not _ctx["started"]:
        _ctx["started"] = True
        threading.Thread(target=_loop, daemon=True).start()
        print("Благодарность после выполнения: включена для карточек", ", ".join(map(str, _cfg()["cards"])))
