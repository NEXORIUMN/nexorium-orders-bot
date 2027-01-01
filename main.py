#!/usr/bin/env python3
"""
Бот уведомлений о заказах GGSel в Telegram-группу (версия для Railway / сервера).

Ключи в этот файл НЕ вписываются. Они задаются переменными окружения:
    GGSEL_SELLER_ID  - ID продавца GGSel
    GGSEL_API_KEY    - API-ключ GGSel
    TG_TOKEN         - токен бота от BotFather
    TG_CHAT_ID       - ID группы (с минусом)

Автовыдача (см. autodelivery.py и products.json):
    AUTODELIVERY     - on / off
    EPINBY_API_KEY   - X-API-Key из бота EpinBy
    G2BULK_API_KEY   - X-API-Key из кабинета g2bulk.com (второй поставщик)
    G2BULK_DRY_RUN   - 1 = товары G2Bulk в тесте (по умолчанию), 0 = боевой режим
    DRY_RUN          - 1 = тест без покупок (по умолчанию), 0 = боевой режим
    STATE_DIR        - папка Volume на Railway, чтобы состояние не терялось при перезапуске
    USD_RUB_RATE     - необязательно: свой курс (рублей за 1 USDT) для прибыли (по умолчанию курс Rapira)

Telegram Stars напрямую через Fragment (см. fragment_stars.py):
    TON_SEED, TON_WALLET_ADDRESS, FRAGMENT_COOKIES, TONCENTER_API_KEY
    FRAGMENT_DRY_RUN - 0 = Fragment основной, EpinBy запасной (по умолчанию), 1 = тест

Кабинет GGSel (см. ggsel_cabinet.py) — для /pending, статус «Доставка»:
    GGSEL_CABINET_COOKIES - cookie запроса orders из DevTools кабинета
    GGSEL_CABINET_AUTH    - authorization того же запроса, если есть (необязательно)

Команды в Telegram (см. pending.py):
    /pending         - заказы в статусе доставки «ожидает» за выбранный период
    /order <номер>   - статус одного заказа
    /stats           - статистика продаж товара за 3 дня, неделю, 2 недели, месяц (см. stats.py)
"""

import functools
import hashlib
import html
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import re

import requests

import autodelivery
import review_promo
import ggsel_cabinet
import pending
import stats
import thank_you

print = functools.partial(print, flush=True)  # чтобы логи появлялись сразу

SELLER_ID = os.getenv("GGSEL_SELLER_ID", "").strip()
API_KEY = os.getenv("GGSEL_API_KEY", "").strip()
TG_TOKEN = os.getenv("TG_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

CHECK_EVERY = int(os.getenv("CHECK_EVERY", "15"))  # секунд между проверками новых заказов
# Пауза после ошибки: растёт 1 → 2 → 4 → ... до 15 минут, чтобы не долбить GGSel
BACKOFF_START = 60
BACKOFF_MAX = 15 * 60
TOP = int(os.getenv("TOP", "20"))                   # сколько последних продаж брать
API_BASE = "https://seller.ggsel.com/api_sellers/api"
STATE_FILE = os.getenv("STATE_FILE") or os.path.join(os.getenv("STATE_DIR", "."), "seen_orders.json")
TOKEN_LIFETIME = 60 * 60

_token = None
_token_time = 0.0
_login_lock = threading.Lock()  # команды и основной цикл работают в разных потоках


def hide(text):
    """Убирает токен и ключ из текста ошибок."""
    text = str(text)
    for secret in (TG_TOKEN, API_KEY, autodelivery.EPINBY_KEY, autodelivery.g2bulk.KEY,
                   *autodelivery.fragment_stars.secrets(), *ggsel_cabinet.secrets(),
                   *autodelivery.packetup.secrets()):
        if secret:
            text = text.replace(secret, "***")
    return text


def login():
    global _token, _token_time
    ts = int(time.time())
    sign = hashlib.sha256((API_KEY + str(ts)).encode("utf-8")).hexdigest()
    r = requests.post(
        f"{API_BASE}/apilogin",
        json={"seller_id": int(SELLER_ID), "timestamp": ts, "sign": sign},
        headers={"Accept": "application/json"},
        timeout=20,
    )
    token = None
    try:
        token = r.json().get("token")
    except Exception:
        pass
    if not (r.ok and token):
        raise RuntimeError(f"вход в API GGSel не удался, код {r.status_code}: {r.text[:300]}")
    _token = token
    _token_time = time.time()


def get_token():
    with _login_lock:
        if _token is None or time.time() - _token_time > TOKEN_LIFETIME:
            login()
        return _token


def get_last_sales(top=None):
    global _token
    r = requests.get(
        f"{API_BASE}/seller-last-sales",
        params={"token": get_token(), "seller_id": SELLER_ID, "top": top or TOP},
        headers={"Accept": "application/json"},
        timeout=20,
    )
    if r.status_code in (401, 403):
        _token = None
        raise RuntimeError("токен GGSel отклонён, получу новый")
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        return data
    return data.get("sales") or []


def sale_id(sale):
    return str(sale.get("invoice_id") or sale.get("id") or sale.get("inv") or "")


_info_errors = {}      # заказ -> последняя ошибка GGSel при запросе подробностей (для сообщений в группу)


def info_error(invoice_id):
    """Почему GGSel не отдал подробности заказа: «код 500: …» или пусто."""
    err = _info_errors.get(str(invoice_id))
    return f" GGSel ответил: {err}." if err else ""


def get_order_info(invoice_id):
    """Подробности заказа: реальная сумма, выплата, количество. None при ошибке."""
    global _token
    for attempt in range(2):
        try:
            r = requests.get(
                f"{API_BASE}/purchase/info/{invoice_id}",
                params={"token": get_token()},
                headers={"Accept": "application/json"},
                timeout=20,
            )
            if r.status_code in (401, 403) and attempt == 0:
                _token = None            # ключ доступа отклонён — берём новый и повторяем
                continue
            if not r.ok:
                text = re.sub(r"\s+", " ", r.text or "")[:150]
                _info_errors[str(invoice_id)] = hide(f"код {r.status_code}" + (f": {text}" if text else ""))
                print(f"Заказ {invoice_id}: подробности не получены, код {r.status_code}: {r.text[:200]}")
                return None
            data = r.json()
            content = data.get("content") or None
            if not isinstance(content, dict):
                msg = data.get("retdesc") or data.get("message") or data.get("error") or "пустой ответ"
                _info_errors[str(invoice_id)] = hide(f"нет данных заказа ({str(msg)[:120]})")
                return None
            # поля вне content (для диагностики /order ... raw)
            content["_root"] = {k: v for k, v in data.items() if k != "content"}
            _info_errors.pop(str(invoice_id), None)
            return content
        except Exception as e:
            _info_errors[str(invoice_id)] = hide(f"{type(e).__name__}: {e}")[:150]
            print(f"Заказ {invoice_id}: подробности не получены:", hide(e)[:200])
            return None
    return None


def get_order_info_retry(invoice_id, tries=4):
    """Подробности заказа с повторами: GGSel иногда отвечает ошибкой или притормаживает."""
    for attempt in range(tries):
        info = get_order_info(invoice_id)
        if info is not None:
            return info
        if attempt < tries - 1:
            time.sleep(3 * 2 ** attempt)      # 3, 6, 12 секунд
    return None


# заказы, по которым GGSel не отдал подробности: автовыдачу запускаем позже, а не отправляем в ручные
RETRY_FILE = os.path.join(os.getenv("STATE_DIR", ".") or ".", "info_retry.json")
RETRY_GIVE_UP = 3 * 3600


def _retry_load():
    try:
        with open(RETRY_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _retry_save(d):
    try:
        tmp = RETRY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, RETRY_FILE)
    except Exception as e:
        print("Очередь повторов не сохранена:", e)


def start_delivery(sale, inv, info, pid):
    """Автовыдача или (если товар не на автомате) приветствие для ручного заказа."""
    handled = autodelivery.start(sale, info, inv, pid)
    if handled:
        print("Автовыдача: заказ", inv, "взят в работу")
    else:
        welcome_manual(inv, pid)
    return handled


def process_retries(limit=5):
    """Повторно запрашиваем подробности отложенных заказов и запускаем автовыдачу."""
    queue = _retry_load()
    if not queue:
        return
    changed = False
    for inv, rec in list(queue.items())[:limit]:
        info = get_order_info(inv)
        if info is not None:
            pending.record_info(inv, info)
            pid = rec.get("pid") or str(info.get("item_id") or info.get("id_goods") or "")
            queue.pop(inv)
            changed = True
            _retry_save(queue)
            notify(f"🔁 Заказ {inv}: подробности от GGSel получены, запускаю выдачу.")
            start_delivery(rec.get("sale") or {}, inv, info, pid)
        elif time.time() - float(rec.get("since") or 0) > RETRY_GIVE_UP:
            queue.pop(inv)
            changed = True
            notify(f"❗ Заказ {inv}: GGSel так и не отдал подробности заказа за 3 часа — "
                   f"автовыдача не запущена, выполните вручную (или /auto {inv}).{info_error(inv)}")
        time.sleep(1)
    if changed:
        _retry_save(queue)


def run_auto(inv, retry=False):
    """/auto 12345678 — запустить автовыдачу по заказу вручную (если не запустилась).
    /retry 12345678 — повторить заказ, где поставщик отказал (баланс, нет товара), если ничего не куплено."""
    inv = re.sub(r"\D", "", str(inv))
    if not inv:
        return "Напишите номер заказа: /retry 12345678" if retry else "Напишите номер заказа: /auto 12345678"
    head = ""
    if retry:
        verdict, head = autodelivery.retry_prepare(inv)
        if verdict != "go":
            return head
        head = head + "\n" if head else ""
    if autodelivery.forget_dry_run(inv):
        pass        # заказ прошёл в тестовом режиме (ничего не куплено) — запускаем заново, уже по-боевому
    elif autodelivery._get_record(inv):
        return (f"Заказ {inv} уже есть в журнале автовыдачи — повторно не запускаю, чтобы не было дубля. "
                f"Посмотреть: /chat {inv}. Поставщик отказал (баланс, нет товара)? — /retry {inv}")
    info = get_order_info_retry(inv)
    if info is None:
        return head + f"❌ GGSel не отдал подробности заказа {inv}, попробуйте позже.{info_error(inv)}"
    pending.record_info(inv, info)
    pid = str(info.get("item_id") or info.get("id_goods") or "")
    q = _retry_load()
    if q.pop(inv, None) is not None:
        _retry_save(q)
    if autodelivery.start({}, info, inv, pid):
        return head + f"✅ Заказ {inv}: автовыдача запущена, результат придёт сообщением."
    return head + f"Заказ {inv} (товар {pid}) не на автовыдаче — выполните вручную."


def _auto_retry_once():
    """Разово после запуска: /retry по заказам из products.json → auto_retry (поставщик отказал, ничего не куплено).
    Каждый номер запускается один раз (сделанные — в auto_retry_done.json); «номер:2» — новая попытка того же заказа."""
    time.sleep(45)                      # пусть бот и Fragment/поставщики успеют подключиться после деплоя
    todo = [str(x) for x in (autodelivery._config or {}).get("auto_retry") or [] if re.fullmatch(r"\d{5,}(?::\w+)?", str(x))]
    path = os.path.join(autodelivery.STATE_DIR, "auto_retry_done.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            done = set(json.load(f))
    except Exception:
        done = set()
    for entry in todo:
        if entry in done:
            continue
        done.add(entry)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(sorted(done), f)
        except Exception:
            pass
        inv = entry.split(":")[0]
        try:
            text = run_auto(inv, retry=True)
        except Exception as e:
            text = f"❌ Заказ {inv}: повтор не запустился — {hide(e)[:150]}"
        notify(f"♻️ Разовый повтор после обновления (/retry {inv}):\n{text}")


def get_product_data(product_id):
    """Карточка товара GGSel: название, цена, опции с вариантами. None при ошибке."""
    try:
        r = requests.get(f"{API_BASE}/products/{product_id}/data", params={"token": get_token()},
                         headers={"Accept": "application/json"}, timeout=20)
        if not r.ok:
            print(f"Карточка {product_id}: данные не получены, код {r.status_code}: {r.text[:200]}")
            return None
        product = (r.json() or {}).get("product")
        return product if isinstance(product, dict) else None
    except Exception as e:
        print(f"Карточка {product_id}: данные не получены:", hide(e)[:200])
        return None


def money(value, currency):
    sign = {"RUB": "₽", "RUR": "₽", "WMR": "₽", "USD": "$", "WMZ": "$",
            "EUR": "€", "WME": "€"}.get(str(currency or "").upper(), str(currency or ""))
    return f"{value} {sign}".strip()


MSK = timezone(timedelta(hours=3))
MSG_WELCOME_MANUAL = (
    "Здравствуйте! Спасибо за покупку 🙌\n"
    "Ваш заказ принят, его выполнит менеджер вручную.\n\n"
    "🕘 Мы работаем ежедневно с {start}:00 до {end}:00 по МСК.\n"
    "{now}\n\n"
    "Если появятся вопросы — пишите сюда, в чат заказа."
)
NOW_WORKING = "Сейчас рабочее время — менеджер скоро возьмётся за ваш заказ."
NOW_CLOSED = "Сейчас нерабочее время — выполним заказ утром, после {start}:00 по МСК."


def welcome_text(now=None, product_id=None):
    """Приветствие для заказа, который выполняется вручную: график работы (products.json → manual_welcome).
    Для отдельных карточек — свой текст: manual_welcome.custom [{"cards": [...], "text": ...}]."""
    cfg = ((getattr(autodelivery, "_config", None) or {}).get("manual_welcome") or {})
    if cfg.get("enabled", True) is False:
        return None
    pid = str(product_id or "")
    own = (cfg.get("by_product") or {}).get(pid) or next(
        (c for c in cfg.get("custom") or [] if pid and pid in [str(x) for x in c.get("cards") or []]), {})
    if own.get("enabled", True) is False:
        return None
    start, end = int(cfg.get("from", 9)), int(cfg.get("to", 23))
    hour = (now or datetime.now(MSK)).hour
    state = NOW_WORKING if start <= hour < end else NOW_CLOSED.format(start=start)
    text = own.get("text") or cfg.get("text") or MSG_WELCOME_MANUAL
    if isinstance(text, list):
        text = "\n".join(text)
    return text.format(start=start, end=end, now=state)


def welcome_manual(invoice_id, product_id=None):
    """Заказ не взяла автовыдача — сразу написать покупателю, что заказ принят, и график работы."""
    try:
        text = welcome_text(product_id=product_id)
        if text:
            send_chat(invoice_id, text)
            print("Приветствие отправлено, заказ", invoice_id)
    except Exception as e:
        print("Приветствие не отправилось, заказ", invoice_id, hide(e)[:200])


def send_chat(invoice_id, text):
    """Сообщение покупателю в чат заказа GGSel."""
    text = review_promo.fill(text)   # строка про промокод за отзыв: «придёт сам» или «напишите менеджеру»
    r = requests.post(
        f"{API_BASE}/debates/v2",
        params={"token": get_token(), "id_i": invoice_id},
        json={"message": text},
        headers={"Accept": "application/json"},
        timeout=20,
    )
    if not r.ok:
        raise RuntimeError(f"GGSel не принял сообщение, код {r.status_code}: {r.text[:200]}")


read_chat_error = {}   # invoice_id -> текст последней ошибки чтения чата (для /chat и уведомлений)


def read_chat(invoice_id, count=None):
    """Сообщения чата заказа GGSel: [{id, message, buyer, seller, deleted, date_written, ...}] или None."""
    attempts = [{"count": count}] if count else []
    attempts += [{}]          # без лишних параметров — как в документации
    last = None
    for extra in attempts:
        try:
            params = {"token": get_token(), "id_i": invoice_id, **extra}
            r = requests.get(f"{API_BASE}/debates/v2", params=params,
                             headers={"Accept": "application/json"}, timeout=20)
            if not r.ok:
                last = f"код {r.status_code}: {r.text[:200]}"
                continue
            data = r.json()
            if isinstance(data, dict):
                inner = None
                for key in ("items", "messages", "content", "data", "debates"):
                    if isinstance(data.get(key), list):
                        inner = data[key]
                        break
                if inner is None:
                    last = f"неожиданный ответ: {str(data)[:200]}"
                    continue
                data = inner
            if not isinstance(data, list):
                last = f"неожиданный ответ: {str(data)[:200]}"
                continue
            read_chat_error.pop(str(invoice_id), None)
            return data
        except Exception as e:
            last = hide(e)[:200]
    read_chat_error[str(invoice_id)] = hide(last or "неизвестная ошибка")
    print(f"Чат заказа {invoice_id}: не прочитан — {read_chat_error[str(invoice_id)]}")
    return None


def list_chats(pagesize=50):
    """Последние чаты GGSel (сначала свежие): [{id_i, product, last_message, cnt_msg, cnt_new}] или None.
    GET /debates/v2/chats из документации Seller API v1."""
    try:
        r = requests.get(f"{API_BASE}/debates/v2/chats",
                         params={"token": get_token(), "pagesize": pagesize, "page": 1},
                         headers={"Accept": "application/json"}, timeout=20)
        if not r.ok:
            print(f"Список чатов GGSel: код {r.status_code}: {hide(r.text[:200])}")
            return None
        data = r.json()
        items = data.get("items") if isinstance(data, dict) else data
        return items if isinstance(items, list) else None
    except Exception as e:
        print("Список чатов GGSel не получен:", hide(e)[:200])
        return None


def sale_product_id(sale):
    product = sale.get("product") or {}
    return str(product.get("id") or sale.get("product_id") or sale.get("id_goods") or "")


def format_sale(sale, info):
    product = sale.get("product") or {}
    info = info or {}
    # название берём из списка продаж: в подробностях заказа вместо него бывает код
    name = product.get("name") or sale.get("name") or info.get("name") or "Товар"
    lines = ["🛒 <b>Новый заказ на GGSel</b>", f"Товар: {html.escape(str(name))}"]

    if info.get("cnt_goods"):
        cnt = str(info["cnt_goods"])
        if cnt.endswith(".0"):
            cnt = cnt[:-2]
        unit = info.get("unit_goods") or ""
        lines.append(f"Количество: {html.escape(cnt)} {html.escape(str(unit))}".strip())

    currency = info.get("currency_type")
    if info.get("amount") is not None:
        lines.append(f"Сумма заказа: {money(info['amount'], currency)}")
        if info.get("profit") is not None:
            lines.append(f"Ваша выплата: {money(info['profit'], currency)}")
    else:
        # подробности не получены - показываем хотя бы цену карточки
        for key in ("price_rub", "price_usd"):
            price = product.get(key)
            if price:
                suffix = {"price_rub": " ₽", "price_usd": " $"}[key]
                lines.append(f"Цена карточки: {price}{suffix}")
                break

    lines.append(f"Заказ №: {sale_id(sale)}")
    if sale.get("date"):
        lines.append(f"Дата: {html.escape(str(sale['date']))}")
    if product.get("id"):
        lines.append(f"ID товара: {product['id']}")
    return "\n".join(lines)


TG_LIMIT = 3800   # Telegram принимает до 4096 знаков; считает в UTF-16 (эмодзи — за два), берём с запасом


def _u16(text):
    """Длина так, как её считает Telegram (UTF-16)."""
    return len(str(text).encode("utf-16-le")) // 2


def _tg_chunks(text, limit=TG_LIMIT):
    """Длинное сообщение -> части не длиннее limit (по счёту Telegram), по границам строк."""
    parts, cur = [], ""
    for line in str(text).split("\n"):
        while _u16(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            cut = limit // 2   # с запасом на эмодзи
            parts.append(line[:cut])
            line = line[cut:]
        if cur and _u16(cur) + 1 + _u16(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts or [str(text)]


def _tg_post(url, payload):
    """sendMessage с повтором: «Too Many Requests» — ждём, сколько просит Telegram; сбой сети/5xx — до 3 раз."""
    r = None
    for attempt in range(4):
        try:
            r = requests.post(url, json=payload, timeout=20)
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 429:
            try:
                wait = float((r.json().get("parameters") or {}).get("retry_after") or 3)
            except Exception:
                wait = 3
            time.sleep(min(wait + 1, 60))
            continue
        if r.status_code >= 500 and attempt < 3:
            time.sleep(3 * (attempt + 1))
            continue
        return r
    return r


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    failed = []
    for chunk in _tg_chunks(text):
        r = _tg_post(url, {"chat_id": TG_CHAT_ID, "text": chunk, "parse_mode": "HTML"})
        if r is not None and r.status_code == 400 and ("parse" in r.text.lower() or "entit" in r.text.lower()):
            # в тексте «&» или «<» (например, «App Store & iTunes») — отправляем без разметки
            r = _tg_post(url, {"chat_id": TG_CHAT_ID, "text": chunk})
        if r is not None and r.status_code == 400 and "too long" in r.text.lower():
            # на всякий случай: Telegram посчитал длиннее — делим ещё раз пополам
            for half in _tg_chunks(chunk, TG_LIMIT // 2):
                r = _tg_post(url, {"chat_id": TG_CHAT_ID, "text": half})
        if r is None or not r.ok:
            failed.append((r.text[:200] if r is not None else "нет ответа"))
            continue   # остальные части всё равно отправляем
        if len(_tg_chunks(text)) > 1:
            time.sleep(0.5)
    if failed:
        raise RuntimeError(f"Telegram не принял {len(failed)} част(ь/и) сообщения: {failed[0]}")


def notify(text):
    """Служебное сообщение в группу. Не падает, если Telegram недоступен."""
    try:
        send_telegram(text)
        return True
    except Exception as e:
        print("Telegram:", hide(e)[:300])
        return False


def load_seen():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_seen(seen):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(seen[-1000:], f)
    except Exception:
        pass


def main():
    missing = [n for n, v in (
        ("GGSEL_SELLER_ID", SELLER_ID), ("GGSEL_API_KEY", API_KEY),
        ("TG_TOKEN", TG_TOKEN), ("TG_CHAT_ID", TG_CHAT_ID)) if not v]
    if missing:
        print("НЕ ЗАДАНЫ ПЕРЕМЕННЫЕ:", ", ".join(missing))
        sys.exit(1)

    # Раньше при ошибке бот завершался, Railway тут же перезапускал его,
    # и вход в API шёл каждые пару секунд — из-за этого GGSel и блокировал.
    # Теперь бот не падает, а ждёт с растущей паузой.
    delay = BACKOFF_START
    warned = False
    while True:
        try:
            sales = get_last_sales()
            break
        except Exception as e:
            print(f"НЕ УДАЛОСЬ ПОЛУЧИТЬ ЗАКАЗЫ GGSEL (жду {delay // 60} мин):", hide(e)[:300])
            if not warned:
                warned = notify("⚠️ Бот GGSel не может подключиться к API GGSel. "
                                "Пробую снова, заказы пока проверяйте в кабинете.")
            time.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)
    print(f"GGSel: связь есть, получено продаж: {len(sales)}.")

    if notify(f"✅ Бот заказов GGSel запущен, связь с GGSel есть. Жду новые заказы "
              f"(проверяю каждые {CHECK_EVERY} сек)."):
        print("Telegram: сообщение о запуске отправлено.")

    autodelivery.setup(notify=notify, send_chat=send_chat, hide=hide, product_data=get_product_data,
                       read_chat=read_chat, read_chat_error=read_chat_error)
    try:
        review_promo.setup(notify=notify, send_chat=send_chat, read_chat=read_chat, list_chats=list_chats,
                           config=(autodelivery._config or {}).get("review_promo"))
    except Exception as e:
        print("Промокоды за отзывы: не запустились", hide(e)[:200])

    seen = load_seen()
    if seen is None:
        seen = [sale_id(s) for s in sales if sale_id(s)]
        save_seen(seen)

    pending.record_sales(sales)
    pending.setup(tg_token=TG_TOKEN, chat_id=TG_CHAT_ID, get_last_sales=get_last_sales,
                  get_order_info=get_order_info, notify=notify, hide=hide, money=money,
                  seen_ids=seen, run_auto=run_auto)
    threading.Thread(target=_auto_retry_once, name="auto-retry", daemon=True).start()
    stats.setup()
    try:
        thank_you.setup(config=(autodelivery._config or {}).get("thank_you"), send_chat=send_chat,
                        get_order_info=get_order_info, load_log=pending._load_log,
                        status_of=lambda info: pending.classify(pending._raw_status(info)), hide=hide)
    except Exception as e:
        print("Благодарность после выполнения: не запустилась", hide(e)[:200])

    print("Работаю.")
    delay = BACKOFF_START
    errors = 0
    while True:
        try:
            sales = get_last_sales()
            if errors >= 3:
                notify("✅ Связь с GGSel восстановлена.")
            errors, delay = 0, BACKOFF_START
            pending.record_sales(sales)
            new = [s for s in sales if sale_id(s) and sale_id(s) not in seen]
            for sale in reversed(new):
                inv = sale_id(sale)
                info = get_order_info_retry(inv)
                pending.record_info(inv, info)
                send_telegram(format_sale(sale, info))
                seen.append(inv)
                save_seen(seen)
                print("Отправлен заказ", inv)
                pid = sale_product_id(sale) or str((info or {}).get("item_id") or (info or {}).get("id_goods") or "")
                if info is not None:
                    start_delivery(sale, inv, info, pid)
                else:
                    # раньше такой заказ молча уходил в «ручные» — теперь повторяем, пока GGSel не ответит
                    q = _retry_load()
                    q[inv] = {"pid": pid, "since": time.time(),
                              "sale": {k: sale.get(k) for k in ("invoice_id", "id", "product", "name") if k in sale}}
                    _retry_save(q)
                    notify(f"⚠️ Заказ {inv}: GGSel не отдал подробности заказа — выдача отложена, "
                           f"повторяю каждую минуту (вручную: /auto {inv}).{info_error(inv)}")
            process_retries()
            time.sleep(CHECK_EVERY)
        except Exception as e:
            errors += 1
            print(f"Ошибка (попробую снова через {delay // 60} мин):", hide(e)[:300])
            if errors == 3:
                notify("⚠️ Бот GGSel потерял связь с API GGSel. "
                       "Пробую снова, заказы пока проверяйте в кабинете.")
            time.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)


if __name__ == "__main__":
    main()