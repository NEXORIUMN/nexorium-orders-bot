"""
Автовыдача заказов GGSel через EpinBy Public API.

Как работает:
  1. main.py видит новый заказ и вызывает start(sale, info).
  2. Если товар есть в products.json, из опций заказа берутся количество UC и ID игрока.
  3. Количество UC раскладывается на пакеты по минимальной цене (985 = 660 + 325).
  4. ID проверяется в EpinBy, затем по каждому пакету создаётся заказ.
     Пакеты UC берутся в EpinBy только из разрешённых категорий (products.json → uc_packs._ep_categories:
     PUBG WEB AUTO, PUBG TOPUP CARD). Нет там такого пакета или EpinBy отказал — MZR, затем G2Bulk.
     Категории из epinby_blocked_categories (PUBG VOUCHER, PUBG AUTO TOPUP) бот не видит совсем.
  5. Бот ждёт статус COMPLETED, пишет покупателю в чат GGSel и отчитывается в группу.
  6. Если что-то не получилось - сообщение в группу, заказ доделывается вручную.

Защита от двойной выдачи: каждый заказ в EpinBy создаётся с ключом идемпотентности,
собранным из номера заказа GGSel. Повторный запрос с тем же ключом не создаёт новый заказ,
а возвращает уже существующий. Поэтому перезапуск бота посреди выдачи безопасен.

Переменные окружения:
    EPINBY_API_KEY  - X-API-Key из бота EpinBy (обязательно для автовыдачи)
    AUTODELIVERY    - "on" чтобы включить (по умолчанию выключено)
    LOW_BALANCE     - порог в $, ниже которого бот напоминает пополнить баланс (по умолчанию 20)
    DRY_RUN         - "1" (по умолчанию): ничего не покупать, только показать в группе план.
                      "0": боевой режим, деньги списываются.
    STATE_DIR       - папка для файла состояния (на Railway - путь к подключённому Volume)
    PACKS_DRY_RUN   - "1" (по умолчанию): товары "kind": "epinby_mix" (UC + наборы, Prime,
                      Elite Pass по названию) в тестовом режиме. "0": боевой режим.
    BUYER_ERROR_MESSAGES - "on": при ошибках писать покупателю в чат GGSel.
                      По умолчанию выключено: при ошибке пишется только в группу.
    USD_RUB_RATE    - свой курс (рублей за 1 USDT) для прибыли в отчёте о выдаче; по умолчанию — курс Rapira
                      (по какому покупаете USDT). Не задан — курс ЦБ, при его недоступности — курс EpinBy.

Второй поставщик — G2Bulk (см. g2bulk.py). Товары с "kind": "g2bulk" в products.json.
    G2BULK_API_KEY  - X-API-Key из кабинета g2bulk.com
    G2BULK_DRY_RUN  - "1" (по умолчанию): товары G2Bulk работают в тестовом режиме,
                      даже если DRY_RUN=0. "0": боевой режим для G2Bulk.
    G2BULK_LOW_BALANCE - порог баланса G2Bulk в $ (по умолчанию 20)

Пополнение Steam по логину (EpinBy, "kind": "steam_topup"):
    STEAM_DRY_RUN   - "1": тестовый режим для Steam. По умолчанию — как dry_run_default
                      в products.json (сейчас "0", боевой). Общий DRY_RUN=1 тоже включает тест.

Telegram Stars напрямую через Fragment (см. fragment_stars.py): TON_SEED, TON_WALLET_ADDRESS,
FRAGMENT_COOKIES, TONCENTER_API_KEY. Пока они не заданы, звёзды идут через EpinBy, как раньше.
    FRAGMENT_DRY_RUN - "0" (по умолчанию): Fragment основной, EpinBy запасной (только если Fragment
                       отказал до оплаты). "1": тест — цена Fragment в группу, выдача через EpinBy.
    Команда /stars <номер заказа> — повторно выдать звёзды по заказу через Fragment, если
    автовыдача не прошла (EpinBy отменил заказ и т.п.). Двойную оплату не допускает.
    Карточке звёзд в products.json можно поставить "fragment": false — тогда она только через EpinBy.

Коды EpinBy (kind "epinby_voucher", например PSN Турция): бот берёт номинал из опций заказа
(«500 TL»), покупает код (или несколько, если сумму нужно сложить из номиналов) и отправляет
его покупателю в чат GGSel с инструкцией. Если код не пришёл через API — в группу, выдать вручную.
MZR Games (см. mzr.py) — второй поставщик PUBG UC и наборов: EpinBy -> MZR -> G2Bulk.
    MZR_API_KEY     - ключ из бота MZR Games; без него MZR пропускается
    MZR_DRY_RUN     - "0" (по умолчанию): боевой; "1": тест — MZR пропускается, в группе только отчёт о каталоге
    MZR_LOW_BALANCE - порог баланса MZR для напоминания (по умолчанию 20)
    PUP_DRY_RUN     - ключи PacketUP HUB (kind "packetup_code", Fortnite Crew): по умолчанию как dry_run_default
                      (сейчас "0", боевой); "1" — тест, ничего не покупается.
    VOUCHER_DRY_RUN - по умолчанию как dry_run_default в products.json (сейчас "0", боевой); "1": тест — в группу
                      пишется, что было бы куплено, ничего не покупается.
"""

import functools
import json
import os
import re
import threading
import time

import requests

import fragment_stars
import g2bulk
import mzr
import thank_you
import packetup
import byprice
import openrouter
from decimal import Decimal

print = functools.partial(print, flush=True)

EPINBY_API = "https://epinby.com/api/v1"
EPINBY_KEY = os.getenv("EPINBY_API_KEY", "").strip()
ENABLED = os.getenv("AUTODELIVERY", "off").strip().lower() in ("on", "1", "true", "yes")
DRY_RUN = os.getenv("DRY_RUN", "1").strip().lower() not in ("0", "off", "false", "no")
STATE_DIR = os.getenv("STATE_DIR", ".").strip() or "."
STATE_FILE = os.path.join(STATE_DIR, "deliveries.json")
PRODUCTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "products.json")

LOW_BALANCE = float(os.getenv("LOW_BALANCE", "20") or 20)  # предупреждать, если баланс ниже ($)
G2_DRY_RUN = DRY_RUN or os.getenv("G2BULK_DRY_RUN", "1").strip().lower() not in ("0", "off", "false", "no")
# Запасной поставщик для PUBG UC: если EpinBy пакет точно не выдал — покупаем его в G2Bulk
G2_UC_FALLBACK = os.getenv("G2BULK_UC_FALLBACK", "on").strip().lower() not in ("0", "off", "false", "no")
# MZR Games — второй поставщик для PUBG UC и наборов (между EpinBy и G2Bulk)
MZR_DRY_RUN = DRY_RUN or os.getenv("MZR_DRY_RUN", "0").strip().lower() not in ("0", "off", "false", "no")
MZR_LOW_BALANCE = float(os.getenv("MZR_LOW_BALANCE", "20") or 20)
G2_PUBG_GAME = os.getenv("G2BULK_PUBG_GAME", "").strip()   # код игры в G2Bulk; пусто — найти самому
BUYER_ERROR_MESSAGES = os.getenv("BUYER_ERROR_MESSAGES", "off").strip().lower() in ("on", "1", "true", "yes")
# новые товары EpinBy (наборы, Prime, Elite Pass): отдельный тестовый режим
MIX_DRY_RUN = DRY_RUN or os.getenv("PACKS_DRY_RUN", "1").strip().lower() not in ("0", "off", "false", "no")
G2_LOW_BALANCE = float(os.getenv("G2BULK_LOW_BALANCE", "20") or 20)
POLL_EVERY = 15          # секунд между проверками статуса (дальше реже: ×4 после 10 мин, ×20 после 2 ч)
# Ждём окончательного ответа поставщика: заказ «в работе» ещё может выполниться, и брать товар
# у другого поставщика до ответа нельзя — будет дубль. Только через столько часов сдаёмся.
POLL_TIMEOUT = float(os.getenv("SUPPLIER_WAIT_HOURS", "24")) * 3600
WAIT_NOTICE = 20 * 60    # через сколько написать в группу «жду ответа, не выдавайте вручную»
NET_RETRIES = 20         # повторы создания заказа при обрыве связи (тот же ключ — дубля нет), ~30 мин
EP_DONE = {"COMPLETED", "SUCCESS", "DELIVERED", "DONE", "FULFILLED", "FINISHED", "SUCCESSFUL", "COMPLETE"}
EP_FAILED = {"FAILED", "CANCELED", "CANCELLED", "REFUNDED", "REJECTED", "EXPIRED"}

# Тексты покупателю
MSG_DONE = (
    "Ваш заказ готов!\n\n"
    "🎉 Спасибо за покупку!\n\n"
    "Рады, что выбрали нас💙\n"
    "Если всё прошло отлично — будем благодарны за ⭐️ отзыв!\n\n"
    "@@PROMO@@\n\n"   # текст про промокод за отзыв (review_promo.PROMO_LINE) — подставляется при отправке
    "Спасибо за доверие! ❤️\n"
    "Покупай выгодно, возвращайся снова"
)
MSG_BAD_ID = (
    "Здравствуйте! Не удалось найти аккаунт с ID {player_id}. "
    "Пожалуйста, проверьте ID и напишите его в этот чат — менеджер выполнит заказ."
)
MSG_BAD_USERNAME = (
    "Здравствуйте! Не удалось найти Telegram-аккаунт {username}. "
    "Пожалуйста, проверьте username (вида @username) и напишите его в этот чат — менеджер выполнит заказ."
)
MSG_MANUAL = (
    "Здравствуйте! Ваш заказ принят. Автоматическая выдача задерживается, "
    "менеджер выполнит его в ближайшее время. Спасибо за ожидание!"
)

# Заполняется из main.py при запуске
_hooks = {"notify": None, "send_chat": None, "hide": None}
_lock = threading.Lock()
_config = None


# ---------------------------------------------------------------- состояние

def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _json_default(o):
    """Decimal и прочие числа из библиотек — в обычные числа, иначе журнал не сохранится."""
    try:
        return float(o)
    except (TypeError, ValueError):
        return str(o)


def _save_state(state):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        # храним последние 2000 заказов
        items = sorted(state.items(), key=lambda kv: kv[1].get("ts", 0))[-2000:]
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(items), f, ensure_ascii=False, default=_json_default)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print("Автовыдача: не удалось сохранить состояние:", e)


def _set_status(invoice_id, **fields):
    with _lock:
        state = _load_state()
        rec = state.get(invoice_id, {"ts": time.time()})
        rec.update(fields)
        state[invoice_id] = rec
        _save_state(state)


def forget_dry_run(invoice_id):
    """Убрать из журнала заказ, прошедший в тестовом режиме (ничего не куплено), чтобы /auto выполнил его снова."""
    with _lock:
        state = _load_state()
        rec = state.get(str(invoice_id))
        if not rec or rec.get("status") != "dry_run" or rec.get("or_stage") or rec.get("costs"):
            return False
        state.pop(str(invoice_id))
        _save_state(state)
        return True


def _get_record(invoice_id):
    with _lock:
        return _load_state().get(invoice_id)


# ---------------------------------------------------------------- /retry: повтор заказа, где поставщик отказал
#
# Поставщик отказал до покупки (не хватило баланса, нет товара) — заказ стоит «вручную». /retry <номер> убирает
# прошлую попытку в архив журнала (ключ «номер#retryN», статус retried) и запускает выдачу заново. Ключи
# идемпотентности у поставщиков получают суффикс rN (_ik): прошлый отказ, запомненный поставщиком под старым
# ключом, не мешает новой покупке. Если по заказу уже что-то куплено или заказ в работе — не повторяем.

RETRY_GEN_FILE = os.path.join(STATE_DIR, "retry_gen.json")
_BUSY_ST = ("new", "in_progress", "await_buyer", "await_epic", "await_epic_nick", "epic_activating", "await_username",
            "await_epic_relogin")


def _retry_gen():
    try:
        with open(RETRY_GEN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _ik(invoice_id):
    """Номер заказа для ключей идемпотентности: после /retry — «номер r1», «номер r2»…"""
    n = _retry_gen().get(str(invoice_id))
    return f"{invoice_id}r{n}" if n else str(invoice_id)


def retry_prepare(invoice_id):
    """
    Подготовить повтор заказа. -> (решение, текст): "go" — запускать выдачу заново, "stop" — нельзя (текст — почему),
    "done" — уже сделано здесь (звёзды: свой безопасный повтор).
    """
    invoice_id = str(invoice_id)
    if _config is None:
        load_config()
    rec = _get_record(invoice_id)
    if not rec:
        return "go", ""
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    status = rec.get("status")
    if product.get("kind") == "tg_stars":
        return "done", retry_stars(invoice_id)
    if status == "dry_run" and forget_dry_run(invoice_id):
        return "go", ""
    if status == "done":
        return "stop", f"Заказ {invoice_id} уже выдан — повторять нечего."
    if status in _BUSY_ST:
        return "stop", (f"Заказ {invoice_id} сейчас в работе ({status}) — второй запуск может купить дважды. "
                        f"Посмотреть: /chat {invoice_id}")
    if status == "stocked":
        return "stop", f"Заказ {invoice_id}: ключи по нему уже в запасе — выдайте заново вручную или /auto не нужен."
    bought = []
    if rec.get("costs"):
        bought.append("закупка: " + ", ".join(f"{v.get('src') or k} {v.get('usd') if v.get('usd') is not None else '?'}$"
                                              for k, v in rec["costs"].items()))
    for key, what in (("bpa_order", "заказ ByPrice"), ("pup_orders", "заказ PacketUP"), ("ep_orders", "заказ EpinBy"),
                      ("pup_codes", "ключи"), ("epic_keys", "ключи")):
        if rec.get(key):
            bought.append(what)
    if rec.get("fragment_stage") in ("paying", "sent", "unknown"):
        bought.append(f"оплата Fragment ({rec.get('fragment_stage')})")
    if rec.get("or_stage") and rec.get("or_stage") not in ("new", "start", "quote", "failed"):
        bought.append(f"OpenRouter ({rec.get('or_stage')})")
    if bought:
        return "stop", (f"Заказ {invoice_id}: по нему уже есть покупки ({'; '.join(bought)[:200]}). Повтор с нуля "
                        f"купил бы их второй раз — выдайте остаток вручную (/chat {invoice_id}).")
    gen = _retry_gen()
    n = int(gen.get(invoice_id) or 0) + 1
    with _lock:
        state = _load_state()
        old = state.pop(invoice_id, None)
        if old is not None:
            old = dict(old, status="retried", retried_at=time.time())
            state[f"{invoice_id}#retry{n}"] = old
        _save_state(state)
    gen[invoice_id] = n
    try:
        tmp = RETRY_GEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(gen, f)
        os.replace(tmp, RETRY_GEN_FILE)
    except Exception as e:
        return "stop", f"Заказ {invoice_id}: не смог сохранить номер повтора ({_hide(e)[:100]}) — не запускаю."
    why = str(rec.get("error") or "")[:150]
    return "go", f"♻️ Заказ {invoice_id}: прошлая попытка ({why or status}) — в архив, запускаю выдачу заново (повтор №{n})."


# ---------------------------------------------------------------- чистая прибыль
#
# В отчёт о каждой автоматической выдаче добавляется строка «💰 Чистая прибыль»:
#   выплата GGSel за заказ (уже без комиссии GGSel) − закупка у поставщиков, в рублях.
# Выплата запоминается при старте заказа (start), закупка — в момент каждой покупки (_cost_add):
# так прибыль верна и после перезапуска бота, и при досылке кода/ключа без новой покупки.
#
#   Прибыль показывается в USDT: выплата в рублях переводится по курсу покупки USDT на бирже Rapira
#   (askPrice пары USDT/RUB, обновляется раз в 10 мин), закупка у поставщиков — в $ = USDT.
#   USD_RUB_RATE — свой курс (рублей за 1 USDT), если нужен вместо Rapira, например 95.5.
#                  Rapira недоступна — курс ЦБ, затем курс EpinBy.

USD_RUB_RATE = os.getenv("USD_RUB_RATE", "").strip().replace(",", ".")
RATES_TTL = 3 * 3600
_rates_cache = {"ts": 0, "rub": None, "src": ""}
_CUR_ALIAS = {"RUR": "RUB", "WMR": "RUB", "WMZ": "USD", "WME": "EUR", "WMK": "KZT", "WMU": "UAH", "USDT": "USD"}


def _cur(code):
    code = str(code or "").upper().strip()
    return _CUR_ALIAS.get(code, code) or "RUB"


def _rub_rates():
    """Рублей за единицу валюты: ({"USD": 92.1, "KZT": 0.18, "RUB": 1.0, …}, источник)."""
    now = time.time()
    if _rates_cache["rub"] and now - _rates_cache["ts"] < RATES_TTL:
        return _rates_cache["rub"], _rates_cache["src"]
    rub, src = None, ""
    try:
        r = requests.get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=15)
        valute = (r.json() or {}).get("Valute") or {}
        rub = {k: float(v["Value"]) / float(v.get("Nominal") or 1) for k, v in valute.items() if v.get("Value")}
        src = "ЦБ"
    except Exception as e:
        print("Курс ЦБ не получен:", _hide(e)[:120])
    if not (rub and rub.get("USD")) and EPINBY_KEY:
        try:
            per_usd = _steam_rates()          # единиц валюты за $1
            if per_usd.get("RUB"):
                rub = {c: per_usd["RUB"] / v for c, v in per_usd.items() if v}
                src = "EpinBy"
        except Exception as e:
            print("Курс EpinBy не получен:", _hide(e)[:120])
    if rub and rub.get("USD"):
        rub["RUB"] = 1.0
        _rates_cache.update(ts=now, rub=rub, src=src)
        return rub, src
    if _rates_cache["rub"]:                   # вчерашний курс лучше, чем никакого
        return _rates_cache["rub"], _rates_cache["src"]
    return {"RUB": 1.0}, ""


RAPIRA_URL = "https://api.rapira.net/open/market/rates"
RAPIRA_TTL = 600
_rapira_cache = {"ts": 0, "rate": None}


def _rapira_usdt_rub():
    """Курс покупки USDT за рубли на Rapira (askPrice пары USDT/RUB). -> рублей за 1 USDT или None."""
    now = time.time()
    if _rapira_cache["rate"] and now - _rapira_cache["ts"] < RAPIRA_TTL:
        return _rapira_cache["rate"]
    try:
        r = requests.get(RAPIRA_URL, timeout=15)
        for it in (r.json() or {}).get("data") or []:
            if str(it.get("symbol") or "").upper() == "USDT/RUB":
                rate = float(it.get("askPrice") or it.get("close") or 0)
                if 20 < rate < 500:          # защита от мусора в ответе
                    _rapira_cache.update(ts=now, rate=rate)
                    return rate
        print("Курс Rapira: пары USDT/RUB нет в ответе")
    except Exception as e:
        print("Курс Rapira не получен:", _hide(e)[:120])
    return _rapira_cache["rate"]               # прошлый курс лучше, чем никакого


def _usd_rub():
    """-> (рублей за 1 USDT/$, откуда курс) или (None, ""). Сначала свой курс, затем Rapira, ЦБ, EpinBy."""
    try:
        if USD_RUB_RATE and float(USD_RUB_RATE) > 0:
            return float(USD_RUB_RATE), "свой"
    except ValueError:
        pass
    rate = _rapira_usdt_rub()
    if rate:
        return rate, "Rapira"
    rub, src = _rub_rates()
    return rub.get("USD"), src


def _usdt(value):
    """1.234 -> «1.23 USDT»."""
    return f"{float(value):.2f} USDT"


def _payout_from(info):
    """Выплата продавцу из подробностей заказа GGSel -> поля для журнала (или {})."""
    for key, kind in (("profit", "выплата"), ("amount", "оплата")):
        try:
            value = float(str((info or {}).get(key)).replace(",", "."))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return {"payout": value, "payout_cur": _cur((info or {}).get("currency_type")), "payout_kind": kind}
    return {}


def _cost_add(invoice_id, key, usd, src=""):
    """Закупка по части заказа, в $. Тот же key перезаписывается — повтор после перезапуска не задвоит сумму.
    usd=None — покупка была, но цену узнать не удалось (тогда прибыль не считается, а не врёт)."""
    try:
        usd = round(float(usd), 4)
    except (TypeError, ValueError):
        usd = None
    try:
        with _lock:
            state = _load_state()
            rec = state.get(str(invoice_id), {"ts": time.time()})
            costs = dict(rec.get("costs") or {})
            costs[str(key)] = {"usd": usd, "src": src}
            rec["costs"] = costs
            state[str(invoice_id)] = rec
            _save_state(state)
    except Exception as e:
        print(f"Заказ {invoice_id}: закупка не записана:", _hide(e)[:150])


def _rub(value):
    """1234.5 -> «1 235 ₽», 7.44 -> «7.4 ₽»."""
    value = float(value)
    text = f"{value:,.1f}" if abs(value) < 10 else f"{value:,.0f}"
    return text.replace(",", " ") + " ₽"


def _profit_line(invoice_id, note=""):
    """Строка «💰 Чистая прибыль …» для отчёта об успешной выдаче. Никогда не падает."""
    try:
        return _profit_text(str(invoice_id), note)
    except Exception as e:
        print(f"Заказ {invoice_id}: прибыль не посчитана:", _hide(e)[:150])
        return ""


def _profit_text(invoice_id, note=""):
    rec = _get_record(invoice_id) or {}
    costs = list((rec.get("costs") or {}).values())
    if not costs:
        return "\n💰 Прибыль: не посчитал — нет цены закупки"
    if any(c.get("usd") is None for c in costs):
        return "\n💰 Прибыль: не посчитал — не узнал цену одной из покупок у поставщика"
    cost_usdt = sum(float(c["usd"]) for c in costs)
    rate, src = _usd_rub()
    if not rate:
        return f"\n💰 Прибыль: не посчитал — нет курса USDT (закупка {_usdt(cost_usdt)})"
    payout, cur, kind = rec.get("payout"), _cur(rec.get("payout_cur") or "RUB"), rec.get("payout_kind") or "выплата"
    if payout is None and rec.get("paid_usd"):      # заказ начат до этой версии бота
        payout, cur, kind = float(rec["paid_usd"]), "USD", rec.get("paid_kind") or "выплата"
    if payout is None:
        return f"\n💰 Прибыль: не посчитал — не знаю выплату GGSel (закупка {_usdt(cost_usdt)})"
    payout = float(payout)
    if cur == "RUB":
        payout_usdt = payout / rate
    elif cur == "USD":
        payout_usdt = payout
    else:
        per = _rub_rates()[0].get(cur)
        if not per:
            return f"\n💰 Прибыль: не посчитал — нет курса {cur} (закупка {_usdt(cost_usdt)})"
        payout_usdt = payout * per / rate
    profit = payout_usdt - cost_usdt
    share = f" ({profit / payout_usdt * 100:+.0f}%)".replace("-", "−") if payout_usdt > 0 else ""
    head = "💰 Чистая прибыль: +" if profit >= 0 else "🔻 Чистый убыток: −"
    fee = "" if kind == "выплата" else " (комиссия GGSel не вычтена)"
    payout_text = (f"{_rub(payout)} ≈ {_usdt(payout_usdt)}" if cur == "RUB"
                   else _usdt(payout_usdt) if cur == "USD" else f"{payout:g} {cur} ≈ {_usdt(payout_usdt)}")
    return (f"\n{head}{_usdt(abs(profit))}{share}{fee}\n"
            f"{kind.capitalize()} {payout_text} − закупка {_usdt(cost_usdt)} "
            f"(курс{' ' + src if src else ''} {rate:.2f} ₽ за USDT){note}")


# ---------------------------------------------------------------- настройка

def load_config():
    global _config
    with open(PRODUCTS_FILE, "r", encoding="utf-8") as f:
        _config = json.load(f)
    return _config


def setup(notify, send_chat, hide, product_data=None, read_chat=None, read_chat_error=None):
    """Вызывается из main.py один раз при запуске."""
    _hooks.update(notify=notify, send_chat=send_chat, hide=hide, product_data=product_data, read_chat=read_chat,
                  read_chat_error=read_chat_error if read_chat_error is not None else {})
    if not ENABLED:
        print("Автовыдача выключена (AUTODELIVERY не равно on).")
        return
    if not EPINBY_KEY and not g2bulk.KEY:
        print("Автовыдача: не задан ни EPINBY_API_KEY, ни G2BULK_API_KEY, выключаю.")
        notify("⚠️ Автовыдача не запущена: не задан ключ ни EpinBy, ни G2Bulk.")
        return
    load_config()
    # отчёт о запуске собирается в фоне: проверки поставщиков могут идти минутами (EpinBy ограничивает
    # частоту запросов), а заказы ждать не должны
    threading.Thread(target=_startup_announce_safe, args=(notify,), name="startup-report", daemon=True).start()
    _resume_unfinished()
    if FRAG_WATCH and fragment_stars.configured():
        threading.Thread(target=_frag_watch_loop, daemon=True).start()
    try:
        _resume_frag_rechecks()
    except Exception as e:
        print("Проверка подтверждений Fragment не возобновилась:", _hide(e)[:150])
    threading.Thread(target=_stock_import_safe, name="stock-import", daemon=True).start()
    threading.Thread(target=_buyer_watch_loop, name="buyer-watch", daemon=True).start()
    threading.Thread(target=_epic_watch_loop, name="epic-watch", daemon=True).start()


def _startup_announce_safe(notify):
    try:
        _startup_announce(notify)
    except Exception as e:
        print("Автовыдача: отчёт о запуске не собран", _hide(e)[:200])
        notify(f"🤖 Автовыдача включена, но отчёт о запуске не собран: {_hide(e)[:200]}")


def _startup_announce(notify):
    mode = "🧪 ТЕСТОВЫЙ режим (ничего не покупаю)" if DRY_RUN else "🟢 БОЕВОЙ режим"
    products = len([k for k in _config.get("ggsel_products", {}) if not k.startswith("_")])
    text = f"🤖 Автовыдача включена. {mode}.\nТоваров на автомате: {products}."
    if EPINBY_KEY:
        try:
            text += f"\nБаланс EpinBy: ${epinby_get('/getMe').get('balance')}"
        except Exception as e:
            print("Автовыдача: EpinBy не ответил:", _hide(e))
    report = _mix_startup_report()
    if report:
        text += "\n\n" + report
    report = _g2_startup_report()
    if report:
        text += "\n\n" + report
    report = _steam_startup_report()
    if report:
        text += "\n\n" + report
    try:
        report = _single_startup_report()
    except Exception as e:
        report = f"⚠️ Карточки «один товар EpinBy»: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _uc_ep_report()
    except Exception as e:
        report = f"⚠️ UC в EpinBy: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _uc_fallback_report()
    except Exception as e:
        report = f"⚠️ Запасной G2Bulk для UC: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _mzr_startup_report()
    except Exception as e:
        report = f"⚠️ MZR: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _voucher_startup_report()
    except Exception as e:
        report = f"⚠️ Коды EpinBy: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = packetup.status_line()
    except Exception as e:
        report = f"⚠️ PacketUP HUB: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _pup_startup_report()
    except Exception as e:
        report = f"⚠️ Товары PacketUP: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n" + report
    try:
        import review_promo
        report = review_promo.status_line()
    except Exception as e:
        report = f"⚠️ Промокоды за отзывы: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    if any(v.get("kind") == "openrouter" for k, v in _config.get("ggsel_products", {}).items()
           if not k.startswith("_")):
        try:
            report = openrouter.startup_report()
        except Exception as e:
            report = f"⚠️ OpenRouter: проверка не удалась ({_hide(e)[:120]})"
        text += "\n\n" + report
    try:
        report = fragment_stars.startup_report(DRY_RUN)
    except Exception as e:
        report = f"⚠️ Fragment: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    try:
        report = _premium_startup_report()
    except Exception as e:
        report = f"⚠️ Telegram Premium: проверка не удалась ({_hide(e)[:120]})"
    if report:
        text += "\n\n" + report
    if not notify(text):
        print("Автовыдача: отчёт о запуске не отправился в Telegram, длина", len(text))


def _stock_import_safe():
    try:
        _stock_import_once()
    except Exception as e:
        print("Запас кодов: перенос не удался", _hide(e)[:200])
    try:
        _relogin_import_once()
        _epic_again_import_once()
    except Exception as e:
        print("Повторный вход Epic: разовый запуск не удался", _hide(e)[:200])


def is_on():
    return ENABLED and bool(EPINBY_KEY or g2bulk.KEY) and _config is not None


def _hide(text):
    fn = _hooks.get("hide")
    text = str(text)
    for secret in (EPINBY_KEY, g2bulk.KEY, *mzr.secrets(), *fragment_stars.secrets(), *packetup.secrets(), byprice.TOKEN):
        if secret:
            text = text.replace(secret, "***")
    return fn(text) if fn else text


def _notify(text):
    fn = _hooks.get("notify")
    if fn:
        fn(text)


# ---------------------------------------------------------------- EpinBy API

class EpinbyError(Exception):
    def __init__(self, code, message, http_status=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


EP_THROTTLE_TRIES = 5


def _epinby(method, path, body=None, idem_key=None):
    headers = {"X-API-KEY": EPINBY_KEY, "Accept": "application/json"}
    if idem_key:
        headers["X-Idempotency-Key"] = idem_key
    for attempt in range(EP_THROTTLE_TRIES):
        r = requests.request(method, EPINBY_API + path, json=body, headers=headers, timeout=30)
        # «Too Many Attempts» (HTTP 429) — EpinBy просит сбавить частоту: запрос не выполнен, ждём и повторяем
        if r.status_code != 429 and "too many attempts" not in r.text[:300].lower():
            break
        try:
            wait = float(r.headers.get("Retry-After") or 0)
        except (TypeError, ValueError):
            wait = 0
        if attempt < EP_THROTTLE_TRIES - 1:
            time.sleep(min(max(wait, 2 * 2 ** attempt), 60))
    try:
        data = r.json()
    except Exception:
        raise EpinbyError("BAD_RESPONSE", f"код {r.status_code}: {r.text[:200]}", r.status_code)
    if not data.get("success"):
        err = data.get("error") or {}
        raise EpinbyError(err.get("code", "UNKNOWN"), err.get("message", str(data)[:200]), r.status_code)
    return data.get("data")


def epinby_get(path):
    return _epinby("GET", path)


def epinby_post(path, body, idem_key=None):
    return _epinby("POST", path, body, idem_key)


def _balance_line():
    """Строка с актуальным балансом EpinBy (и предупреждение, если денег мало)."""
    try:
        bal = float(epinby_get("/getMe").get("balance"))
    except Exception as e:
        print("Баланс EpinBy не получен:", _hide(e)[:150])
        return "\n💰 Баланс EpinBy: не удалось получить"
    line = f"\n💰 Баланс EpinBy: ${bal:.2f}"
    if bal < LOW_BALANCE:
        line += f"\n⚠️ Баланс ниже ${LOW_BALANCE:.0f} — пора пополнить!"
    return line


# ---------------------------------------------------------------- разбор заказа

def _options(info):
    """Опции заказа GGSel -> список (название, значение)."""
    raw = info.get("options") or []
    result = []
    if isinstance(raw, dict):
        raw = [{"name": k, "value": v} for k, v in raw.items()]
    for opt in raw:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or opt.get("label") or opt.get("title") or "")
        value = opt.get("value")
        if value is None:
            value = opt.get("user_data") or opt.get("variant") or opt.get("text") or ""
        if isinstance(value, dict):
            value = value.get("text") or value.get("name") or value.get("value") or ""
        result.append((name, str(value)))
    return result


def _option_name_match(name, keyword):
    """keyword может содержать варианты через «|»: "свой id|твой id"."""
    low = str(name).lower()
    return any(k.strip() and k.strip() in low for k in str(keyword).lower().split("|"))


def _find_option(options, keyword):
    for name, value in options:
        if _option_name_match(name, keyword):
            return value
    return None


def parse_uc_amount(text):
    """'3850 UC (+4575.0 RUB)' -> 3850"""
    if not text:
        return None
    m = re.search(r"(\d[\d\s]*)\s*(?:UC|ЮС|юси|ЮСИ)", text, re.IGNORECASE)
    if not m:
        m = re.search(r"\d+", text)
        return int(m.group(0)) if m else None
    return int(re.sub(r"\s", "", m.group(1)))


def parse_player_id(text):
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    return digits or None


def split_uc(amount, packs):
    """
    Раскладывает amount UC на пакеты так, чтобы сумма совпала точно, а цена была минимальной.
    packs: {размер: цена}. Возвращает список размеров (от большего к меньшему) или None.
    """
    sizes = sorted(packs)
    step = 5
    if amount <= 0 or amount % step or any(s % step for s in sizes):
        return None
    n = amount // step
    INF = float("inf")
    best = [(0.0, 0)] + [(INF, 0)] * n   # (цена, кол-во пакетов)
    choice = [0] * (n + 1)
    for i in range(1, n + 1):
        for s in sizes:
            u = s // step
            if u <= i and best[i - u][0] < INF:
                cand = (best[i - u][0] + packs[s] + g2bulk.PACK_PENALTY, best[i - u][1] + 1)
                if cand < best[i]:
                    best[i] = cand
                    choice[i] = s
    if best[n][0] == INF or best[n][1] > g2bulk.MAX_PACKS:
        return None
    result, i = [], n
    while i > 0:
        result.append(choice[i])
        i -= choice[i] // step
    return sorted(result, reverse=True)


# ---------------------------------------------------------------- выдача

def start(sale, info, invoice_id, product_id):
    """Вызывается из main.py для каждого нового заказа. Возвращает True, если заказ взят в работу."""
    if not is_on():
        return False
    if str(product_id) in {str(x) for x in _config.get("manual_only") or []}:
        return False   # карточка выполняется вручную: автовыдача не берёт, уходит приветствие с графиком
    prod = (sale or {}).get("product") or {}
    sale_name = str(prod.get("name") or (sale or {}).get("name") or (info or {}).get("name") or "")
    key = str(product_id)
    product = _config.get("ggsel_products", {}).get(key)
    if not product:
        key = _match_by_title(sale_name)
        if not key:
            crew_hint(invoice_id, sale_name)
            return False
        product = _config["ggsel_products"][key]
        if not _get_record(invoice_id):
            _notify(f"ℹ️ Карточка {product_id} («{sale_name[:80]}») нет в настройках — "
                    f"выдаю как «{product.get('title', key)}» (по названию).")
    if product.get("kind") == "fortnite_keys":
        # В-баксы ключами: на автомате только «без входа» (и отряд); всё со входом — менеджер, уходит приветствие
        plan = _fnk_plan(product, info)
        if not plan["auto"]:
            return False
        if not byprice.configured():
            _notify(f"⚠️ Заказ {invoice_id}: {plan['title']} без входа — ByPrice не подключён (нет BPA_API_KEY), "
                    f"выдайте вручную.")
            return False
    needs_g2 = product.get("kind") == "g2bulk"
    needs_pup = product.get("kind") == "packetup_code"
    own = product.get("kind") in ("openrouter", "tg_premium", "fortnite_keys")   # не EpinBy
    if (needs_g2 and not g2bulk.KEY) or (needs_pup and not packetup.configured()) or \
            (not needs_g2 and not needs_pup and not own and not EPINBY_KEY):
        _notify(f"⚠️ Заказ {invoice_id}: нет ключа поставщика для «{product.get('title', '')}», "
                f"выдайте вручную.")
        return False
    if _get_record(invoice_id):
        return True  # уже обрабатывали
    _set_status(invoice_id, status="new", product_id=str(product_id), config_key=key, **_payout_from(info))
    info = dict(info or {})
    info["_product_name"] = sale_name
    t = threading.Thread(target=_deliver_safe, args=(invoice_id, product, info), daemon=True)
    t.start()
    return True


def _match_by_title(name):
    """
    Карточка, которой нет в настройках, по названию: правила title_rules в products.json —
    {"all": [слова, варианты через |], "none": [слова], "use": номер карточки-образца}.
    """
    low = str(name or "").lower().replace("ё", "е")
    if not low:
        return None
    for rule in _config.get("title_rules") or []:
        if not all(any(w in low for w in str(part).lower().split("|")) for part in rule.get("all") or []):
            continue
        if any(w.lower() in low for w in rule.get("none") or []):
            continue
        if str(rule.get("use")) in _config.get("ggsel_products", {}):
            return str(rule["use"])
    return None


def _resume_unfinished():
    """После перезапуска доделывает заказы, которые были в работе (повтор безопасен)."""
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        if rec.get("status") in ("new", "in_progress") and rec.get("plan"):
            print("Автовыдача: продолжаю заказ", inv)
            product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", ""))
            if product:
                threading.Thread(target=_deliver_safe, args=(inv, product, None, rec),
                                 daemon=True).start()


def _deliver_safe(invoice_id, product, info, resume=None):
    try:
        if product.get("kind") == "tg_stars":
            _deliver_stars(invoice_id, product, info, resume)
        elif product.get("kind") == "steam_topup":
            _deliver_steam(invoice_id, product, info, resume)
        elif product.get("kind") == "epinby_single":
            _deliver_single(invoice_id, product, info, resume)
        elif product.get("kind") == "g2bulk":
            _deliver_g2bulk(invoice_id, product, info, resume)
        elif product.get("kind") == "epinby_mix":
            _deliver_mix(invoice_id, product, info, resume)
        elif product.get("kind") == "fortnite_keys":
            _deliver_fnk(invoice_id, product, info, resume)
        elif product.get("kind") == "packetup_code":
            _deliver_packetup(invoice_id, product, info, resume)
        elif product.get("kind") == "epinby_voucher":
            _deliver_voucher(invoice_id, product, info, resume)
        elif product.get("kind") == "openrouter":
            _deliver_openrouter(invoice_id, product, info, resume)
        elif product.get("kind") == "tg_premium":
            _deliver_premium(invoice_id, product, info, resume)
        else:
            _deliver(invoice_id, product, info, resume)
    except Exception as e:
        _set_status(invoice_id, status="error", error=_hide(e)[:300])
        _notify(f"❗ Автовыдача, заказ {invoice_id}: внутренняя ошибка, выдайте вручную.\n"
                f"{_hide(e)[:300]}")


def _deliver(invoice_id, product, info, resume=None):
    title = product.get("title", "")
    if resume:
        player_id = resume["player_id"]
        plan = resume["plan"]
        amount = resume.get("amount")
    else:
        options = _options(info or {})
        amount = parse_uc_amount(_find_option(options, product["amount_option"]))
        player_id = parse_player_id(_find_option(options, product["id_option"]))
        if not amount or not player_id:
            _set_status(invoice_id, status="manual", error="не разобраны опции")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): не смог прочитать опции заказа, "
                    f"выдайте вручную.\nОпции: {options or info.get('options')}")
            return
        packs = {int(k): v["price"] for k, v in _config["uc_packs"].items() if not k.startswith("_")}
        plan = split_uc(amount, packs)
        if not plan:
            _set_status(invoice_id, status="manual", error=f"нельзя собрать {amount} UC")
            _notify(f"❗ Автовыдача, заказ {invoice_id}: {amount} UC нельзя собрать из пакетов, "
                    f"выдайте вручную. ID: {player_id}")
            return
        _set_status(invoice_id, status="new", player_id=player_id, amount=amount, plan=plan)

    plan_text = " + ".join(str(p) for p in plan)
    est = sum(_config["uc_packs"][str(p)]["price"] for p in plan)

    # проверка игрока
    cands = _uc_check_ids(plan)
    cands += [i for k, v in _config["uc_packs"].items() if not k.startswith("_") for i in v.get("ids", [])]
    verdict, nickname, answer = _check_player(cands, player_id, "pubg mobile")
    if verdict == "bad":
        _set_status(invoice_id, status="manual", error="неверный ID")
        if not DRY_RUN:
            _send_error_chat(invoice_id, MSG_BAD_ID.format(player_id=player_id))
        _notify(f"⚠️ Заказ {invoice_id}: игрок с ID {player_id} не найден. "
                f"Покупателю не писал, выдайте вручную.\nОтвет: {answer}")
        return

    who = f"{player_id}" + (f" ({nickname})" if nickname else "")
    if DRY_RUN:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {amount} UC → игрок {who}.\n"
                f"Купил бы: {plan_text} (≈ ${est:.2f}).\n"
                f"Ничего не куплено (DRY_RUN=1)." + _balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    done, failed = [], []
    via_g2, via_mzr = [], []
    for idx, size in enumerate(plan):
        # каждый пакет отдельно: если один не прошёл, остальные всё равно выдаём
        ok, err, via = _buy_uc_part(invoice_id, idx, size, _config["uc_packs"][str(size)]["ids"], player_id)
        if ok:
            done.append((f"{size} UC", via))
            if via == "G2Bulk":
                via_g2.append(size)
            if via == "MZR":
                via_mzr.append(size)
        else:
            failed.append((f"{size} UC", err))
    if failed:
        _set_status(invoice_id, status="manual", error="; ".join(f"{w}: {e}" for w, e in failed),
                    done=[w for w, _ in done])
        _send_error_chat(invoice_id, MSG_MANUAL)
        _notify(_partial_report(invoice_id, "", who, f"{amount} UC" if amount else "", done, failed)
                + _balance_line() + (_mzr_balance_line() if via_mzr or any("MZR" in e for _, e in failed) else "")
                + (_g2_balance_line() if via_g2 or any("G2Bulk" in e for _, e in failed) else ""))
        return
    done = [int(w.split()[0]) for w, _ in done]

    _set_status(invoice_id, status="done", done=done)
    _send_chat(invoice_id, MSG_DONE)
    g2_note = (f"\n🔁 Через MZR: {' + '.join(map(str, via_mzr))} UC" if via_mzr else "") + \
              (f"\n🔁 Через G2Bulk: {' + '.join(map(str, via_g2))} UC" if via_g2 else "")
    _notify(f"✅ Заказ {invoice_id} выдан автоматически: {amount} UC ({plan_text}) → {who}."
            + g2_note + _profit_line(invoice_id) + _balance_line()
            + (_mzr_balance_line() if via_mzr else "") + (_g2_balance_line() if via_g2 else ""))


def _uc_parts(invoice_id):
    return dict((_get_record(invoice_id) or {}).get("uc_parts") or {})


def _set_uc_part(invoice_id, idx, value):
    with _lock:
        state = _load_state()
        rec = state.get(invoice_id, {"ts": time.time()})
        parts = dict(rec.get("uc_parts") or {})
        parts[str(idx)] = value
        rec["uc_parts"] = parts
        state[invoice_id] = rec
        _save_state(state)


def _pack_amount(name):
    """«105 BC» -> 105, «510» -> 510, «50 + 5 Gold» -> 55; «Strike Pass Elite» -> None."""
    text = _ep_clean(name)
    if not re.fullmatch(r"\d[\d\s,]*(?:\+\s*\d[\d,]*)*\s*[a-zа-я]*", text):
        return None
    return _parse_number(text)


UNSURE = "⚠️"   # причина начинается с этого знака: заказ у поставщика мог пройти


def _ep_human(err, definitive):
    """Ошибка EpinBy -> коротко и по-русски. Неясный исход помечается UNSURE."""
    err = str(err or "")
    if not definitive:
        if "долго" in err or "TIMEOUT" in err or "статус" in err:
            return f"{UNSURE} EpinBy ещё выполняет заказ — возможно, уже выдано. Сначала проверьте в EpinBy"
        if "сеть" in err:
            return f"{UNSURE} EpinBy не ответил — возможно, уже выдано. Сначала проверьте в EpinBy"
        return f"{UNSURE} EpinBy: исход неизвестен ({err[:120]}). Сначала проверьте в EpinBy"
    parts = []
    for one in err.split("; "):
        m = re.search(r"товар (\d+)[^)]*\):\s*(.*)$", one)
        pid, what = (m.group(1), m.group(2)) if m else (None, one)
        low = what.lower()
        if "product id is invalid" in low or "not found" in low:
            what = "товар снят с продажи"
        elif "failed" in low:
            what = "заказ не прошёл"
        elif "canceled" in low or "cancelled" in low or "refunded" in low or "rejected" in low or "expired" in low:
            what = "заказ отменён"
        elif "мало денег" in low or "insufficient" in low:
            what = "мало денег на балансе"
        parts.append(f"{what} (товар {pid})" if pid else what)
    return "EpinBy: " + "; ".join(dict.fromkeys(parts))


def _buy_with_fallback(invoice_id, idx, label, ids, player_id, g2_buy, mzr_buy=None, ep_missing=None):
    """
    Одна часть заказа: EpinBy (основной и запасные товары) -> MZR (если mzr_buy) -> G2Bulk.
    К следующему поставщику идём, только если предыдущий часть ТОЧНО не выдал.
    -> (успех, ошибка, у кого)

    Защита от дублей:
      * переход дальше — только при «точно не выдано» (отказ или FAILED/CANCELED);
        обрыв связи или долгое выполнение — ручная выдача, следующих поставщиков не трогаем;
      * перед переходом часть помечается в состоянии ("mzr", "g2"), поэтому после перезапуска
        бота предыдущий поставщик по этой части больше не вызывается;
      * в MZR и G2Bulk покупка подписана номером заказа и части, повтор находит прежний заказ.
    """
    mark = _uc_parts(invoice_id).get(str(idx))
    if mark == "ep_done":
        return True, None, "EpinBy"
    if mark == "mzr_done":
        return True, None, "MZR"
    if mark == "g2_done":
        return True, None, "G2Bulk"
    rec_err = lambda key: (_get_record(invoice_id) or {}).get(f"{key}_{idx}")
    use_mzr = mzr_buy is not None and mzr.configured()
    if mark not in ("mzr", "g2"):
        if ids:
            ok, _, err, definitive = _buy_ids_ex(invoice_id, idx, label, ids, player_id)
            if ok:
                _set_uc_part(invoice_id, idx, "ep_done")
                return True, None, "EpinBy"
            ep_err = _ep_human(err, definitive)
            if not definitive:
                return False, ep_err, None
        else:
            # товара нет в разрешённых категориях EpinBy — в EpinBy ничего не покупали, сразу дальше
            ep_err = ep_missing or "EpinBy: товара нет"
        _set_status(invoice_id, **{f"ep_err_{idx}": ep_err})
        if use_mzr and not MZR_DRY_RUN:
            _set_uc_part(invoice_id, idx, "mzr")    # дальше — MZR, EpinBy больше не трогаем
            if ids:
                _notify(f"ℹ️ Заказ {invoice_id}: {label} — в EpinBy не прошло, беру в MZR.\n{ep_err}")
            mark = "mzr"
        elif use_mzr:
            _set_status(invoice_id, **{f"mzr_err_{idx}": "не пробовал (тестовый режим MZR_DRY_RUN=1)"})
    if mark == "mzr":
        ok, err, definitive = mzr_buy()
        if ok:
            _set_uc_part(invoice_id, idx, "mzr_done")
            return True, None, "MZR"
        _set_status(invoice_id, **{f"mzr_err_{idx}": err})
        head = f"{rec_err('ep_err') or 'EpinBy: не выдал'}\nMZR: {err}"
        if not definitive:
            return False, head, None
    if mark != "g2":
        head = rec_err("ep_err") or "EpinBy: не выдал"
        if rec_err("mzr_err"):
            head += f"\nMZR: {rec_err('mzr_err')}"
        if g2_buy is None or not (G2_UC_FALLBACK and g2bulk.KEY):
            return False, head, None
        if G2_DRY_RUN:
            return False, head + "\nG2Bulk: не пробовал (тестовый режим G2BULK_DRY_RUN=1)", None
        _set_uc_part(invoice_id, idx, "g2")      # дальше — только G2Bulk
        where = "в EpinBy и MZR" if rec_err("mzr_err") and "не пробовал" not in rec_err("mzr_err") else "в EpinBy"
        _notify(f"ℹ️ Заказ {invoice_id}: {label} — {where} не прошло, беру в G2Bulk.\n{head}")
    ok, err = g2_buy()
    if ok:
        _set_uc_part(invoice_id, idx, "g2_done")
        return True, None, "G2Bulk"
    head = rec_err("ep_err") or "EpinBy: не выдал"
    if rec_err("mzr_err"):
        head += f"\nMZR: {rec_err('mzr_err')}"
    return False, f"{head}\nG2Bulk: {err}", None


# ---------------------------------------------------------------- MZR Games

def _mzr_buy_one(invoice_id, slot, kind, offer, player_id):
    """
    Одна покупка в MZR. -> (успех, ошибка, точно_не_выдано)
    Подпись comment = номер заказа + слот: после перезапуска заказ находится по ней,
    второй раз не покупаем. Если исход неясен — только ручная проверка.
    """
    name = str(offer.get("title") or offer.get("id"))
    comment = f"ggsel-{_ik(invoice_id)}-{slot}"[:50]
    parts = dict((_get_record(invoice_id) or {}).get("mzr_parts") or {})
    part = parts.get(str(slot)) or {}
    oid = part.get("order_id")
    status, text = "PROCESSING", ""

    if not oid and part.get("attempted"):
        try:
            found = mzr.find_order(comment)
        except mzr.MzrError as e:
            return False, f"{name}: не смог проверить историю MZR ({_hide(e.message)[:120]}), проверьте вручную (подпись {comment})", False
        if not found:
            return False, f"{name}: покупка в MZR прервалась, заказа с подписью {comment} нет — проверьте в MZR", False
        oid = found.get("id")

    if not oid:
        parts[str(slot)] = {"attempted": True, "ts": time.time()}
        _set_status(invoice_id, mzr_parts=parts)
        try:
            if kind == "pubgMobile":
                oid, status, text = mzr.buy_uc(offer["id"], player_id, comment)
            else:
                oid, status, text = mzr.buy_topup(kind, offer["id"], player_id, comment)
        except mzr.MzrError as e:
            if e.definitive:
                parts[str(slot)] = {}
                _set_status(invoice_id, mzr_parts=parts)
                if e.no_money:
                    _notify("💸 На балансе MZR не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    return False, "мало денег на балансе MZR", True
                return False, f"{name}: {_hide(e.message)[:200]}", True
            # исход неизвестен: ищем заказ по подписи
            for _ in range(6):
                time.sleep(10)
                try:
                    found = mzr.find_order(comment)
                except mzr.MzrError:
                    found = None
                if found:
                    oid, status = found.get("id"), str(found.get("status") or "PROCESSING").upper()
                    break
            if not oid:
                return False, (f"{name}: MZR не ответил ({_hide(e.message)[:100]}) — возможно, уже выдано, "
                               f"проверьте в MZR (подпись {comment})"), False
        parts[str(slot)] = {"attempted": True, "ts": part.get("ts") or time.time(), "order_id": oid}
        _set_status(invoice_id, mzr_parts=parts)
        if status in EP_FAILED:
            return False, f"{name} (MZR #{oid}): не выдано{f' — {text}' if text else ''}, деньги вернулись на баланс MZR", True

    if status not in EP_DONE:
        status = _poll(lambda: mzr.get_order(oid).get("status"), EP_DONE | EP_FAILED, f"MZR #{oid}",
                       notice=lambda m: _notify(
                           f"⏳ Заказ {invoice_id}: {name} — MZR выполняет уже {m} мин, жду ответа. "
                           f"Вручную не выдавайте, чтобы не было дубля."))
    if status in EP_DONE:
        price = offer.get("unit_price")
        try:
            price = float(mzr.get_order(oid).get("total_price") or price)
        except Exception:
            pass
        _cost_add(invoice_id, f"mzr:{slot}", price, "MZR")
        print(f"Заказ {invoice_id}: {name} выдано (MZR #{oid})")
        return True, None, False
    if status in EP_FAILED:
        return False, f"{name} (MZR #{oid}): статус {status}, деньги вернулись на баланс MZR", True
    return False, f"{name} (MZR #{oid}): долго выполняется — возможно, уже выдано, проверьте в MZR", False


def _mzr_uc_packs():
    """Пакеты UC в MZR (PUBG Mobile): {количество: оффер}, самый дешёвый из доступных."""
    packs = {}
    for it in mzr.pubg_offers():
        qty = mzr.uc_amount(it.get("title"))
        if not qty or it.get("unit_price") is None:
            continue
        if it.get("stock") is not None and int(it.get("stock") or 0) <= 0:
            continue
        if qty not in packs or float(it["unit_price"]) < float(packs[qty]["unit_price"]):
            packs[qty] = it
    return packs


def _mzr_uc_buy(invoice_id, idx, size, player_id):
    """size UC в MZR (одним пакетом или сборкой). -> (успех, ошибка, точно_не_выдано)"""
    try:
        packs = _mzr_uc_packs()
    except mzr.MzrError as e:
        return False, f"каталог не получен ({_hide(e.message)[:120]})", True   # ничего не куплено
    sizes = g2bulk.split(int(size), {q: float(o["unit_price"]) for q, o in packs.items()})
    if not sizes:
        return False, (f"нет пакета {size} UC, собрать тоже нельзя "
                       f"(в MZR есть: {', '.join(map(str, sorted(packs))) or 'ничего'})"), True
    given = []
    for j, q in enumerate(sizes):
        ok, err, definitive = _mzr_buy_one(invoice_id, f"uc{idx}-{j}", "pubgMobile", packs[q], player_id)
        if not ok:
            if given:
                # часть уже выдана — у G2Bulk брать нельзя, иначе будет перебор
                return False, err + f" (из этого пакета в MZR уже выдано: {' + '.join(map(str, given))} UC)", False
            return False, err, definitive
        given.append(q)
    return True, None, False


MZR_PUBG_PACKS = {"category": r"^\s*pubg\s*mobile\s*$"}   # регион «PUBG Mobile»: Prime, Elite Pass, наборы


def _mzr_named_offer(names):
    """
    Набор / Prime / Elite Pass в MZR: регион «PUBG Mobile» (категория), затем PUBG Web Purchase.
    Ровно один товар по словам названия. -> (kind, оффер) или (None, None).
    """
    pools = []
    try:
        kind, packs, err = _mzr_game(MZR_PUBG_PACKS)
        if not err:
            pools.append((kind, packs))
    except mzr.MzrError:
        pass
    try:
        pools.append(("pubgWeb", mzr.web_offers()))
    except mzr.MzrError:
        pass
    if not pools:
        raise mzr.MzrError("каталог PUBG в MZR не получен")
    for want in names:
        if not want:
            continue
        w = _g2_words(want)
        if not (w - {"pas", "pack"}):
            continue
        for kind, items in pools:       # первый подходящий регион, внутри — ровно один товар
            hits = [o for o in items if not mzr.uc_amount(o.get("title")) and _g2_words(o.get("title")) == w]
            if len(hits) == 1:
                return kind, hits[0]
    return None, None


def _mzr_game(rule):
    """
    Игра в MZR по правилу карточки "mzr": {"category": "регулярка названия категории", "exclude": "..."}.
    -> (kind, пакеты [{id, title, unit_price}], ошибка). Только если категория ровно одна и покупается по ID.
    """
    want = re.compile(rule.get("category") or "^$", re.I)
    ex = re.compile(rule["exclude"], re.I) if rule.get("exclude") else None
    cats = [c for c in mzr.categories() if c.get("is_auto") and want.search(str(c.get("name") or ""))
            and not (ex and ex.search(str(c.get("name") or "")))]
    if len(cats) != 1:
        names = ", ".join(str(c.get("name")) for c in cats) or "нет"
        return None, [], f"игра не найдена однозначно (подходят: {names})"
    guide = mzr.game_guide(cats[0]["id"])
    kind = mzr.guide_kind(guide)
    if not kind:
        return None, [], f"«{cats[0].get('name')}» в MZR продаётся кодами, не по ID"
    need = {str(f.get("key")) for f in guide.get("fields") or [] if f.get("required")} - {"player_id", "callback_url"}
    if need:
        return None, [], f"«{cats[0].get('name')}» требует ещё поля: {', '.join(sorted(need))}"
    return kind, [p for p in guide.get("packages") or [] if p.get("id")], None


def _mzr_game_part_buy(invoice_id, idx, part, rule, player_id):
    """Часть заказа другой игры (Arena Breakout и т.п.) в MZR. -> (успех, ошибка, точно_не_выдано)"""
    try:
        kind, packs, err = _mzr_game(rule)
    except mzr.MzrError as e:
        return False, f"каталог не получен ({_hide(e.message)[:120]})", True
    if err:
        return False, err, True
    if part.get("amount"):
        # только пакет ровно того же размера: «510» (как реальное количество) или «500» (как у EpinBy)
        amount = int(part["amount"])
        ep_base = _pack_amount(part.get("ep_name") or "")
        hits = []
        for pk in packs:
            nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", str(pk.get("title") or ""))]
            if nums and (sum(nums) == amount or (len(nums) == 1 and ep_base and nums[0] == ep_base)):
                hits.append(pk)
        if len(hits) != 1:
            return False, (f"в MZR нет пакета ровно {amount} (или подходит не один; есть: "
                           f"{', '.join(str(pk.get('title')) for pk in packs)[:200] or 'нет пакетов'})"), True
        offer = hits[0]
    else:
        offer = None
        for want in (part["label"], part.get("want")):
            if not want:
                continue
            w = _g2_words(want)
            found = [pk for pk in packs if _g2_words(pk.get("title")) == w]
            if len(found) == 1:
                offer = found[0]
                break
        if not offer:
            return False, f"«{part.get('want') or part['label']}» нет в каталоге MZR (или подходит не один товар)", True
    return _mzr_buy_one(invoice_id, f"p{idx}", kind, offer, player_id)


def _mzr_part_buy(invoice_id, idx, part, player_id):
    """Часть заказа наборов PUBG в MZR. -> (успех, ошибка, точно_не_выдано)"""
    try:
        kind, offer = _mzr_named_offer([part["label"], part.get("want")])
    except mzr.MzrError as e:
        return False, f"каталог не получен ({_hide(e.message)[:120]})", True   # ничего не куплено
    if not offer:
        return False, f"«{part.get('want') or part['label']}» нет в каталоге MZR (или подходит не один товар)", True
    return _mzr_buy_one(invoice_id, f"p{idx}", kind, offer, player_id)


def _mzr_balance_line():
    try:
        bal = mzr.balance()
    except Exception as e:
        print("Баланс MZR не получен:", _hide(e)[:150])
        return "\n💰 Баланс MZR: не удалось получить"
    line = f"\n💰 Баланс MZR: ${bal:.2f}"
    if bal < MZR_LOW_BALANCE:
        line += f"\n⚠️ Баланс MZR ниже ${MZR_LOW_BALANCE:.0f} — пора пополнить!"
    return line


def _mzr_startup_report():
    if not mzr.KEY:
        return ""
    head = mzr.status_line()
    if not mzr.configured():
        return head
    mode = " (тест: MZR_DRY_RUN=1, не покупает)" if MZR_DRY_RUN else ""
    lines = [f"🔁 MZR — второй поставщик UC и наборов PUBG{mode}. {head}"]
    try:
        packs = _mzr_uc_packs()
        miss = [k for k in _config.get("uc_packs", {}) if not k.startswith("_")
                and not g2bulk.split(int(k), {q: float(o["unit_price"]) for q, o in packs.items()})]
        lines.append("UC в MZR: " + (", ".join(f"{q} (${float(o['unit_price']):.2f})" for q, o in sorted(packs.items()))
                                     or "❗ пакетов нет")
                     + (f"\n❗ нельзя собрать в MZR: {', '.join(miss)}" if miss else ""))
    except Exception as e:
        lines.append(f"⚠️ UC в MZR: каталог не получен ({_hide(e)[:120]})")
    games = {}
    for v in _config.get("ggsel_products", {}).values():
        if isinstance(v, dict) and isinstance(v.get("mzr"), dict):
            games.setdefault(v["mzr"].get("category"), (v.get("title") or v["mzr"].get("category"), v["mzr"]))
    for title, rule in games.values():
        try:
            kind, packs, err = _mzr_game(rule)
            lines.append(f"MZR для «{title}»: " + (f"❗ {err}" if err else
                         ", ".join(str(pk.get("title")) for pk in packs)[:400] or "❗ пакетов нет"))
        except Exception as e:
            lines.append(f"⚠️ MZR для «{title}»: каталог не получен ({_hide(e)[:120]})")
    names = []
    for v in _config.get("ggsel_products", {}).values():
        if isinstance(v, dict) and (v.get("g2_fallback") or {}).get("match") == "pubg mobile":
            names += [n for n in v.get("check_names", []) if n not in names]
    if names:
        try:
            found, missing = [], []
            for n in names:
                kind, o = _mzr_named_offer([n])
                (found if o else missing).append(f"{n} → {o.get('title')}" if o else n)
            lines.append(f"Наборы в MZR: найдено {len(found)} из {len(names)}"
                         + (f"\n❗ нет в MZR: {', '.join(missing)}" if missing else ""))
        except Exception as e:
            lines.append(f"⚠️ Наборы в MZR: каталог не получен ({_hide(e)[:120]})")
    return "\n".join(lines)


def _partial_report(invoice_id, title, who, ordered, done, failed):
    """
    Итог, если выдано не всё. done — [(что, у кого)], failed — [(что, причина)].
    Чётко: что выдано, что осталось выдать вручную и почему.
    """
    unsure = [what for what, why in failed if UNSURE in why]
    head = "выдан не полностью" if done else "не выдан"
    lines = [f"❗ Заказ {invoice_id}{f' ({title})' if title else ''} {head} — доделайте вручную",
             f"Игрок: {who}"]
    if ordered:
        lines.append(f"Заказано: {ordered}")
    if done:
        lines.append("✅ Выдано: " + " + ".join(f"{what} ({via})" for what, via in done))
    else:
        lines.append("✅ Выдано: ничего")
    lines.append("❌ Осталось выдать: " + " + ".join(what for what, _ in failed))
    for what, why in failed:
        lines.append(f"\nПочему не выдано {what}:")
        lines += [f"• {line}" for line in str(why).splitlines() if line.strip()]
    if unsure:
        lines.append(f"\n⚠️ {', '.join(unsure)}: заказ у поставщика мог пройти. "
                     f"Проверьте в EpinBy, прежде чем выдавать вручную, — иначе будет дубль.")
    lines.append("Покупателю не писал.")
    return "\n".join(lines)


def _g2_game_for(rule):
    """Код игры в G2Bulk по правилу g2_fallback: {"game": код} или {"match": "часть названия"}."""
    if rule.get("game"):
        return str(rule["game"])
    want = str(rule.get("match") or "").lower()
    if want == "pubg mobile":
        return _g2_pubg_game()
    key = "game:" + want
    if key in _g2_pubg_cache:
        return _g2_pubg_cache[key]
    found = []
    for g in g2bulk.games():
        if isinstance(g, dict):
            code = g.get("code") or g.get("slug") or g.get("game") or g.get("id")
            name = str(g.get("name") or g.get("title") or code or "")
        else:
            code = name = str(g)
        if want and want in f"{name} {code}".lower().replace("_", " ").replace("-", " "):
            found.append((str(code), name))
    exact = [c for c, n in found if n.strip().lower() == want]
    game = exact[0] if len(exact) == 1 else (found[0][0] if len(found) == 1 else None)
    _g2_pubg_cache[key] = game
    return game


_G2_NOISE = {"pubg", "mobile", "global", "gl", "blood", "strike", "bloodstrike", "arena", "breakout",
             "infinity", "infinite", "the", "of", "for", "item"}


def _g2_words(text):
    """Слова названия без названия игры; «months» = «month»."""
    out = set()
    for w in _words(text):
        if w in _G2_NOISE:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") else w)
    return out


def _g2_named_item(game, names):
    """
    Товар каталога G2Bulk для части заказа. Совпасть должны ВСЕ слова (кроме названия игры),
    порядок не важен: «Strike Pass Elite» = «Elite Strike Pass», но «Prime» ≠ «Prime Plus».
    Только если такой товар ровно один.
    """
    items = [it for it in g2bulk.catalogue(game) if not _pack_amount(it.get("name"))]
    for want in names:
        if not want:
            continue
        exact = [it for it in items if _ep_clean(it.get("name")) == _ep_clean(want)]
        if len(exact) == 1:
            return exact[0]
        w = _g2_words(want)
        if not (w - {"pas", "pack"}):
            continue
        hits = [it for it in items if _g2_words(it.get("name")) == w]
        if len(hits) == 1:
            return hits[0]
    return None


def _g2_currency_packs(game, ep_name):
    """Пакеты валюты в G2Bulk той же единицы, что у EpinBy («105 BC» -> «bc», потом без единицы)."""
    unit = re.sub(r"[\d\s,+]", " ", _ep_clean(ep_name or "")).strip()
    for u in ([unit] if unit else []) + [""]:
        packs = g2bulk.denominations(game, u)
        if packs:
            return packs
    # другая единица: берём, только если в каталоге она одна
    units = set()
    for it in g2bulk.catalogue(game):
        m = re.match(r"^\s*\d[\d,]*(?:\s*\+\s*\d[\d,]*)*\s*([a-zA-Zа-яА-Я ]*?)\s*(?:\(.*)?$", str(it.get("name") or ""))
        if m:
            units.add(g2bulk._norm(m.group(1)))
    if len(units) == 1:
        return g2bulk.denominations(game, units.pop())
    return {}


def _g2_part_buy(invoice_id, idx, part, rule, player_id):
    """Часть заказа наборов в G2Bulk. -> (успех, ошибка)"""
    try:
        game = _g2_game_for(rule)
    except Exception as e:
        return False, f"список игр не получен ({_hide(e)[:120]})"
    if not game:
        return False, f"игра «{rule.get('match') or rule.get('game')}» не найдена в G2Bulk однозначно"
    try:
        if part.get("amount"):
            # только пакет ровно того же размера: у разных поставщиков бонусы считаются по-разному
            # («500» у EpinBy = 510), и сборка из мелких пакетов может выдать не то количество
            packs = _g2_currency_packs(game, part.get("ep_name") or part["label"])
            amount = int(part["amount"])
            if amount not in packs:
                return False, (f"в G2Bulk нет пакета ровно {amount} "
                               f"(есть: {', '.join(map(str, sorted(packs))) or 'нет пакетов'})")
            names = [packs[amount][0]]
        else:
            item = _g2_named_item(game, [part["label"], part.get("want")])
            if not item:
                return False, f"«{part.get('want') or part['label']}» нет в каталоге G2Bulk (или подходит не один товар)"
            names = [str(item.get("name"))]
    except Exception as e:
        return False, f"каталог не получен ({_hide(e)[:120]})"
    given = []
    for j, name in enumerate(names):
        ok, err, _ = _g2_buy_one(invoice_id, f"p{idx}-{j}", game, name, player_id, None)
        if not ok:
            if given:
                err += f" (из этой части в G2Bulk уже выдано: {', '.join(given)})"
            return False, err
        given.append(name)
    return True, None


def _part_ids(invoice_id, idx, ids, extra=None):
    """
    Список товаров EpinBy для части заказа фиксируется при первой попытке.
    После перезапуска бот идёт ровно по нему (каталог мог измениться) — так не появится
    второй заказ у другого товара, пока первый ещё выполняется.
    """
    key = f"ids_{idx}"
    frozen = (_get_record(invoice_id) or {}).get(key)
    if frozen:
        return [int(i) for i in frozen]
    full = list(ids) + [i for i in (extra() if extra else []) if i not in ids]
    _set_status(invoice_id, **{key: full})
    return full


def _buy_uc_part(invoice_id, idx, size, ids, player_id):
    """
    Один пакет UC: EpinBy (только разрешённые категории, см. _uc_ep_ids) -> MZR -> G2Bulk.
    -> (успех, ошибка, у кого куплено). ids из настроек больше не покупаются (старые категории).

    Защита от дублей:
      * дальше идём только при «точно не выдано» (отказ, FAILED или пакета нет в EpinBy);
      * перед переходом пакет помечается в состоянии ("mzr", "g2"), после перезапуска бота
        предыдущий поставщик по этому пакету больше не вызывается;
      * заказ, начатый до обновления, доделывается ровно по прежнему списку товаров.
    """
    frozen = (_get_record(invoice_id) or {}).get(f"ids_{idx}")
    missing = None
    if frozen:
        ids = [int(i) for i in frozen]
    else:
        ids, missing = _uc_ep_ids(size)
        if ids:
            ids = _part_ids(invoice_id, idx, ids)
    return _buy_with_fallback(invoice_id, idx, f"{size} UC", ids, player_id,
                              lambda: _g2_uc_buy(invoice_id, idx, size, player_id),
                              lambda: _mzr_uc_buy(invoice_id, idx, size, player_id), ep_missing=missing)


def _g2_pubg_game(fresh=False):
    """Код PUBG Mobile (глобальной версии) в G2Bulk."""
    if G2_PUBG_GAME:
        return G2_PUBG_GAME
    if _g2_pubg_cache.get("game") and not fresh:
        return _g2_pubg_cache["game"]
    found = []
    for g in g2bulk.games():
        if isinstance(g, dict):
            code = g.get("code") or g.get("slug") or g.get("game") or g.get("id")
            name = str(g.get("name") or g.get("title") or code or "")
        else:
            code = name = str(g)
        text = f"{name} {code}".lower().replace("_", " ").replace("-", " ")
        if "pubg" not in text or not re.search(r"mobile|\bm\b|pubgm", text):
            continue
        if re.search(r"\bkr\b|korea|vietnam|\bvn\b|\bvng\b|india|bgmi|lite|\btw\b|taiwan|japan|\bjp\b|\bcn\b|china", text):
            continue
        found.append((str(code), name))
    _g2_pubg_cache["found"] = found
    exact = [c for c, n in found if re.sub(r"\s+", " ", n).strip().lower() == "pubg mobile"]
    if len(exact) == 1:
        _g2_pubg_cache["game"] = exact[0]      # «PUBG Mobile», а не «PUBG Mobile Instant»
    else:
        _g2_pubg_cache["game"] = found[0][0] if len(found) == 1 else None
    return _g2_pubg_cache["game"]


_g2_pubg_cache = {}


def _g2_uc_buy(invoice_id, idx, size, player_id):
    """Покупает size UC в G2Bulk (одним или несколькими пакетами). -> (успех, ошибка)"""
    try:
        game = _g2_pubg_game()
    except Exception as e:
        return False, f"список игр не получен ({_hide(e)[:120]})"
    if not game:
        return False, "PUBG Mobile не найден однозначно — задайте G2BULK_PUBG_GAME"
    try:
        packs = _g2_uc_packs(game)
    except Exception as e:
        return False, f"каталог не получен ({_hide(e)[:120]})"
    sizes = g2bulk.split(int(size), {q: p for q, (_, p) in packs.items()})
    if not sizes:
        return False, (f"нет пакета {size} UC, собрать тоже нельзя "
                       f"(в G2Bulk есть: {', '.join(map(str, sorted(packs))) or 'ничего'})")
    given = []
    for j, s in enumerate(sizes):
        ok, err, _ = _g2_buy_one(invoice_id, f"uc{idx}-{j}", game, packs[s][0], player_id, None)
        if not ok:
            if given:
                err += f" (из этого пакета в G2Bulk уже выдано: {' + '.join(map(str, given))} UC)"
            return False, err
        given.append(s)
    return True, None


_UC_NOISE = {"uc", "global", "gl", "pubg", "mobile", "pubgm", "instant", "auto", "topup", "top", "up",
             "direct", "id", "by", "via", "fast", "unknown", "cash", "region", "all"}


def _g2_uc_name(name):
    """«60 UC», «60 UC Global», «PUBG Mobile 60 UC», «UC 60», «60+6 UC (Instant)» -> 60 / 66; иначе None."""
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", str(name or "")).lower().replace("ю", "u")
    if re.fullmatch(r"\s*\d[\d,]*(?:\s*\+\s*\d[\d,]*)*\s*", text):
        # в G2Bulk у PUBG Mobile пакеты UC названы просто числом: «60», «660», «985»
        return sum(int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", text))
    if not re.search(r"\buc\b|\d\s*uc\b|\buc\s*\d", text):
        return None
    nums = re.findall(r"\d[\d,]*(?:\s*\+\s*\d[\d,]*)*", text)
    if len(nums) != 1:
        return None
    words = set(re.findall(r"[a-zа-я]+", text))
    if words - _UC_NOISE:
        return None            # «Prime», «Pass», «Royale», «Pack» и прочее — не пакет UC
    return sum(int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", nums[0]))


def _g2_uc_packs(game):
    """Пакеты UC в каталоге G2Bulk: {количество: (название, цена)}."""
    result = {}
    for item in g2bulk.catalogue(game):
        qty = _g2_uc_name(item.get("name"))
        price = item.get("amount")
        if not qty or price is None:
            continue
        if qty not in result or float(price) < result[qty][1]:
            result[qty] = (str(item.get("name")), float(price))
    return result


def _uc_fallback_report():
    if not (G2_UC_FALLBACK and g2bulk.KEY and EPINBY_KEY):
        return ""
    lines = []
    mode = " (тест: G2BULK_DRY_RUN=1, не покупает)" if G2_DRY_RUN else ""
    lines.append(f"⏳ Ответа поставщика жду до {POLL_TIMEOUT / 3600:g} ч, к запасному перехожу только при отказе.")
    rules = {}
    for v in _config.get("ggsel_products", {}).values():
        if isinstance(v, dict) and isinstance(v.get("g2_fallback"), dict):
            r = v["g2_fallback"]
            rules[r.get("game") or r.get("match")] = r
    for label, r in rules.items():
        if (r.get("match") or "") == "pubg mobile":
            continue
        try:
            game = _g2_game_for(r)
            lines.append(f"🔁 Запасной G2Bulk для «{label}»: " + (f"игра {game}" if game else "❗ игра не найдена"))
        except Exception as e:
            lines.append(f"⚠️ Запасной G2Bulk для «{label}»: {_hide(e)[:100]}")
    try:
        game = _g2_pubg_game(fresh=True)
    except Exception as e:
        return "\n".join([f"⚠️ Запасной G2Bulk для UC: список игр не получен ({_hide(e)[:120]})"] + lines)
    if not game:
        found = _g2_pubg_cache.get("found") or []
        what = ("несколько похожих: " + ", ".join(f"{n} ({c})" for c, n in found)) if found else "PUBG Mobile не найден"
        return "\n".join([f"⚠️ Запасной G2Bulk для UC выключен: {what}. Задайте G2BULK_PUBG_GAME."] + lines)
    try:
        packs = _g2_uc_packs(game)
        miss = [k for k in _config.get("uc_packs", {}) if not k.startswith("_")
                and not g2bulk.split(int(k), {q: p for q, (_, p) in packs.items()})]
        if miss:
            # покажем, как называются товары с числами, — чтобы понять, почему пакет не узнан
            odd = [str(it.get("name")) for it in g2bulk.catalogue(game)
                   if re.search(r"\d", str(it.get("name"))) and not _g2_uc_name(it.get("name"))]
            if odd:
                lines.append("ℹ️ Не узнал как пакеты UC: " + "; ".join(odd)[:700])
        lines.insert(0, f"🔁 Запасной G2Bulk для UC и наборов PUBG{mode}: игра {game}, пакеты {', '.join(map(str, sorted(packs))) or '❗ нет'}"
                     + (f"\n❗ нельзя собрать в G2Bulk: {', '.join(miss)}" if miss else ""))
    except Exception as e:
        lines.insert(0, f"⚠️ Запасной G2Bulk для UC: каталог {game} не получен ({_hide(e)[:120]})")
    return "\n".join(lines)


def _buy_pack(invoice_id, idx, size, player_id):
    """Покупает один пакет UC, перебирая основной и запасные товары. -> (успех, product_id, ошибка)"""
    return _buy_ids(invoice_id, idx, f"{size} UC", _config["uc_packs"][str(size)]["ids"], player_id)


def _buy_ids(invoice_id, idx, label, ids, player_id):
    """Покупает одну часть заказа в EpinBy, перебирая основной и запасные товары."""
    return _buy_ids_ex(invoice_id, idx, label, ids, player_id)[:3]


def _buy_ids_ex(invoice_id, idx, label, ids, player_id, server_id=None):
    """
    -> (успех, product_id, ошибка, точно_не_выдано).
    точно_не_выдано = True, только если по каждому товару EpinBy сразу отказал
    или заказ закончился FAILED/CANCELED. При обрыве сети или долгом выполнении — False:
    заказ мог пройти, и брать товар у другого поставщика нельзя (будет дубль).
    """
    size = label
    last_err = "нет товаров"
    errors = []
    for pid in ids:
        key = f"ggsel-{_ik(invoice_id)}-{idx}-{pid}"
        body = {"product_id": pid, "qty": 1, "player_id": player_id}
        if server_id:
            body["server_id"] = server_id
        order = None
        for attempt in range(NET_RETRIES):
            try:
                order = epinby_post("/order", body, idem_key=key)
                break
            except EpinbyError as e:
                if e.code == "INSUFFICIENT_FUNDS":
                    _notify("💸 На балансе EpinBy не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    return False, pid, "; ".join(errors + ["мало денег на балансе EpinBy"]), True
                last_err = f"{size} (товар {pid}): {e.code} {e.message}"
                break
            except Exception as e:
                # сеть: заказ мог создаться, поэтому повторяем с ТЕМ ЖЕ ключом - дубля не будет
                last_err = f"{size} (товар {pid}): сеть: {_hide(e)[:150]}"
                time.sleep(min(5 * 2 ** attempt, 120))
        if order is None:
            if "сеть" in last_err:
                # не знаем, создан ли заказ - запасной брать нельзя, иначе возможна двойная выдача
                return False, pid, last_err, False
            errors.append(last_err)
            print(f"Заказ {invoice_id}: {last_err}, пробую запасной")
            continue

        status = _wait_order(order.get("order_id"), order.get("status"), notice=lambda m, pid=pid: _notify(
            f"⏳ Заказ {invoice_id}: {size} — EpinBy выполняет уже {m} мин, жду окончательного ответа "
            f"(до {POLL_TIMEOUT / 3600:g} ч). Вручную не выдавайте, чтобы не было дубля."))
        if status in EP_DONE:
            _cost_add(invoice_id, f"ep:{idx}", _ep_price(pid, order), "EpinBy")
            redeem = _ep_manual_redeem(order.get("order_id"))
            if redeem is not None:
                # деньги ушли, но вместо пополнения пришёл код: к другому поставщику не идём (двойная покупка)
                _notify(f"❗ Заказ {invoice_id}: {size} — EpinBy #{order.get('order_id')} вместо пополнения выдал "
                        f"код для ручной активации. На аккаунт {player_id} ничего не зачислено.\n{redeem}\n"
                        f"Код можно отправить покупателю: активировать его он должен сам, со своего аккаунта "
                        f"Midasbuy (за другого Midasbuy не даёт).")
                return False, pid, (f"{size} (товар {pid}, EpinBy #{order.get('order_id')}): выдан код "
                                    f"вместо пополнения, ничего не зачислено"), False
            print(f"Заказ {invoice_id}: {size} выдано (товар {pid}, EpinBy #{order.get('order_id')})")
            return True, pid, None, False
        last_err = f"{size} (товар {pid}, EpinBy #{order.get('order_id')}): статус {status}"
        if status not in EP_FAILED:
            # не дождались ответа: заказ ещё может выполниться - запасной не берём, чтобы не выдать дважды
            return False, pid, last_err + " (долго выполняется, проверьте в EpinBy)", False
        errors.append(last_err)
        print(f"Заказ {invoice_id}: {last_err}, пробую запасной")
    return False, None, "; ".join(errors) or last_err, True


def _ep_manual_redeem(order_id):
    """Заказ EpinBy выполнен, но с пометкой manual_redeem_required (код вместо пополнения)?
    -> текст с кодом и сообщением EpinBy или None. Не удалось проверить — None (как раньше)."""
    if not order_id:
        return None
    try:
        data = epinby_get(f"/order/{order_id}")
    except Exception as e:
        print(f"EpinBy #{order_id}: подробности не получены:", _hide(e)[:120])
        return None
    flag = data.get("manual_redeem_required") if isinstance(data, dict) else None
    if flag in (None, False, 0, "", "0", "false", "False", "no"):
        return None
    codes = _voucher_codes(data)
    msg = str(data.get("manual_redeem_message") or "").strip()
    return ((f"Код: {', '.join(codes)}" if codes else f"Ответ EpinBy: {_voucher_raw(data)}")
            + (f"\nEpinBy пишет: {msg[:300]}" if msg and not codes else ""))


def _poll(get_status, final, label="", notice=None, notice_after=None):
    """
    Ждёт окончательного статуса заказа у поставщика (до POLL_TIMEOUT).
    Сначала проверяет часто, потом реже. Через WAIT_NOTICE один раз зовёт notice(минуты).
    -> статус или "TIMEOUT".
    """
    start = time.time()
    noticed = False
    status = ""
    first = True
    while True:
        if not first or status == "":
            try:
                status = (get_status() or "").upper()
            except Exception as e:
                print(f"{label}: статус не получен:", _hide(e)[:150])
        first = False
        if status in final:
            return status
        elapsed = time.time() - start
        if elapsed > POLL_TIMEOUT:
            return "TIMEOUT"
        if notice and not noticed and elapsed > (WAIT_NOTICE if notice_after is None else notice_after):
            noticed = True
            try:
                notice(int(elapsed // 60))
            except Exception:
                pass
        time.sleep(POLL_EVERY * (1 if elapsed < 600 else 4 if elapsed < 7200 else 20))


def _wait_order(order_id, status, notice=None):
    status = (status or "").upper()
    if status in EP_DONE | EP_FAILED:
        return "COMPLETED" if status in EP_DONE else status
    status = _poll(lambda: epinby_get(f"/order/{order_id}").get("status"), EP_DONE | EP_FAILED,
                   f"EpinBy #{order_id}", notice)
    return "COMPLETED" if status in EP_DONE else status


def _is_product_error(message):
    """«The selected product id is invalid» — это про товар (снят с продажи), а не про игрока."""
    low = str(message or "").lower()
    return "product" in low or "товар" in low


def _check_player(pids, player_id, g2_rule=None):
    """
    Проверка ID игрока. -> ("ok"|"bad"|"unknown", ник, ответ).
    EpinBy проверяет через товар; если товар снят («product id is invalid») — пробуем следующий.
    Если EpinBy проверить не смог — спрашиваем G2Bulk. "unknown" — проверить не удалось, выдаём дальше:
    с неверным ID поставщики сами откажут, и заказ уйдёт на ручную выдачу.
    """
    seen, tried = set(), 0
    for pid in pids:
        if pid in seen or tried >= 6:
            continue
        seen.add(pid)
        tried += 1
        try:
            v = epinby_post("/validate-player", {"product_id": pid, "player_id": player_id})
            return "ok", v.get("nickname") or v.get("player_name"), None
        except EpinbyError as e:
            if e.code == "VALIDATION_ERROR" and not _is_product_error(e.message):
                return "bad", None, f"EpinBy: {e.message}"
            print(f"Проверка игрока через товар {pid}: {e.code} {e.message} — пробую другой")
        except Exception as e:
            print(f"Проверка игрока через товар {pid}: {_hide(e)[:120]}")
    if g2_rule and g2bulk.KEY:
        try:
            game = _g2_game_for({"match": g2_rule} if " " in str(g2_rule) else {"game": g2_rule})
            if game:
                ok, name = g2bulk.check_player(game, player_id)
                if ok is True:
                    return "ok", name, None
                if ok is False:
                    return "bad", None, "G2Bulk: игрок не найден"
        except Exception as e:
            print("Проверка игрока в G2Bulk:", _hide(e)[:120])
    return "unknown", None, None


def _send_error_chat(invoice_id, text):
    """Сообщение покупателю об ошибке. По умолчанию выключено (BUYER_ERROR_MESSAGES=on - включить)."""
    if BUYER_ERROR_MESSAGES:
        _send_chat(invoice_id, text)


def _send_chat(invoice_id, text):
    fn = _hooks.get("send_chat")
    if not fn:
        return
    thanks = False
    if text == MSG_DONE:
        # для отдельных карточек — своё сообщение после выполнения (thank_you.py)
        alt = thank_you.done_text(invoice_id, (_get_record(invoice_id) or {}).get("product_id"))
        if alt == "":
            return          # уже отправлено
        if alt:
            text, thanks = alt, True
    try:
        fn(invoice_id, text)
        if thanks:
            thank_you.mark(invoice_id, sent="auto")
    except Exception as e:
        _notify(f"⚠️ Заказ {invoice_id}: не смог написать покупателю в чат GGSel: {_hide(e)[:200]}")


# ---------------------------------------------------------------- Telegram Stars

def parse_username(text):
    """'@user', 'user', 't.me/user', 'https://t.me/user' -> '@user'. None, если не похоже на username."""
    if not text:
        return None
    t = text.strip()
    m = re.search(r"(?:t\.me/|telegram\.me/)([A-Za-z0-9_]{4,32})", t)
    if m:
        name = m.group(1)
    else:
        m = re.search(r"@?([A-Za-z][A-Za-z0-9_]{3,31})", t)
        if not m:
            return None
        name = m.group(1)
    return "@" + name


def parse_stars_amount(text):
    """'500 звёзд (+700 RUB)' -> 500"""
    if not text:
        return None
    m = re.search(r"\d[\d\s]*", text)
    return int(re.sub(r"\s", "", m.group(0))) if m else None


def _deliver_stars(invoice_id, product, info, resume=None):
    title = product.get("title", "Telegram Stars")
    if resume:
        username = resume["player_id"]
        amount = resume["amount"]
    else:
        options = _options(info or {})
        username = parse_username(_find_option(options, product["username_option"]))
        src = product.get("amount_option")
        if src == "quantity":
            amount = parse_stars_amount(str((info or {}).get("cnt_goods") or ""))
        else:
            amount = parse_stars_amount(_find_option(options, src))
        amount = (amount or 0) * int(product.get("multiplier", 1)) or None
        if not amount or not username:
            _set_status(invoice_id, status="manual", error="не разобраны опции")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): не смог прочитать опции заказа, "
                    f"выдайте вручную.\nОпции: {options or (info or {}).get('options')}\n"
                    f"Количество: {(info or {}).get('cnt_goods')}")
            return
        _set_status(invoice_id, status="new", player_id=username, amount=amount, plan=[amount])

    use_fragment = fragment_stars.configured() and product.get("fragment", True) is not False
    if resume:
        if resume.get("fragment_stage") == "paying":
            # бот упал между подписью и ответом сети — деньги могли уйти
            _set_status(invoice_id, status="manual", error="перезапуск во время оплаты Fragment")
            _notify(f"❗ Заказ {invoice_id}: {amount} ⭐ для {username} — бот перезапустился во время оплаты "
                    f"через Fragment. Проверьте, ушли ли деньги: {fragment_stars.wallet_link()}\n"
                    f"EpinBy не трогал, при необходимости доделайте вручную.")
            return
        if resume.get("route") != "fragment":
            use_fragment = False  # заказ уже шёл через EpinBy (или начат до Fragment) — продолжаем там же
    if use_fragment:
        if DRY_RUN or fragment_stars.DRY_RUN:
            _fragment_stars_test(invoice_id, username, amount)
        elif _deliver_stars_fragment(invoice_id, username, amount):
            return
    _deliver_stars_epinby(invoice_id, username, amount)


def _epinby_stars_price(amount):
    """Цена EpinBy в $ за amount звёзд или None."""
    if not EPINBY_KEY:
        return None
    try:
        return epinby_post("/telegram-stars/quote", {"stars_amount": amount}).get("reseller_price_usd")
    except Exception as e:
        print("EpinBy: цена звёзд не получена:", _hide(e)[:150])
        return None


def _gram(value):
    return f"{value:.4f} GRAM" if value is not None else "? GRAM"


def _fragment_stars_test(invoice_id, username, amount):
    """Тест Fragment: счёт создаётся, но не оплачивается. Сам заказ дальше выдаётся через EpinBy."""
    q = fragment_stars.quote(username, amount)
    head = f"🧪 Fragment (тест), заказ {invoice_id}: {amount} ⭐ → {username}"
    if not q.get("ok"):
        _notify(f"{head}\nНе получилось: {q.get('error')}\nЗаказ выдаю через EpinBy.")
        return
    lines = [head, f"Fragment: {_gram(q.get('to_pay') or q.get('gram'))}"
             + (f" ≈ ${q['usd']}" if q.get("usd") is not None else "")]
    epin = _epinby_stars_price(amount)
    if epin is not None:
        lines.append(f"EpinBy: ${epin}")
    if q.get("short"):
        lines.append(f"⚠️ Сейчас не хватило бы денег: {q['short']}")
    lines.append("Счёт на Fragment создан, но не оплачен. Заказ выдаю через EpinBy.")
    _notify("\n".join(lines))


def retry_stars(invoice_id):
    """
    Команда /stars <номер>: повторная выдача звёзд по заказу через Fragment (без EpinBy).
    Возвращает текст ответа; сама покупка идёт в фоне, итог придёт в группу обычным отчётом.
    """
    invoice_id = str(invoice_id)
    if not fragment_stars.configured():
        return "⭐ Fragment не подключён — не хватает: " + ", ".join(fragment_stars.missing())
    if DRY_RUN:
        return "Общий DRY_RUN=1 (тестовый режим) — покупать не буду."
    if _config is None:
        load_config()
    rec = _get_record(invoice_id)
    if not rec:
        return f"Заказа {invoice_id} нет в журнале автовыдачи — выдайте вручную."
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    username, amount = rec.get("player_id"), rec.get("amount")
    if product.get("kind") != "tg_stars" or not username or not amount:
        return f"Заказ {invoice_id} — не звёзды или в нём нет username/количества. Выдайте вручную."
    status, stage = rec.get("status"), rec.get("fragment_stage")
    if status == "done":
        return f"Заказ {invoice_id} уже выдан."
    if status in ("new", "in_progress"):
        return f"Заказ {invoice_id} ещё в работе — дождитесь результата."
    if stage in ("paying", "sent", "unknown", "done"):
        return (f"По заказу {invoice_id} уже была оплата через Fragment — повторно не покупаю. "
                f"Проверьте кошелёк: {fragment_stars.wallet_link()}")
    if rec.get("route") == "epinby":
        # EpinBy мог всё-таки выдать: покупаем, только если его заказ точно отменён
        m = re.search(r"EpinBy #(\d+)", str(rec.get("error") or ""))
        if not m:
            return (f"Не могу убедиться, что EpinBy не выдал заказ {invoice_id} "
                    f"(причина: {rec.get('error') or 'нет'}). Проверьте в EpinBy и выдайте вручную.")
        try:
            ep_status = str(epinby_get(f"/telegram-stars/order/{m.group(1)}").get("status") or "").upper()
        except Exception as e:
            return f"EpinBy не ответил про заказ #{m.group(1)}: {_hide(e)[:150]}. Попробуйте позже."
        if ep_status not in EP_FAILED:
            return f"У EpinBy заказ #{m.group(1)} в статусе {ep_status or '?'} — повторно не покупаю."
    threading.Thread(target=_retry_stars_safe, args=(invoice_id, username, amount), daemon=True).start()
    return f"⏳ Заказ {invoice_id}: покупаю {amount} ⭐ для {username} через Fragment. Итог пришлю сюда."


def stuck_report(hours=24, fix=False):
    """
    /stuck — заказы автовыдачи за последние hours часов, которые не выданы (с причиной).
    /stuck fix — то же, и звёзды повторно выдаются через Fragment там, где это безопасно
    (те же проверки, что у /stars: если оплата уже могла уйти — не покупаем).
    """
    if _config is None:
        load_config()
    now = time.time()
    with _lock:
        state = _load_state()
    rows, fixed = [], []
    for inv, rec in sorted(state.items(), key=lambda kv: kv[1].get("ts", 0)):
        if now - float(rec.get("ts") or 0) > hours * 3600:
            continue
        status = rec.get("status")
        if status in ("done", "dry_run", "retried", None) or "#" in str(inv):
            continue
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
        kind = product.get("kind")
        what = product.get("title") or rec.get("product_id") or "?"
        if kind == "tg_stars":
            what = f"{rec.get('amount') or '?'} ⭐ → {rec.get('player_id') or '?'}"
        age = int((now - float(rec.get("ts") or now)) // 60)
        line = (f"• {inv} — {what}: {status}"
                + (f", Fragment: {rec.get('fragment_stage')}" if rec.get("fragment_stage") else "")
                + (f" ({str(rec.get('error'))[:120]})" if rec.get("error") else "") + f", {age} мин назад")
        if fix and kind == "tg_stars":
            stage = rec.get("fragment_stage")
            # заказы «в работе» не трогаем: их ведёт свой поток, второй запуск = риск двойной оплаты
            line += "\n   → " + retry_stars(inv)
            fixed.append(inv)
        rows.append(line)
    if not rows:
        return f"✅ За последние {hours} ч невыданных заказов автовыдачи нет."
    head = f"Невыданные заказы автовыдачи за {hours} ч: {len(rows)}"
    tail = "" if fix else "\n\nПовторить выдачу звёзд (где безопасно): /stuck fix"
    return head + "\n" + "\n".join(rows) + tail


def stars_check(hours=24):
    """
    /starscheck — по каждому невыданному заказу звёзд: была ли оплата и есть ли покупка в истории Fragment.
    Ничего не покупает.
    """
    if _config is None:
        load_config()
    now = time.time()
    with _lock:
        state = _load_state()
    orders = []
    for inv, rec in state.items():
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
        if product.get("kind") != "tg_stars" or rec.get("status") in ("done", "dry_run", None):
            continue
        if now - float(rec.get("ts") or 0) > hours * 3600 or not rec.get("player_id"):
            continue
        orders.append((inv, rec))
    if not orders:
        return f"✅ Невыданных заказов звёзд за {hours} ч нет."
    hist = fragment_stars.history_matches({(r["player_id"], int(r.get("amount") or 0)) for _, r in orders}) \
        if fragment_stars.configured() else None
    lines = [f"⭐ Невыданные заказы звёзд за {hours} ч: {len(orders)}"]
    for inv, r in sorted(orders, key=lambda kv: kv[1].get("ts", 0)):
        u, a, stage = r["player_id"], int(r.get("amount") or 0), r.get("fragment_stage")
        paid = stage in ("paying", "sent", "unknown")
        if hist is None:
            h = "история Fragment не получена"
        else:
            n = hist.get((u, a), 0)
            h = f"в истории Fragment: {n} покуп. {a} ⭐ для {u}" if n else "в истории Fragment нет"
        if paid:
            verdict = "⚠️ оплата могла уйти — " + ("скорее всего ВЫДАНО, повторно не выдавайте" if hist and hist.get((u, a)) else "проверьте кошелёк")
        elif r.get("route") == "epinby":
            verdict = "через EpinBy (оплата Fragment не уходила)"
        else:
            verdict = "оплата не уходила — можно выдавать"
        lines.append(f"• {inv} — {a} ⭐ → {u}: {r.get('status')}, этап {stage or '—'}; {h}. {verdict}")
    return "\n".join(lines)


FRAG_WATCH = os.getenv("FRAGMENT_WATCH", "1").strip().lower() not in ("0", "off", "false", "no")
FRAG_WATCH_HOURS = 48
FRAG_WATCH_EVERY = 180
_close_lock = threading.Lock()


def _frag_close(inv, how):
    """Закрыть оплаченный заказ звёзд: один раз, даже если его нашли два потока."""
    with _close_lock:
        rec = _get_record(inv) or {}
        if rec.get("status") == "done":
            return False
        _set_status(inv, status="done", fragment_stage="done", error=None, frag_confirmed=how)
    _cost_add(inv, "stars", rec.get("frag_usd"), "Fragment")
    _send_chat(inv, MSG_DONE)
    return True


MSG_FRAG_WAIT = (
    "Здравствуйте, заказ полностью оплачен, проблемы на стороне телеграм из за большого количества спроса "
    "на пополнение, давайте подождем, не переживайте, звезды зачислятся в полном объеме"
)
FRAG_WAIT_NOTICE_AFTER = 180      # сек после оплаты без подтверждения


def _frag_wait_notice_later(invoice_id):
    """Если через 3 минуты после оплаты Fragment не подтвердил — один раз успокаиваем покупателя."""
    def run():
        time.sleep(FRAG_WAIT_NOTICE_AFTER)
        with _close_lock:
            rec = _get_record(invoice_id) or {}
            if (rec.get("status") == "done" or rec.get("frag_wait_msg")
                    or rec.get("fragment_stage") not in ("paying", "sent")):
                return
            _set_status(invoice_id, frag_wait_msg=time.time())
        _send_chat(invoice_id, MSG_FRAG_WAIT)
        print(f"Заказ {invoice_id}: покупателю отправлено «оплачено, ждём Telegram»")
    threading.Thread(target=run, daemon=True).start()


def frag_watch_once(report=False):
    """
    Сверяет оплаченные, но не подтверждённые заказы звёзд с историей Fragment (по нику, количеству и времени)
    и закрывает найденные: пишет покупателю «готово». Ничего не покупает.
    """
    if _config is None:
        load_config()
    now = time.time()
    with _lock:
        state = _load_state()
    wait, done_frag = [], []
    for inv, rec in state.items():
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
        if product.get("kind") != "tg_stars" or not rec.get("player_id"):
            continue
        t0 = float(rec.get("ts") or 0)
        if now - t0 > FRAG_WATCH_HOURS * 3600:
            continue
        user = str(rec["player_id"]).lower().lstrip("@")
        amount = int(rec.get("amount") or 0)
        if rec.get("status") == "done":
            if rec.get("route") != "epinby":
                done_frag.append((t0, user, amount))
        elif rec.get("fragment_stage") in ("sent", "unknown", "paying"):
            wait.append((t0, inv, user, amount, rec))
    if not wait:
        return "✅ Неподтверждённых оплат Fragment нет." if report else None
    rows = fragment_stars.history_rows()
    if rows is None:
        return (f"⏳ История Fragment пока не открывается — проверю позже. Ждут подтверждения: {len(wait)}"
                if report else None)
    used = set()
    def take(user, amount, t0):
        for i, (u, a, t) in sorted(enumerate(rows), key=lambda x: x[1][2]):
            if i not in used and u == user and a == amount and t >= t0 - 600:
                used.add(i)
                return t
        return None
    for t0, user, amount in sorted(done_frag):      # уже закрытые заказы «съедают» свои строки
        take(user, amount, t0)
    closed, left = [], []
    for t0, inv, user, amount, rec in sorted(wait):
        t = take(user, amount, t0)
        if t is not None:
            if _frag_close(inv, "история"):
                closed.append(f"{inv} ({amount} ⭐ → @{user})")
        else:
            left.append(f"{inv} ({amount} ⭐ → @{user}, {int((now - t0) // 60)} мин)")
    if closed:
        _notify(f"✅ Fragment подтвердил по истории {len(closed)} заказ(ов), покупателям написал «готово»:\n"
                + "\n".join("• " + c for c in closed[:60]) + fragment_stars.balance_line())
    if report:
        return (f"Найдено в истории и закрыто: {len(closed)}\n"
                + (f"Пока не нашёл в истории ({len(left)}):\n" + "\n".join("• " + x for x in left[:80])
                   if left else "Все оплаченные заказы подтверждены."))
    return None


def _frag_watch_loop():
    time.sleep(60)
    while True:
        try:
            frag_watch_once()
        except Exception as e:
            print("Наблюдатель Fragment:", _hide(e)[:200])
        time.sleep(FRAG_WATCH_EVERY)


FRAG_RECHECK_HOURS = 2
FRAG_RECHECK_EVERY = 120
_frag_watch = set()
_frag_watch_lock = threading.Lock()


def _start_frag_recheck(invoice_id):
    with _frag_watch_lock:
        if invoice_id in _frag_watch:
            return
        _frag_watch.add(invoice_id)
    threading.Thread(target=_frag_recheck_loop, args=(invoice_id,), daemon=True).start()


def _frag_recheck_loop(invoice_id):
    """Ждём, пока оплаченная покупка появится в истории Fragment, и закрываем заказ."""
    try:
        rec = _get_record(invoice_id) or {}
        started = float(rec.get("frag_paid_at") or time.time())
        if not rec.get("frag_paid_at"):
            _set_status(invoice_id, frag_paid_at=started)
        username, amount, before = rec.get("player_id"), int(rec.get("amount") or 0), rec.get("frag_before")
        while time.time() - started < FRAG_RECHECK_HOURS * 3600:
            time.sleep(FRAG_RECHECK_EVERY)
            rec = _get_record(invoice_id) or {}
            if rec.get("status") == "done" or rec.get("fragment_stage") != "sent":
                return          # закрыли вручную или командой
            if fragment_stars.recheck(username, amount, before):
                if not _frag_close(invoice_id, "повторная проверка"):
                    return
                mins = int((time.time() - started) // 60)
                _notify(f"✅ Заказ {invoice_id}: Fragment подтвердил {amount} ⭐ → {username} "
                        f"(через {mins} мин после оплаты). Покупателю написал."
                        + _profit_line(invoice_id) + fragment_stars.balance_line())
                return
        _notify(f"❗ Заказ {invoice_id}: {amount} ⭐ для {username} — за {FRAG_RECHECK_HOURS} ч покупка так и не "
                f"появилась в истории Fragment. Проверьте кошелёк ({fragment_stars.wallet_link()}) и "
                f"fragment.com/stars/history. Повторно не выдавал.")
    except Exception as e:
        _notify(f"⚠️ Заказ {invoice_id}: проверка подтверждения Fragment упала: {_hide(e)[:150]}. Проверьте вручную.")
    finally:
        with _frag_watch_lock:
            _frag_watch.discard(invoice_id)


def _resume_frag_rechecks():
    """После перезапуска — продолжаем ждать подтверждения по оплаченным, но не подтверждённым заказам."""
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        if (rec.get("fragment_stage") == "sent" and rec.get("frag_before") is not None
                and rec.get("status") != "done"
                and time.time() - float(rec.get("frag_paid_at") or rec.get("ts") or 0) < FRAG_RECHECK_HOURS * 3600):
            _start_frag_recheck(inv)


def _retry_stars_safe(invoice_id, username, amount):
    try:
        _deliver_stars_fragment(invoice_id, username, amount, force=True)
    except Exception as e:
        _set_status(invoice_id, status="manual", error=_hide(e)[:300])
        _notify(f"❗ Заказ {invoice_id}: повторная выдача через Fragment упала: {_hide(e)[:300]}")


def _deliver_stars_fragment(invoice_id, username, amount, force=False):
    """True — заказ обработан здесь (выдан или ждёт ручной проверки); False — выдавать через EpinBy.
    force — повтор по команде /stars: без сравнения с EpinBy и без перехода на EpinBy."""
    _set_status(invoice_id, status="in_progress", route="fragment", fragment_stage="start")

    def on_paying(msg_hash):
        # пишется до отправки денег: после перезапуска бот увидит, что оплата могла уйти
        _set_status(invoice_id, fragment_stage="paying", fragment_msg=msg_hash, frag_paid_at=time.time())
        _frag_wait_notice_later(invoice_id)

    compare = _epinby_stars_price(amount) if fragment_stars.CHEAPEST and not force else None
    # /stars и /stuck fix ждут очередь Fragment до 30 минут, обычный заказ — недолго, потом EpinBy
    r = fragment_stars.buy(username, amount, on_paying, compare_usd=compare, queue_wait=1800 if force else None)
    status = r.get("status")
    cost = _gram(r.get("gram")) + (f" ≈ ${r['usd']}" if r.get("usd") is not None else "")

    if status == "done":
        _set_status(invoice_id, frag_usd=r.get("usd"))
        if not _frag_close(invoice_id, "сразу"):
            return True     # уже закрыл наблюдатель по истории
        note = "\n(Fragment подтвердил через историю покупок)" if r.get("via_history") else ""
        _notify(f"✅ Заказ {invoice_id} выдан через Fragment: {amount} ⭐ → {username} ({cost})."
                + note + _profit_line(invoice_id) + fragment_stars.balance_line())
        return True

    if status == "bad_username":
        _set_status(invoice_id, status="manual", error="неверный username", fragment_stage="none")
        _send_error_chat(invoice_id, MSG_BAD_USERNAME.format(username=username))
        _notify(f"⚠️ Заказ {invoice_id}: Fragment не нашёл Telegram {username}. "
                f"Покупателю не писал, выдайте вручную.")
        return True

    if status in ("unconfirmed", "unknown") and FRAG_WATCH:
        # оплата ушла (или могла уйти), Fragment задерживает подтверждение: наблюдатель сам найдёт покупку
        # в истории Fragment и напишет покупателю. EpinBy не трогаем (дубль).
        _set_status(invoice_id, status="manual", fragment_stage="sent" if status == "unconfirmed" else "unknown",
                    frag_paid_at=time.time(), frag_usd=r.get("usd"),
                    error="Fragment ещё не подтвердил — бот проверяет историю")
        _notify(f"⏳ Заказ {invoice_id}: {amount} ⭐ для {username} оплачены ({cost}), Fragment пока не подтвердил. "
                f"Бот сам проверяет историю Fragment и напишет покупателю, как только звёзды появятся "
                f"(до {FRAG_WATCH_HOURS} ч). Вручную не выдавайте.")
        return True

    if status == "unconfirmed" and r.get("before") is not None:
        # оплата ушла, Fragment задерживает подтверждение: продолжаем сами смотреть историю покупок,
        # и как только покупка появится — сообщаем покупателю. EpinBy не трогаем (дубль).
        _set_status(invoice_id, status="manual", fragment_stage="sent", frag_before=int(r["before"]),
                    frag_usd=r.get("usd"), error="Fragment ещё не подтвердил — бот проверяет историю")
        _notify(f"⏳ Заказ {invoice_id}: {amount} ⭐ для {username} оплачены ({cost}), Fragment пока не подтвердил. "
                f"Проверяю историю Fragment каждые 2 минуты до {FRAG_RECHECK_HOURS} ч — как только звёзды "
                f"появятся, сам напишу покупателю. Вручную не выдавайте.")
        _start_frag_recheck(invoice_id)
        return True

    if status in ("unconfirmed", "unknown"):
        _set_status(invoice_id, status="manual", fragment_stage="sent" if status == "unconfirmed" else "unknown",
                    error=str(r.get("error") or status)[:300])
        what = ("оплата ушла, но Fragment не подтвердил выдачу" if status == "unconfirmed"
                else "непонятно, ушла ли оплата")
        _notify(f"❗ Заказ {invoice_id}: {amount} ⭐ для {username} — {what}.\n"
                + (f"Причина: {r['error']}\n" if r.get("error") else "")
                + f"Проверьте кошелёк ({fragment_stars.wallet_link()}) и fragment.com/stars/history.\n"
                f"EpinBy не трогал, чтобы не выдать дважды.")
        return True

    if force:
        _set_status(invoice_id, status="manual", fragment_stage="skipped", error=str(r.get("error"))[:300])
        _notify(f"❗ Заказ {invoice_id}: Fragment не смог — {r.get('error')}. Денег не списано, выдайте вручную.")
        return True

    # денег не тратили — выдаём через EpinBy
    _set_status(invoice_id, route="epinby", fragment_stage="skipped")
    icon = "ℹ️" if r.get("cheaper") or r.get("busy") else "⚠️"
    _notify(f"{icon} Заказ {invoice_id}: Fragment — {r.get('error')}. Выдаю через EpinBy.")
    return False


def _deliver_stars_epinby(invoice_id, username, amount):
    _set_status(invoice_id, route="epinby")
    # проверка получателя
    try:
        epinby_post("/telegram-stars/recipient", {"telegram_username": username})
    except EpinbyError as e:
        if e.code in ("VALIDATION_ERROR", "RECIPIENT_NOT_FOUND", "NOT_FOUND"):
            _set_status(invoice_id, status="manual", error="неверный username")
            if not DRY_RUN:
                _send_error_chat(invoice_id, MSG_BAD_USERNAME.format(username=username))
            _notify(f"⚠️ Заказ {invoice_id}: EpinBy не нашёл Telegram {username}. "
                    f"Покупателю не писал, выдайте вручную.\n"
                    f"Ответ: {e.message}")
            return
        print(f"Заказ {invoice_id}: проверка получателя не удалась ({e.code}), продолжаю")

    try:
        quote = epinby_post("/telegram-stars/quote", {"stars_amount": amount})
        price = quote.get("reseller_price_usd")
    except EpinbyError as e:
        _set_status(invoice_id, status="manual", error=f"{e.code} {e.message}")
        _notify(f"❗ Заказ {invoice_id}: {amount} ⭐ для {username} — EpinBy не дал цену: "
                f"{e.code} {e.message}. Выдайте вручную." + _balance_line())
        return

    if DRY_RUN:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {amount} ⭐ → {username}.\n"
                f"Стоимость: ${price}. Ничего не куплено (DRY_RUN=1)." + _balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    body = {"telegram_username": username, "stars_amount": amount}
    order, err = None, None
    for attempt in range(3):
        try:
            order = epinby_post("/telegram-stars/order", body, idem_key=f"ggsel-{_ik(invoice_id)}-stars")
            break
        except EpinbyError as e:
            if e.code == "INSUFFICIENT_FUNDS":
                _notify("💸 На балансе EpinBy не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
            err = f"{e.code} {e.message}"
            break
        except Exception as e:
            err = f"сеть: {_hide(e)[:150]}"
            time.sleep(5)

    status = None
    if order:
        status = _wait_stars(order.get("order_id"), order.get("status"))
        if status == "COMPLETED":
            _set_status(invoice_id, status="done")
            _cost_add(invoice_id, "stars", price, "EpinBy")
            _send_chat(invoice_id, MSG_DONE)
            _notify(f"✅ Заказ {invoice_id} выдан автоматически: {amount} ⭐ → {username} (${price})."
                    + _profit_line(invoice_id) + _balance_line())
            return
        err = f"EpinBy #{order.get('order_id')}: статус {status}"

    _set_status(invoice_id, status="manual", error=err)
    _send_error_chat(invoice_id, MSG_MANUAL)
    _notify(f"❗ Заказ {invoice_id}: {amount} ⭐ для {username} не выдано.\nПричина: {err}\n"
            f"Проверьте в EpinBy и доделайте вручную." + _balance_line())


def _wait_stars(order_id, status):
    status = (status or "").upper()
    if status in EP_DONE | EP_FAILED:
        return "COMPLETED" if status in EP_DONE else status
    status = _poll(lambda: epinby_get(f"/telegram-stars/order/{order_id}").get("status"), EP_DONE | EP_FAILED,
                   f"EpinBy Stars #{order_id}")
    return "COMPLETED" if status in EP_DONE else status


# ---------------------------------------------------------------- Steam (пополнение по логину)

STEAM_CURRENCIES = {
    "RUB": ("rub", "руб", "₽", "рф", "росси", "russia"),
    "KZT": ("kzt", "тенге", "тг", "₸", "казах", "kazakh", "kz"),
    "UAH": ("uah", "грн", "гривн", "₴", "украин", "ukrain", "ua"),
    "USD": ("usd", "$", "доллар", "dollar"),
}
MSG_BAD_STEAM_LOGIN = (
    "Здравствуйте! Не получается пополнить Steam-аккаунт с логином {login}. "
    "Пожалуйста, проверьте логин (это логин для входа, не ник и не ссылка на профиль) "
    "и напишите его в этот чат — менеджер выполнит заказ."
)


def _steam_dry(product):
    env = product.get("dry_run_env", "STEAM_DRY_RUN")
    default = str(product.get("dry_run_default", "1"))
    return DRY_RUN or os.getenv(env, default).strip().lower() not in ("0", "off", "false", "no")


def parse_steam_login(text):
    """Логин Steam: латиница, цифры, _ (3–64 символа). Ссылку на профиль логином не считаем."""
    if not text:
        return None
    t = str(text).strip().strip("'\"«»`")
    if "steamcommunity" in t.lower() or "/" in t or " " in t:
        return None
    return t if re.fullmatch(r"[A-Za-z0-9_]{3,64}", t) else None


def parse_steam_currency(text):
    low = f" {_PRICE_TAIL.sub('', str(text or '')).lower()} "
    for code, words in STEAM_CURRENCIES.items():
        for w in words:
            if (len(w) <= 2 and re.search(rf"(?<![a-zа-я]){re.escape(w)}(?![a-zа-я])", low)) or \
                    (len(w) > 2 and w in low):
                return code
    return None


def parse_steam_amount(text):
    """'1000 руб (+1150 RUB)' -> 1000.0, '500,50' -> 500.5"""
    if not text:
        return None
    t = _PRICE_TAIL.sub("", str(text))
    m = re.search(r"\d[\d\s]*(?:[.,]\d+)?", t)
    if not m:
        return None
    try:
        return float(re.sub(r"\s", "", m.group(0)).replace(",", "."))
    except ValueError:
        return None


def _steam_rates():
    """Курсы EpinBy (сколько единиц валюты за $1) -> {"RUB": 84.3, ...}"""
    cfg = epinby_get("/steam-topup/config") or {}
    rates = {"USD": 1.0}
    for c in cfg.get("currencies") or []:
        try:
            rates[str(c.get("code")).upper()] = float(c.get("rate"))
        except (TypeError, ValueError):
            pass
    return rates


def _steam_paid_usd(info):
    """Сколько мы получим за заказ (выплата продавцу, иначе сумма оплаты), в $ по курсу EpinBy.
    -> (сумма в $, "выплата"|"оплата") или (None, None)."""
    paid, kind = None, None
    for key, name in (("profit", "выплата"), ("amount", "оплата")):
        try:
            paid = float((info or {}).get(key))
            if paid > 0:
                kind = name
                break
        except (TypeError, ValueError):
            pass
    if not kind:
        return None, None
    cur = str((info or {}).get("currency_type") or "").upper()
    cur = {"RUR": "RUB", "WMR": "RUB", "WMZ": "USD", "WMK": "KZT", "WMU": "UAH"}.get(cur, cur)
    if cur in ("RUB", "USD"):
        rate = _usd_rub()[0] if cur == "RUB" else 1.0   # рубли — по курсу USDT на Rapira
        if rate:
            return paid / rate, kind
    try:
        rate = _steam_rates().get(cur)
    except Exception:
        return None, None
    return (paid / rate, kind) if rate else (None, None)


def _steam_parse(product, info):
    """-> (логин, валюта, сумма, ошибка)"""
    options = _options(info or {})
    login = parse_steam_login(_find_option(options, product.get("login_option", "логин|login")))
    cur_text = _find_option(options, product.get("currency_option", "валют|currency|регион|region|страна"))
    currency = parse_steam_currency(cur_text) if cur_text else None
    amount_text = _find_option(options, product.get("amount_option", "сумм|amount|номинал|пополн"))
    amount = parse_steam_amount(amount_text) if amount_text else None
    if amount is None and product.get("amount_from_quantity", True):
        # сумма = количество товара (карточка «1 шт = 1 рубль/тенге/гривна»)
        amount = parse_steam_amount(str((info or {}).get("cnt_goods") or ""))
    if not currency:
        # валюта в тексте суммы или в единицах товара
        for src in (amount_text, (info or {}).get("unit_goods")):
            currency = parse_steam_currency(src) if src else None
            if currency:
                break
    if not currency:
        # в названии карточки — только если там одна валюта («RUB/KZT/UAH» не подходит)
        name = str((info or {}).get("_product_name") or "")
        found = {parse_steam_currency(w) for w in re.split(r"[\s/|,]+", name) if w} - {None}
        currency = found.pop() if len(found) == 1 else None
    currency = currency or product.get("default_currency", "RUB")
    missing = [w for w, v in (("логин", login), ("сумма", amount)) if not v]
    return login, currency, amount, (", ".join(missing) if missing else None)


def _deliver_steam(invoice_id, product, info, resume=None):
    title = product.get("title", "Steam")
    dry = _steam_dry(product)
    if resume:
        login, currency, amount = resume["player_id"], resume.get("currency", "RUB"), float(resume["amount"])
        paid_usd, paid_kind = resume.get("paid_usd"), resume.get("paid_kind")
    else:
        login, currency, amount, missing = _steam_parse(product, info)
        if missing:
            _set_status(invoice_id, status="manual", error=f"не разобраны опции: {missing}")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): не смог прочитать {missing}, "
                    f"выдайте вручную.\nОпции: {_options(info or {}) or (info or {}).get('options')}\n"
                    f"Количество: {(info or {}).get('cnt_goods')} {(info or {}).get('unit_goods') or ''}")
            return
        paid_usd, paid_kind = _steam_paid_usd(info)
        _set_status(invoice_id, status="new", player_id=login, amount=amount, currency=currency,
                    plan=[amount], paid_usd=paid_usd, paid_kind=paid_kind)
    what = f"Steam {amount:g} {currency} → {login}"

    # проверка логина
    try:
        chk = epinby_post("/steam-topup/check-login", {"steam_login": login}) or {}
        if chk.get("can_refill") is False:
            raise EpinbyError("STEAM_LOGIN_NOT_REFILLABLE", "логин нельзя пополнить")
    except EpinbyError as e:
        if e.code in ("STEAM_LOGIN_NOT_REFILLABLE", "VALIDATION_ERROR", "NOT_FOUND"):
            _set_status(invoice_id, status="manual", error="логин нельзя пополнить")
            if not dry:
                _send_error_chat(invoice_id, MSG_BAD_STEAM_LOGIN.format(login=login))
            _notify(f"⚠️ Заказ {invoice_id}: {what} — EpinBy не может пополнить этот логин. "
                    f"Покупателю не писал, выдайте вручную.\nОтвет: {e.message}")
            return
        print(f"Заказ {invoice_id}: проверка логина Steam не удалась ({e.code}), продолжаю")
    except Exception as e:
        print(f"Заказ {invoice_id}: проверка логина Steam не удалась ({_hide(e)[:120]}), продолжаю")

    # цена
    body = {"currency": currency, "amount": f"{amount:.2f}"}
    try:
        quote = epinby_post("/steam-topup/quote", body) or {}
        price = float(quote.get("price"))
    except EpinbyError as e:
        _set_status(invoice_id, status="manual", error=f"{e.code} {e.message}")
        hint = " (сумма вне лимитов EpinBy)" if e.code == "AMOUNT_OUT_OF_RANGE" else \
            " (пополнение Steam в EpinBy сейчас выключено)" if e.code == "SERVICE_DISABLED" else ""
        _notify(f"❗ Заказ {invoice_id}: {what} — EpinBy не дал цену: {e.code} {e.message}{hint}. "
                f"Выдайте вручную." + _balance_line())
        return
    except (TypeError, ValueError):
        _set_status(invoice_id, status="manual", error="нет цены в ответе")
        _notify(f"❗ Заказ {invoice_id}: {what} — EpinBy вернул ответ без цены, выдайте вручную.")
        return
    receive = quote.get("will_receive")
    receive_text = f"\nПридёт на аккаунт: {float(receive):g} {currency}" if receive else ""

    # защита от убытка и от ошибки в опциях (не та валюта, не та сумма):
    #   себестоимость выше выплаты — не покупаем (минус);
    #   себестоимость намного ниже выплаты — скорее всего, сумма/валюта прочитаны неверно
    #   (покупатель получил бы меньше, чем оплатил) — тоже не покупаем.
    if not paid_usd:
        _set_status(invoice_id, status="manual", error="не известна сумма оплаты")
        _notify(f"❗ Заказ {invoice_id}: {what} (${price:.2f}) — не смог узнать, сколько заплатил покупатель, "
                f"поэтому не покупаю. Выдайте вручную.")
        return
    margin = f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, прибыль ≈ {paid_usd - price:.2f} USDT"
    max_share = float(product.get("max_cost_share", 1.0))
    min_share = float(product.get("min_cost_share", 0.5))
    if price > paid_usd * max_share:
        _set_status(invoice_id, status="manual", error="себестоимость выше оплаты")
        _notify(f"❗ Заказ {invoice_id}: {what} стоит ${price:.2f} в EpinBy, а наша {paid_kind} "
                f"≈ {paid_usd:.2f} USDT. Не покупаю (был бы минус) — проверьте валюту и сумму, выдайте вручную.")
        return
    if price < paid_usd * min_share:
        _set_status(invoice_id, status="manual", error="себестоимость подозрительно низкая")
        _notify(f"❗ Заказ {invoice_id}: {what} стоит всего ${price:.2f}, а наша {paid_kind} ≈ {paid_usd:.2f} USDT. "
                f"Похоже, сумма или валюта прочитаны неверно (покупатель получил бы меньше, чем оплатил). "
                f"Не покупаю — выдайте вручную.\nОпции: {_options(info or {}) or '—'}")
        return

    if dry:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {what}.\nСтоимость в EpinBy: ${price:.2f}{receive_text}{margin}\n"
                f"Ничего не куплено (STEAM_DRY_RUN=1)." + _balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    order, err = None, None
    for attempt in range(NET_RETRIES):
        try:
            order = epinby_post("/steam-topup/order", dict(body, steam_login=login),
                                idem_key=f"ggsel-{_ik(invoice_id)}-steam")
            break
        except EpinbyError as e:
            if e.code == "INSUFFICIENT_FUNDS":
                _notify("💸 На балансе EpinBy не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
            err = f"{e.code} {e.message}"
            if e.code == "IDEMPOTENCY_CONFLICT" or (e.http_status or 0) >= 500:
                err = f"{UNSURE} {err} — заказ в EpinBy мог создаться, проверьте перед ручной выдачей"
            break
        except Exception as e:
            err = f"{UNSURE} сеть: {_hide(e)[:150]} — заказ в EpinBy мог создаться, проверьте перед ручной выдачей"
            time.sleep(min(90, 5 * (attempt + 1)))

    if order:
        oid = order.get("order_id")
        status = _wait_steam(oid, order.get("status"), notice=lambda m: _notify(
            f"⏳ Заказ {invoice_id}: {what} — EpinBy #{oid} в обработке уже {m} мин. "
            f"Жду дальше, вручную не выдавайте."))
        if status == "COMPLETED":
            _set_status(invoice_id, status="done")
            _cost_add(invoice_id, "steam", price, "EpinBy")
            _send_chat(invoice_id, MSG_DONE)
            _notify(f"✅ Заказ {invoice_id} выдан автоматически: {what} (${price:.2f}, EpinBy #{oid})."
                    + _profit_line(invoice_id) + _balance_line())
            return
        err = f"EpinBy #{oid}: статус {status}"
        if status == "TIMEOUT":
            err = f"{UNSURE} {err} — заказ мог пройти, проверьте в EpinBy"

    _set_status(invoice_id, status="manual", error=err)
    _send_error_chat(invoice_id, MSG_MANUAL)
    _notify(f"❗ Заказ {invoice_id}: {what} не выдано.\nПричина: {err}\n"
            f"Проверьте в EpinBy и доделайте вручную." + _balance_line())


def _wait_steam(order_id, status, notice=None):
    status = (status or "").upper()
    if status in EP_DONE | EP_FAILED:
        return "COMPLETED" if status in EP_DONE else status
    status = _poll(lambda: epinby_get(f"/steam-topup/order/{order_id}").get("status"), EP_DONE | EP_FAILED,
                   f"EpinBy Steam #{order_id}", notice)
    return "COMPLETED" if status in EP_DONE else status


def _steam_startup_report():
    items = [v for k, v in (_config or {}).get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "steam_topup"]
    if not items or not EPINBY_KEY:
        return ""
    mode = "🧪 тест" if _steam_dry(items[0]) else "🟢 боевой"
    try:
        cfg = epinby_get("/steam-topup/config") or {}
        curs = [c.get("code") for c in cfg.get("currencies") or [] if c.get("enabled", True)]
        state = "работает" if cfg.get("enabled", True) else "⚠️ ВЫКЛЮЧЕН в EpinBy"
        return f"🎮 Steam (EpinBy): {mode} режим, сервис {state}, валюты: {', '.join(map(str, curs)) or '?'}"
    except Exception as e:
        return f"🎮 Steam (EpinBy): {mode} режим, ⚠️ настройки не получены ({_hide(e)[:100]})"


# ---------------------------------------------------------------- одна карточка = один товар EpinBy (с сервером)
#
# "kind": "epinby_single" — например, MLBB «50+5 X2 алмазов»: каждая карточка GGSel — один товар EpinBy.
# Товар ищется в каталоге EpinBy: категория содержит category_match (предпочтительно с category_prefer,
# например «global»), название подходит под name_regex и не подходит под name_exclude.
# Нашлось несколько товаров с одинаковым названием — берутся по цене, следующий только если
# предыдущий ТОЧНО не выдан (отказ / FAILED). Нашлось несколько разных — не угадываем, ручная выдача.

_REGION_WORDS = re.compile(r"russia|росси|\bru\b|indonesia|\bid\b|philipp|\bph\b|malaysia|\bmy\b|brazil|\bbr\b|"
                           r"myanmar|\bmm\b|cambodia|thailand|vietnam|singapore|\bsg\b|india|turkey", re.I)


def _single_candidates(product):
    """-> (список товаров EpinBy по возрастанию цены, ошибка)"""
    want_cat = str(product.get("category_match") or "").lower()
    prefer = str(product.get("category_prefer") or "").lower()
    ex = re.compile(product["name_exclude"], re.I) if product.get("name_exclude") else None
    items = []
    # name_regex — основное название («50+5»), name_regex_alt — запасное («55 Diamonds»), только если основного нет
    for key in ("name_regex", "name_regex_alt"):
        if not product.get(key):
            continue
        rx = re.compile(product[key], re.I)
        found = [it for it in _ep_topups()
                 if want_cat in str(it.get("category") or "").lower()
                 and rx.search(str(it.get("name") or "")) and not (ex and ex.search(str(it.get("name") or "")))]
        if prefer:
            pref = [it for it in found if prefer in str(it.get("category") or "").lower()]
            found = pref or [it for it in found if not _REGION_WORDS.search(str(it.get("category") or ""))]
        if found:
            items = found
            break
    items = [it for it in items if str(it.get("stock_status") or "in_stock").lower() not in ("out_of_stock", "disabled")]
    if not items:
        return [], "подходящего товара нет в каталоге EpinBy (или нет в наличии)"
    names = {_ep_clean(it.get("name")) for it in items}
    if len(names) > 1:
        listing = "; ".join(sorted({f"{it.get('name')} [{it.get('category')}]" for it in items}))[:400]
        return [], f"подходит несколько разных товаров EpinBy, не угадываю: {listing}"
    return sorted(items, key=lambda it: float(it.get("price") or 1e9)), None


def parse_id_server(id_text, server_text):
    """'123456789', '1234' -> ('123456789', '1234'); '123456789 (1234)' в одном поле — тоже."""
    pid = sid = None
    nums = re.findall(r"\d+", str(id_text or ""))
    if nums:
        pid = nums[0]
        if len(nums) >= 2 and not server_text:
            sid = nums[1]
    if server_text:
        m = re.search(r"\d+", str(server_text))
        sid = m.group(0) if m else None
    return pid, sid


_SINGLE_QTY_RE = re.compile(r"(?:[xх×]\s*(10|[2-9])\b|\b(10|[2-9])\s*(?:шт|недел|weeks?)|\b(10|[2-9])\s*[xх×](?![\w]))", re.I)


def _single_qty(product, item_text):
    """Сколько штук (только для товаров с qty_multiplier — например, недельный пропуск «x3», «3 недели»)."""
    if not product.get("qty_multiplier"):
        return 1
    m = _SINGLE_QTY_RE.search(_PRICE_TAIL.sub("", str(item_text or "")))
    return int(next(g for g in m.groups() if g)) if m else 1


def _single_pick(product, item_text):
    """Вариант из поля «желаемый товар»: «💎 500+65 X2 ...» — настройка с этим пакетом; пропуск
    («Недельный алмазный пропуск», «Сумеречный пропуск») — настройка, у которой item_match подходит под текст.
    Не узнали вариант — ошибка (ручная выдача), а не пакет карточки по умолчанию.
    -> (ключ настройки или None, товар-настройка или None, ошибка)"""
    text = _PRICE_TAIL.sub("", str(item_text or "")).strip()
    if not text:
        return None, product, None
    # сначала пропуски по словам (в их названии тоже бывают цифры через «+»), потом пакеты «N+M»
    for k, v in _config.get("ggsel_products", {}).items():
        if not k.startswith("_") and v.get("kind") == "epinby_single" and v.get("item_match") \
                and v.get("category_match") == product.get("category_match") \
                and re.search(v["item_match"], text, re.I):
            return (None, product, None) if v is product else (k, v, None)
    m = re.search(r"(\d+)\s*\+\s*(\d+)", text)
    if not m:
        return None, None, f"выбран товар «{text[:80]}» — бот его не узнал, для него нет настройки"
    pack = f"{m.group(1)}+{m.group(2)}"
    if str(product.get("pack") or "") == pack:
        return None, product, None
    for k, v in _config.get("ggsel_products", {}).items():
        if not k.startswith("_") and v.get("kind") == "epinby_single" and str(v.get("pack") or "") == pack \
                and v.get("category_match") == product.get("category_match"):
            return k, v, None
    return None, None, f"выбран пакет «{pack}», для него нет настройки"


def _deliver_single(invoice_id, product, info, resume=None):
    if resume and resume.get("single_key"):
        product = _config.get("ggsel_products", {}).get(resume["single_key"]) or product
    if not resume and product.get("item_option"):
        item_text = _find_option(_options(info or {}), product["item_option"])
        card = str((_get_record(invoice_id) or {}).get("product_id") or "")
        if _loss_first(product) and _is_first_variant(card, product["item_option"], item_text):
            _set_status(invoice_id, first_pos=True)
        key, picked, err = _single_pick(product, item_text)
        if err:
            _set_status(invoice_id, status="manual", error=err)
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({product.get('title', '')}): {err}. Выдайте вручную.\n"
                    f"Опции: {_options(info or {})}")
            return
        if key:
            product = picked
            _set_status(invoice_id, single_key=key)
        _set_status(invoice_id, single_qty=_single_qty(product, item_text))
    title = product.get("title", "")
    dry = _mix_dry(product)
    need_server = bool(product.get("server_option"))
    if resume:
        player_id, server_id = resume["player_id"], resume.get("server_id")
        paid_usd, paid_kind = resume.get("paid_usd"), resume.get("paid_kind")
    else:
        options = _options(info or {})
        id_opts = [(n, v) for n, v in options
                   if not (need_server and _option_name_match(n, product["server_option"]))
                   and not (product.get("item_option") and _option_name_match(n, product["item_option"]))]
        id_text = _find_option(id_opts, product.get("id_option", "id"))
        server_text = _find_option(options, product["server_option"]) if need_server else None
        if not id_text and server_text and len(re.findall(r"\d+", server_text)) >= 2:
            id_text, server_text = server_text, None   # одно поле «ID (Server)»: 55667788 (1234)
        player_id, server_id = parse_id_server(id_text, server_text)
        if not player_id or (need_server and not server_id):
            _set_status(invoice_id, status="manual", error="не разобраны ID/сервер")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): не смог прочитать ID игрока"
                    f"{' или сервер' if need_server else ''}, выдайте вручную.\nОпции: {options or (info or {}).get('options')}")
            return
        paid_usd, paid_kind = _steam_paid_usd(info)
        _set_status(invoice_id, status="new", player_id=player_id, server_id=server_id, plan=[title],
                    paid_usd=paid_usd, paid_kind=paid_kind)
    who = f"{player_id}" + (f" ({server_id})" if server_id else "")

    try:
        items, err = _single_candidates(product)
    except Exception as e:
        items, err = [], f"каталог EpinBy не получен: {_hide(e)[:150]}"
    if not items:
        _set_status(invoice_id, status="manual", error=err)
        _notify(f"❗ Заказ {invoice_id}: {title} → {who} — {err}. Выдайте вручную." + _balance_line())
        return
    ids = [int(it["id"]) for it in items]
    ep_name = items[0].get("name")
    qty = max(1, int((_get_record(invoice_id) or {}).get("single_qty") or 1))
    unit_price = float(items[0].get("price") or 0)
    price = unit_price * qty
    if qty > 1:
        ep_name = f"{ep_name} ×{qty}"

    # проверка игрока (с сервером)
    if not resume:
        try:
            body = {"product_id": ids[0], "player_id": player_id}
            if server_id:
                body["server_id"] = server_id
            v = epinby_post("/validate-player", body) or {}
            nick = v.get("nickname") or v.get("player_name")
            if nick:
                who += f" — {nick}"
        except EpinbyError as e:
            if e.code == "VALIDATION_ERROR" and not _is_product_error(e.message):
                _set_status(invoice_id, status="manual", error="неверный ID")
                if not dry:
                    _send_error_chat(invoice_id, MSG_BAD_ID.format(player_id=who))
                _notify(f"⚠️ Заказ {invoice_id}: {title} — игрок {who} не найден. "
                        f"Покупателю не писал, выдайте вручную.\nОтвет: {e.message}")
                return
            print(f"Заказ {invoice_id}: проверка игрока не удалась ({e.code} {e.message}), продолжаю")
        except Exception as e:
            print(f"Заказ {invoice_id}: проверка игрока не удалась ({_hide(e)[:120]}), продолжаю")

    # защита от убытка (первая позиция карточки продаётся в минус намеренно — до loss× от оплаты)
    share = float(product.get("max_cost_share", 1.0))
    if (_get_record(invoice_id) or {}).get("first_pos"):
        share = max(share, _loss_first(product))
    if paid_usd and price and price > paid_usd * share:
        _set_status(invoice_id, status="manual", error="себестоимость выше оплаты")
        _notify(f"❗ Заказ {invoice_id}: {title} — «{ep_name}» стоит ${price:.2f} в EpinBy, а наша {paid_kind} "
                f"≈ {paid_usd:.2f} USDT. Не покупаю (был бы минус), выдайте вручную.")
        return
    margin = f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, прибыль ≈ {paid_usd - price:.2f} USDT" if paid_usd and price else ""

    if dry:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {title} → {who}.\nКупил бы в EpinBy: «{ep_name}» "
                f"(товар {ids[0]}, ${price:.2f}){margin}\nНичего не куплено (тестовый режим)." + _balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    done = 0
    for idx in range(qty):   # каждая штука — свой заказ EpinBy со своим ключом (без дублей после перезапуска)
        ok, pid, err, definitive = _buy_ids_ex(invoice_id, idx, title, ids, player_id, server_id)
        if not ok:
            break
        done += 1
    if done == qty:
        _set_status(invoice_id, status="done")
        _send_chat(invoice_id, MSG_DONE)
        _notify(f"✅ Заказ {invoice_id} выдан автоматически: {title}{f' ×{qty}' if qty > 1 else ''} → {who}.\n"
                f"EpinBy: «{ep_name}» (товар {pid}, ≈ ${price:.2f})." + _profit_line(invoice_id) + _balance_line())
        return
    _set_status(invoice_id, status="manual", error=err)
    _send_error_chat(invoice_id, MSG_MANUAL)
    part = f"\n✅ Выдано {done} из {qty}, ❌ осталось выдать {qty - done}." if qty > 1 else ""
    _notify(f"❗ Заказ {invoice_id}: {title} → {who} не выдано.{part}\nПричина: {_ep_human(err, definitive)}\n"
            f"Доделайте вручную." + _balance_line())


# ---------------------------------------------------------------- коды (ваучеры) EpinBy: PSN Турция и т.п.

MSG_VOUCHER = (
    "Здравствуйте! Ваш заказ готов 🎉\n\n"
    "🎁 {title}\n"
    "{codes}\n\n"
    "{howto}\n\n"
    "Спасибо за покупку! Если всё прошло отлично — будем благодарны за ⭐ отзыв.\n\n"
    "@@PROMO@@"
)
VOUCHER_HOWTO = (
    "Как активировать:\n"
    "▪️ PS5: PlayStation Store → «…» (три точки вверху) → «Активировать код» → введите код.\n"
    "▪️ PS4: PlayStation Store → «Активировать коды» (внизу меню слева).\n"
    "▪️ С компьютера или телефона: store.playstation.com → войдите в аккаунт → значок профиля → "
    "«Активировать коды».\n\n"
    "❗ Важно:\n"
    "• Код работает только на аккаунте PSN региона Турция.\n"
    "• Сумма зачислится на кошелёк аккаунта в лирах (TRY).\n"
    "• Если код не активируется — напишите сюда в чат, менеджер поможет. Пожалуйста, не открывайте спор."
)


MSG_VOUCHER_WARN = (
    "Здравствуйте! Спасибо за покупку 🙌\n"
    "Ваш заказ: {title}.\n\n"
    "📹 Перед получением кода обязательно включите запись экрана:\n"
    "• запись должна начаться ДО получения кода и идти без остановки до успешной активации;\n"
    "• без склеек, обрезки, пауз и монтажа;\n"
    "• в кадре должны быть этот чат с кодом, ввод кода в {store} и результат активации.\n\n"
    "❗ Видео, начатое после получения кода, не принимается — без такой записи претензии "
    "по коду не рассматриваются.\n\n"
    "Когда включите запись — напишите в этот чат «Готов», и код придёт автоматически."
)
MSG_VOUCHER_REMIND = (
    "Чтобы получить код: включите запись экрана и напишите в чат «Готов» — код придёт автоматически."
)
VOUCHER_RECORDING_NOTE = "📹 Не останавливайте запись экрана до завершения активации."
# ответ покупателя «готов / прочитал / хорошо / ок / +» и т.п.
_READY_RE = re.compile(r"готов|прочит|прочт|хорошо|окей|оке[йи]?\b|\bок\b|\bok\b|okay|ready|понял|поняла|понятн|"
                       r"соглас|\bда\b|включил|записыва|запись идет|запись идёт|давай|^\s*\+\s*$|\+\s*$", re.I)
WATCH_EVERY = 20            # сек между проверками чатов
WATCH_MAX_DAYS = 7          # потом — в ручную выдачу
WATCH_REMINDERS = 2


def _voucher_title(product, total):
    return f"{product.get('card_name') or 'Подарочная карта ' + product.get('title', 'Код')} — " \
           f"{total} {product.get('unit', 'TRY')}"


def _chat_max_id(invoice_id):
    fn = _hooks.get("read_chat")
    msgs = fn(invoice_id) if fn else None
    ids = [int(m.get("id")) for m in msgs or [] if str(m.get("id") or "").isdigit()]
    return max(ids) if ids else 0


def _is_buyer(msg):
    return str(msg.get("buyer")).lower() in ("1", "true", "yes") and \
        str(msg.get("deleted") or "0").lower() in ("0", "false", "none", "")


def _buyer_watch_loop():
    """Ждёт ответа покупателя «Готов» по заказам с кодами (статус await_buyer) и запускает выдачу."""
    while True:
        try:
            _buyer_watch_once()
        except Exception as e:
            print("Ожидание ответов покупателей: ошибка", _hide(e)[:200])
        try:
            _or_link_watch_once()
        except Exception as e:
            print("Ожидание ссылок OpenRouter: ошибка", _hide(e)[:200])
        try:
            _activation_watch_once()
        except Exception as e:
            print("Проверка активации ключей: ошибка", _hide(e)[:200])
        time.sleep(WATCH_EVERY)


def _buyer_watch_once():
    fn = _hooks.get("read_chat")
    if not fn:
        return
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        if rec.get("status") != "await_buyer":
            continue
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", ""))
        if not product:
            continue
        if time.time() - float(rec.get("warned_at") or time.time()) > WATCH_MAX_DAYS * 86400:
            _set_status(inv, status="manual", error="покупатель не ответил «Готов»")
            _notify(f"⚠️ Заказ {inv}: {_voucher_title(product, rec.get('amount'))} — покупатель "
                    f"{WATCH_MAX_DAYS} дней не ответил «Готов». Код не покупал, решите вручную.")
            continue
        msgs = fn(inv)
        if msgs is None:
            fails = int(rec.get("chat_fails") or 0) + 1
            _set_status(inv, chat_fails=fails)
            if fails == 3:   # ~1 минута подряд не читается — сообщаем один раз
                err = (_hooks.get("read_chat_error") or {}).get(str(inv), "причина неизвестна")
                _notify(f"⚠️ Заказ {inv}: не могу прочитать чат GGSel, чтобы увидеть «Готов» ({err}). "
                        f"Если покупатель ответил — выдайте код командой /code {inv}")
            continue
        if rec.get("chat_fails"):
            _set_status(inv, chat_fails=0)
        seen = int(rec.get("seen_id") or rec.get("baseline_id") or 0)
        new = sorted((m for m in msgs if _is_buyer(m) and str(m.get("id") or "").isdigit()
                      and int(m["id"]) > seen), key=lambda m: int(m["id"]))
        if not new:
            continue
        ready = next((m for m in new if _READY_RE.search(str(m.get("message") or ""))), None)
        if ready:
            confirm_voucher(inv, f"покупатель написал: «{str(ready.get('message'))[:60]}»")
            continue
        _set_status(inv, seen_id=int(new[-1]["id"]))
        if int(rec.get("reminders") or 0) < WATCH_REMINDERS:
            _send_chat(inv, MSG_VOUCHER_REMIND)
            _set_status(inv, reminders=int(rec.get("reminders") or 0) + 1)


def confirm_voucher(invoice_id, why="подтверждено вручную"):
    """Покупатель готов (или менеджер скомандовал /code): покупаем и отправляем код. -> текст для ответа."""
    invoice_id = str(invoice_id)
    with _lock:
        rec0 = dict(_load_state().get(invoice_id) or {})
    err0 = str(rec0.get("error") or "")
    if rec0.get("status") == "stocked":
        return _stock_pull_back(invoice_id, rec0)
    if rec0.get("status") in ("manual", "error") and (rec0.get("buy_started") or rec0.get("stock_codes")) \
            and ("код не пришёл" in err0 or "не отправлен в чат" in err0):
        return _voucher_resend(invoice_id, rec0)
    with _lock:
        state = _load_state()
        rec = state.get(invoice_id)
        status = rec.get("status") if rec else None
        # можно: ждём «Готов»; или заказ ушёл в ручную выдачу ДО покупки кода (например, не загрузился каталог)
        retry_ok = status in ("manual", "error") and rec.get("plan") and not rec.get("buy_started")
        if not rec or not (status == "await_buyer" or retry_ok):
            extra = " — код по нему уже покупался, проверьте в EpinBy" if rec and rec.get("buy_started") else ""
            return (f"Заказ {invoice_id} не ждёт ответа покупателя"
                    + (f" (статус: {status}){extra}." if status else " (его нет в журнале автовыдачи)."))
        rec.update(status="in_progress", confirmed=True, confirm_note=why, updated=time.time())
        _save_state(state)
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", ""))
    if not product:
        _set_status(invoice_id, status="manual", error="нет настроек карточки")
        return f"Заказ {invoice_id}: нет настроек карточки — выдайте вручную."
    _notify(f"▶️ Заказ {invoice_id}: {why} — покупаю и отправляю код.")
    threading.Thread(target=_deliver_safe, args=(invoice_id, product, None, dict(rec)), daemon=True).start()
    return f"⏳ Заказ {invoice_id}: покупаю код и отправляю покупателю. Итог придёт сюда."


def _voucher_resend(invoice_id, rec):
    """Код уже куплен, но не дошёл до покупателя: перечитать заказы EpinBy (без новой покупки) и отправить."""
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    held = [e["code"] for e in rec.get("stock_codes") or [] if e.get("code")]
    got = {}
    for g in rec.get("got") or []:
        if g.get("code") and not (g.get("g2_order") or g.get("pup_order")):
            got.setdefault(str(g.get("ep_order")), []).append(g["code"])
    g2_codes = [g["code"] for g in rec.get("got") or [] if g.get("code") and (g.get("g2_order") or g.get("pup_order"))]
    ids = [str(x) for x in rec.get("ep_orders") or []] or re.findall(r"EpinBy #(\d+)", str(rec.get("error") or ""))
    buy = rec["buy_plan"] if rec.get("buy_plan") is not None else (rec.get("plan") or [])
    if not ids and buy and not g2_codes:
        return f"Заказ {invoice_id}: не знаю номер заказа EpinBy — возьмите код в кабинете EpinBy."
    codes, raws = list(held) + g2_codes, []
    for oid in ids:
        if oid in got:
            codes += got[oid]
            continue
        try:
            data = epinby_get(f"/order/{oid}") or {}
        except Exception as e:
            return f"EpinBy не ответил про заказ #{oid}: {_hide(e)[:150]}. Попробуйте позже."
        if str(data.get("status") or "").upper() not in EP_DONE:
            return f"У EpinBy заказ #{oid} в статусе {data.get('status')} — код не выдан."
        found = _voucher_codes(data)
        codes += found
        if not found:
            raws.append(f"#{oid}: {_voucher_raw(data)}")
    need = len(held) + (len(buy) or (len(ids) + len(g2_codes)))
    if raws or len(codes) < need:
        return (f"Заказ {invoice_id}: код в ответе EpinBy всё ещё не распознан — отправьте вручную "
                f"(или /tostock {invoice_id}, если покупателю код уже не нужен).\n" + "\n".join(raws))
    try:
        _send_voucher(invoice_id, product, rec.get("amount"), codes)
    except Exception as e:
        return f"Заказ {invoice_id}: код найден, но в чат не отправился ({_hide(e)[:120]}). Коды: " + ", ".join(codes)
    _set_status(invoice_id, status="done", error=None)
    where = f"EpinBy #{', #'.join(ids)}" if ids else "запас"
    _notify(f"✅ Заказ {invoice_id}: код дослан покупателю ({', '.join(_mask(c) for c in codes)}), "
            f"{where}, без новой покупки." + _profit_line(invoice_id))
    return f"✅ Заказ {invoice_id}: код найден и отправлен покупателю (без новой покупки)."


def _voucher_codes_block(codes):
    if len(codes) == 1:
        return f"Ваш код:\n{codes[0]}"
    lines = "\n".join(f"{i}) {c}" for i, c in enumerate(codes, 1))
    return f"Ваши коды ({len(codes)} шт. — активируйте все по очереди, суммы сложатся):\n{lines}"
_TL_RE = re.compile(r"(\d[\d\s.,]*)\s*(?:tl|try|лир|₺|турецк)", re.I)
# рупии: «₹1000», «1000 INR», «INR 1,000», «Rs. 500», «2000 рупий»
INR_RE_SRC = (r"(?:₹|\binr|\brs\.?)\s*(\d[\d,.\s]*\d|\d)"
              r"|(?<![\d.,])(\d[\d,.\s]*\d|\d)\s*(?:₹|inr\b|rs\b|руп|rupee)")
# доллары: «$10», «10$», «10 USD», «USD 10», «$10.00», «25 долларов»
USD_RE_SRC = (r"(?<![\d.,])(\d{1,5})(?:[.,]\d{2})?\s*(?:\$|usd|us\s*dollars?|долл)"
              r"|(?:\$|usd)\s*(\d{1,5})(?![\d])")


def _amount_rx(product):
    """Шаблон номинала в опциях заказа и вариантах карточки: amount_regex карточки или лиры (TL/TRY/₺)."""
    src = product.get("amount_regex")
    return re.compile(src, re.I) if src else _TL_RE


def _rx_int(m):
    """Число из совпадения шаблона номинала (первая непустая группа, без копеек и пробелов)."""
    if not m:
        return None
    g = next((x for x in m.groups() if x), None) if m.groups() else m.group(0)
    g = re.sub(r"\s", "", str(g or ""))
    th = re.fullmatch(r"(\d{1,3}(?:[.,]\d{3})+)(?:[.,]\d{1,2})?", g)   # разделители тысяч
    digits = re.sub(r"\D", "", th.group(1)) if th else re.sub(r"\D", "", re.split(r"[.,]", g)[0])
    return int(digits) if digits else None


def _voucher_text_ok(product, text):
    """Подходит ли товар поставщика карточке: слова voucher_match (подстрокой), регион voucher_match_re
    (регулярками, целыми словами — чтобы «us» не нашлось в «plus» или «Russia») и не voucher_exclude."""
    low = text.lower()
    words = [w.lower() for w in product.get("voucher_match", [])]
    if not all(any(v in low for v in w.split("|")) for w in words):
        return False
    if not all(re.search(rx, text, re.I) for rx in product.get("voucher_match_re") or []):
        return False
    ex = product.get("voucher_exclude")
    return not (ex and re.search(ex, text, re.I))


def _plain_amount(text):
    """«500 (+1000 RUB)» / «1 000» -> первое число до скобки (номинал без «TL»)."""
    head = str(text or "").split("(")[0]
    m = re.search(r"\d[\d\s]*", head)
    return int(re.sub(r"\s", "", m.group(0))) if m else None


_PRICE_MOD_RE = re.compile(r"\(\s*[+\-−]\s*[\d\s.,]+\s*(?:rub|руб\.?|₽|р\.?|usd|\$|eur|€)?\s*\)", re.I)


def _strip_price_mod(text):
    """«500 ₽ (+550 RUB)» -> «500 ₽»: доплата GGSel в скобках — не номинал (важно для рублёвых карточек)."""
    return _PRICE_MOD_RE.sub("", str(text or "")).strip()


def _voucher_amount(product, info):
    """Сколько лир (или единиц) нужно выдать. -> (сумма, откуда) или (None, причина)."""
    options = [(n, _strip_price_mod(v)) for n, v in _options(info or {})]
    rx = _amount_rx(product)
    texts = []
    if product.get("amount_option"):
        val = _find_option(options, product["amount_option"])
        if val:
            texts.append(val)
            if not rx.search(val):
                n = _plain_amount(val)   # в поле номинала может быть просто «500»
                if n and n >= int(product.get("min_amount", 50)):
                    return n, f"«{val[:60]}»"
    texts += [v for _n, v in options]
    texts += [str((info or {}).get("_product_name") or "")]
    for text in texts:
        m = rx.search(str(text))
        if m:
            n = _rx_int(m)
            if n:
                try:
                    cnt = int(float((info or {}).get("cnt_goods") or 1))
                except (TypeError, ValueError):
                    cnt = 1
                if 1 < cnt <= 10 and str(text) != str((info or {}).get("_product_name")):
                    n *= cnt   # несколько штук одного номинала
                return n, f"«{str(text)[:60]}»"
    try:
        cnt = int(float((info or {}).get("cnt_goods") or 0))
    except (TypeError, ValueError):
        cnt = 0
    if cnt >= int(product.get("min_amount", 50)):
        return cnt, "количество в заказе"
    return None, f"не нашёл номинал в опциях: {options}"


def _voucher_catalog(product):
    """Коды EpinBy для товара: {номинал: [товары по возрастанию цены]} (только в наличии)."""
    rx = re.compile(product.get("voucher_regex") or r"(\d[\d\s]*)\s*(?:tl|try|₺)", re.I)
    by_value = {}
    for it in _ep_vouchers():
        text = f"{it.get('category') or ''} {it.get('game') or ''} {it.get('name') or ''}"
        if not _voucher_text_ok(product, text):
            continue
        if str(it.get("stock_status") or "in_stock").lower() in ("out_of_stock", "disabled"):
            continue
        if it.get("stock_count") is not None and str(it.get("stock_count")).isdigit() and int(it["stock_count"]) <= 0:
            continue
        m = rx.search(str(it.get("name") or ""))
        if not m:
            continue
        value = _rx_int(m)
        if not value:
            continue
        by_value.setdefault(value, []).append(it)
    for value in by_value:
        by_value[value].sort(key=lambda it: float(it.get("price") or 1e9))
    return by_value


_G2_REGION_RE = re.compile(r"turk|türk|турц|\btr\b|\btry\b|\btl\b|₺", re.I)


def _g2_voucher_catalog(product):
    """Запасной поставщик кодов — G2Bulk (если в карточке g2_codes: true): {номинал: [товары по возрастанию цены]}.
    Товары приводятся к виду EpinBy: {id, name, price, _src: "g2"}."""
    if not product.get("g2_codes") or not g2bulk.KEY:
        return {}
    rules = dict(product)
    if product.get("g2_match"):
        rules["voucher_match"] = product["g2_match"]
    if product.get("g2_exclude"):
        rules["voucher_exclude"] = product["g2_exclude"]
    rx = re.compile(product.get("voucher_regex") or r"(\d[\d\s]*)\s*(?:tl|try|₺)", re.I)
    by_value = {}
    for it in g2bulk.products():
        title = str(it.get("title") or "")
        text = f"{it.get('category_title') or ''} {title}"
        if not _voucher_text_ok(rules, text):
            continue
        stock = it.get("stock")
        if stock is not None and str(stock).lstrip("-").isdigit() and int(stock) == 0:
            continue
        value = _rx_int(rx.search(title))
        if not value:   # номинал без валюты в названии — только если регион виден по названию/категории
            fv = re.sub(r"[^\d.]", "", str(it.get("face_value") or "")).split(".")[0]
            region_ok = bool(product.get("voucher_match_re")) or _G2_REGION_RE.search(text)
            if fv.isdigit() and region_ok:
                value = int(fv)
        if not value:
            continue
        by_value.setdefault(value, []).append({"id": it.get("id"), "name": title, "_src": "g2",
                                               "price": float(it.get("unit_price") or 1e9)})
    for value in by_value:
        by_value[value].sort(key=lambda it: float(it.get("price") or 1e9))
    return by_value


def _pup_voucher_catalog(product):
    """Коды PacketUP HUB (если в карточке pup_codes: true — основной поставщик): {номинал: [товары по цене]}.
    Только товары-коды (не пополнения по ID и не claim-ссылки). Вид товаров — как у EpinBy: {id, sku, name, price, _src}."""
    if not product.get("pup_codes") or not packetup.configured():
        return {}
    rules = dict(product)
    if product.get("pup_match"):
        rules["voucher_match"] = product["pup_match"]
    if product.get("pup_exclude"):
        rules["voucher_exclude"] = product["pup_exclude"]
    rx = re.compile(product.get("voucher_regex") or r"(\d[\d\s]*)\s*(?:tl|try|₺)", re.I)
    unit_rx = product.get("_unit_detect") or re.escape(str(product.get("unit") or "")) or None
    by_value = {}
    for it in packetup.products():
        kind = str(it.get("kind") or it.get("type") or "code").lower()
        if kind not in ("code", "codes", "voucher", "pin", "gift_card", "giftcard", "key"):
            continue
        if it.get("available") is False or str(it.get("available")).lower() in ("0", "false"):
            continue
        name = str(it.get("name") or "")
        text = f"{it.get('category') or ''} {it.get('product') or ''} {name} {it.get('region') or ''}"
        if not _voucher_text_ok(rules, text):
            continue
        denom = str(it.get("denomination") or "")
        value = _rx_int(rx.search(f"{name} {denom}"))
        if not value and re.fullmatch(r"\d[\d\s.,]*", denom.strip()) and unit_rx and re.search(unit_rx, text, re.I):
            value = _rx_int(re.search(r"(.+)", denom.strip()))   # «denomination: 800» у товара «Roblox · Robux»
        if not value:
            continue
        try:
            price = float(it.get("price"))
        except (TypeError, ValueError):
            continue
        by_value.setdefault(value, []).append({"id": it.get("sku"), "sku": it.get("sku"), "name": name or it.get("sku"),
                                               "price": price, "_src": "pup"})
    for value in by_value:
        by_value[value].sort(key=lambda x: float(x.get("price") or 1e9))
    return by_value


def _pup_voucher_catalog_safe(product):
    try:
        return _pup_voucher_catalog(product), None
    except Exception as e:
        return {}, _hide(e)[:120]


def _pup_buy_code(invoice_id, idx, value, item):
    """Купить один код в PacketUP HUB. Номер заказа и исход пишутся в журнал: после перезапуска — тот же заказ
    (тот же ключ идемпотентности), окончательно отклонённый заказ не повторяется.
    -> (коды, номер заказа, ошибка, исход точно известен: False — заказ мог пройти, к другому поставщику нельзя)."""
    slots = dict((_get_record(invoice_id) or {}).get("pup_vbuy") or {})
    slot = dict(slots.get(str(idx)) or {})
    sku = slot.get("sku") or (item or {}).get("sku") or (item or {}).get("id")

    def save():
        slots[str(idx)] = slot
        _set_status(invoice_id, pup_vbuy=slots)

    if slot.get("final"):
        return [], slot.get("order_no"), slot.get("err") or "PacketUP отказал", True
    if not sku:
        return [], None, "нет товара PacketUP для этого номинала", True
    idem = f"ggsel-{_ik(invoice_id)}-v{idx}-{value}-pup"
    oid = slot.get("order_id")
    if not oid:
        slot.update(sku=sku, started=slot.get("started") or time.time())
        save()
        order, err, network = None, "нет ответа", True
        for attempt in range(6):
            try:
                order = packetup.create_order(sku, idem, quantity=1)
                break
            except packetup.PacketUpError as e:
                err = f"{e.code} {e.message}"
                network = e.code == "NETWORK" or (e.status or 0) >= 500 or e.status == 429
                if not network:
                    if "balance" in str(e.code).lower() or "fund" in str(e.code).lower():
                        _notify("💸 На балансе PacketUP HUB не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    break
                time.sleep(min(5 * 2 ** attempt, 60))
        if order is None:
            if not network:   # PacketUP точно не принял заказ
                slot.update(final=True, err=f"PacketUP не принял заказ: {err[:120]}")
                save()
                return [], None, slot["err"], True
            return [], None, f"PacketUP не ответил ({err[:120]}) — заказ мог пройти", False
        oid = order.get("id") or order.get("order_id")
        slot.update(order_id=oid, order_no=order.get("number") or oid)
        save()
    last = {"data": {}}

    def status_now():
        data = packetup.get_order(oid) or {}
        last["data"] = data
        return data.get("status")

    status = _poll(status_now, PUP_FINAL, label=f"Заказ {invoice_id} PacketUP")
    data = last["data"] or {}
    order_no = data.get("number") or slot.get("order_no") or oid
    codes = []
    for it in data.get("items") or []:
        if str(it.get("status") or "").lower() == "delivered":
            c = str(it.get("code") or it.get("pin") or "").strip()
            if c:
                codes.extend(_code_from_text(c) or [c])
    if codes:
        return codes, order_no, None, True
    if str(status or "").upper() == "TIMEOUT":
        return [], order_no, f"PacketUP, заказ {order_no}: нет итога — проверьте его в кабинете PacketUP", False
    reasons = ", ".join(str(it.get("failure_reason")) for it in data.get("items") or [] if it.get("failure_reason"))
    slot.update(final=True, order_no=order_no, err=f"PacketUP, заказ {order_no}: {status}" + (f" ({reasons})" if reasons else ""))
    save()
    return [], order_no, slot["err"], True


def _g2_voucher_catalog_safe(product):
    try:
        return _g2_voucher_catalog(product), None
    except Exception as e:
        return {}, _hide(e)[:120]


def _g2_buy_code(invoice_id, idx, value, item):
    """Купить один код в G2Bulk. Покупка помечается в журнале ДО запроса: после перезапуска бот найдёт тот же
    заказ (ключ идемпотентности G2Bulk живёт 30 мин, дальше — поиск по подписи в истории), без второй покупки.
    -> (коды, номер заказа G2Bulk, ошибка)."""
    desc = f"ggsel-{_ik(invoice_id)}-v{idx}-{value}"
    key = g2bulk.idem_key("voucher", _ik(invoice_id), idx, value)
    g2 = dict((_get_record(invoice_id) or {}).get("g2_buy") or {})
    slot = dict(g2.get(str(idx)) or {})
    pid = slot.get("product_id") or (item or {}).get("id")

    def save():
        g2[str(idx)] = slot
        _set_status(invoice_id, g2_buy=g2)

    oid = slot.get("order_id")
    if not oid and slot.get("started"):
        try:
            found = g2bulk.find_product_order(desc, pid)
        except g2bulk.G2Error as e:
            return [], None, f"не смог проверить историю G2Bulk ({e.message[:100]})"
        if found:
            oid = found.get("id")
            slot["order_id"] = oid
            save()
        elif time.time() - float(slot["started"]) > 25 * 60:
            return [], None, (f"покупка кода в G2Bulk начиналась, но заказ «{desc}» не найден в истории — "
                              f"проверьте кабинет G2Bulk, повторно не покупаю")
    if not oid:
        if not pid:
            return [], None, "нет товара G2Bulk для этого номинала"
        slot.update(started=slot.get("started") or time.time(), product_id=pid, desc=desc)
        save()
        data, err, network = None, "нет ответа", True
        for attempt in range(6):
            try:
                data = g2bulk.buy_product(pid, 1, desc, key)
                break
            except g2bulk.G2Error as e:
                err, network = e.message, e.network
                if not e.network:
                    if e.no_money:
                        _notify("💸 На балансе G2Bulk не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    break
                time.sleep(min(5 * 2 ** attempt, 60))
        if data is None:
            if not network:   # G2Bulk точно не принял заказ — отметку снимаем
                slot.pop("started", None)
                save()
            return [], None, f"G2Bulk не принял заказ: {err[:150]}"
        oid = data.get("order_id") or data.get("id")
        slot["order_id"] = oid
        save()
        items = _g2_codes(data.get("delivery_items"))
        if str(data.get("status") or "").upper() == "COMPLETED" and items:
            return items, oid, None
    last = {"d": {}}

    def status_now():
        d = g2bulk.product_delivery(oid) or {}
        last["d"] = d
        if d.get("delivery_items"):
            return "COMPLETED"
        return d.get("status")

    status = _poll(status_now, {"COMPLETED", "REFUNDED", "FAILED", "CANCELLED"}, label=f"Заказ {invoice_id} G2Bulk")
    items = _g2_codes(last["d"].get("delivery_items"))
    if status == "COMPLETED" and items:
        return items, oid, None
    if status == "COMPLETED":
        return [], oid, f"G2Bulk выполнил заказ #{oid}, но кода в ответе нет"
    return [], oid, f"G2Bulk, заказ #{oid}: {status}" + (" (деньги вернулись на баланс)" if status == "REFUNDED" else "")


def _pup_balance_line():
    try:
        return f"\n📦 Баланс PacketUP HUB: ${packetup.balance().get('available')}"
    except Exception:
        return ""


def _g2_codes(items):
    """Коды из delivery_items G2Bulk (строки; «PIN=… - SERIAL=…» -> PIN)."""
    out = []
    for c in items or []:
        c = str(c).strip()
        if c:
            out.extend(_code_from_text(c) or [c])
    return out


VOUCHER_CODE_PENALTY = 0.5   # $ «штрафа» за каждый лишний код: меньше кодов покупателю, если экономия копеечная


def _plan_opts(product):
    """Как раскладывать сумму на коды. cheapest_combo — всегда самая дешёвая закупка (точный номинал не в приоритете,
    если 2×1000 дешевле одного 2000); code_penalty — $ за каждый лишний код (меньше кодов, если экономия копеечная)."""
    return {"penalty": float(product.get("code_penalty", VOUCHER_CODE_PENALTY)),
            "exact_first": not product.get("cheapest_combo")}


def _voucher_plan(total, by_value, max_codes, penalty=VOUCHER_CODE_PENALTY, exact_first=True):
    """Самая дешёвая раскладка суммы на номиналы (с учётом штрафа за число кодов). -> список номиналов или None."""
    values = sorted(by_value)
    if not values or total <= 0:
        return None
    if exact_first and total in by_value:
        return [total]
    best = {0: (0.0, [])}
    for _ in range(max_codes):
        nxt = dict(best)
        for s, (cost, combo) in best.items():
            for v in values:
                t = s + v
                if t > total:
                    continue
                c = cost + float(by_value[v][0].get("price") or 1e9) + penalty
                if t not in nxt or c < nxt[t][0]:
                    nxt[t] = (c, combo + [v])
        best = nxt
    return sorted(best[total][1], reverse=True) if total in best else None


def _looks_like_code(v):
    """PSN и подобные: буквы/цифры с дефисами, без пробелов-фраз, дат, ссылок и почты.
    Код Apple (16 заглавных букв/цифр, бывает и без цифр) — тоже код."""
    return bool(6 <= len(v) <= 80 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_ ]*[A-Za-z0-9]", v)
                and (re.search(r"\d", v) or "-" in v or re.fullmatch(r"[A-Z0-9]{12,25}", v)) and v.count(" ") <= 3
                and v.upper() not in EP_DONE | EP_FAILED)


# «PIN=X3PLK7H827DQJH9K - SERIAL=EPY20912717021» (так EpinBy иногда отдаёт App Store): код — это PIN,
# серийный номер покупателю для активации не нужен
_PIN_RE = re.compile(r"\b(?:pin|code|key|redeem[_ ]?code|код)\s*[=:]\s*([A-Za-z0-9][A-Za-z0-9-]{5,}[A-Za-z0-9])", re.I)
_SERIAL_RE = re.compile(r"\bserial\s*[=:]\s*([A-Za-z0-9-]{4,})", re.I)


def _code_from_text(text):
    """Коды из строки вида «PIN=… - SERIAL=…» (несколько — по строкам). -> [коды] или [] (не такой формат)."""
    return _PIN_RE.findall(str(text or ""))


def _serials(data):
    """Серийные номера из ответа (для отчёта в группу)."""
    return _SERIAL_RE.findall(json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data)


_CODE_IN_TEXT = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z0-9]{3,6}(?:-[A-Za-z0-9]{3,6}){2,5}(?![A-Za-z0-9-])")


def _voucher_codes(data):
    """Коды из ответа EpinBy по заказу (delivery / redeem_code_results / codes / pins …)."""
    keys = {"delivery", "codes", "code", "vouchers", "voucher", "voucher_codes", "pins", "pin", "pin_code",
            "serials", "serial", "keys", "key", "items", "cards", "card", "card_number", "value", "secret",
            "redeem_code_results", "redeem_codes", "redeem_code", "results", "result", "data", "content", "text",
            "manual_redeem_message"}
    skip = {"status", "order_id", "client_order_id", "id", "product", "product_id", "product_name", "name", "title",
            "player", "player_id", "player_name", "server_id", "price", "amount", "currency", "callback_url",
            "callback_mode", "message", "type", "kind", "format", "note", "notes", "description", "instruction",
            "instructions", "game", "category", "region", "error", "qty", "quantity", "fulfilled_qty",
            "refunded_qty", "manual_redeem_required"}
    found = []

    def take(value, inside):
        if isinstance(value, str):
            if not inside:
                return
            v = value.strip().strip(".,;:!").strip()          # «B7T3-F8KK-NDLR .» -> «B7T3-F8KK-NDLR»
            pins = _code_from_text(value)
            if pins:                                          # «PIN=XXXX - SERIAL=YYYY» -> XXXX
                found.extend(pins)
            elif _looks_like_code(v):
                found.append(v)
            else:
                found.extend(_CODE_IN_TEXT.findall(value))   # код внутри текста: «Ваш код: XXXX-XXXX-XXXX»
        elif isinstance(value, list):
            for x in value:
                take(x, inside)
        elif isinstance(value, dict):
            for k, x in value.items():
                kl = str(k).lower()
                if kl in skip or kl.endswith("_at") or kl.endswith("_url") or kl.startswith("date"):
                    continue
                take(x, inside or kl in keys)

    take(data, False)
    seen, out = set(), []
    for code in found:
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _strong_codes(codes):
    """Только то, что точно похоже на код (PSN XXXX-XXXX-XXXX, Apple X1Y2…: от 10 знаков, буквы и цифры) —
    чтобы не принять за код «200 TRY» и т. п. в ответе по ещё не выполненному заказу."""
    out = []
    for c in codes or []:
        bare = re.sub(r"[\s-]", "", str(c))
        if len(bare) >= 10 and re.search(r"[A-Za-z]", bare) and re.search(r"\d", bare):
            out.append(c)
    return out


def _voucher_raw(data):
    """Поля ответа EpinBy, где может лежать код, — как есть (для ручной выдачи и разбора)."""
    data = data if isinstance(data, dict) else {}
    parts = {k: data.get(k) for k in ("delivery", "redeem_code_results", "manual_redeem_required",
                                      "manual_redeem_message", "message") if data.get(k) not in (None, "", [], {})}
    return json.dumps(parts, ensure_ascii=False)[:900] if parts else "пусто"


def _mask(code):
    return f"…{code[-4:]}" if len(code) > 4 else "…"


# ---------------------------------------------------------------- запас кодов
# Коды, которые уже куплены, но не ушли покупателю (код не распознан, заказ отменён и т.п.).
# Новый заказ на тот же номинал сначала берёт код из запаса и только остальное докупает в EpinBy.

STOCK_FILE = os.path.join(STATE_DIR, "voucher_stock.json")
STOCK_HISTORY = 300          # сколько записей о выданных из запаса кодах хранить


def _stock_load():
    try:
        with open(STOCK_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("items", [])
            data.setdefault("imported", [])
            return data
    except Exception:
        pass
    return {"items": [], "imported": []}


def _stock_save(data):
    os.makedirs(STATE_DIR, exist_ok=True)
    free = [e for e in data["items"] if not e.get("used_by")]
    used = sorted((e for e in data["items"] if e.get("used_by")), key=lambda e: float(e.get("used_at") or 0))
    data["items"] = free + used[-STOCK_HISTORY:]
    tmp = STOCK_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, STOCK_FILE)


def _stock_key(product):
    return str(product.get("stock_key") or product.get("title") or "codes")


def _stock_free(data, skey, invoice_id=None):
    """Свободные коды запаса (плюс уже взятые этим заказом — на случай перезапуска)."""
    return [e for e in data["items"] if e.get("key") == skey
            and (not e.get("used_by") or (invoice_id and e.get("used_by") == str(invoice_id)))]


def _plan_cost(plan, by_value):
    return sum(float(by_value[v][0].get("price") or 1e9) if v in by_value else 1e9 for v in plan)


def _stock_choice(skey, invoice_id, total, by_value, max_codes, base_plan, penalty=VOUCHER_CODE_PENALTY,
                  exact_first=True):
    """Что взять из запаса и что докупить, чтобы вышло дешевле. -> (коды из запаса, номиналы к покупке)."""
    with _lock:
        entries = _stock_free(_stock_load(), skey, invoice_id)
    base = (_plan_cost(base_plan, by_value) + penalty * len(base_plan)) if base_plan else 1e18
    if not entries or not total:
        return [], base_plan
    sums = {0: []}       # сумма из запаса -> самый короткий набор кодов
    for e in sorted(entries, key=lambda e: -int(e["value"])):
        for s0, combo in list(sums.items()):
            t = s0 + int(e["value"])
            if t <= total and len(combo) < max_codes and (t not in sums or len(combo) + 1 < len(sums[t])):
                sums[t] = combo + [e]
    best = ([], base_plan, base)
    for s0, combo in sums.items():
        if not s0:
            continue
        rest = total - s0
        buy = [] if rest == 0 else _voucher_plan(rest, by_value, max_codes - len(combo), penalty, exact_first)
        if buy is None:
            continue
        cost = _plan_cost(buy, by_value) + penalty * (len(combo) + len(buy))
        if cost < best[2] - 1e-9:
            best = (combo, buy, cost)
    return best[0], best[1]


def _stock_reserve(skey, invoice_id, codes):
    """Закрепить коды запаса за заказом (одной записью в файл). -> True, если все были свободны."""
    try:
        with _lock:
            data = _stock_load()
            pick = [e for e in data["items"] if e.get("key") == skey and e.get("code") in codes]
            if len(pick) != len(set(codes)) or any(e.get("used_by") not in (None, "", str(invoice_id))
                                                   for e in pick):
                return False
            for e in pick:
                e["used_by"], e["used_at"] = str(invoice_id), time.time()
            _stock_save(data)
            return True
    except Exception as e:
        print("Запас кодов: не удалось сохранить", e)
        return False


def _stock_release(invoice_id):
    """Вернуть в запас коды, которые заказ взял, но покупателю они не ушли."""
    with _lock:
        data = _stock_load()
        back = [e for e in data["items"] if e.get("used_by") == str(invoice_id)]
        for e in back:
            e["used_by"] = e["used_at"] = None
        if back:
            _stock_save(data)
    return back


def stock_add(skey, value, code, src="", ep_order=""):
    """Положить код в запас. -> (True, текст) или (False, причина)."""
    code = str(code or "").strip().strip(".,;:!").strip()
    if not _looks_like_code(code):
        return False, f"«{code[:40]}» не похоже на код"
    try:
        value = int(value)
    except (TypeError, ValueError):
        return False, f"номинал «{value}» — не число"
    if value <= 0:
        return False, "номинал должен быть больше нуля"
    with _lock:
        data = _stock_load()
        same = next((e for e in data["items"] if e.get("code") == code), None)
        if same:
            where = f"уже выдан из запаса в заказ {same['used_by']}" if same.get("used_by") else "уже есть в запасе"
            return False, f"код {_mask(code)} {where}"
        data["items"].append({"key": skey, "value": value, "code": code, "src": str(src or ""),
                              "ep_order": str(ep_order or ""), "added": time.time()})
        _stock_save(data)
    return True, f"{value} — код {_mask(code)}{_src_text(src)}"


def _src_text(src):
    src = str(src or "")
    return f" (из заказа {src})" if src.isdigit() else (f" ({src})" if src else "")


def stock_del(code_or_tail):
    """Убрать свободный код из запаса (полностью или по последним символам)."""
    q = str(code_or_tail or "").strip().lstrip("…").upper()
    if len(q) < 4:
        return "Напишите код или хотя бы последние 4 символа: /stockdel ABCD"
    with _lock:
        data = _stock_load()
        found = [e for e in data["items"] if not e.get("used_by")
                 and (e.get("code", "").upper() == q or e.get("code", "").upper().endswith(q))]
        if len(found) != 1:
            return ("Такого свободного кода в запасе нет." if not found
                    else "Под это окончание подходит несколько кодов — напишите код целиком.")
        data["items"].remove(found[0])
        _stock_save(data)
    return f"🗑 Убрал из запаса: {found[0]['value']} — код {_mask(found[0]['code'])}."


def stock_summary():
    with _lock:
        data = _stock_load()
    free = [e for e in data["items"] if not e.get("used_by")]
    used = sorted((e for e in data["items"] if e.get("used_by")), key=lambda e: float(e.get("used_at") or 0))
    if not free:
        text = "📦 Запас кодов пуст."
    else:
        lines = ["📦 Запас кодов (уже куплены, выдаются новым заказам вместо покупки):"]
        for e in sorted(free, key=lambda e: (e.get("key", ""), -int(e["value"]))):
            lines.append(f"• {e.get('key')}: {e['value']} — {_mask(e['code'])}{_src_text(e.get('src'))}")
        text = "\n".join(lines)
    if used:
        last = used[-5:][::-1]
        text += "\n\nПоследние выданные из запаса: " + ", ".join(
            f"{e['value']} {_mask(e['code'])} → заказ {e['used_by']}" for e in last)
    return text


def stock_line():
    """Короткая строка для отчёта при запуске."""
    with _lock:
        free = [e for e in _stock_load()["items"] if not e.get("used_by")]
    if not free:
        return None
    titles = {}
    for k, p in (_config or {}).get("ggsel_products", {}).items():
        if not k.startswith("_") and p.get("kind") == "epinby_voucher":
            titles.setdefault(_stock_key(p), p.get("title", k))
    groups = {}
    for e in free:
        counts = groups.setdefault(titles.get(e.get("key"), e.get("key")), {})
        counts[int(e["value"])] = counts.get(int(e["value"]), 0) + 1
    return "📦 В запасе кодов: " + "; ".join(
        f"{name} — " + ", ".join(f"{v}×{n}" if n > 1 else str(v) for v, n in sorted(counts.items()))
        for name, counts in sorted(groups.items()))


def _ep_order_value(data, product):
    """Номинал кода по названию товара в заказе EpinBy («… 2000 TL»)."""
    rx = re.compile(product.get("voucher_regex") or r"(\d[\d\s]*)\s*(?:tl|try|₺)", re.I)
    for k in ("product_name", "name", "title", "product"):
        v = data.get(k)
        if isinstance(v, dict):
            v = v.get("name") or v.get("title")
        n = _rx_int(rx.search(str(v or "")))
        if n:
            return n
    return None


def stock_from_order(invoice_id, force=False):
    """Коды заказа, которые куплены, но не ушли покупателю, -> в запас.
    -> (итог, текст): итог "ok" — положил, "skip" — делать нечего, "retry" — не вышло, можно повторить."""
    invoice_id = str(invoice_id)
    rec = _get_record(invoice_id)
    if not rec:
        return "skip", f"Заказа {invoice_id} нет в журнале автовыдачи."
    fn_product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    if fn_product.get("kind") in ("packetup_code", "fortnite_keys"):
        return _fn_stock_from_order(invoice_id, rec, fn_product, force)
    status = rec.get("status")
    if status == "done":
        return "skip", f"Заказ {invoice_id}: код уже отправлен покупателю — в запас не кладу."
    if status == "stocked":
        return "skip", f"Заказ {invoice_id}: его коды уже в запасе."
    if status in ("new", "in_progress", "await_buyer"):
        return "skip", f"Заказ {invoice_id} ещё в работе (статус {status}) — в запас не кладу."
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    if product.get("kind") != "epinby_voucher":
        return "skip", f"Заказ {invoice_id}: это не заказ с кодами."
    if not rec.get("buy_started") and not rec.get("stock_codes"):
        return "skip", f"Заказ {invoice_id}: код по нему не покупался."
    skey = _stock_key(product)
    plan = rec["buy_plan"] if rec.get("buy_plan") is not None else (rec.get("plan") or [])
    got = [g for g in rec.get("got") or [] if g.get("code")]
    known = {str(g.get("ep_order")) for g in got}
    add = [(g.get("value"), g["code"], g.get("ep_order")) for g in got]
    ids = [str(x) for x in rec.get("ep_orders") or []] or re.findall(r"EpinBy #(\d+)", str(rec.get("error") or ""))
    for idx, oid in enumerate(ids):
        if oid in known:
            continue
        try:
            data = epinby_get(f"/order/{oid}") or {}
        except Exception as e:
            return "retry", f"Заказ {invoice_id}: EpinBy не ответил про #{oid} ({_hide(e)[:120]})."
        if str(data.get("status") or "").upper() not in EP_DONE:
            return "skip", f"Заказ {invoice_id}: у EpinBy заказ #{oid} в статусе {data.get('status')} — кода нет."
        codes = _voucher_codes(data)
        if len(codes) != 1:
            why = "код не распознан" if not codes else f"похожих на код строк {len(codes)}"
            return "retry", (f"Заказ {invoice_id}: в заказе EpinBy #{oid} {why}. Добавьте вручную: "
                             f"/stockadd <номинал> <код>\nОтвет EpinBy: {_voucher_raw(data)}")
        value = _ep_order_value(data, product)
        if not value:
            value = plan[idx] if len(ids) == len(plan) else (plan[0] if len(plan) == 1 else None)
        add.append((value, codes[0], oid))
    if any(not v for v, _c, _o in add):
        return "retry", f"Заказ {invoice_id}: не понял номинал кода — добавьте вручную: /stockadd <номинал> <код>"
    if not add and not rec.get("stock_codes"):
        return "skip", f"Заказ {invoice_id}: кодов для запаса не нашёл."
    lines, skipped, mine = [], [], []
    for value, code, oid in add:
        ok, text = stock_add(skey, value, code, src=invoice_id, ep_order=oid)
        (lines if ok else skipped).append(text)
        if ok:
            mine.append(code)
    back = _stock_release(invoice_id)
    lines += [f"{e['value']} — код {_mask(e['code'])} (снова свободен)" for e in back]
    mine += [e["code"] for e in back]
    _set_status(invoice_id, status="stocked", error=None, stocked_at=time.time(), stocked_codes=mine)
    text = f"📦 Заказ {invoice_id}: коды переложены в запас — их получат следующие заказы этого номинала."
    if lines:
        text += "\n" + "\n".join(f"• {x}" for x in lines)
    if skipped:
        text += "\nНе добавлено: " + "; ".join(skipped)
    text += f"\nЕсли код всё-таки нужен этому покупателю: /code {invoice_id}"
    return "ok", text


def _relogin_import_once():
    """Разово: заказы из products.json → crew_relogin (сайт ждал повторный вход в Epic) — просим покупателя войти
    заново и продолжаем тот же заказ активации. Повторно не запускается (список сделанных — в epic_relogin_done.json)."""
    # запись «номер» или «номер:попытка» — новая попытка (другой суффикс) запускается заново
    todo = [str(x) for x in (_config or {}).get("crew_relogin") or [] if re.fullmatch(r"\d{5,}(?::\w+)?", str(x))]
    path = os.path.join(STATE_DIR, "epic_relogin_done.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            done = set(json.load(f))
    except Exception:
        done = set()
    for entry in todo:
        if entry in done:
            continue
        inv = entry.split(":")[0]
        try:
            text = crew_relogin(inv)
        except Exception as e:
            text = f"Заказ {inv}: повторный вход не запущен — {_hide(e)[:150]}"
        done.add(entry)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(sorted(done), f)
        except Exception:
            pass
        if not text.startswith("🔐"):
            _notify(f"🔐 {text}")


def _stock_import_once():
    """Разовый перенос в запас кодов из заказов, перечисленных в products.json → stock_import."""
    todo = [str(x) for x in (_config or {}).get("stock_import") or [] if str(x).isdigit()]
    with _lock:
        done = set(_stock_load().get("imported") or [])
    for inv in todo:
        if inv in done:
            continue
        try:
            result, text = stock_from_order(inv)
        except Exception as e:
            result, text = "retry", f"Заказ {inv}: ошибка {_hide(e)[:150]}"
        if result != "retry":
            with _lock:
                data = _stock_load()
                data["imported"] = sorted(set(data.get("imported") or []) | {inv})
                _stock_save(data)
        _notify(text if result == "ok" else f"📦 Запас кодов: {text}")


def _stock_pull_back(invoice_id, rec):
    """/code по заказу, чьи коды лежат в запасе: забрать их обратно и отправить покупателю."""
    product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
    with _lock:
        data = _stock_load()
        own = set(rec.get("stocked_codes") or [])
        mine = [e for e in data["items"] if (e.get("code") in own if own else e.get("src") == invoice_id)]
        gone = [e for e in mine if e.get("used_by") and e.get("used_by") != invoice_id]
        if not mine:
            return f"Заказ {invoice_id}: его кодов в запасе нет (убраны вручную) — выдайте вручную."
        if gone:
            return (f"Заказ {invoice_id}: код(ы) из него уже выданы из запаса в заказ "
                    f"{', '.join(sorted({e['used_by'] for e in gone}))}. Выдайте этому покупателю вручную.")
        for e in mine:
            e["used_by"], e["used_at"] = invoice_id, time.time()
        _stock_save(data)
    codes = [e["code"] for e in mine]
    try:
        _send_voucher(invoice_id, product, rec.get("amount"), codes)
    except Exception as e:
        _stock_release(invoice_id)
        return f"Заказ {invoice_id}: в чат не отправилось ({_hide(e)[:120]}) — коды остались в запасе."
    _set_status(invoice_id, status="done", error=None)
    _notify(f"✅ Заказ {invoice_id}: коды забраны из запаса и отправлены покупателю "
            f"({', '.join(_mask(c) for c in codes)})." + _profit_line(invoice_id))
    return f"✅ Заказ {invoice_id}: коды забраны из запаса и отправлены покупателю."


def _send_voucher(invoice_id, product, total, codes):
    block = _voucher_codes_block(codes)
    if product.get("confirm_before_code"):
        block += "\n\n" + VOUCHER_RECORDING_NOTE
    text = MSG_VOUCHER.format(title=_voucher_title(product, total), codes=block,
                              howto=product.get("howto") or VOUCHER_HOWTO)
    fn = _hooks.get("send_chat")
    if not fn:
        raise RuntimeError("отправка в чат не настроена")
    fn(invoice_id, text)


def _voucher_warn(invoice_id, product, total):
    """Предупреждение о видеозаписи в чат заказа. -> id точки отсчёта (ответы покупателя — после неё)."""
    fn = _hooks.get("send_chat")
    if not fn:
        raise RuntimeError("отправка в чат не настроена")
    fn(invoice_id, product.get("warn_text") or MSG_VOUCHER_WARN.format(
        title=_voucher_title(product, total), store=product.get("store_name") or "PlayStation Store"))
    try:
        msgs = (_hooks.get("read_chat") or (lambda _i: []))(invoice_id) or []
    except Exception:
        msgs = []
    ids = [m for m in msgs if str(m.get("id") or "").isdigit()]
    own = [int(m["id"]) for m in ids if not _is_buyer(m)]
    baseline = max(own) if own else max((int(m["id"]) for m in ids), default=0)
    _set_status(invoice_id, warned_at=time.time(), baseline_id=baseline, seen_id=baseline, reminders=0)
    return baseline


def _deliver_voucher(invoice_id, product, info, resume=None):
    product = _resolve_unit(product, (_get_record(invoice_id) or {}).get("config_key"))
    return _deliver_voucher_main(invoice_id, product, info, resume)


def _deliver_voucher_main(invoice_id, product, info, resume=None):
    title = product.get("title", "Код")
    dry = _mix_dry(product)
    max_codes = int(product.get("max_codes", 5))
    skey = _stock_key(product)
    unit = product.get("unit", "TRY")
    if resume:
        plan, total = resume.get("plan") or [], resume.get("amount")
        paid_usd, paid_kind = resume.get("paid_usd"), resume.get("paid_kind")
        held = resume.get("stock_codes")      # None — запас ещё не смотрели; [] — решено без запаса
    else:
        total, src = _voucher_amount(product, info)
        if not total:
            _set_status(invoice_id, status="manual", error="не разобран номинал")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): {src}. Выдайте вручную.")
            return
        plan, held = None, None
    confirm_first = bool(product.get("confirm_before_code"))
    # предупреждение о видеозаписи — сразу после покупки, ещё до проверок у поставщика
    early = None
    if confirm_first and not dry and not (resume and (resume.get("confirmed") or resume.get("warned_at"))):
        try:
            early = _voucher_warn(invoice_id, product, total)
        except Exception as e:
            _set_status(invoice_id, status="manual", error="предупреждение не отправилось")
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — не смог отправить покупателю предупреждение о "
                    f"видеозаписи ({_hide(e)[:150]}). Код не покупал, выдайте вручную.")
            return
    elif resume and resume.get("warned_at") and not resume.get("confirmed"):
        early = resume.get("baseline_id") or 0
    warned = ("\nПокупателю уже ушло предупреждение о видеозаписи — после его «Готов» выдайте код вручную."
              if early is not None else "")
    if not resume:
        paid_usd, paid_kind = _steam_paid_usd(info)
    ep_err = None
    try:
        ep_by = _voucher_catalog(product)
    except Exception as e:
        ep_by, ep_err = {}, _hide(e)[:150]
    # порядок поставщиков: PacketUP (если pup_codes) -> EpinBy -> G2Bulk (номиналы, которых нет у предыдущих)
    pup_by, pup_err = _pup_voucher_catalog_safe(product)
    by_value = dict(pup_by)
    for v, its in ep_by.items():
        by_value.setdefault(v, its)
    g2_by, g2_err = _g2_voucher_catalog_safe(product)
    for v, its in g2_by.items():
        by_value.setdefault(v, its)
    if not by_value and ep_err:
        _set_status(invoice_id, status="manual", error="каталог EpinBy не получен")
        _notify(f"❗ Заказ {invoice_id}: {title} — каталог кодов EpinBy не получен ({ep_err})"
                + (f", в G2Bulk тоже нет ({g2_err})" if product.get("g2_codes") else "")
                + ". Выдайте вручную." + warned + _balance_line())
        return
    popts = _plan_opts(product)
    if not plan:
        plan = _voucher_plan(total, by_value, max_codes, **popts)
        if not plan:   # у EpinBy нет такого номинала — может, соберётся из запаса
            s_used, s_buy = _stock_choice(skey, invoice_id, total, by_value, max_codes, None, **popts)
            if s_used and s_buy == []:
                plan = sorted((int(e["value"]) for e in s_used), reverse=True)
        if not plan:
            have = ", ".join(str(v) for v in sorted(by_value)) or "нет"
            where = "EpinBy и G2Bulk" if product.get("g2_codes") else "EpinBy"
            _set_status(invoice_id, status="manual", error=f"нет номинала {total}")
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — нет подходящих кодов в {where} "
                    f"(в наличии номиналы: {have}). Выдайте вручную." + warned + _balance_line())
            return
        _set_status(invoice_id, status="new", amount=total, plan=plan, paid_usd=paid_usd, paid_kind=paid_kind)

    # коды из запаса (куплены раньше, но не ушли покупателю) идут вместо новой покупки
    reserved = held is not None
    if reserved:
        buy = resume.get("buy_plan") if resume.get("buy_plan") is not None else plan
    elif resume and resume.get("buy_started"):
        held, buy = [], plan          # покупка по старой раскладке уже начиналась — не меняем её
    else:
        held, buy = _stock_choice(skey, invoice_id, total, by_value, max_codes, plan, **popts)

    def priced(buy):
        miss = [v for v in buy if v not in by_value]
        picks = [] if miss else [by_value[v][0] for v in buy]
        return miss, picks, sum(float(it.get("price") or 0) for it in picks)

    sold_out = "EpinBy и G2Bulk" if product.get("g2_codes") else "EpinBy"
    missing, picks, cost = priced(buy)
    if missing:
        _set_status(invoice_id, status="manual", error=f"нет номинала {missing}")
        _notify(f"❗ Заказ {invoice_id}: {title} — коды {missing} закончились в {sold_out}. Выдайте вручную." + warned)
        return

    def describe(held, picks, cost):
        parts = []
        if held:
            parts.append(f"из запаса {' + '.join(str(e['value']) for e in held)} {unit} (уже оплачены)")
        if picks:
            parts.append(" + ".join(f"«{it.get('name')}»"
                                    f"{' (G2Bulk)' if it.get('_src') == 'g2' else ' (PacketUP)' if it.get('_src') == 'pup' else ''} "
                                    f"${float(it.get('price') or 0):.2f}" for it in picks)
                         + f" = ${cost:.2f}")
        return "; ".join(parts) or "—"

    listing = describe(held, picks, cost)

    # номиналы, которые продаются в минус намеренно (цена ниже рынка): cost_share_by_value {"250": 2.0} —
    # выдавать, пока себестоимость не больше 2× выплаты (страховка от ошибки цены у поставщика)
    share = float(product.get("max_cost_share", 1.0))
    share = float((product.get("cost_share_by_value") or {}).get(str(total), share))
    # первая (самая маленькая) позиция карточки продаётся в минус намеренно — выдаём до loss× от оплаты
    if _loss_first(product) and str(total) not in (product.get("cost_share_by_value") or {}):
        card = str((_get_record(invoice_id) or {}).get("config_key") or "")
        if card.isdigit() and total == _card_min_value(card, product):
            share = max(share, _loss_first(product))
    # max_cost_usd_by_value {"10": 1.0}: дешёвый номинал выдаём всегда, даже в минус, —
    # лишь бы код стоил не больше $1 (страховка от ошибки цены у поставщика)
    cap = (product.get("max_cost_usd_by_value") or {}).get(str(total))

    def cost_ok(c):
        if cap is not None:
            return c <= float(cap)
        return not (paid_usd and c > paid_usd * share)

    if cap is not None and cost > float(cap):
        _set_status(invoice_id, status="manual", error="себестоимость выше предела")
        _notify(f"❗ Заказ {invoice_id}: {title} {total} — коды стоят ${cost:.2f} в EpinBy, а предел для этого "
                f"номинала ${float(cap):.2f}. Не покупаю (похоже на ошибку цены), выдайте вручную." + warned)
        return
    if cap is None and paid_usd and cost > paid_usd * share:
        _set_status(invoice_id, status="manual", error="себестоимость выше оплаты")
        _notify(f"❗ Заказ {invoice_id}: {title} {total} — коды стоят ${cost:.2f} в EpinBy, а наша {paid_kind} "
                f"≈ {paid_usd:.2f} USDT. Не покупаю (был бы минус больше допустимого), выдайте вручную." + warned)
        return

    def margin_text(held, cost):
        if not paid_usd:
            return ""
        diff = paid_usd - cost
        note = " (коды из запаса оплачены раньше)" if held else ""
        return (f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, " +
                (f"прибыль ≈ {diff:.2f} USDT{note}" if diff >= 0
                 else f"убыток ≈ {-diff:.2f} USDT (номинал {total} в минус намеренно)"))

    if dry:
        _set_status(invoice_id, status="dry_run")
        flow = ("сначала отправил бы покупателю предупреждение о видеозаписи, после ответа «Готов» купил бы код"
                if confirm_first else "код отправил бы покупателю в чат")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {title} {total}.\nВзял бы: {listing}"
                f"{margin_text(held, cost)}\nПорядок: {flow}. Ничего не куплено и не отправлено (тестовый режим)."
                + _balance_line())
        return

    if confirm_first and not (resume and resume.get("confirmed")):
        # предупреждение о видеозаписи уже у покупателя; код — после его ответа «Готов» (_buyer_watch_loop)
        if early is None:
            try:
                early = _voucher_warn(invoice_id, product, total)
            except Exception as e:
                _set_status(invoice_id, status="manual", error="предупреждение не отправилось")
                _notify(f"❗ Заказ {invoice_id}: {title} {total} — не смог отправить покупателю предупреждение о "
                        f"видеозаписи ({_hide(e)[:150]}). Код не покупал, выдайте вручную.")
                return
        baseline = early
        _set_status(invoice_id, status="await_buyer", baseline_id=baseline, seen_id=baseline,
                    warned_at=time.time(), reminders=0)
        _notify(f"⏳ Заказ {invoice_id}: {title} {total} — покупателю отправлено предупреждение о видеозаписи, "
                f"жду ответа «Готов». Код выдам после ответа ({listing}).\n"
                f"Выдать сразу, не дожидаясь: /code {invoice_id}")
        return

    if not reserved:
        if held and not _stock_reserve(skey, invoice_id, [e["code"] for e in held]):
            held, buy = [], plan      # запас успел уйти в другой заказ — покупаем как обычно
            missing, picks, cost = priced(buy)
            if missing:
                _set_status(invoice_id, status="manual", error=f"нет номинала {missing}")
                _notify(f"❗ Заказ {invoice_id}: {title} — коды {missing} закончились в {sold_out}. Выдайте вручную.")
                return
            listing = describe(held, picks, cost)
        held = [{"value": int(e["value"]), "code": e["code"], "src": e.get("src", "")} for e in held]
        _set_status(invoice_id, stock_codes=held, buy_plan=buy)

    _set_status(invoice_id, status="in_progress", **({"buy_started": True} if buy else {}))
    codes, done_orders, got, g2_orders, serials = [e["code"] for e in held], [], [], [], []
    pup_orders = []
    rec_now = _get_record(invoice_id) or {}
    g2_started = dict(rec_now.get("g2_buy") or {})    # коды, покупка которых уже начиналась в G2Bulk
    ep_started = dict(rec_now.get("ep_try") or {})    # … и в EpinBy (номер товара EpinBy)
    pup_started = dict(rec_now.get("pup_vbuy") or {})  # … и в PacketUP

    actual = list(picks)   # что купили на самом деле (для отчёта): G2Bulk вместо EpinBy и т. п.

    def take_g2(idx, value, item, why=None):
        """Купить код в G2Bulk. -> True, если код получен (иначе заказ уже ушёл в ручную выдачу)."""
        nonlocal codes, got
        if item:
            actual[idx] = item
        if why:
            _notify(f"↪️ Заказ {invoice_id}: {title} — {why}. Беру код {value} в G2Bulk"
                    + (f" («{item.get('name')}», ${float(item.get('price') or 0):.2f})." if item else "."))
        got_codes, g2_oid, err = _g2_buy_code(invoice_id, idx, value, item)
        if got_codes:
            _cost_add(invoice_id, f"code:{idx}", item.get("price") if item else None, "G2Bulk")
        if not got_codes:
            _set_status(invoice_id, status="manual", error=f"G2Bulk: {err}"[:300])
            got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — код {value} не получен: {err}.{got_line}\n"
                    f"Доделайте вручную." + _g2_balance_line())
            return False
        codes += got_codes
        g2_orders.append(str(g2_oid))
        got += [{"value": value if len(got_codes) == 1 else None, "code": c, "g2_order": str(g2_oid)}
                for c in got_codes]
        _set_status(invoice_id, got=got, g2_orders=list(g2_orders))
        return True

    def take_pup(idx, value, item):
        """Код из PacketUP. -> ("ok", None) | ("fail", причина — можно к следующему поставщику) | ("stop", None)."""
        nonlocal codes, got
        got_codes, order_no, err, definitive = _pup_buy_code(invoice_id, idx, value, item)
        if got_codes:
            if item:
                actual[idx] = item
            _cost_add(invoice_id, f"code:{idx}", item.get("price") if item else None, "PacketUP")
            codes += got_codes
            pup_orders.append(str(order_no))
            got += [{"value": value if len(got_codes) == 1 else None, "code": c, "pup_order": str(order_no)}
                    for c in got_codes]
            _set_status(invoice_id, got=got, pup_orders=list(pup_orders))
            return "ok", None
        if not definitive:
            _set_status(invoice_id, status="manual", error=f"PacketUP: {err}"[:300])
            got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — код {value}: {err}. К другому поставщику не иду, "
                    f"чтобы не купить дважды — проверьте заказ в кабинете PacketUP и доделайте вручную.{got_line}")
            return "stop", None
        return "fail", err

    def ep_instead(value, item):
        """Код EpinBy на замену коду PacketUP, если цена укладывается в пределы. -> товар или None."""
        alt = (ep_by.get(value) or [None])[0]
        if not alt:
            return None
        new_cost = cost - float((item or {}).get("price") or 0) + float(alt.get("price") or 0)
        return alt if cost_ok(new_cost) else None

    def g2_instead(value, item):
        """Товар G2Bulk на замену коду EpinBy, если цена укладывается в пределы. -> товар или None."""
        alt = (g2_by.get(value) or [None])[0]
        if not alt:
            return None
        new_cost = cost - float(item.get("price") or 0) + float(alt.get("price") or 0)
        return alt if cost_ok(new_cost) else None

    for idx, (value, item) in enumerate(zip(buy, picks)):
        # основной поставщик PacketUP (или покупка там уже начиналась до перезапуска)
        if str(idx) in pup_started or (item.get("_src") == "pup" and str(idx) not in ep_started
                                       and str(idx) not in g2_started):
            res, why = take_pup(idx, value, item if item.get("_src") == "pup" else None)
            if res == "ok":
                continue
            if res == "stop":
                return
            alt = ep_instead(value, item) if str(idx) not in g2_started else None
            if alt:
                _notify(f"↪️ Заказ {invoice_id}: {title} — {why}. Беру код {value} в EpinBy "
                        f"(«{alt.get('name')}», ${float(alt.get('price') or 0):.2f}).")
                actual[idx] = alt
                item = alt
            else:
                alt = g2_instead(value, item)
                if alt:
                    if not take_g2(idx, value, alt, why):
                        return
                    continue
                _set_status(invoice_id, status="manual", error=str(why)[:300])
                got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
                _notify(f"❗ Заказ {invoice_id}: {title} {total} — код {value} не получен: {why}; у EpinBy и G2Bulk "
                        f"такого кода нет (или дороже допустимого).{got_line}\nДоделайте вручную.")
                return
        if str(idx) in g2_started or (item.get("_src") == "g2" and str(idx) not in ep_started):
            if not take_g2(idx, value, (g2_by.get(value) or [None])[0] if str(idx) in g2_started else item):
                return
            continue
        pid = int(ep_started.get(str(idx)) or item["id"])   # после перезапуска — тот же товар EpinBy
        ep_started[str(idx)] = pid
        _set_status(invoice_id, ep_try=dict(ep_started))
        key = f"ggsel-{_ik(invoice_id)}-v{idx}-{value}"   # тот же ключ после перезапуска — тот же заказ, без дубля
        order, net_fail = None, False
        for attempt in range(NET_RETRIES):
            try:
                order = epinby_post("/order", {"product_id": pid, "qty": 1}, idem_key=key)
                break
            except EpinbyError as e:
                if e.code == "INSUFFICIENT_FUNDS":
                    _notify("💸 На балансе EpinBy не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                err = f"{e.code} {e.message}"
                net_fail = False
                break
            except Exception as e:
                err = f"сеть: {_hide(e)[:150]}"
                net_fail = True
                time.sleep(min(5 * 2 ** attempt, 120))
        if order is None:
            alt = None if net_fail else g2_instead(value, item)   # обрыв связи — заказ мог пройти, не дублируем
            if alt:
                if not take_g2(idx, value, alt, f"EpinBy не принял заказ кода {value} ({err[:80]})"):
                    return
                continue
            _set_status(invoice_id, status="manual", error=err[:300])
            got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — EpinBy не принял заказ кода {value}: {err}."
                    f"{got_line}\nДоделайте вручную." + _balance_line())
            return
        order_id = order.get("order_id") or order.get("id")
        last = {"data": order}
        poll_err = {"text": None}

        def status_now(oid=order_id):
            try:
                data = epinby_get(f"/order/{oid}") or {}
            except Exception as e:
                poll_err["text"] = _hide(e)[:120]
                raise
            poll_err["text"] = None
            last["data"] = data
            st = str(data.get("status") or "").upper()
            # код уже в ответе, а статус у EpinBy подписан иначе (processing / свой вариант) — забираем код
            if st not in EP_DONE | EP_FAILED and _strong_codes(_voucher_codes(data)):
                return "COMPLETED"
            return data.get("status")

        def wait_notice(minutes, oid=order_id, value=value):
            st = (last["data"] or {}).get("status") or "?"
            err = f"; запрос статуса не проходит: {poll_err['text']}" if poll_err["text"] else ""
            _notify(f"⏳ Заказ {invoice_id}: {title} {total} — EpinBy #{oid} (код {value}) уже {minutes} мин без кода "
                    f"(статус «{st}»{err}). Бот ждёт и сам отправит код, как только EpinBy его отдаст. "
                    f"Если код уже виден в кабинете EpinBy, его можно отправить покупателю вручную "
                    f"(тогда бот позже пришлёт ему тот же код ещё раз).\nЧто видит бот: /epinorder {oid}")

        status = _poll(status_now, EP_DONE | EP_FAILED, label=f"Заказ {invoice_id}", notice=wait_notice,
                       notice_after=180)
        if status not in EP_DONE:
            alt = g2_instead(value, item) if status in EP_FAILED else None   # TIMEOUT — EpinBy ещё может выдать
            if alt:
                if not take_g2(idx, value, alt, f"EpinBy #{order_id} (код {value}): {status}"):
                    return
                continue
            _set_status(invoice_id, status="manual", error=f"EpinBy #{order_id}: {status}")
            got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — EpinBy #{order_id} (код {value}): статус {status}."
                    f"{got_line}\nПроверьте в EpinBy и доделайте вручную." + _balance_line())
            return
        # заказ выполнен — деньги списаны, даже если код ниже не распознается (тогда его дошлют по /code)
        try:
            same = pid == int(item.get("id") or 0)
        except (TypeError, ValueError):
            same = False
        _cost_add(invoice_id, f"code:{idx}", item.get("price") if same else _ep_price(pid), "EpinBy")
        got_codes = _voucher_codes(last["data"])
        if not got_codes:
            _set_status(invoice_id, status="manual", error=f"EpinBy #{order_id}: код не пришёл в API",
                        ep_orders=done_orders + [str(order_id)])
            got_line = f"\nУже получены коды: {', '.join(codes)}" if codes else ""
            _notify(f"❗ Заказ {invoice_id}: {title} {total} — EpinBy выполнил заказ #{order_id} (код {value}), "
                    f"но бот не узнал код в ответе. Возьмите его в кабинете EpinBy и отправьте покупателю "
                    f"(или /code {invoice_id} — бот перечитает заказ без новой покупки; "
                    f"/tostock {invoice_id} — переложит код в запас для следующего заказа).{got_line}\n"
                    f"Ответ EpinBy: {_voucher_raw(last['data'])}")
            return
        codes += got_codes
        serials += _serials(last["data"])
        done_orders.append(str(order_id))
        got += [{"value": value if len(got_codes) == 1 else None, "code": c, "ep_order": str(order_id)}
                for c in got_codes]
        _set_status(invoice_id, ep_orders=list(done_orders), got=got)

    # коды из запаса оплачены раньше (для другого заказа) — в прибыль этого заказа идут по текущей цене
    stock_note = ""
    if held:
        try:
            held_vals = [int(e["value"]) for e in held]
            held_usd = (sum(float(by_value[v][0].get("price") or 0) for v in held_vals)
                        if all(v in by_value for v in held_vals) else None)
        except (TypeError, ValueError, KeyError, IndexError):
            held_usd = None
        _cost_add(invoice_id, "stock", held_usd, "запас")
        if held_usd is not None:
            stock_note = f"\n(в закупке коды из запаса ≈ ${held_usd:.2f} по текущей цене)"

    try:
        _send_voucher(invoice_id, product, total, codes)
    except Exception as e:
        _set_status(invoice_id, status="manual", error="код куплен, но не отправлен в чат")
        _notify(f"❗ Заказ {invoice_id}: {title} {total} — код куплен, но в чат GGSel не отправился "
                f"({_hide(e)[:150]}). Отправьте покупателю вручную:\n" + "\n".join(codes))
        return
    _set_status(invoice_id, status="done")
    src_line = ""
    if held:
        srcs = sorted({str(e.get("src")) for e in held if str(e.get("src") or "").isdigit()})
        items = ", ".join(f"{e['value']} {_mask(e['code'])}" for e in held)
        src_line = (f"\nИз запаса: {items}"
                    + (f" (куплены для заказа {', '.join(srcs)})" if srcs else ""))
    ep_line = f"\nEpinBy: {describe([], picks, cost)}, заказ #{', #'.join(done_orders)}" if done_orders else ""
    if g2_orders or pup_orders:
        cost = sum(float(it.get("price") or 0) for it in actual)
        ep_line = (f"\nКупил: {describe([], actual, cost)}"
                   + (f"\nPacketUP HUB: заказ {', '.join(pup_orders)}" if pup_orders else "")
                   + (f"\nEpinBy: заказ #{', #'.join(done_orders)}" if done_orders else "")
                   + (f"\nG2Bulk (запасной): заказ #{', #'.join(g2_orders)}" if g2_orders else ""))
    if serials:
        ep_line += f"\nСерийный номер карты (покупателю не отправлялся): {', '.join(serials)}"
    _notify(f"✅ Заказ {invoice_id} выдан автоматически: {title} {total} — код отправлен покупателю в чат "
            f"({', '.join(_mask(c) for c in codes)}).{src_line}{ep_line}"
            + _profit_line(invoice_id, stock_note) + (_balance_line() if done_orders else "")
            + (_g2_balance_line() if g2_orders else "") + (_pup_balance_line() if pup_orders else ""))


# ---------------------------------------------------------------- ключи PacketUP HUB: Fortnite Crew и т.п.

MSG_PUP_TEMPLATES = {
    "fortnite": (
        "✅ Спасибо за покупку!\n\n"
        "🎥 Важно: включите запись экрана ДО того, как откроете ключ (он в самом конце сообщения), "
        "и не выключайте до конца активации. Без видео претензии не принимаются.\n\n"
        "Как активировать (всё в одном браузере):\n"
        "1. Войдите в свой аккаунт на epicgames.com\n"
        "2. Откройте bypriceactivate.pro/fortnite\n"
        "3. В поле «Список кодов» вставьте ваш ключ (он в конце сообщения)\n"
        "4. Нажмите «Получить код Epic». Откроется страница с непонятным текстом в фигурных скобках, "
        "примерно такая: {{\"redirectUrl\": … \"authorizationCode\": \"…\"}}\n"
        "✅ Это НЕ ошибка — так и должно быть! Выделите весь текст на этой странице (⌘A на Mac / Ctrl+A), "
        "скопируйте и вернитесь на вкладку bypriceactivate\n"
        "5. Вставьте скопированный текст в поле «Код Epic или полный ответ страницы»\n"
        "6. Нажмите «Проверить Epic-аккаунт и коды», подтвердите аккаунт и дождитесь начисления\n\n"
        "⚠️ Если сайт пишет, что код неверный или устарел, — снова нажмите «Получить код Epic» (п. 4) "
        "и скопируйте текст заново. Не помогло — напишите нам в этот чат и приложите видео; "
        "спор сразу не открывайте, мы поможем.\n\n"
        "🔐 Код Epic даёт партнёру временный доступ к аккаунту только для активации — никому, кроме сайта из п. 2, "
        "его не передавайте. После активации можно выйти из всех сессий в настройках аккаунта Epic.\n\n"
        "После активации подтвердите заказ и оставьте отзыв 🙏\n"
        "Приятной игры! 💙\n\n"
        "{codes}"
    ),
}
PUP_FINAL = {"COMPLETED", "PARTIAL", "FAILED"}


def _pup_codes_line(codes):
    if len(codes) == 1:
        return f"🔑 Ваш ключ: {codes[0]}"
    return "🔑 Ваши ключи (активируйте все):\n" + "\n".join(f"{i}) {c}" for i, c in enumerate(codes, 1))


def _pup_pick(product, fresh=False):
    """Товар PacketUP для карточки: по pup_sku или по словам pup_match (один вид товара). -> (товар, ошибка)."""
    items = packetup.products(fresh=fresh)
    if product.get("pup_sku"):
        found = [it for it in items if str(it.get("sku")) == str(product["pup_sku"])]
    else:
        words = [w.lower() for w in product.get("pup_match", [])]
        ex = re.compile(product["pup_exclude"], re.I) if product.get("pup_exclude") else None
        found = []
        for it in items:
            text = " ".join(str(it.get(k) or "") for k in ("name", "product", "denomination", "category"))
            if all(any(v in text.lower() for v in w.split("|")) for w in words) and not (ex and ex.search(text)):
                found.append(it)
    if product.get("pup_kind"):
        found = [it for it in found if str(it.get("kind")) == product["pup_kind"]]
    avail = [it for it in found if it.get("available", True) is not False]
    if not found:
        return None, "подходящего товара нет в каталоге PacketUP HUB"
    if not avail:
        return None, f"«{found[0].get('name')}» сейчас нет в наличии в PacketUP HUB"
    names = {str(it.get("name")) for it in avail}
    if len(names) > 1:
        return None, "подходит несколько разных товаров PacketUP, не угадываю: " + "; ".join(sorted(names))[:400]
    return sorted(avail, key=lambda it: float(it.get("price") or 1e9))[0], None


# «нет в наличии» у PacketUP обычно на минуты: такие отказы бот повторяет новым заказом
PUP_RETRY_RE = re.compile(r"stock|unavailab|temporar|try.?later|sold.?out|no.?items|нет в наличии", re.I)
PUP_RETRY_MINUTES = 60      # по умолчанию; в карточке — oos_retry_minutes


def _pup_idem(invoice_id, attempt):
    """Ключ идемпотентности попытки: тот же номер попытки — тот же заказ PacketUP (без дубля после перезапуска)."""
    return f"ggsel-{_ik(invoice_id)}-pup" if attempt <= 1 else f"ggsel-{_ik(invoice_id)}-pup-{attempt}"


def _pup_next_attempt(rec):
    """С какой попытки начинать новый запуск (/crew): окончательно отклонённую попытку тем же ключом не повторяем —
    PacketUP вернул бы тот же отказ. Если исход прошлой попытки неизвестен — тот же ключ (дубля не будет)."""
    n = int(rec.get("pup_attempt") or (1 if rec.get("buy_started") else 0))
    if not n:
        return 1
    final = rec.get("pup_attempt_final") or re.search(r"PacketUP \S+: (FAILED|PARTIAL|COMPLETED)", str(rec.get("error") or ""))
    return n + 1 if final else n


def _pup_wait(started):
    """Пауза между попытками: первые 15 минут — минута, дальше — 3 минуты."""
    return 60 if time.time() - started < 15 * 60 else 180


def _pup_sleep(invoice_id, seconds):
    """Пауза перед следующей попыткой. -> True, если менеджер остановил повторы (/crew НОМЕР стоп)."""
    end = time.time() + seconds
    while time.time() < end:
        if (_get_record(invoice_id) or {}).get("pup_stop"):
            return True
        time.sleep(min(5, max(0.01, end - time.time())))
    return bool((_get_record(invoice_id) or {}).get("pup_stop"))


def _pup_stopped(invoice_id, title):
    _set_status(invoice_id, status="manual", error="повторы остановлены командой")
    _notify(f"⏹ Заказ {invoice_id}: {title} — повторные попытки остановлены, ключ не покупаю.")


def _activation_site(links):
    """Адрес активации из ссылки ByPrice: «https://287.bypriceactivate.pro/fortnite?code=…» -> «287.bypriceactivate.pro/fortnite»."""
    from urllib.parse import urlparse
    for link in links or []:
        u = urlparse(str(link or ""))
        if u.netloc.endswith("bypriceactivate.pro") and u.path.strip("/"):
            return u.netloc + "/" + u.path.strip("/")
    return None


def _pup_send(invoice_id, product, codes, qty, label, order_no, margin, attempts=1, supplier=None):
    """Отправить купленные ключи покупателю и отчитаться в группу. supplier="ByPrice" — ключи с bypriceactivate.pro."""
    title = product.get("title", "Товар")
    supplier = supplier or (_get_record(invoice_id) or {}).get("key_supplier") or "PacketUP HUB"
    if _epic_chat_on(product) and not (_get_record(invoice_id) or {}).get("epic_fallback"):
        # активация прямо в чате: покупатель присылает код Epic, ключ ему не показываем
        if _epic_start(invoice_id, product, codes, qty, label, order_no, attempts, supplier):
            return
    template = MSG_PUP_TEMPLATES.get(product.get("message", ""), "✅ Спасибо за покупку!\n\n{codes}")
    text = template.format(codes=_pup_codes_line(codes))
    links = [l for l in (_get_record(invoice_id) or {}).get("bpa_links") or [] if l] if supplier == "ByPrice" else []
    site = _activation_site(links)
    if site and site != "bypriceactivate.pro/fortnite":
        text = text.replace("bypriceactivate.pro/fortnite", site)   # ключ ByPrice активируется на своём адресе
    if links:
        # ссылка активации, которую выдал ByPrice, — как есть, прямо перед ключом
        uniq = list(dict.fromkeys(links))
        link_line = ("🔗 Ссылка для активации: " + uniq[0]) if len(uniq) == 1 else \
            "🔗 Ссылки для активации:\n" + "\n".join(uniq)
        key_line = _pup_codes_line(codes)
        text = text.replace(key_line, link_line + "\n" + key_line) if key_line in text else text + "\n" + link_line
    fn = _hooks.get("send_chat")
    try:
        if not fn:
            raise RuntimeError("отправка в чат не настроена")
        fn(invoice_id, text)
    except Exception as e:
        _set_status(invoice_id, status="manual", error="ключ куплен, но не отправлен в чат")
        _notify(f"❗ Заказ {invoice_id}: {title} — ключ куплен, но в чат GGSel не отправился ({_hide(e)[:150]}). "
                f"Отправьте покупателю вручную (или повторите /crew {invoice_id} — бот дошлёт этот же ключ, "
                f"новый не купит):\n" + "\n".join(codes))
        return
    _set_status(invoice_id, status="done", pup_codes_sent=True)
    _thank_you_after(invoice_id, product)
    if product.get("activation_check") == "bypriceactivate":
        # следим, когда покупатель активирует ключ, чтобы попросить подтвердить заказ (_activation_watch_once)
        _set_status(invoice_id, watch_keys=codes, watch_since=time.time(), watch_last=time.time())
    _pup_report(invoice_id, title, codes, qty, label, order_no, attempts, supplier,
                "ключ с инструкцией отправлен покупателю")


def _thank_you_after(invoice_id, product):
    """Вслед за выдачей — новогоднее сообщение с промокодом (текст из products.json → thank_you)."""
    fn = _hooks.get("send_chat")
    if not (fn and product.get("thank_you_after") and thank_you.active() and not thank_you.already(invoice_id)):
        return
    try:
        card = next((k for k, v in _config.get("ggsel_products", {}).items() if v is product),
                    (_get_record(invoice_id) or {}).get("product_id"))
        fn(invoice_id, thank_you.text(card))
        thank_you.mark(invoice_id, sent="crew")
    except Exception as e:
        print(f"Заказ {invoice_id}: сообщение с промокодом не отправилось:", _hide(e)[:150])


def _pup_report(invoice_id, title, codes, qty, label, order_no, attempts, supplier, what):
    partial = (f"\n⚠️ Выдано {len(codes)} из {qty} — остальное {supplier} вернул на баланс."
               if len(codes) < qty else "")
    tries = f"\nКупил с {attempts}-й попытки (до этого у PacketUP не было в наличии)." if attempts > 1 else ""
    try:
        if supplier == "ByPrice":
            bal_line = f"\n📦 Баланс ByPrice: {byprice.balance():.2f} USDT"
        else:
            bal_line = f"\n📦 Баланс PacketUP HUB: ${packetup.balance().get('available')}"
    except Exception:
        bal_line = ""
    _notify(f"✅ Заказ {invoice_id} выдан автоматически: {title} — {what} "
            f"({', '.join(_mask(c) for c in codes)}).\n{supplier}: {label}, заказ {order_no}"
            f"{partial}{tries}{_profit_line(invoice_id)}{bal_line}")


# ---------------------------------------------------------------- Fortnite: активация через чат (код Epic)
#
# Включается в products.json у карточки: "chat_activation": true. Ключ бот покупает как обычно, но покупателю
# не отправляет: даёт ссылку входа Epic (epic_login_url, официальный epicgames.com). Покупатель присылает в чат
# текст страницы с кодом, бот отправляет ключ + код на сайт активации (bypriceactivate.Activation), показывает
# ник аккаунта, после «да» подтверждает и ждёт начисления. Код Epic живёт около минуты — чаты таких заказов
# читаются каждые EPIC_EVERY секунд. Сам код нигде не сохраняется и в группу не попадает.
# Не вышло до подтверждения (сайт поменялся, ключ не принят, покупатель молчит) — бот отправляет ключ
# с обычной инструкцией (как раньше). После подтверждения ключ уже мог уйти на аккаунт — тогда только менеджер.

EPIC_EVERY = 4                # сек между проверками чатов заказов, ждущих код Epic
EPIC_WAIT_HOURS = 24          # покупатель не прислал код — отправляем ключ с инструкцией
EPIC_REMIND_MIN = 20          # напоминание, если код не пришёл
EPIC_CONFIRM_MIN = 45         # сайт хранит вход 60 мин; после — нужен новый код
EPIC_MAX_CODES = 5            # столько раз код «устарел/неверный» — дальше ключ с инструкцией
EPIC_STATUS_MIN = 20          # столько ждём начисления после подтверждения
EPIC_STOCK_EVERY = 180        # сек между проверками наличия активаций на сайте, пока его нет
EPIC_STOCK_WAIT_H = 8         # столько ждём, пока у сайта появятся активации; дальше — менеджер
EPIC_RELOGIN_HOURS = 24       # столько ждём повторный вход покупателя (needs_login)
EPIC_CONFIRM_EVERY = 90       # сек: подтверждение без ответа сайта — проверяем статус и повторяем подтверждение
EPIC_CONFIRM_RETRIES = 25     # столько повторов подтверждения (в пределах EPIC_CONFIRM_MIN от ввода кода)
EPIC_SITE_EVERY = 120         # сек: сайт активации не отвечает — так часто проверяем, ожил ли
EPIC_RESTARTS = 2             # столько раз сами просим новый код после сбоя сайта; дальше — менеджер
EPIC_LINK = ("https://www.epicgames.com/id/login/switch-account?redirect_uri=https%3A%2F%2Fwww.epicgames.com"
             "%2Fid%2Fapi%2Fredirect%3Fflow%3Dlogin%26responseType%3Dcode%26clientId%3Daf43dc71dd91452396fcdffbd7a8e8a9")
_EPIC_YES = re.compile(r"^\s*(?:да|дa|ага|верно|правильно|подтверждаю|yes|y|ok|ок|окей|\+|го|давай|он|мой)\b", re.I)
_EPIC_NO = re.compile(r"^\s*(?:нет|не тот|не мой|другой|no)\b", re.I)
_epic_sessions = {}           # заказ -> {"act": Activation, "ts": время} — только в памяти бота

MSG_EPIC_START = (
    "✅ Спасибо за покупку! Активируем {title} прямо здесь, в чате — это 2 минуты.\n\n"
    "🎥 Включите запись экрана до начала и не выключайте до конца активации — без видео претензии не принимаются.\n\n"
    "1. Откройте ссылку — это официальный сайт Epic Games — и войдите в аккаунт, на который нужен {title} "
    "(если уже вошли — выберите нужный аккаунт):\n{link}\n\n"
    "2. Откроется страница с текстом в фигурных скобках — это не ошибка, так и должно быть. "
    "Выделите весь текст (⌘A на Mac / Ctrl+A), скопируйте и сразу пришлите сюда, в чат. "
    "Можно прислать только код — 32 символа после «authorizationCode». Код действует около минуты.\n\n"
    "3. Я покажу ник аккаунта — проверьте и ответьте «да». Через пару минут {title} будет начислен.\n\n"
    "🔐 Epic предупреждает, что код нельзя никому передавать: он даёт временный доступ к аккаунту. "
    "Мы используем его только для активации — отправляйте его только сюда. После активации можно выйти "
    "из всех сессий в настройках аккаунта Epic."
)
MSG_EPIC_NICK = ("Аккаунт Epic: {nick}\n\nАктивируем {title} на этот аккаунт? Ответьте «да».\n"
                 "Если аккаунт не тот — откройте ссылку ещё раз, выберите нужный аккаунт и пришлите новый текст:\n{link}")
MSG_EPIC_EXPIRED = ("⏳ Код Epic не подошёл — скорее всего, устарел (он действует около минуты). "
                    "Откройте ссылку ещё раз и сразу пришлите новый текст:\n{link}")
MSG_EPIC_SIGNIN = ("На странице нет кода — значит, вход в Epic не выполнен. Войдите в аккаунт по ссылке, "
                   "откройте её ещё раз и пришлите текст:\n{link}")
MSG_EPIC_AGAIN = "Подтверждение устарело. Откройте ссылку ещё раз и пришлите новый текст:\n{link}"
MSG_EPIC_OTHER = "Хорошо. Откройте ссылку, выберите нужный аккаунт Epic и пришлите новый текст:\n{link}"
MSG_EPIC_WORKING = "⏳ Активирую, обычно это 1–3 минуты…"
MSG_EPIC_SITE = ("⏳ Сайт активации сейчас не отвечает — это временно, ваш заказ закреплён за вами. Ничего делать не "
                 "нужно: как только он заработает, я напишу здесь.")
MSG_EPIC_SITE_BACK = ("✅ Активация снова доступна! Откройте ссылку, войдите в аккаунт Epic и сразу пришлите текст "
                      "со страницы:\n{link}")
MSG_EPIC_SITE_AGAIN = ("Извините за задержку: сайт активации не подтвердил активацию. Заказ цел — откройте ссылку ещё раз "
                       "и пришлите новый текст со страницы, активирую сразу:\n{link}")
MSG_EPIC_REMIND = "Жду текст со страницы Epic, чтобы активировать {title}. Ссылка для входа:\n{link}"
MSG_EPIC_DONE = ("✅ Готово! {title} начислен на аккаунт Epic {nick}. Если в игре не видно — перезапустите Fortnite.\n\n"
                 "Подтвердите, пожалуйста, заказ и оставьте отзыв 🙏 Приятной игры! 💙")
MSG_EPIC_STOCK = ("⏳ Код Epic принят, но «{title}» сейчас временно нельзя активировать: у платёжной системы закончился "
                  "лимит на этот номинал (обычно это от нескольких минут до пары часов).\n\n"
                  "Заказ закреплён за вами. Как только активация станет доступна, я напишу здесь — нужно будет ещё раз "
                  "открыть ссылку и прислать текст со страницы Epic (код одноразовый).")
MSG_EPIC_STOCK_FIRST = ("✅ Спасибо за покупку! Заказ «{title}» закреплён за вами.\n\n"
                        "Активация этого номинала сейчас временно недоступна: у платёжной системы закончился лимит "
                        "(обычно это от нескольких минут до пары часов). Как только станет доступно, я напишу здесь "
                        "и пришлю инструкцию — пока ничего делать не нужно 🙏")
MSG_EPIC_RELOGIN = ("Epic попросил подтвердить вход ещё раз, чтобы завершить активацию «{title}». "
                    "Откройте, пожалуйста, ссылку, войдите в тот же аккаунт Epic и сразу пришлите сюда текст со страницы "
                    "(код действует около минуты). Повторной оплаты не будет — продолжим тот же заказ.\n{link}")
MSG_EPIC_MANUAL = ("Активация задерживается — менеджер уже проверяет заказ и напишет вам здесь "
                   "(часы работы 9:00–23:00 МСК). Спор открывать не нужно 🙏")


FN_STOCK_VB = "Fortnite V-Bucks"     # группы в запасе кодов (/stock): номинал = количество В-баксов
FN_STOCK_CREW = "Fortnite Crew"      # номинал 1
EPIC_GONE_EVERY = 300                # раз в 5 мин проверяем, не вернул ли покупатель деньги, пока ждём код Epic


def _fn_key_type(code, product=None, rec=None):
    """Ключ Fortnite -> (группа запаса, номинал) или None. VB800-… — 800 В-баксов, FNCREW-… — отряд."""
    known = ((rec or {}).get("fn_types") or {}).get(code)
    if known:
        return tuple(known)
    c = str(code or "").strip().upper()
    m = re.match(r"VB(\d{3,6})\b", c)
    if m:
        return FN_STOCK_VB, int(m.group(1))
    if c.startswith(("FNCREW", "CREW")):
        return FN_STOCK_CREW, 1
    if product is not None and product.get("kind") == "packetup_code":    # карточка отряда — других ключей нет
        return FN_STOCK_CREW, 1
    return None


def _fn_unit_cost(rec, n):
    costs = [c.get("usd") for c in (rec.get("costs") or {}).values()]
    if not costs or any(c is None for c in costs) or not n:
        return None
    return round(sum(float(c) for c in costs) / n, 4)


def _fn_stock_put(invoice_id, why, notify=True):
    """Ключи заказа, которые покупатель так и не получил (не видел), — в запас для следующих заказов. -> текст."""
    rec = _get_record(invoice_id) or {}
    product = _epic_product(rec)
    codes = list(rec.get("epic_keys") or rec.get("pup_codes") or [])
    unit = rec.get("fnk_unit_usd") or {}
    avg = _fn_unit_cost(rec, len(codes))
    added, unknown = [], []
    with _lock:
        data = _stock_load()
        have = {e.get("code"): e for e in data["items"]}
        for code in codes:
            kind = _fn_key_type(code, product, rec)
            if code in have:
                # ключ и так из запаса (взят этим заказом) — просто освобождаем
                e = have[code]
                if e.get("used_by") in (None, "", str(invoice_id)):
                    e["used_by"] = e["used_at"] = None
                    added.append((kind or (e.get("key"), e.get("value")), code))
                continue
            if not kind:
                unknown.append(code)
                continue
            data["items"].append({"key": kind[0], "value": int(kind[1]), "code": code, "src": str(invoice_id),
                                  "ep_order": str(rec.get("epic_order_no") or rec.get("pup_order_no") or ""),
                                  "added": time.time(), "usd": unit.get(code, avg)})
            added.append((kind, code))
        if added:
            _stock_save(data)
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="stocked", error=None, stocked_at=time.time(),
                stocked_codes=[c for _, c in added], stock_why=why)
    lead = "" if "не активирован" in why else "Ключи покупатель не получал — "
    text = (f"↩️ Заказ {invoice_id}: {why}. {lead}"
            + (f"{'п' if lead else 'П'}оложил в запас: {', '.join(f'{k[1]} {_mask(c)}' if k[0] == FN_STOCK_VB else f'отряд {_mask(c)}' for k, c in added)}. "
               f"Следующие заказы возьмут их вместо покупки (/stock)." if added else
               ("в запас класть нечего." if lead else "В запас класть нечего.")))
    if unknown:
        text += (f"\n❗ Не понял, что за ключи: {', '.join(_mask(c) for c in unknown)} — добавьте вручную "
                 f"или выдайте другим заказом.")
    if notify:
        _notify(text)
    return text


def _fn_stock_from_order(invoice_id, rec, product, force=False):
    """/tostock по заказу Fortnite (отряд, В-баксы): ключи, которых покупатель не видел, — в запас."""
    status = rec.get("status")
    codes = list(rec.get("epic_keys") or rec.get("pup_codes") or [])
    if status == "stocked":
        return "skip", f"Заказ {invoice_id}: его ключи уже в запасе."
    if not codes:
        return "skip", f"Заказ {invoice_id}: ключи по нему не покупались."
    if status == "epic_activating" or rec.get("epic_done"):
        return "skip", f"Заказ {invoice_id}: ключи уже ушли на активацию на аккаунт покупателя — в запас не кладу."
    shown = bool(rec.get("pup_codes_sent")) and status not in ("await_epic", "await_epic_nick")
    if shown:
        if not force:
            return "skip", (f"Заказ {invoice_id}: ключ уже отправлен покупателю в чат — он мог его активировать, "
                            f"в запас не кладу. Если деньги вернули и ключ точно не активирован: /tostock {invoice_id} !")
        import bypriceactivate
        used = []
        for code in codes:
            try:
                chk = bypriceactivate.check_key(code, base=rec.get("epic_base"))
            except Exception:
                chk = {}
            if chk.get("ok") and chk.get("done"):
                used.append(code)
        if used:
            return "skip", (f"Заказ {invoice_id}: ключ(и) {', '.join(_mask(c) for c in used)} уже активированы — "
                            f"в запас не кладу.")
    who = "по команде /tostock" if not shown else "по команде /tostock !, ключ не активирован"
    return "ok", _fn_stock_put(invoice_id, f"покупатель отказался от товара ({who})", notify=False)


# ---------------------------------------------------------------- /addkey: ключ в запас по номеру заказа или сам ключ
#
# /addkey 74031465 — ключи заказа GGSel (как /tostock); /addkey <заказ ByPrice> — ключи этого заказа ByPrice
# (если он не привязан к заказу GGSel — например, ключ купили вручную в кабинете); /addkey VB800-… FNCREW-… — сами
# ключи. Тип ключа (отряд / сколько В-баксов) — по виду ключа или по товару ByPrice. Перед добавлением ключ
# проверяем на сайте активации: уже активированный в запас не попадает. «!» — ключ уже отправлялся покупателю,
# но деньги вернули и ключ не активирован.

def _addkey_state():
    with _lock:
        return {k: v for k, v in _load_state().items() if "#" not in k}


def _addkey_by_id(token, state):
    """Номер заказа GGSel или заказа ByPrice -> номер заказа GGSel в журнале или None."""
    t = str(token).strip()
    if t in state:
        return t
    tl = t.lower()
    for inv, rec in state.items():
        if tl in {str(rec.get(k) or "").strip().lower() for k in ("bpa_order", "pup_order_no", "epic_order_no")}:
            return inv
    return None


def _addkey_owner(code, state):
    """Заказ, в котором куплен этот ключ: (номер, запись) или (None, None)."""
    for inv, rec in state.items():
        codes = list(rec.get("epic_keys") or []) + list(rec.get("pup_codes") or []) + [
            g.get("code") for g in rec.get("got") or [] if isinstance(g, dict)]
        if code in codes:
            return inv, rec
    return None, None


def _addkey_put(code, kind, src, ep_order="", usd=None, owner=None):
    """Ключ в запас (или снова свободен, если его держал заказ-владелец). -> (True/False, текст)."""
    with _lock:
        data = _stock_load()
        same = next((e for e in data["items"] if e.get("code") == code), None)
        if same:
            if same.get("used_by") and owner and same.get("used_by") == str(owner):
                same["used_by"] = same["used_at"] = None
                _stock_save(data)
                return True, "снова свободен в запасе"
            if same.get("used_by"):
                return False, f"уже выдан из запаса в заказ {same['used_by']}"
            return False, "уже есть в запасе"
        data["items"].append({"key": kind[0], "value": int(kind[1]), "code": code, "src": str(src or ""),
                              "ep_order": str(ep_order or ""), "added": time.time(), "usd": usd})
        _stock_save(data)
    return True, "положил в запас"


def _addkey_one(code, force, state, kind=None, src="вручную", ep_order="", usd=None):
    """Один ключ в запас. -> строка итога для группы."""
    code = str(code or "").strip().strip(".,;:!").strip()
    if re.match(r"(?:VB\d|FNCREW|CREW)", code, re.I):
        code = code.upper()                    # ключи Fortnite — заглавными, как их выдаёт поставщик
    m = _mask(code)
    inv, rec = _addkey_owner(code, state)
    product = _epic_product(rec) if rec else None
    kind = kind or _fn_key_type(code, product, rec)
    if not kind:
        if inv:
            return f"❌ {m}: это код из заказа {inv} — положить его коды в запас: /addkey {inv}"
        return (f"❌ {m}: не понял, что за ключ (жду VB800-… или FNCREW-…). "
                f"Коды PSN/App Store: /stockadd группа номинал код")
    if rec is not None:
        st = rec.get("status")
        if st == "epic_activating" or rec.get("epic_done"):
            return f"❌ {m}: ключ из заказа {inv} уже ушёл на активацию на аккаунт покупателя — в запас не кладу."
        if st in _BUSY_ST:
            return f"❌ {m}: заказ {inv} ещё в работе ({st}). Забрать его ключи в запас: /addkey {inv}"
        if (rec.get("pup_codes_sent") or st == "done") and not force:
            return (f"❌ {m}: ключ из заказа {inv} уже отправлен покупателю — он мог его активировать. "
                    f"Если деньги вернули и ключ точно не активирован: /addkey {code} !")
        if usd is None:
            codes = list(rec.get("epic_keys") or rec.get("pup_codes") or [])
            usd = (rec.get("fnk_unit_usd") or {}).get(code, _fn_unit_cost(rec, len(codes)))
        src = inv
        ep_order = ep_order or str(rec.get("epic_order_no") or rec.get("pup_order_no") or "")
    try:
        chk = _bpa_key_results(rec or {}, [code])[0]
    except Exception as e:
        chk = {"ok": False, "error": _hide(e)[:100]}
    if chk.get("ok") and chk.get("done"):
        return f"❌ {m}: ключ уже активирован — в запас не кладу."
    ok, what = _addkey_put(code, kind, src, ep_order, usd, owner=inv)
    name = f"{kind[1]} V-Bucks" if kind[0] == FN_STOCK_VB else "отряд"
    if not ok:
        return f"❌ {name} {m}: {what}."
    if inv and rec is not None:
        codes = list(rec.get("epic_keys") or rec.get("pup_codes") or [])
        done = list(dict.fromkeys(list(rec.get("stocked_codes") or []) + [code]))
        upd = {"stocked_codes": done}
        if codes and set(codes) <= set(done):
            upd.update(status="stocked", error=None, stocked_at=time.time(), stock_why="ключи в запас командой /addkey")
            _epic_sessions.pop(inv, None)
        _set_status(inv, **upd)
    note = "" if chk.get("ok") else " (на сайте активации не проверил — сайт не ответил)"
    return f"✅ {name} {m}: {what}{_src_text(src)}{note}."


def _addkey_byprice(token, force, state):
    """Заказ ByPrice, которого нет в журнале (ключ купили вручную), -> ключи в запас. None — такого заказа нет."""
    import byprice
    if not byprice.configured():
        return None
    try:
        data = byprice.get_order(token) or {}
    except Exception:
        data = {}
    dels = data.get("deliveries") if isinstance(data, dict) else None
    if not dels:
        try:
            dels = byprice.deliveries(token)
        except Exception:
            dels = None
    if not data and not dels:
        return None
    try:
        items = {str(it.get("product_key")): it for it in byprice.products()}
    except Exception:
        items = {}
    out = []
    for d in dels or []:
        code = str(d.get("code") or "").strip()
        if not code:
            continue
        if str(d.get("status") or "").upper() in BPA_REDEEMED:
            out.append(f"❌ {_mask(code)}: по ByPrice ключ уже активирован.")
            continue
        pk = str(d.get("product_key") or (d.get("item") or {}).get("product_key") or "")
        it = items.get(pk) or {}
        name = f"{it.get('display_name') or ''} {pk}"
        kind = _fn_key_type(code)
        if not kind and re.search(r"crew|отряд", name, re.I):
            kind = (FN_STOCK_CREW, 1)
        if not kind:
            amount = _vb_amount(str(it.get("display_name") or "")) or _vb_amount(pk.replace("_", " "))
            kind = (FN_STOCK_VB, amount) if amount else None
        try:
            usd = byprice.price(it) if it else None
        except Exception:
            usd = None
        out.append(_addkey_one(code, force, state, kind=kind, src=f"ByPrice {token}", ep_order=token, usd=usd))
    if not out:
        return f"Заказ ByPrice {token}: ключей в нём нет (статус {data.get('status') or '?'})."
    return f"📦 Заказ ByPrice {token}:\n" + "\n".join(out)


def add_key(args):
    """/addkey <номер заказа GGSel | заказ ByPrice | ключ> […] [!] -> текст для группы."""
    if _config is None:
        load_config()
    force = "!" in str(args) or "force" in str(args).lower()
    tokens = [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]{3,}", str(args or "")) if t.lower() != "force"][:15]
    if not tokens:
        return ("Напишите номер заказа или сам ключ:\n/addkey 74031465 — ключи заказа GGSel в запас\n"
                "/addkey VB800-XXXX-XXXX-XXXX — ключ в запас (можно несколько через пробел)\n"
                "В конце «!» — если ключ уже отправлялся покупателю, но деньги вернули и ключ не активирован.")
    state = _addkey_state()
    out, keys = [], []
    for t in tokens:
        inv = _addkey_by_id(t, state)
        if inv:
            lead = "" if inv == t else f"Заказ ByPrice {t} — это заказ GGSel {inv}.\n"
            out.append(lead + stock_from_order(inv, force)[1])
        elif _fn_key_type(t) or _addkey_owner(t, state)[0]:
            keys.append(t)
        else:
            res = _addkey_byprice(t, force, state)
            if res:
                out.append(res)
            elif not t.isdigit() and _looks_like_code(t):
                keys.append(t)
            else:
                out.append(f"Заказа {t} нет ни в журнале автовыдачи, ни в ByPrice. Если это ключ — "
                           f"пришлите его целиком (VB800-… / FNCREW-…).")
    if keys:
        out.append("📦 Ключи:\n" + "\n".join(_addkey_one(k, force, state) for k in keys))
    return "\n\n".join(out)


def _fn_stock_take(invoice_id, group, value, n):
    """Взять из запаса n ключей группы/номинала (уже взятые этим заказом — снова они). -> список записей."""
    with _lock:
        free = [e for e in _stock_free(_stock_load(), group, invoice_id) if int(e.get("value") or 0) == int(value)]
    pick = sorted(free, key=lambda e: (e.get("used_by") != str(invoice_id), float(e.get("added") or 0)))[:n]
    if pick and _stock_reserve(group, invoice_id, [e["code"] for e in pick]):
        return pick
    return []


def _epic_order_gone(invoice_id, refuted_ok=False):
    """Покупатель вернул деньги / заказ отменён? -> "refunded" | "cancelled" | None (оплачен или не узнали).
    refuted_ok — ещё и «покупатель оспорил/отказался» (для заказов, где ключ покупателю не показывали)."""
    try:
        import pending
        get = pending._h.get("get_order_info")
        info = get(invoice_id) if get else None
        if not info:
            return None
        st = pending.classify(pending._raw_status(info))
        return st if st in ("refunded", "cancelled") or (refuted_ok and st == "refuted") else None
    except Exception as e:
        print(f"Заказ {invoice_id}: статус GGSel не получен:", _hide(e)[:120])
        return None


def _epic_needs(codes, product=None, rec=None):
    """Какие активации нужны под ключи: {("vb", 4500): 2, ("crew", 1): 1}. None — какой-то ключ не распознан."""
    need = {}
    for code in codes or []:
        kind = _fn_key_type(code, product, rec)
        if not kind:
            return None
        key = ("crew", 1) if kind[0] == FN_STOCK_CREW else ("vb", int(kind[1]))
        need[key] = need.get(key, 0) + 1
    return need


def _epic_stock_ok(codes, base, product=None, rec=None):
    """Хватает ли сейчас активаций на сайте под эти ключи: True / False / None (не узнали — пробуем как обычно)."""
    import bypriceactivate
    need = _epic_needs(codes, product, rec)
    stock = bypriceactivate.activation_stock(base) if need else None
    if not need or stock is None:
        return None
    return all(stock.get(k, 0) >= n for k, n in need.items())


def _epic_stock_text(codes, base, product=None, rec=None):
    import bypriceactivate
    need = _epic_needs(codes, product, rec) or {}
    stock = bypriceactivate.activation_stock(base) or {}
    names = lambda k: "отряд" if k[0] == "crew" else f"{k[1]:,} V-Bucks".replace(",", " ")
    return ", ".join(f"{names(k)}: нужно {n}, на сайте {stock.get(k, '?')}" for k, n in need.items())


def _epic_chat_on(product):
    return str(product.get("chat_activation") or "").lower() in ("1", "true", "yes", "on")


def _epic_link(product):
    return product.get("epic_login_url") or EPIC_LINK


def _epic_base(invoice_id, supplier):
    """Сайт активации: у ключей ByPrice — адрес из их ссылки (287.bypriceactivate.pro), иначе bypriceactivate.pro."""
    import bypriceactivate
    links = [l for l in (_get_record(invoice_id) or {}).get("bpa_links") or [] if l] if supplier == "ByPrice" else []
    site = _activation_site(links)
    return ("https://" + site.split("/")[0]) if site else bypriceactivate.BASE


def _epic_start(invoice_id, product, codes, qty, label, order_no, attempts, supplier):
    """Вместо ключа — ссылка Epic. -> True, если сообщение ушло и заказ ждёт код."""
    fn = _hooks.get("send_chat")
    title = _epic_title(_get_record(invoice_id) or {}, product)
    if not fn:
        return False
    base = _epic_base(invoice_id, supplier)
    wait = _epic_stock_ok(codes, base, product, _get_record(invoice_id)) is False
    try:
        fn(invoice_id, (MSG_EPIC_STOCK_FIRST if wait else MSG_EPIC_START).format(title=title, link=_epic_link(product)))
    except Exception as e:
        print(f"Заказ {invoice_id}: ссылка Epic не отправилась:", _hide(e)[:150])
        return False
    _set_status(invoice_id, status="await_epic", epic_keys=list(codes), epic_qty=qty, epic_label=label,
                epic_order_no=order_no, epic_attempts=attempts, epic_supplier=supplier,
                epic_base=base, epic_since=time.time(), epic_seen=_chat_max_id(invoice_id),
                epic_codes_tried=0, epic_reminded=False, epic_wait_stock=wait,
                epic_wait_since=time.time() if wait else None)
    bought = f"{'ключи куплены' if len(codes) > 1 else 'ключ куплен'} ({', '.join(_mask(c) for c in codes)}, {supplier})"
    if wait:
        _notify(f"⏳ Заказ {invoice_id}: {title} — {bought}, но у сайта активации сейчас нет мест "
                f"({_epic_stock_text(codes, base, product, _get_record(invoice_id))}). Покупателю написал, что нужно "
                f"подождать; как появятся — сам пришлю ему инструкцию. Ждать буду до {EPIC_STOCK_WAIT_H} ч.")
    else:
        _notify(f"🔑 Заказ {invoice_id}: {title} — {bought}, покупателю отправлена ссылка Epic. "
                f"Жду код в чате и активирую сам.")
    return True


def _epic_title(rec, product):
    return rec.get("fnk_title") or product.get("activated_title") or product.get("title", "Товар")


def _epic_product(rec):
    return _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}


def _epic_fallback(invoice_id, why):
    """Активация через чат не получилась (ключ ещё не использован) — отправляем ключ с обычной инструкцией."""
    rec = _get_record(invoice_id) or {}
    product = _epic_product(rec)
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="in_progress", epic_fallback=True, epic_why=why)
    _notify(f"⚠️ Заказ {invoice_id}: активация через чат не получилась ({why}). "
            f"Отправляю покупателю ключ с обычной инструкцией.")
    _send_chat(invoice_id, "Активировать прямо в чате сейчас не получается — ниже ключ и инструкция, "
                           "как активировать самостоятельно. Если что-то не выйдет — напишите сюда, поможем.")
    _pup_send(invoice_id, product, list(rec.get("epic_keys") or []), int(rec.get("epic_qty") or 1),
              rec.get("epic_label") or product.get("title", "Товар"), rec.get("epic_order_no") or "?", "",
              int(rec.get("epic_attempts") or 1), supplier=rec.get("epic_supplier"))


def _epic_manual(invoice_id, why, tell_buyer=True):
    """После подтверждения что-то пошло не так — ключ мог уйти на аккаунт: только менеджер."""
    rec = _get_record(invoice_id) or {}
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="manual", error=f"активация через чат: {why}")
    if tell_buyer:
        _send_chat(invoice_id, MSG_EPIC_MANUAL)
    pid = rec.get("epic_public_id")
    page = f"{rec.get('epic_base') or 'https://bypriceactivate.pro'}/fortnite/{pid}" if pid else None
    _notify(f"❗ Заказ {invoice_id}: активация через чат — {why}. Ключ: "
            f"{', '.join(_mask(c) for c in rec.get('epic_keys') or [])} ({rec.get('epic_supplier')}).\n"
            + (f"Заказ на сайте активации: {page} (открывается по ключу, новой покупки не будет). " if page else "")
            + (f"Повторный вход покупателя: /crewlogin {invoice_id}. " if pid else "")
            + f"Попросить новый код и активировать тот же ключ заново: /epicagain {invoice_id}. "
            + "Новый ключ через /crew НЕ покупайте — ключи по заказу уже есть.")


def _epic_new_msgs(invoice_id, rec):
    fn = _hooks.get("read_chat")
    msgs = fn(invoice_id) if fn else None
    if msgs is None:
        return None
    seen = int(rec.get("epic_seen") or 0)
    new = sorted((m for m in msgs if _is_buyer(m) and str(m.get("id") or "").isdigit() and int(m["id"]) > seen),
                 key=lambda m: int(m["id"]))
    if new:
        _set_status(invoice_id, epic_seen=int(new[-1]["id"]))
    return new


def _epic_try_code(invoice_id, rec, product, code):
    """Ключи + код Epic -> страница с ником (ничего не покупаем). Решает, что ответить покупателю."""
    import bypriceactivate
    title = _epic_title(rec, product)
    link = _epic_link(product)
    act = bypriceactivate.Activation(rec.get("epic_base"))
    res = act.prepare(list(rec.get("epic_keys") or []), code)
    if res.get("ok"):
        nick = res.get("nick") or "(ник не прочитался)"
        _epic_sessions[invoice_id] = {"act": act, "ts": time.time()}
        _set_status(invoice_id, epic_prep_id=res.get("public_id"), epic_wait_site=False)
        if product.get("chat_confirm_nick", True):
            _set_status(invoice_id, status="await_epic_nick", epic_nick=res.get("nick"), epic_nick_at=time.time())
            _send_chat(invoice_id, MSG_EPIC_NICK.format(nick=nick, title=title, link=link))
            _notify(f"👤 Заказ {invoice_id}: код Epic принят, аккаунт {nick} — жду «да» от покупателя.")
        else:
            _set_status(invoice_id, epic_nick=res.get("nick"))
            _epic_confirm(invoice_id, _get_record(invoice_id) or rec, product)
        return
    err = res.get("error") or "неизвестная ошибка"
    if bypriceactivate.stock_issue(err):
        first = not rec.get("epic_wait_stock")
        _set_status(invoice_id, status="await_epic", epic_wait_stock=True, epic_last_error=err[:200],
                    epic_wait_since=rec.get("epic_wait_since") or time.time())
        _epic_sessions.pop(invoice_id, None)
        if first or time.time() - float(rec.get("epic_stock_msg_at") or 0) > 1800:
            _set_status(invoice_id, epic_stock_msg_at=time.time())
            _send_chat(invoice_id, MSG_EPIC_STOCK.format(title=title))
        if first:
            _notify(f"⏳ Заказ {invoice_id}: сайт активации — «{err[:150]}». Ключи не тронуты; покупателю написал, "
                    f"что нужно подождать. Как появятся места — сам попрошу новый код (жду до {EPIC_STOCK_WAIT_H} ч).")
        return
    if not res.get("epic") and bypriceactivate.site_issue(err):
        _epic_site_wait(invoice_id, rec, err)
        return
    tried = int(rec.get("epic_codes_tried") or 0) + 1
    _set_status(invoice_id, epic_codes_tried=tried, epic_last_error=err[:200])
    if res.get("epic") and tried < EPIC_MAX_CODES:
        _send_chat(invoice_id, MSG_EPIC_EXPIRED.format(link=link))
        if tried >= 2:
            _notify(f"ℹ️ Заказ {invoice_id}: код Epic не подошёл уже {tried} раз(а) ({err[:150]}). Попросил новый.")
        return
    if rec.get("epic_confirm_sent"):
        # раньше по этому заказу уже отправляли подтверждение — ключ мог уйти в активацию, покупателю его не шлём
        _epic_manual(invoice_id, f"сайт активации: {err[:200]} (подтверждение уже отправлялось — "
                                 f"проверьте ключ через /fncheck)")
        return
    _epic_fallback(invoice_id, f"сайт активации: {err[:200]}")


def _epic_site_wait(invoice_id, rec, err):
    """Сайт активации не ответил (таймаут, 5xx): ключ не тронут — ждём, пока сайт оживёт, потом просим новый код."""
    first = not rec.get("epic_wait_site")
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="await_epic", epic_wait_site=True, epic_last_error=str(err)[:200],
                epic_site_since=rec.get("epic_site_since") if not first else time.time(), epic_site_checked=time.time())
    if first or time.time() - float(rec.get("epic_site_msg_at") or 0) > 1800:
        _set_status(invoice_id, epic_site_msg_at=time.time())
        _send_chat(invoice_id, MSG_EPIC_SITE)
    if first:
        _notify(f"⏳ Заказ {invoice_id}: сайт активации не отвечает ({str(err)[:150]}). Ключ не тронут; покупателю "
                f"написал подождать. Проверяю сайт каждые {EPIC_SITE_EVERY // 60} мин — как оживёт, сам попрошу "
                f"новый код (жду до {EPIC_STOCK_WAIT_H} ч).")


def _epic_restart(invoice_id, rec, product, why):
    """Активация не подтвердилась из-за сайта, ключи не использованы — сами просим у покупателя новый код."""
    n = int(rec.get("epic_restarts") or 0)
    if n >= EPIC_RESTARTS:
        _epic_manual(invoice_id, f"{why}; уже {n} раз(а) просил новый код — дальше вручную")
        return
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="await_epic", epic_restarts=n + 1, epic_codes_tried=0, epic_confirm_unsure=False,
                epic_since=time.time(), epic_reminded=False, epic_seen=_chat_max_id(invoice_id))
    _send_chat(invoice_id, MSG_EPIC_SITE_AGAIN.format(link=_epic_link(product)))
    _notify(f"🔁 Заказ {invoice_id}: {why}. Ключи не использованы — попросил у покупателя новый код, "
            f"активирую заново сам (попытка {n + 2}).")


def _epic_confirm(invoice_id, rec, product):
    sess = _epic_sessions.get(invoice_id)
    link = _epic_link(product)
    if not sess or time.time() - sess["ts"] > EPIC_CONFIRM_MIN * 60:
        _epic_sessions.pop(invoice_id, None)
        _set_status(invoice_id, status="await_epic")
        _send_chat(invoice_id, MSG_EPIC_AGAIN.format(link=link))
        return
    _set_status(invoice_id, epic_confirm_sent=True)
    res = sess["act"].confirm()
    if not res.get("ok"):
        if res.get("unknown"):
            # ответа нет — но подтверждение могло пройти. Не бросаем заказ: проверяем статус и повторяем сами
            _set_status(invoice_id, status="epic_activating", epic_public_id=sess["act"].public_id,
                        epic_confirm_unsure=True, epic_confirm_retries=0, epic_confirm_at=time.time(),
                        epic_checked=time.time(), epic_status_fails=0)
            _send_chat(invoice_id, MSG_EPIC_WORKING)
            _notify(f"⏳ Заказ {invoice_id}: сайт активации не ответил на подтверждение ({str(res.get('error'))[:120]}). "
                    f"Проверяю статус и повторяю подтверждение сам — новый ключ НЕ покупайте.")
        else:
            # сайт отказал до начала активации — ключ не использован, отдаём его покупателю
            _epic_fallback(invoice_id, f"подтверждение не принято: {str(res.get('error'))[:200]}")
        return
    _set_status(invoice_id, status="epic_activating", epic_public_id=res.get("public_id"), epic_confirm_at=time.time(),
                epic_status_fails=0)
    _send_chat(invoice_id, MSG_EPIC_WORKING)


def _epic_finish(invoice_id, rec, product, nick=None):
    title = _epic_title(rec, product)
    nick = nick or rec.get("epic_nick") or "—"
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="done", pup_codes_sent=True, activated=True, activated_at=time.time(),
                epic_done=True)
    _send_chat(invoice_id, MSG_EPIC_DONE.format(title=title, nick=nick))
    _thank_you_after(invoice_id, product)
    _pup_report(invoice_id, product.get("title", "Товар"), list(rec.get("epic_keys") or []),
                int(rec.get("epic_qty") or 1), rec.get("epic_label") or title, rec.get("epic_order_no") or "?",
                int(rec.get("epic_attempts") or 1), rec.get("epic_supplier") or "?",
                f"активирован через чат на аккаунт {nick}")


def _epic_relogin_ask(invoice_id, rec, product, first=False, sorry=False):
    """Сайт ждёт повторный вход в Epic (needs_login): просим у покупателя свежий код, заказ тот же."""
    tries = int(rec.get("epic_relogin_tries") or 0) + (1 if first else 0)
    _epic_sessions.pop(invoice_id, None)
    _set_status(invoice_id, status="await_epic_relogin", epic_relogin_since=rec.get("epic_relogin_since") or time.time(),
                epic_relogin_tries=tries, epic_seen=_chat_max_id(invoice_id))
    _send_chat(invoice_id, ("Извините за неудобство: прошлые коды не дошли из-за сбоя на нашей стороне. " if sorry else "")
               + MSG_EPIC_RELOGIN.format(title=_epic_title(rec, product), link=_epic_link(product)))
    if first:
        _notify(f"🔐 Заказ {invoice_id}: сайт активации просит повторный вход в Epic (needs_login) — попросил покупателя "
                f"прислать новый код, продолжу тот же заказ сам (новой покупки не будет).")


def _epic_confirm_retry(inv, rec, product):
    """Подтверждение ушло без ответа сайта: статус → готово / идёт / повторить подтверждение / новый код."""
    import bypriceactivate
    sess = _epic_sessions.get(inv)
    st = sess["act"].status() if sess else bypriceactivate.order_status(rec.get("epic_public_id"), rec.get("epic_base"))
    if st.get("ok") and st["state"] == "done":
        _epic_finish(inv, rec, product, st.get("nick"))
        return
    if st.get("ok") and st["state"] == "login":
        _set_status(inv, epic_confirm_unsure=False)
        _epic_relogin_ask(inv, _get_record(inv) or rec, product, first=True)
        return
    if st.get("ok") and st["state"] in ("failed", "partial"):
        _set_status(inv, epic_confirm_unsure=False)
        _epic_manual(inv, f"сайт активации: {st['state']} ({st.get('raw', '')[:200]})")
        return
    tries = int(rec.get("epic_confirm_retries") or 0)
    if sess and time.time() - sess["ts"] < EPIC_CONFIRM_MIN * 60 and tries < EPIC_CONFIRM_RETRIES:
        _set_status(inv, epic_confirm_retries=tries + 1)
        res = sess["act"].confirm()
        if res.get("ok"):
            _set_status(inv, epic_confirm_unsure=False, epic_confirm_at=time.time(), epic_checked=0,
                        epic_public_id=res.get("public_id") or rec.get("epic_public_id"))
            _notify(f"✅ Заказ {inv}: сайт активации принял подтверждение (повтор {tries + 1}) — жду начисления.")
        elif not res.get("unknown"):
            # сайт ответил, но не «принято» — часто значит «уже подтверждено»; дальше решит обычная проверка статуса
            _set_status(inv, epic_confirm_unsure=False, epic_checked=0, epic_last_error=str(res.get("error"))[:200])
        return
    # повторять больше нечем (бот перезапускался или вход на сайте истёк): ключ не использован — новый код
    keys = list(rec.get("epic_keys") or [])
    try:
        checks = _bpa_key_results(rec, keys)
    except Exception:
        checks = []
    if checks and all(c.get("ok") and c.get("done") for c in checks):
        _epic_finish(inv, rec, product, next((c.get("nick") for c in checks if c.get("nick")), None))
        return
    if st.get("ok") and st["state"] == "work" and tries and time.time() - float(rec.get("epic_confirm_at") or 0) < \
            EPIC_STATUS_MIN * 60:
        return                          # сайт показывает «в работе» — ещё подождём
    _set_status(inv, epic_confirm_unsure=False)
    _epic_restart(inv, rec, product, "сайт активации так и не подтвердил активацию")


def epic_again(invoice_id):
    """/epicagain <заказ>: активация через чат сорвалась из-за сайта — проверить ключ и, если он не использован,
    попросить у покупателя новый код и активировать тот же ключ заново (новой покупки нет)."""
    if _config is None:
        load_config()
    inv = str(invoice_id).strip()
    rec = _get_record(inv) or {}
    keys = list(rec.get("epic_keys") or [])
    if not keys:
        return f"Заказ {inv}: ключей активации через чат по нему нет — перезапускать нечего."
    if rec.get("epic_done") or rec.get("status") == "done":
        return f"Заказ {inv} уже активирован."
    if rec.get("status") in ("await_epic", "await_epic_nick", "epic_activating", "await_epic_relogin") \
            and not rec.get("epic_wait_site"):
        return f"Заказ {inv} уже в работе ({rec.get('status')}) — бот ведёт его сам."
    if rec.get("status") == "stocked":
        return f"Заказ {inv}: ключи уже в запасе — перезапускать нечего."
    product = _epic_product(rec)
    import bypriceactivate
    if rec.get("epic_public_id"):
        st = bypriceactivate.order_status(rec.get("epic_public_id"), rec.get("epic_base"))
        if st.get("ok") and st["state"] == "done":
            _epic_finish(inv, rec, product, st.get("nick"))
            return f"✅ Заказ {inv}: сайт показывает, что активация прошла — закрыл заказ, покупателю написал."
    checks = _bpa_key_results(rec, keys)
    if checks and all(c.get("ok") and c.get("done") for c in checks):
        _epic_finish(inv, rec, product, next((c.get("nick") for c in checks if c.get("nick")), None))
        return f"✅ Заказ {inv}: ключ уже активирован — закрыл заказ, покупателю написал."
    if any(c.get("ok") and c.get("done") for c in checks):
        return f"❗ Заказ {inv}: часть ключей уже активирована — разберите вручную (/fncheck)."
    _epic_sessions.pop(inv, None)
    # epic_confirm_sent: прошлая попытка могла дойти до подтверждения — при отказе сайта ключ покупателю не шлём
    _set_status(inv, status="await_epic", error=None, epic_codes_tried=0, epic_confirm_unsure=False,
                epic_wait_site=False, epic_wait_stock=False, epic_since=time.time(), epic_reminded=False,
                epic_seen=_chat_max_id(inv), epic_restarts=int(rec.get("epic_restarts") or 0), epic_confirm_sent=True)
    _send_chat(inv, MSG_EPIC_SITE_AGAIN.format(link=_epic_link(product)))
    note = "" if all(c.get("ok") for c in checks) else " (сайт активации ключ не проверил — если он уже активирован, бот это увидит)"
    return f"🔁 Заказ {inv}: ключ не использован{note} — попросил у покупателя новый код, активирую заново сам."


def _epic_again_import_once():
    """Разово: заказы из products.json → epic_again (активация сорвалась из-за сайта) — перезапуск /epicagain."""
    todo = [str(x) for x in (_config or {}).get("epic_again") or [] if re.fullmatch(r"\d{5,}(?::\w+)?", str(x))]
    path = os.path.join(STATE_DIR, "epic_again_done.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            done = set(json.load(f))
    except Exception:
        done = set()
    for entry in todo:
        if entry in done:
            continue
        inv = entry.split(":")[0]
        try:
            text = epic_again(inv)
        except Exception as e:
            text = f"Заказ {inv}: перезапуск активации не сработал — {_hide(e)[:150]}"
        done.add(entry)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(sorted(done), f)
        except Exception:
            pass
        _notify(text)


def crew_relogin(invoice_id):
    """/crewlogin <заказ>: попросить покупателя повторно войти в Epic и продолжить активацию (после needs_login)."""
    inv = str(invoice_id)
    rec = _get_record(inv) or {}
    if not rec.get("epic_public_id") or not rec.get("epic_keys"):
        return f"Заказ {inv}: активации через чат по нему не было — продолжать нечего."
    if rec.get("epic_done") or rec.get("status") == "done":
        return f"Заказ {inv} уже активирован."
    if rec.get("status") in ("await_epic_relogin", "epic_activating"):
        return f"Заказ {inv} уже ждёт покупателя / активируется ({rec.get('status')})."
    import bypriceactivate
    st = bypriceactivate.order_status(rec.get("epic_public_id"), rec.get("epic_base"))
    if st.get("ok") and st["state"] == "done":
        _epic_finish(inv, rec, _epic_product(rec), st.get("nick"))
        return f"✅ Заказ {inv}: на сайте активация уже завершена — отметил выданным."
    if st.get("ok") and st["state"] == "work":
        _set_status(inv, status="epic_activating", epic_confirm_at=time.time(), epic_checked=0)
        return f"⏳ Заказ {inv}: активация на сайте идёт — слежу за ней, повторный вход не нужен."
    sorry = int(rec.get("epic_relogin_tries") or 0) >= 2
    _set_status(inv, epic_relogin_since=time.time(), epic_relogin_tries=0)
    _epic_relogin_ask(inv, _get_record(inv) or rec, _epic_product(rec), first=True, sorry=sorry)
    return f"🔐 Заказ {inv}: попросил покупателя заново войти в Epic — как пришлёт код, продолжу тот же заказ сам."


def _epic_watch_loop():
    while True:
        try:
            _epic_watch_once()
        except Exception as e:
            print("Активация через чат: ошибка", _hide(e)[:200])
        try:
            _premium_watch_once()
        except Exception as e:
            print("Premium: ошибка проверки чата", _hide(e)[:200])
        time.sleep(EPIC_EVERY)


EPIC_MANUAL_GONE_DAYS = 7       # ручные заказы с купленными ключами: следим за возвратом денег неделю
EPIC_MANUAL_GONE_EVERY = 600


def _epic_manual_gone(inv, rec):
    """Заказ ушёл на ручную выдачу, ключи куплены, покупатель их не видел. Деньги вернули / заказ отменили →
    ключи (если не активированы) — в запас. Раньше возврат проверялся только пока бот ждал код Epic."""
    keys = list(rec.get("epic_keys") or [])
    if not keys or rec.get("pup_codes_sent") or rec.get("epic_done") or rec.get("stocked_at"):
        return
    if time.time() - float(rec.get("ts") or 0) > EPIC_MANUAL_GONE_DAYS * 86400:
        return
    if time.time() - float(rec.get("epic_gone_checked") or 0) < EPIC_MANUAL_GONE_EVERY:
        return
    _set_status(inv, epic_gone_checked=time.time())
    gone = _epic_order_gone(inv)
    if not gone:
        return
    try:
        checks = _bpa_key_results(rec, keys)
    except Exception:
        checks = []
    used = [k for k, c in zip(keys, checks) if c.get("ok") and c.get("done")]
    if used:
        _set_status(inv, stocked_at=time.time())          # больше не проверяем
        _notify(f"⚠️ Заказ {inv}: деньги вернули, но ключ уже активирован ({', '.join(_mask(k) for k in used)}) — "
                f"в запас не кладу.")
        return
    _fn_stock_put(inv, "покупатель вернул деньги (ручной заказ)" if gone == "refunded" else "заказ отменён")


def _epic_watch_once():
    import bypriceactivate
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        status = rec.get("status")
        if status == "manual" and "#" not in inv:
            _epic_manual_gone(inv, rec)
            continue
        if status not in ("await_epic", "await_epic_nick", "epic_activating", "await_epic_relogin"):
            continue
        product = _epic_product(rec)
        title = _epic_title(rec, product)
        link = _epic_link(product)
        if status == "await_epic_relogin":
            if time.time() - float(rec.get("epic_relogin_since") or time.time()) > EPIC_RELOGIN_HOURS * 3600:
                _epic_manual(inv, f"покупатель {EPIC_RELOGIN_HOURS} ч не прислал код для повторного входа "
                                  f"(активация {rec.get('epic_public_id')})", tell_buyer=False)
                continue
            new = _epic_new_msgs(inv, rec)
            code = next((c for c in (bypriceactivate.extract_epic_code(str(m.get("message") or ""))
                                     for m in reversed(new or [])) if c), None)
            if not code:
                if new and any(bypriceactivate.epic_not_signed_in(str(m.get("message") or "")) for m in new):
                    _send_chat(inv, MSG_EPIC_SIGNIN.format(link=link))
                continue
            res = bypriceactivate.reauth(rec.get("epic_public_id"), list(rec.get("epic_keys") or []), code,
                                         rec.get("epic_base"))
            if res.get("ok"):
                _set_status(inv, status="epic_activating", epic_confirm_at=time.time(), epic_checked=0,
                            epic_status_fails=0)
                _send_chat(inv, MSG_EPIC_WORKING)
                _notify(f"🔐 Заказ {inv}: покупатель вошёл повторно — активация продолжается.")
            elif res.get("epic") and int(rec.get("epic_relogin_tries") or 0) < EPIC_MAX_CODES:
                _set_status(inv, epic_relogin_tries=int(rec.get("epic_relogin_tries") or 0) + 1)
                _send_chat(inv, MSG_EPIC_EXPIRED.format(link=link))
            else:
                _epic_manual(inv, f"повторный вход не принят: {str(res.get('error'))[:200]} "
                                  f"(активация {rec.get('epic_public_id')})")
            continue
        if status == "epic_activating" and rec.get("epic_confirm_unsure"):
            if time.time() - float(rec.get("epic_checked") or 0) >= EPIC_CONFIRM_EVERY:
                _set_status(inv, epic_checked=time.time())
                _epic_confirm_retry(inv, rec, product)
            continue
        if status == "epic_activating":
            if time.time() - float(rec.get("epic_checked") or 0) < 8:
                continue
            _set_status(inv, epic_checked=time.time())
            sess = _epic_sessions.get(inv)
            st = sess["act"].status() if sess else bypriceactivate.order_status(rec.get("epic_public_id"),
                                                                                rec.get("epic_base"))
            if st.get("ok") and st["state"] == "done":
                _epic_finish(inv, rec, product, st.get("nick"))
            elif st.get("ok") and st["state"] == "login":
                _epic_relogin_ask(inv, rec, product, first=True)
            elif st.get("ok") and st["state"] in ("failed", "partial"):
                _epic_manual(inv, f"сайт активации: {st['state']} ({st.get('raw', '')[:200]})")
            elif time.time() - float(rec.get("epic_confirm_at") or 0) > EPIC_STATUS_MIN * 60:
                # статус так и не стал «готово» — последняя проверка по ключу на странице «Проверка кода»
                checks = [bypriceactivate.check_key(k, base=rec.get("epic_base")) for k in rec.get("epic_keys") or []]
                if checks and all(c.get("ok") and c.get("done") for c in checks):
                    _epic_finish(inv, rec, product, next((c.get("nick") for c in checks if c.get("nick")), None))
                else:
                    _epic_manual(inv, f"за {EPIC_STATUS_MIN} мин начисление не подтвердилось "
                                      f"({st.get('raw') or st.get('error') or ''})"[:300])
            elif not st.get("ok"):
                _set_status(inv, epic_status_fails=int(rec.get("epic_status_fails") or 0) + 1)
            continue
        waited = time.time() - float(rec.get("epic_since") or time.time())
        if time.time() - float(rec.get("epic_gone_checked") or 0) > EPIC_GONE_EVERY or \
                (status == "await_epic" and waited > EPIC_WAIT_HOURS * 3600):
            _set_status(inv, epic_gone_checked=time.time())
            gone = _epic_order_gone(inv, refuted_ok=True)      # ключ покупателю не показывали — можно и при отказе
            if gone:
                _fn_stock_put(inv, {"refunded": "покупатель вернул деньги", "refuted": "покупатель отказался от заказа "
                                    "на GGSel"}.get(gone, "заказ отменён"))
                continue
        if status == "await_epic" and rec.get("epic_wait_site"):
            if time.time() - float(rec.get("epic_site_since") or time.time()) > EPIC_STOCK_WAIT_H * 3600:
                _epic_manual(inv, f"{EPIC_STOCK_WAIT_H} ч сайт активации не отвечает "
                                  f"({str(rec.get('epic_last_error') or '')[:150]}). Ключи не использованы")
                continue
            if time.time() - float(rec.get("epic_site_checked") or 0) > EPIC_SITE_EVERY:
                _set_status(inv, epic_site_checked=time.time())
                alive, _err = bypriceactivate.site_ok(rec.get("epic_base"))
                if alive:
                    _set_status(inv, epic_wait_site=False, epic_site_since=None, epic_since=time.time(),
                                epic_reminded=False, epic_codes_tried=0)
                    _send_chat(inv, MSG_EPIC_SITE_BACK.format(link=link))
                    _notify(f"✅ Заказ {inv}: сайт активации снова отвечает — попросил у покупателя новый код.")
                    continue
        if status == "await_epic" and rec.get("epic_wait_stock"):
            if time.time() - float(rec.get("epic_wait_since") or time.time()) > EPIC_STOCK_WAIT_H * 3600:
                _epic_manual(inv, f"{EPIC_STOCK_WAIT_H} ч у сайта активации нет мест "
                                  f"({_epic_stock_text(rec.get('epic_keys'), rec.get('epic_base'), product, rec)}). "
                                  f"Ключи не использованы: можно подождать и попросить код вручную, выдать со входом "
                                  f"или /tostock {inv} + возврат")
                continue
            if time.time() - float(rec.get("epic_stock_checked") or 0) > EPIC_STOCK_EVERY:
                _set_status(inv, epic_stock_checked=time.time())
                ok = _epic_stock_ok(rec.get("epic_keys"), rec.get("epic_base"), product, rec)
                waited_stock = time.time() - float(rec.get("epic_wait_since") or time.time())
                if ok or (ok is None and waited_stock > 1800):     # не прочитали наличие — через 30 мин просто пробуем
                    _set_status(inv, epic_wait_stock=False, epic_since=time.time(), epic_reminded=False)
                    _send_chat(inv, "✅ Активация снова доступна!\n\n" + MSG_EPIC_START.format(title=title, link=link))
                    _notify(f"✅ Заказ {inv}: у сайта активации появились места — отправил покупателю инструкцию, "
                            f"жду код Epic.")
                    continue
        new = _epic_new_msgs(inv, rec)
        if new is None:
            continue
        if status == "await_epic":
            if not new:
                if rec.get("epic_wait_stock") or rec.get("epic_wait_site"):
                    continue
                if waited > EPIC_WAIT_HOURS * 3600:
                    _epic_fallback(inv, f"покупатель {EPIC_WAIT_HOURS} ч не прислал код Epic")
                elif waited > EPIC_REMIND_MIN * 60 and not rec.get("epic_reminded"):
                    _set_status(inv, epic_reminded=True)
                    _send_chat(inv, MSG_EPIC_REMIND.format(title=title, link=link))
                continue
        texts = [str(m.get("message") or "") for m in new]
        code = next((c for c in (bypriceactivate.extract_epic_code(t) for t in reversed(texts)) if c), None)
        if code:
            _epic_try_code(inv, _get_record(inv) or rec, product, code)
            continue
        if any(bypriceactivate.epic_not_signed_in(t) for t in texts):
            _send_chat(inv, MSG_EPIC_SIGNIN.format(link=link))
            continue
        if status == "await_epic_nick":
            if any(_EPIC_YES.search(t) for t in texts):
                _epic_confirm(inv, rec, product)
            elif any(_EPIC_NO.search(t) for t in texts):
                _epic_sessions.pop(inv, None)
                _set_status(inv, status="await_epic")
                _send_chat(inv, MSG_EPIC_OTHER.format(link=link))


def crew_test(text):
    """/crewtest: проверить связку с сайтом активации. Без кода — только форма; с кодом Epic — шаг с ником
    на тестовом ключе (ничего не покупает и не подтверждает). Код в ответе не показывается."""
    import bypriceactivate
    base = str((getattr(byprice, "_base", None) or {}).get("url") or os.getenv("BPA_BASE", "") or "").rstrip("/")
    base = base if "bypriceactivate" in base else bypriceactivate.BASE
    act = bypriceactivate.Activation(base)
    lines = [f"🧪 Проверка активации через чат ({act.base})"]
    try:
        form, err = act.form_info()
    except Exception as e:
        return lines[0] + f"\n❌ страница не открылась: {_hide(e)[:150]}"
    if not form:
        return lines[0] + f"\n❌ {err}"
    lines.append(f"✅ форма найдена: ключи → «{form['codes']}», код Epic → «{form['epic']}», "
                 f"скрытые поля: {', '.join(form['hidden']) or 'нет'}")
    code = bypriceactivate.extract_epic_code(text)
    if not code:
        if bypriceactivate.epic_not_signed_in(text):
            lines.append("❌ в тексте нет кода: вход в Epic не выполнен")
        else:
            lines.append(f"Чтобы проверить шаг с ником: откройте ссылку, войдите в Epic и пришлите "
                         f"/crewtest <весь текст страницы>\n{EPIC_LINK}")
        return "\n".join(lines)
    res = act.prepare(["FNCREW-TEST-TEST-TEST"], code)
    if res.get("ok"):
        lines.append(f"✅ код Epic принят, страница подтверждения открылась: ник «{res.get('nick') or '?'}», "
                     f"активация {res.get('public_id') or '?'} (НЕ подтверждаю — тест)")
    else:
        lines.append(f"ответ сайта: {res.get('error')}"
                     + (" — сайт считает, что дело в коде Epic" if res.get("epic") else ""))
        lines.append("(тестовый ключ ненастоящий — ошибка про ключ ожидаема; важно, что сайт ответил по-человечески)")
    return "\n".join(lines)


# ---------------------------------------------------------------- Fortnite: В-баксы ключами ByPrice («без входа»)
#
# "kind": "fortnite_keys" — карточка с вариантами «800 V-BUCKS (БЕЗ ВХОДА)», «… (СО ВХОДОМ)», «Не нужны В-БАКСЫ»
# и галочками (отряд, наборы, пропуска). На автомате только заказ, где всё «без входа»: В-баксы без входа и/или
# отряд. Есть хоть что-то со входом (В-баксы со входом, набор, пропуск) — заказ целиком менеджеру.
# Сумма В-баксов собирается из ключей ByPrice (800 / 2400 / 4500 / 12500 …) по минимальной цене, всё — одним
# заказом ByPrice (Idempotency-Key — без дублей), затем активация через чат по коду Epic, как у отряда.

_VB_RE = re.compile(r"(\d[\d\s.,]*)\s*(?:v-?bucks|в-?бакс|вбакс)", re.I)
_UNSET = {"", "нет", "no", "none", "0", "false", "-", "не нужно", "не надо"}


def _vb_amount(text):
    m = _VB_RE.search(str(text or ""))
    return int(re.sub(r"[\s.,]", "", m.group(1))) if m else None


def _fnk_plan(product, info):
    """
    Опции заказа -> {"auto", "vbucks", "crew", "qty", "title", "why"}.
    На автомате, только если отмечено «без входа» (галочка «Выбор активации: БЕЗ ВХОДА В АККАУНТ (АВТО)»,
    activation_option) и в заказе нет ничего, что делается со входом (набор, пропуск).
    """
    auto_m = str(product.get("auto_marker", "без входа")).lower()
    login_m = str(product.get("login_marker", "со входом")).lower()
    none_m = str(product.get("none_marker", "не нужны")).lower()
    crew_m = str(product.get("crew_marker", "crew|отряд")).lower().split("|")
    act_names = str(product.get("activation_option", "выбор активации|активац")).lower().split("|")
    skip_names = [w for w in str(product.get("ignore_options", "")).lower().split("|") if w]
    vb, crew, auto_on, login, why = 0, False, False, [], []
    for name, value in _options(info or {}):
        v = str(value or "").strip()
        low = v.lower().replace("ё", "е")
        lname = str(name).lower()
        if not low or low in _UNSET:
            continue
        if any(w and w in lname for w in act_names) or (auto_m in low and not _vb_amount(low)):
            if auto_m in low or "авто" in low:
                auto_on = True           # галочка «без входа»
            elif login_m in low:
                login.append(v)
            continue
        if any(w in lname for w in skip_names):
            continue
        if re.search(r"v-?bucks|в-?бакс|вбакс", low) and not any(w in low for w in crew_m) \
                and "набор" not in low and "pack" not in low:
            if none_m in low:
                continue
            if login_m in low:
                login.append(v)
            elif _vb_amount(low):
                vb += _vb_amount(low)
                auto_on = auto_on or auto_m in low     # старые варианты «… (БЕЗ ВХОДА)»
            else:
                login.append(v)
        elif any(w and w in low for w in crew_m):
            crew = True
        else:
            login.append(v)              # набор, пропуск, что-то ещё — только со входом
    try:
        qty = max(1, int(float((info or {}).get("cnt_goods") or 1)))
    except (TypeError, ValueError):
        qty = 1
    parts = ([f"{vb:,} V-Bucks".replace(",", " ")] if vb else []) + (["Fortnite Crew"] if crew else [])
    title = " + ".join(parts) or product.get("title", "Fortnite")
    if qty > 1:
        title = f"{title} ×{qty}"
    if not auto_on:
        why.append("не отмечено «без входа» — выполняется со входом")
    if login:
        why.append("есть позиции со входом: " + "; ".join(_PRICE_TAIL.sub("", x).strip() for x in login)[:200])
    auto = auto_on and not login and (vb > 0 or crew) and qty <= int(product.get("max_qty", 3))
    return {"auto": auto, "vbucks": vb, "crew": crew, "qty": qty, "title": title, "why": "; ".join(why)}


def _fnk_catalog():
    """Ключи В-баксов в ByPrice: {количество: товар (самый дешёвый из доступных)}."""
    out = {}
    for it in byprice.products():
        name = f"{it.get('display_name') or ''} {it.get('product_key') or ''}"
        if it.get("active") is False or re.search(r"pack|набор|crew|отряд|pass|пропуск|bundle|skin", name, re.I):
            continue
        amount = _vb_amount(str(it.get("display_name") or "")) or _vb_amount(
            str(it.get("product_key") or "").replace("_", " "))
        if not amount:
            m = re.search(r"v-?bucks?[_\s-]*(\d{3,6})", str(it.get("product_key") or ""), re.I)
            amount = int(m.group(1)) if m else None
        if not amount or byprice.price(it) is None:
            continue
        if amount not in out or (byprice.price(it) or 1e9) < (byprice.price(out[amount]) or 1e9):
            out[amount] = it
    return out


def _fnk_split(amount, catalog):
    """Самая дешёвая точная раскладка суммы на ключи: {количество: штук} или None."""
    sizes = sorted(catalog)
    best = {0: (0.0, {})}
    for total in range(100, amount + 1, 100):
        cand = None
        for size in sizes:
            if size <= total and (total - size) in best:
                cost = best[total - size][0] + (byprice.price(catalog[size]) or 0)
                if cand is None or cost < cand[0] - 1e-9:
                    combo = dict(best[total - size][1])
                    combo[size] = combo.get(size, 0) + 1
                    cand = (cost, combo)
        if cand:
            best[total] = cand
    return best.get(amount, (None, None))[1] if amount % 100 == 0 else None


def _deliver_fnk(invoice_id, product, info, resume=None):
    card_title = product.get("title", "Fortnite")
    dry = _mix_dry(product)
    rec = _get_record(invoice_id) or {}
    # ключи уже получены, но покупателю не ушли — досылаем (после перезапуска / /crew)
    if rec.get("pup_codes") and not rec.get("pup_codes_sent"):
        _pup_send(invoice_id, product, list(rec["pup_codes"]), len(rec["pup_codes"]), rec.get("fnk_title") or card_title,
                  rec.get("pup_order_no") or "?", "", 1, supplier="ByPrice")
        return
    if not rec.get("plan"):
        plan = _fnk_plan(product, info)
        if not plan["auto"]:
            _set_status(invoice_id, status="manual", error=plan["why"] or "не на автомате")
            return
        try:
            catalog = _fnk_catalog()
        except Exception as e:
            _set_status(invoice_id, status="manual", error="ByPrice: каталог не получен")
            _notify(f"❗ Заказ {invoice_id}: {plan['title']} — каталог ByPrice не получен ({_hide(e)[:120]}). "
                    f"Выдайте вручную или повторите /retry {invoice_id}.")
            return
        items, label_parts, stock, types = {}, [], [], {}
        if plan["vbucks"]:
            split = _fnk_split(plan["vbucks"], catalog)
            try:
                import bypriceactivate
                act = bypriceactivate.activation_stock()
            except Exception:
                act = None
            if act:
                # номиналы, которые сайт может активировать прямо сейчас (Apple-сток), — если из них сумма собирается
                live = {k: v for k, v in catalog.items() if act.get(("vb", k), 0) > 0}
                for _ in range(len(live) + 1):
                    alt = _fnk_split(plan["vbucks"], live) if live else None
                    short = [k for k, n in (alt or {}).items() if act.get(("vb", k), 0) < n * plan["qty"]]
                    if not short:
                        break
                    live = {k: v for k, v in live.items() if k not in short}
                if alt and not short:
                    split = alt
            if not split:
                _set_status(invoice_id, status="manual", error="сумму не собрать из ключей ByPrice")
                _notify(f"❗ Заказ {invoice_id}: {plan['title']} — из ключей ByPrice "
                        f"({', '.join(str(k) for k in sorted(catalog)) or 'нет ключей'}) сумму не собрать. "
                        f"Выдайте вручную.")
                return
            for size, n in sorted(split.items(), reverse=True):
                need = n * plan["qty"]
                took = [] if dry else _fn_stock_take(invoice_id, FN_STOCK_VB, size, need)
                stock += took
                for e in took:
                    types[e["code"]] = [FN_STOCK_VB, size]
                if need - len(took):
                    key = str(catalog[size].get("product_key"))
                    items[key] = items.get(key, 0) + need - len(took)
                    types["key:" + key] = [FN_STOCK_VB, size]
                label_parts.append(f"{size}×{need}" + (f" (из запаса {len(took)})" if took else ""))
        crew_item = None
        if plan["crew"]:
            took = [] if dry else _fn_stock_take(invoice_id, FN_STOCK_CREW, 1, plan["qty"])
            stock += took
            for e in took:
                types[e["code"]] = [FN_STOCK_CREW, 1]
            if plan["qty"] - len(took):
                crew_cfg = _config.get("ggsel_products", {}).get(str(product.get("crew_card", "105391677"))) or {}
                try:
                    crew_item, err = _bpa_pick(crew_cfg, plan["qty"] - len(took))
                except Exception as e:
                    crew_item, err = None, f"каталог не получен ({_hide(e)[:80]})"
                if not crew_item:
                    _stock_release(invoice_id)
                    _set_status(invoice_id, status="manual", error=f"отряд: {err}")
                    _notify(f"❗ Заказ {invoice_id}: {plan['title']} — ключ отряда в ByPrice не найден ({err}). "
                            f"Выдайте вручную.")
                    return
                key = str(crew_item.get("product_key"))
                items[key] = items.get(key, 0) + plan["qty"] - len(took)
                types["key:" + key] = [FN_STOCK_CREW, 1]
            label_parts.append(f"Crew×{plan['qty']}" + (f" (из запаса {len(took)})" if took else ""))
        prices = {str(it.get("product_key")): byprice.price(it) for it in byprice.products()}
        if crew_item is not None and crew_item.get("product_key") not in prices:
            prices[str(crew_item.get("product_key"))] = byprice.price(crew_item)
        stock_usd = [e.get("usd") for e in stock]
        cost = sum((prices.get(k) or 0) * n for k, n in items.items()) + sum(float(u or 0) for u in stock_usd)
        unknown = any(prices.get(k) is None for k in items) or None in stock_usd
        paid_usd, paid_kind = _steam_paid_usd(info)
        label = f"{plan['title']} ({', '.join(label_parts)})"
        if paid_usd and not unknown and cost > paid_usd * float(product.get("max_cost_share", 2.0)):
            _stock_release(invoice_id)
            _set_status(invoice_id, status="manual", error=f"закупка {cost:.2f} > {paid_kind} {paid_usd:.2f}")
            _notify(f"❗ Заказ {invoice_id}: {label} — закупка {cost:.2f} USDT намного больше, чем {paid_kind} "
                    f"{paid_usd:.2f} USDT. Похоже, вариант прочитан неверно — не покупаю, выдайте вручную.")
            return
        if dry:
            _set_status(invoice_id, status="dry_run")
            _notify(f"🧪 Тест. Заказ {invoice_id}: купил бы в ByPrice {label} ≈ {cost:.2f} USDT"
                    + (f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, прибыль ≈ {paid_usd - cost:.2f} USDT" if paid_usd else "")
                    + "\nДальше — активация через чат по коду Epic. Ничего не куплено (тестовый режим).")
            return
        # всё про покупку записано ДО заказа: после перезапуска тот же Idempotency-Key — второго заказа не будет
        _set_status(invoice_id, status="in_progress", plan=list(items) or ["stock"], fnk_items=items,
                    fnk_title=plan["title"], fnk_label=label, fnk_cost=None if unknown else cost, paid_usd=paid_usd,
                    paid_kind=paid_kind, key_supplier="ByPrice" if items else "запас",
                    qty=sum(items.values()) + len(stock), fnk_stock=[e["code"] for e in stock], fn_types=types,
                    fnk_unit_usd={e["code"]: e.get("usd") for e in stock}, from_stock=[e["code"] for e in stock])
        rec = _get_record(invoice_id) or {}
    items, label = dict(rec.get("fnk_items") or {}), rec.get("fnk_label") or card_title
    total = sum(int(n) for n in items.values())
    from_stock = list(rec.get("fnk_stock") or [])
    public_id = rec.get("bpa_order")
    if not items:
        # всё нашлось в запасе — ничего не покупаем
        _set_status(invoice_id, pup_codes=from_stock, pup_order_no="запас", pup_codes_sent=False)
        _cost_add(invoice_id, "stock", rec.get("fnk_cost"), "запас")
        _pup_send(invoice_id, product, from_stock, len(from_stock), label, "запас", "", 1, supplier="запас")
        return
    if not public_id:
        order, err = None, None
        for net_try in range(NET_RETRIES):
            try:
                order = byprice.create_order_items(items, f"ggsel-{_ik(invoice_id)}-fnk")
                break
            except byprice.ByPriceError as e:
                err = e
                if e.code != "NETWORK" and 0 < (e.status or 0) < 500:
                    break
                time.sleep(min(5 * 2 ** net_try, 60))
        if order is None:
            if err is not None and re.search(r"balance|fund|wallet|баланс|insufficient|purchasing",
                                             f"{err.code} {err.message}", re.I):
                _notify("💸 На балансе ByPrice не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
            back = _stock_release(invoice_id)
            _set_status(invoice_id, status="manual", error=f"ByPrice: {err}"[:300])
            _notify(f"❗ Заказ {invoice_id}: {label} — ByPrice не принял заказ ({_hide(err)[:150]}). "
                    + (f"Ключи из запаса ({len(back)}) вернул в запас. " if back else "") +
                    f"Пополните баланс / дождитесь товара и повторите: /retry {invoice_id} (ничего не куплено).")
            return
        public_id = order.get("public_id")
        _set_status(invoice_id, bpa_order=public_id)
    last = {"codes": [], "links": []}

    def status_now():
        data = byprice.get_order(public_id) or {}
        st = str(data.get("status") or "").upper()
        ds = data.get("deliveries") or []
        if len([d for d in ds if d.get("code")]) < total:
            ds = byprice.deliveries(public_id)
        good = [d for d in ds if d.get("code")]
        last["codes"] = [str(d["code"]).strip() for d in good]
        last["links"] = [str(d.get("activation_url") or "") for d in good]
        return "DONE" if len(last["codes"]) >= total else st

    status = _poll(status_now, BPA_FINAL, label=f"Заказ {invoice_id}")
    if status == "DONE":
        codes = from_stock + last["codes"]
        # что за ключ — из ответа ByPrice (product_key), иначе по виду ключа (VB800-…, FNCREW-…)
        types = dict(rec.get("fn_types") or {})
        units = dict(rec.get("fnk_unit_usd") or {})
        try:
            prices = {str(it.get("product_key")): byprice.price(it) for it in byprice.products()}
        except Exception:
            prices = {}
        for d in (byprice.get_order(public_id) or {}).get("deliveries") or []:
            pk, code = str(d.get("product_key") or (d.get("item") or {}).get("product_key") or ""), d.get("code")
            if code and ("key:" + pk) in types:
                types[str(code).strip()] = types["key:" + pk]
                units[str(code).strip()] = prices.get(pk)
        if len(items) == 1:                      # один вид ключей — все ключи заказа этого вида
            pk = next(iter(items))
            for code in last["codes"]:
                types.setdefault(code, types.get("key:" + pk))
                units.setdefault(code, prices.get(pk))
        _set_status(invoice_id, pup_codes=codes, pup_order_no=str(public_id), pup_codes_sent=False,
                    bpa_links=last["links"], fn_types={k: v for k, v in types.items() if v}, fnk_unit_usd=units)
        _cost_add(invoice_id, "bpa", rec.get("fnk_cost"), "ByPrice" + (" + запас" if from_stock else ""))
        _pup_send(invoice_id, product, codes, len(codes), label, public_id, "", 1,
                  supplier="ByPrice" + (" + запас" if from_stock else ""))
        return
    got = len(last["codes"])
    _stock_release(invoice_id)
    _set_status(invoice_id, status="manual", error=f"ByPrice {public_id}: {status}, ключей {got} из {total}")
    _notify(f"❗ Заказ {invoice_id}: {label} — ByPrice, заказ {public_id}: {status}, выдано ключей {got} из {total}. "
            f"Проверьте заказ в кабинете ByPrice и выдайте вручную"
            + (f" (полученные ключи: {', '.join(_mask(c) for c in last['codes'])})" if got else "") + ".")


def _deliver_packetup(invoice_id, product, info, resume=None):
    title = product.get("title", "Товар")
    dry = _mix_dry(product)
    rec = _get_record(invoice_id) or {}
    if resume:
        qty = int(resume.get("qty") or 1)
        paid_usd, paid_kind = resume.get("paid_usd"), resume.get("paid_kind")
    else:
        try:
            qty = int(float((info or {}).get("cnt_goods") or 1))
        except (TypeError, ValueError):
            qty = 1
        if not 1 <= qty <= int(product.get("max_qty", 5)):
            _set_status(invoice_id, status="manual", error=f"количество {qty}")
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): необычное количество ({qty}), выдайте вручную.")
            return
        paid_usd, paid_kind = _steam_paid_usd(info)
    margin_of = lambda cost: f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, прибыль ≈ {paid_usd - cost:.2f} USDT" if paid_usd else ""

    # ключи уже куплены раньше, но покупателю не ушли — досылаем их, новые не покупаем
    if rec.get("pup_codes") and not rec.get("pup_codes_sent"):
        _set_status(invoice_id, status="in_progress")
        _pup_send(invoice_id, product, list(rec["pup_codes"]), int(rec.get("qty") or qty), rec.get("pup_label") or title,
                  rec.get("pup_order_no") or "?", "", int(rec.get("pup_attempt") or 1))
        return

    # ключ отряда из запаса (куплен под заказ, который вернули) — без новой покупки
    if not (rec.get("bpa_started") or rec.get("bpa_order") or rec.get("pup_orders") or rec.get("pup_attempt")
            or rec.get("pup_codes")) and not dry:
        got = _fn_stock_take(invoice_id, FN_STOCK_CREW, 1, qty)
        if len(got) == qty:
            codes = [e["code"] for e in got]
            usd = [e.get("usd") for e in got]
            _set_status(invoice_id, status="in_progress", pup_codes=codes, pup_codes_sent=False, qty=qty,
                        pup_label=title, pup_order_no="запас", key_supplier="запас", plan=["stock"],
                        paid_usd=paid_usd, paid_kind=paid_kind, from_stock=codes)
            _cost_add(invoice_id, "stock", None if None in usd else sum(float(u) for u in usd), "запас")
            _pup_send(invoice_id, product, codes, qty, title, "запас", "", 1, supplier="запас")
            return
        if got:
            _stock_release(invoice_id)          # частично не берём — покупаем всё как обычно

    # сначала ByPrice (bypriceactivate.pro), если он подключён и у него есть этот товар; не вышло — PacketUP HUB
    if (product.get("bpa_match") or product.get("bpa_product_key")) and byprice.configured():
        if _bpa_try(invoice_id, product, qty, paid_usd, paid_kind, dry, resume):
            return
        rec = _get_record(invoice_id) or {}

    retry_min = float(product.get("oos_retry_minutes", PUP_RETRY_MINUTES))
    deadline = float(rec.get("pup_retry_until") or 0) if resume else 0
    if not deadline:
        deadline = time.time() + retry_min * 60
    started = deadline - retry_min * 60
    noticed = bool(resume and rec.get("pup_oos_noticed"))

    def oos_notice(why):
        nonlocal noticed
        if not noticed:
            noticed = True
            _set_status(invoice_id, pup_oos_noticed=True)
            _notify(f"⏳ Заказ {invoice_id}: {title} — {why}. Пробую снова: первые 15 мин каждую минуту, потом раз в "
                    f"3 мин, всего до {int(retry_min)} мин. Выдали вручную — остановить: /crew {invoice_id} стоп")

    # товар в каталоге PacketUP (если «нет в наличии» — ждём, пока появится)
    fresh = False
    while True:
        try:
            item, err = _pup_pick(product, fresh=fresh)
        except packetup.PacketUpError as e:
            item, err = None, f"каталог PacketUP HUB не получен ({e.code} {e.message})"
        if item or not ("нет в наличии" in err or "не получен" in err) or dry \
                or time.time() + _pup_wait(started) > deadline:
            break
        # plan нужен, чтобы после перезапуска бот продолжил ждать (_resume_unfinished)
        _set_status(invoice_id, status="in_progress", pup_retry_until=deadline, plan=rec.get("plan") or ["?"],
                    qty=qty, paid_usd=paid_usd, paid_kind=paid_kind)
        oos_notice(err)
        if _pup_sleep(invoice_id, _pup_wait(started)):
            return _pup_stopped(invoice_id, title)
        fresh = True
    if not item:
        _set_status(invoice_id, status="manual", error=err[:300])
        _notify(f"❗ Заказ {invoice_id}: {title} — {err}. Выдайте вручную.")
        return
    sku = str(item.get("sku"))
    cost = float(item.get("price") or 0) * qty
    label = f"«{item.get('name')}» ×{qty}" if qty > 1 else f"«{item.get('name')}»"
    margin = margin_of(cost)
    if not resume:
        _set_status(invoice_id, status="new", plan=[sku], sku=sku, qty=qty, paid_usd=paid_usd, paid_kind=paid_kind,
                    pup_label=label)
    share = float(product.get("max_cost_share", 1.0))
    if paid_usd and cost > paid_usd * share:
        _set_status(invoice_id, status="manual", error="себестоимость выше оплаты")
        _notify(f"❗ Заказ {invoice_id}: {title} — {label} стоит ${cost:.2f} в PacketUP, а наша {paid_kind} "
                f"≈ {paid_usd:.2f} USDT. Не покупаю (был бы минус), выдайте вручную.")
        return
    if dry:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id}: {title}.\nКупил бы в PacketUP HUB: {label} (sku {sku}) = ${cost:.2f}"
                f"{margin}\nКлюч с инструкцией отправил бы покупателю в чат. Ничего не куплено (тестовый режим).")
        return

    if resume:
        attempt = int(resume.get("pup_attempt") or 1) + (1 if resume.get("pup_attempt_final") else 0)
    else:
        attempt = _pup_next_attempt(rec)
    while True:
        # номер попытки записан ДО заказа: после перезапуска — тот же ключ идемпотентности, без дубля
        _set_status(invoice_id, status="in_progress", buy_started=True, pup_attempt=attempt, pup_attempt_final=False,
                    pup_retry_until=deadline)
        idem = _pup_idem(invoice_id, attempt)
        order, err = None, "нет ответа"
        for net_try in range(NET_RETRIES):
            try:
                order = packetup.create_order(sku, idem, quantity=qty)
                break
            except packetup.PacketUpError as e:
                err = f"{e.code} {e.message}"
                if e.code != "NETWORK" and (e.status or 0) < 500:
                    if "balance" in str(e.code).lower() or "fund" in str(e.code).lower():
                        _notify("💸 На балансе PacketUP HUB не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    break
                time.sleep(min(5 * 2 ** net_try, 120))
        if order is None:
            # отказ «нет в наличии» прямо при создании заказа — тоже повторяем
            if PUP_RETRY_RE.search(err) and time.time() + _pup_wait(started) <= deadline:
                _set_status(invoice_id, pup_attempt_final=True)
                oos_notice(f"PacketUP не принял заказ ({err[:80]})")
                if _pup_sleep(invoice_id, _pup_wait(started)):
                    return _pup_stopped(invoice_id, title)
                attempt += 1
                continue
            _set_status(invoice_id, status="manual", error=err[:300])
            _notify(f"❗ Заказ {invoice_id}: {title} — PacketUP HUB не принял заказ: {err}. Выдайте вручную.")
            return
        order_id = order.get("id") or order.get("order_id")
        last = {"data": order}

        def status_now():
            data = packetup.get_order(order_id) or {}
            last["data"] = data
            return data.get("status")

        status = str(order.get("status") or "").upper()
        if status not in PUP_FINAL:
            status = _poll(status_now, PUP_FINAL, label=f"Заказ {invoice_id}")
        else:
            try:
                status_now()
            except Exception:
                pass
        data = last["data"] or {}
        order_no = data.get("number") or order_id
        codes = [str(it.get("code") or it.get("pin") or it.get("claim_url"))
                 for it in data.get("items") or []
                 if str(it.get("status") or "").lower() == "delivered" and (it.get("code") or it.get("pin") or it.get("claim_url"))]
        if codes:
            break
        reasons = ", ".join(str(it.get("failure_reason")) for it in data.get("items") or [] if it.get("failure_reason"))
        if status == "TIMEOUT":
            _set_status(invoice_id, status="manual", error=f"PacketUP {order_id}: нет итога")
            _notify(f"❗ Заказ {invoice_id}: {title} — PacketUP HUB, заказ {order_no} так и не завершился. "
                    f"Проверьте его в кабинете PacketUP и выдайте вручную.")
            return
        _set_status(invoice_id, pup_attempt_final=True)
        retry = status == "FAILED" and PUP_RETRY_RE.search(reasons or str(data.get("failure_reason") or ""))
        if retry and time.time() + _pup_wait(started) <= deadline:
            oos_notice(f"у PacketUP нет в наличии (заказ {order_no}: {reasons or status})")
            if _pup_sleep(invoice_id, _pup_wait(started)):
                return _pup_stopped(invoice_id, title)
            attempt += 1
            continue
        tried = (f" Пробовал {attempt} раз за {max(1, int((time.time() - started) // 60))} мин — так и не появилось."
                 if attempt > 1 and retry else "")
        _set_status(invoice_id, status="manual", error=f"PacketUP {order_id}: {status}")
        _notify(f"❗ Заказ {invoice_id}: {title} — PacketUP HUB, заказ {order_no}: статус {status}"
                + (f" ({reasons})" if reasons else "") + f", ключ не получен.{tried} Деньги за невыданное PacketUP "
                f"возвращает. Выдайте вручную (или позже повторите /crew {invoice_id}).")
        return

    # ключи записаны до отправки: если чат GGSel не примет сообщение, повтор дошлёт их же, а не купит новые
    _set_status(invoice_id, pup_codes=codes, pup_order_no=order_no, pup_codes_sent=False)
    try:
        unit_price = float(item.get("price"))
    except (TypeError, ValueError):
        unit_price = None
    _cost_add(invoice_id, "pup", unit_price * len(codes) if unit_price is not None else None, "PacketUP")
    _pup_send(invoice_id, product, codes, qty, label, order_no, margin, attempt)

# ---------------------------------------------------------------- ByPrice (bypriceactivate.pro) — ключи Crew

BPA_FINAL = {"DONE"} | byprice.FAILED


def _bpa_pick(product, qty, fresh=False):
    """Товар ByPrice для карточки: bpa_product_key или слова bpa_match. -> (товар, ошибка)."""
    try:
        items = byprice.products(fresh=fresh)
    except byprice.ByPriceError as e:
        key = product.get("bpa_product_key")
        if not key:
            raise
        # список товаров не отдают («Stock is updating») — товар известен по ключу: берём его карточку,
        # а если и она недоступна — покупаем без проверки наличия (нет товара — ByPrice откажет, возьмём у PacketUP)
        try:
            one = byprice.product(key)
        except byprice.ByPriceError:
            one = {}
        if one.get("product_key"):
            items = [one]
        else:
            return {"product_key": key, "display_name": product.get("bpa_name") or key, "price_micro_usdt": None,
                    "availability": None, "_unchecked": True}, None
    if product.get("bpa_product_key"):
        found = [it for it in items if str(it.get("product_key")) == str(product["bpa_product_key"])]
    else:
        ex = re.compile(product["bpa_exclude"], re.I) if product.get("bpa_exclude") else None
        found = []
        for it in items:
            text = f"{it.get('display_name') or ''} {it.get('product_key') or ''}".lower()
            if all(any(v in text for v in w.lower().split("|")) for w in product.get("bpa_match") or []) \
                    and not (ex and ex.search(text)):
                found.append(it)
    found = [it for it in found if it.get("active") is not False]
    if not found:
        return None, "подходящего товара нет в ByPrice"
    names = sorted({str(it.get("display_name") or it.get("product_key")) for it in found})
    if len(names) > 1:
        return None, "в ByPrice подходит несколько товаров, не угадываю: " + "; ".join(names)[:300]
    avail = [it for it in found if byprice.available(it, qty)]
    if not avail:
        return None, f"«{names[0]}» нет в наличии в ByPrice"
    return min(avail, key=lambda it: byprice.price(it) or 1e9), None


def _bpa_try(invoice_id, product, qty, paid_usd, paid_kind, dry, resume):
    """Купить ключи в ByPrice и отправить покупателю. -> True, если заказ решён здесь (выдан, тест или ручная
    выдача); False — ByPrice не подошёл, покупаем у PacketUP HUB."""
    title = product.get("title", "Товар")
    rec = _get_record(invoice_id) or {}
    if rec.get("bpa_failed"):
        return False
    public_id = rec.get("bpa_order")
    if not rec.get("bpa_started"):
        try:
            item, err = _bpa_pick(product, qty)
        except byprice.ByPriceError as e:
            item, err = None, f"ByPrice не ответил ({e.code} {e.message[:100]})"
        if not item:
            if not dry:
                _notify(f"ℹ️ Заказ {invoice_id}: {title} — {err}. Беру ключ у PacketUP HUB.")
            return False
        unit = byprice.price(item)          # None — цену узнаем из ответа на заказ
        cost = (unit or 0) * qty
        name = item.get("display_name") or item.get("product_key")
        label = f"«{name}» ×{qty}" if qty > 1 else f"«{name}»"
        share = float(product.get("max_cost_share", 1.0))
        if unit is not None and paid_usd and cost > paid_usd * share:
            _notify(f"ℹ️ Заказ {invoice_id}: {title} — в ByPrice {label} стоит {cost:.2f} USDT, а наша {paid_kind} "
                    f"≈ {paid_usd:.2f} USDT. Пробую PacketUP HUB.")
            return False
        if dry:
            _set_status(invoice_id, status="dry_run")
            _notify(f"🧪 Тест. Заказ {invoice_id}: {title}.\nКупил бы в ByPrice: {label} = {cost:.2f} USDT"
                    + (f"\nНаша {paid_kind} ≈ {paid_usd:.2f} USDT, прибыль ≈ {paid_usd - cost:.2f} USDT" if paid_usd else "")
                    + "\nКлюч с инструкцией отправил бы покупателю в чат. Ничего не куплено (тестовый режим).")
            return True
        # всё про покупку записано ДО заказа: после перезапуска — тот же Idempotency-Key, без второй покупки
        _set_status(invoice_id, status="in_progress", bpa_started=True, bpa_key=item.get("product_key"),
                    bpa_unit=unit, bpa_label=label, pup_label=label, qty=qty, plan=[str(item.get("product_key"))],
                    paid_usd=paid_usd, paid_kind=paid_kind, key_supplier="ByPrice")
        rec = _get_record(invoice_id) or {}
    key, unit, label = rec.get("bpa_key"), rec.get("bpa_unit"), rec.get("bpa_label") or title
    qty = int(rec.get("qty") or qty)
    if not public_id:
        order, err = None, None
        for net_try in range(NET_RETRIES):
            try:
                order = byprice.create_order(key, qty, f"ggsel-{_ik(invoice_id)}-bpa")
                break
            except byprice.ByPriceError as e:
                err = e
                if e.code != "NETWORK" and 0 < (e.status or 0) < 500:
                    break
                time.sleep(min(5 * 2 ** net_try, 60))
        if order is None:
            refused = err is not None and (0 < (err.status or 0) < 500 or str(err.code).upper() == "SERVICE_UNAVAILABLE"
                                           or "stock is updating" in str(err.message).lower())
            if refused:
                # ByPrice отказал (баланс, наличие…) — денег не списал, покупаем у PacketUP
                _set_status(invoice_id, bpa_failed=f"{err.code} {err.message}"[:200], key_supplier="PacketUP HUB")
                if re.search(r"balance|fund|wallet|баланс|insufficient|purchasing", f"{err.code} {err.message}", re.I):
                    _notify("💸 На балансе ByPrice не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                _notify(f"ℹ️ Заказ {invoice_id}: {title} — ByPrice не принял заказ ({err.code} {err.message[:120]}). "
                        f"Беру ключ у PacketUP HUB.")
                return False
            _set_status(invoice_id, status="manual", error=f"ByPrice: нет ответа на заказ ({err})"[:300])
            _notify(f"❗ Заказ {invoice_id}: {title} — ByPrice не ответил на покупку ключа ({_hide(err)[:120]}). "
                    f"Проверьте заказы в кабинете ByPrice. Повтор /crew {invoice_id} безопасен: тот же заказ, "
                    f"второй раз не купит.")
            return True
        public_id = order.get("public_id")
        if unit is None:     # покупали без списка товаров — цена из самого заказа
            unit = next((byprice.micro(it.get("unit_price_micro")) for it in order.get("items") or []
                         if it.get("unit_price_micro") is not None), None)
        _set_status(invoice_id, bpa_order=public_id, bpa_unit=unit)
    last = {"codes": [], "links": [], "status": ""}

    def status_now():
        data = byprice.get_order(public_id) or {}
        last["status"] = str(data.get("status") or "").upper()
        ds = data.get("deliveries") or []
        if len([d for d in ds if d.get("code")]) < qty:
            ds = byprice.deliveries(public_id)
        good = [d for d in ds if d.get("code")]
        last["codes"] = [str(d["code"]).strip() for d in good]
        last["links"] = [str(d.get("activation_url") or "") for d in good]
        if len(last["codes"]) >= qty:
            return "DONE"
        return last["status"]

    status = _poll(status_now, BPA_FINAL, label=f"Заказ {invoice_id}")
    if status != "DONE" and last["codes"] and status in byprice.FAILED | {"TIMEOUT"}:
        status = "DONE"          # часть ключей выдана — отправляем их, остальное ByPrice вернёт
    if status == "DONE":
        codes = last["codes"]
        _set_status(invoice_id, pup_codes=codes, pup_order_no=f"{public_id}", pup_codes_sent=False,
                    key_supplier="ByPrice", bpa_links=last["links"])
        _cost_add(invoice_id, "bpa", unit * len(codes) if unit is not None else None, "ByPrice")
        _pup_send(invoice_id, product, codes, qty, label, public_id, "", 1, supplier="ByPrice")
        return True
    if status == "TIMEOUT":
        _set_status(invoice_id, status="manual", error=f"ByPrice {public_id}: нет итога")
        _notify(f"❗ Заказ {invoice_id}: {title} — ByPrice, заказ {public_id} так и не выдал ключ. Проверьте его "
                f"в кабинете ByPrice. Когда ключ появится, /crew {invoice_id} дошлёт его покупателю (новый не купит).")
        return True
    # заказ ByPrice не выполнен (деньги за невыданное возвращаются) — покупаем у PacketUP
    _set_status(invoice_id, bpa_failed=f"заказ {public_id}: {status}", key_supplier="PacketUP HUB")
    _notify(f"ℹ️ Заказ {invoice_id}: {title} — ByPrice, заказ {public_id}: статус {status}, ключ не выдан. "
            f"Беру ключ у PacketUP HUB.")
    return False


def _bpa_startup_line():
    try:
        line = byprice.status_line()
    except Exception as e:
        return f"⚠️ ByPrice: {_hide(e)[:120]}"
    if not line or line.startswith("⚠️"):
        return line
    for key, product in (_config or {}).get("ggsel_products", {}).items():
        if key.startswith("_") or not (product.get("bpa_match") or product.get("bpa_product_key")):
            continue
        try:
            item, err = _bpa_pick(product, 1, fresh=True)
        except Exception as e:
            item, err = None, f"каталог не получен ({_hide(e)[:100]})"
        if item and item.get("_unchecked"):
            line += (f"\n• {product.get('title', key)}: список товаров ByPrice недоступен, покупаю по ключу "
                     f"«{item.get('product_key')}» без проверки наличия — ByPrice основной, PacketUP запасной")
        elif item:
            stock = (f", в наличии {item.get('available_quantity')}" if item.get("availability") == "in_stock"
                     else f", {item.get('availability')}")
            line += (f"\n• {product.get('title', key)}: «{item.get('display_name')}» "
                     f"{(byprice.price(item) or 0):.2f} USDT{stock} — ByPrice основной, PacketUP запасной")
        else:
            line += f"\n❗ {product.get('title', key)}: {err} — ключи пока берутся у PacketUP HUB"
            if "не получен" in err and not _bpa_recheck["on"]:
                _bpa_recheck["on"] = True
                threading.Thread(target=_bpa_recheck_loop, args=(key, product), name="bpa-recheck", daemon=True).start()
    return line


_bpa_recheck = {"on": False}


def _bpa_recheck_loop(key, product, every=180, total=3600):
    """Каталог ByPrice при запуске не получен (склад обновлялся) — проверять раз в 3 мин до часа и сообщить итог."""
    end = time.time() + total
    err = ""
    try:
        while time.time() < end:
            time.sleep(every)
            try:
                item, err = _bpa_pick(product, 1, fresh=True)
            except Exception as e:
                item, err = None, f"каталог не получен ({_hide(e)[:100]})"
            if item:
                _notify(f"✅ ByPrice снова отвечает. {product.get('title', key)}: «{item.get('display_name')}» "
                        f"{(byprice.price(item) or 0):.2f} USDT — ключи Crew теперь берутся в ByPrice "
                        f"(PacketUP — запасной).")
                return
            if "не получен" not in err:
                break
        _notify(f"⚠️ ByPrice за час так и не отдал список товаров ({err[:150]}). Ключи Crew берутся у PacketUP HUB. "
                f"Проверить вручную: /bpa crew")
    finally:
        _bpa_recheck["on"] = False


CREW_CARD = "105391677"   # карточка с настройками набора Fortnite Crew (товар PacketUP, текст инструкции)
# В-баксы пишут как угодно: V-БАКСЫ (латинская V + кириллица), В-баксы, V-Bucks, vbucks, вбаксы, «Баксы Фортнайт»…
_CREW_TITLE_RE = re.compile(r"fortnite|фортнайт|fortnait|crew|отряд|\bкрю\b|[vв][\s\-]*(?:bucks?|бакс|baks)|\bбакс", re.I)
_crew_hinted = set()


def crew_hint(invoice_id, name):
    """Заказ с карточки, которой нет в настройках, но по названию похоже на Fortnite — подсказать /crew."""
    inv = str(invoice_id)
    if inv in _crew_hinted or not _CREW_TITLE_RE.search(str(name or "")):
        return
    _crew_hinted.add(inv)
    if CREW_CARD not in (_config or {}).get("ggsel_products", {}):
        return
    _notify(f"🎮 Заказ {inv}: «{str(name)[:80]}» — эту карточку бот сам не выдаёт.\n"
            f"Если покупателю нужен набор Fortnite Crew, выдать ключ с инструкцией: /crew {inv}")


def crew_stop(invoice_id):
    """/crew НОМЕР стоп — прекратить повторные попытки купить ключ (например, выдали вручную)."""
    inv = str(invoice_id)
    rec = _get_record(inv) or {}
    if rec.get("status") not in ("new", "in_progress"):
        return f"По заказу {inv} бот сейчас ничего не покупает."
    _set_status(inv, pup_stop=True)
    return f"⏹ Заказ {inv}: остановлю повторы — новых покупок по нему не будет (текущую попытку бот доведёт до итога)."


def crew_manual(invoice_id, info, qty=None, force=False):
    """
    Команда /crew <номер> [кол-во]: купить ключ Fortnite Crew в PacketUP HUB и отправить покупателю инструкцию —
    для заказа с любой карточки, в том числе той, что бот не знает. Ответ сразу, итог — обычным отчётом в группу.
    """
    inv = str(invoice_id)
    if _config is None:
        load_config()
    rec = _get_record(inv) or {}
    if (rec.get("epic_keys") or rec.get("epic_public_id")) and not force:
        return (f"Заказ {inv}: ключи по нему уже куплены ({', '.join(_mask(c) for c in rec.get('epic_keys') or [])}) "
                f"и шли на активацию через чат (статус {rec.get('status')}). Новый ключ не покупаю. "
                f"Повторный вход покупателя: /crewlogin {inv}. Если точно нужен ещё ключ: /crew {inv} !")
    product = (_config or {}).get("ggsel_products", {}).get(CREW_CARD)
    if not product or product.get("kind") != "packetup_code":
        return f"Нет настроек набора Fortnite Crew (карточка {CREW_CARD} в products.json)."
    if not packetup.configured():
        return "PacketUP HUB не подключён — в Railway нет " + ", ".join(packetup.missing())
    if not info:
        return f"Заказ {inv} не найден на GGSel (или GGSel не ответил) — проверьте номер."
    # в подробностях заказа вместо названия бывает код — смотрим ещё название карточки
    names = [str(info.get("name") or "")]
    fn = _hooks.get("product_data")
    if info.get("item_id") and fn:
        try:
            names.append(str((fn(info["item_id"]) or {}).get("name") or ""))
        except Exception:
            pass
    names = [n for n in names if n.strip()]
    name = next((n for n in names if _CREW_TITLE_RE.search(n)), names[-1] if names else "")
    rec = _get_record(inv) or {}
    if rec.get("status") == "done":
        return f"Заказ {inv} уже выдан ботом — повторно не покупаю."
    if rec.get("status") in ("new", "in_progress"):
        return f"Заказ {inv} уже в работе — дождитесь результата."
    if rec.get("config_key") and rec.get("config_key") != CREW_CARD and not force:
        return (f"Заказ {inv} бот выдавал как другой товар ({rec.get('config_key')}). "
                f"Если точно нужен ключ Crew: /crew {inv} !")
    if name and not _CREW_TITLE_RE.search(name) and not force:
        return f"Заказ {inv} — «{name[:80]}», не похоже на Fortnite. Если точно нужен ключ Crew: /crew {inv} !"
    try:
        cnt = int(float(info.get("cnt_goods") or 1))
    except (TypeError, ValueError):
        cnt = 1
    max_qty = int(product.get("max_qty", 5))
    if qty is None:
        qty = cnt if 1 <= cnt <= max_qty else 1
    if not 1 <= int(qty) <= max_qty:
        return f"Количество ключей — от 1 до {max_qty}."
    info = dict(info)
    info["cnt_goods"] = int(qty)
    info["_product_name"] = name
    # исход прошлой попытки запоминаем до сброса ошибки: отклонённый заказ PacketUP тем же ключом не повторяем
    prev = int(rec.get("pup_attempt") or (1 if rec.get("buy_started") else 0))
    final = bool(rec.get("pup_attempt_final")
                 or re.search(r"PacketUP \S+: (FAILED|PARTIAL|COMPLETED)", str(rec.get("error") or "")))
    _set_status(inv, status="new", product_id=str(info.get("item_id") or rec.get("product_id") or ""),
                config_key=CREW_CARD, manual_crew=True, error=None, pup_stop=False, pup_oos_noticed=False,
                pup_retry_until=None, pup_attempt=prev or None, pup_attempt_final=final, **_payout_from(info))
    threading.Thread(target=_deliver_safe, args=(inv, product, info), daemon=True).start()
    many = f"{qty} ключа" if 2 <= int(qty) <= 4 else (f"{qty} ключей" if int(qty) > 4 else "ключ")
    dry = " (🧪 тестовый режим — только покажу, что купил бы)" if _mix_dry(product) else ""
    return f"⏳ Заказ {inv}: покупаю {many} Fortnite Crew в PacketUP и отправлю покупателю инструкцию{dry}. Итог пришлю сюда."


MSG_ACTIVATED = (
    "✅ {title} зачислен на ваш аккаунт Epic Games{nick}!\n\n"
    "Если всё в порядке — пожалуйста, подтвердите заказ и оставьте отзыв ⭐ Это очень помогает нам 🙏\n\n"
    "@@PROMO@@\n\n"
    "Приятной игры! 💙"
)
ACT_CHECK_EVERY = 150       # сек между проверками одного заказа на сайте активации
ACT_MAX_DAYS = 7


BPA_REDEEMED = {"REDEEMED", "USED", "ACTIVATED", "CONSUMED", "APPLIED", "ACTIVATION_COMPLETED"}


def _bpa_key_results(rec, keys):
    """Статус ключей ByPrice: «Проверка кода» на адресе активации из ссылки ByPrice (и на основном сайте),
    плюс статус выдачи в Store API (redeemed/used — ключ активирован)."""
    import bypriceactivate
    from urllib.parse import urlparse
    hosts = []
    for link in rec.get("bpa_links") or []:
        u = urlparse(str(link or ""))
        if u.netloc.endswith("bypriceactivate.pro"):
            hosts.append(f"{u.scheme or 'https'}://{u.netloc}")
    hosts = list(dict.fromkeys(hosts + [bypriceactivate.BASE]))
    api_done = set()
    try:
        for d in byprice.deliveries(rec.get("bpa_order")) if rec.get("bpa_order") else []:
            if str(d.get("status") or "").upper() in BPA_REDEEMED:
                api_done.add(str(d.get("code") or "").strip())
    except Exception:
        pass
    out = []
    for k in keys:
        if k in api_done:
            out.append({"ok": True, "done": True, "status": "API ByPrice: активирован"})
            continue
        res = None
        for h in hosts:
            res = bypriceactivate.check_key(k, base=h)
            if res.get("ok") and (res.get("done") or res.get("key_found") or res.get("status")):
                break
        out.append(res or {"ok": False, "error": "нет ответа"})
    return out


def _activation_watch_once():
    """Выданные ключи (Fortnite Crew): как только сайт активации пишет «начислено» — сообщение покупателю."""
    import bypriceactivate
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        keys = rec.get("watch_keys")
        if not keys or rec.get("activated"):
            continue
        if time.time() - float(rec.get("watch_since") or 0) > ACT_MAX_DAYS * 86400:
            _set_status(inv, watch_keys=None)
            continue
        if time.time() - float(rec.get("watch_last") or 0) < ACT_CHECK_EVERY:
            continue
        _set_status(inv, watch_last=time.time())
        if rec.get("key_supplier") == "ByPrice":
            results = _bpa_key_results(rec, keys)
        else:
            results = [bypriceactivate.check_key(k) for k in keys]
        bad = next((r for r in results if not r.get("ok")), None)
        if bad:
            fails = int(rec.get("watch_fails") or 0) + 1
            _set_status(inv, watch_fails=fails)
            if fails == 10:
                _notify(f"⚠️ Заказ {inv}: не получается проверить статус ключа на bypriceactivate.pro "
                        f"({bad.get('error')}). Сообщение «зачислено» покупателю само не придёт.")
            continue
        if rec.get("watch_fails"):
            _set_status(inv, watch_fails=0)
        if not all(r.get("done") for r in results):
            continue
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
        nick = next((r.get("nick") for r in results if r.get("nick")), None)
        title = product.get("activated_title") or product.get("title", "Заказ")
        # покупателю не пишем: просьба подтвердить заказ уже есть в инструкции, лишний раз не беспокоим
        _set_status(inv, activated=True, watch_keys=None, activated_at=time.time())
        _notify(f"🎮 Заказ {inv}: покупатель активировал ключ — {title} зачислен"
                + (f" (ник {nick})" if nick else "") + ".")


def _pup_startup_report():
    lines = []
    for key, product in _config.get("ggsel_products", {}).items():
        if key.startswith("_") or product.get("kind") != "fortnite_keys":
            continue
        mode = "🧪 тест" if _mix_dry(product) else "🟢 боевой"
        try:
            cat = _fnk_catalog() if byprice.configured() else {}
            what = ", ".join(f"{k} (${byprice.price(v):.2f})" for k, v in sorted(cat.items())) or "ключей нет"
        except Exception as e:
            what = f"каталог не получен ({_hide(e)[:80]})"
        lines.append(f"🎮 {product.get('title', key)} (карточка {key}): {mode}; только «без входа», ключи ByPrice: {what}; "
                     f"активация через чат: {'включена' if _epic_chat_on(product) else 'выключена'}")
    for key, product in _config.get("ggsel_products", {}).items():
        if key.startswith("_") or product.get("kind") != "packetup_code":
            continue
        mode = "🧪 тест" if _mix_dry(product) else "🟢 боевой"
        if not packetup.configured():
            lines.append(f"📦 {product.get('title', key)} (карточка {key}): {mode}; PacketUP HUB не подключён — "
                         f"в Railway (сервис nexorium-orders-bot) нет {', '.join(packetup.missing())}")
            continue
        try:
            item, err = _pup_pick(product)
            what = f"«{item.get('name')}» ${item.get('price')} (sku {item.get('sku')})" if item else err
        except Exception as e:
            what = f"каталог не получен ({_hide(e)[:100]})"
        lines.append(f"📦 {product.get('title', key)} (карточка {key}): {mode}; PacketUP: {what}")
        lines.append("   💬 активация через чат (код Epic): " + ("включена" if _epic_chat_on(product) else
                     "выключена — покупатель получает ключ с инструкцией"))
    if any((p.get("bpa_match") or p.get("bpa_product_key")) for k, p in _config.get("ggsel_products", {}).items()
           if not k.startswith("_")):
        if byprice.configured():
            lines.append(_bpa_startup_line() or "")
        else:
            lines.append("⚠️ ByPrice: API-токен не найден — в Railway нет BPA_API_KEY (значение stk_…), "
                         "ключи Crew берутся у PacketUP HUB")
    return "\n".join(x for x in lines if x) or None


def _voucher_startup_report():
    names = [v.get("title", k) for k, v in _config.get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "epinby_voucher"]
    if not names:
        return None
    lines = []
    keys = [k for k, v in _config["ggsel_products"].items()
            if not k.startswith("_") and v.get("kind") == "epinby_voucher"]
    if any(k.isdigit() for k in keys):
        keys = [k for k in keys if k.isdigit()]   # запасные настройки «по названию» не показываем
    for key in keys:
        product = _resolve_unit(_config["ggsel_products"][key], key)
        mode = "🧪 тест" if _mix_dry(product) else "🟢 боевой"
        if product.get("_unit_name"):
            mode += f", номиналы в {product['_unit_name']}"
        try:
            by_value = _voucher_catalog(product)
            have = ", ".join(f"{v} (${float(its[0].get('price') or 0):.2f})" for v, its in sorted(by_value.items()))
            pup_line = None
            if product.get("pup_codes"):
                pup_by, pup_err = _pup_voucher_catalog_safe(product)
                pup_have = ", ".join(f"{v} (${float(its[0].get('price') or 0):.2f})" for v, its in sorted(pup_by.items()))
                pup_line = ("   📦 основной PacketUP HUB: "
                            + (f"каталог не получен ({pup_err})" if pup_err else
                               "не подключён (нет ключа)" if not packetup.configured() else
                               pup_have or "подходящих кодов нет"))
                merged = dict(pup_by)
                for v, its in by_value.items():
                    merged.setdefault(v, its)
                by_value = merged
            lines.append(f"🎟 {product.get('title', key)}{' (карточка ' + key + ')' if key.isdigit() else ''}: "
                         f"{mode}; коды в EpinBy: {have or 'нет в наличии'}")
            if pup_line:
                lines.append(pup_line)
            if product.get("g2_codes"):
                g2_by, g2_err = _g2_voucher_catalog_safe(product)
                if g2_err:
                    lines.append(f"   ↪️ запасной G2Bulk: каталог не получен ({g2_err})")
                elif not g2bulk.KEY:
                    lines.append("   ↪️ запасной G2Bulk: нет G2BULK_API_KEY — запасной поставщик не работает")
                else:
                    g2_have = ", ".join(f"{v} (${float(its[0].get('price') or 0):.2f})" for v, its in sorted(g2_by.items()))
                    lines.append(f"   ↪️ запасной G2Bulk: {g2_have or 'подходящих кодов нет'}")
                for v, its in g2_by.items():
                    by_value.setdefault(v, its)
            if key.isdigit():
                lines.append(voucher_card_check(key, product, by_value))
        except Exception as e:
            lines.append(f"🎟 {product.get('title', key)}: {mode}; каталог не получен ({_hide(e)[:80]})")
    try:
        line = stock_line()
        if line:
            lines.append(line)
    except Exception:
        pass
    return "\n".join(lines)


_card_values_cache = {}
_card_data_cache = {}


def _card_data(card_id):
    """Описание карточки GGSel (варианты опций) через API продавца, кэш 10 мин; если GGSel не ответил — последнее известное."""
    hit = _card_data_cache.get(str(card_id))
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    fn = _hooks.get("product_data")
    try:
        data = fn(card_id) if fn else None
    except Exception:
        data = None
    if data:
        _card_data_cache[str(card_id)] = (time.time(), data)
        return data
    return hit[1] if hit else None


def _loss_first(product):
    """Во сколько раз код/товар первой позиции карточки может быть дороже оплаты (первая позиция продаётся в минус
    намеренно). Карточка: loss_ok_min_variant; иначе общее loss_ok_first_position в products.json; 0 — запрещено."""
    v = product.get("loss_ok_min_variant")
    if v is None:
        v = (_config or {}).get("loss_ok_first_position")
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _norm_variant(text):
    return re.sub(r"[\s💎]+", "", _strip_price_mod(text).lower())


def _is_first_variant(card_id, option_keyword, text):
    """Выбран ли в заказе первый вариант опции карточки (первая позиция — в минус намеренно)."""
    data = _card_data(card_id) if str(card_id or "").isdigit() else None
    for opt in (data or {}).get("options") or []:
        label = str(opt.get("label") or opt.get("name") or "")
        if not _option_name_match(label, option_keyword):
            continue
        vis = [v for v in opt.get("variants") or [] if str(v.get("visible", 1)) != "0"]
        if len(vis) >= 2:
            first = _norm_variant(vis[0].get("text") or vis[0].get("value") or "")
            return bool(first) and first == _norm_variant(text)
    return False


def _resolve_unit(product, card_id):
    """Единицы номинала по вариантам карточки (unit_options): «800 Robux» — Robux, «$10» — доллары.
    -> копия настроек с нужными amount_regex / voucher_regex / unit."""
    opts = product.get("unit_options")
    if not opts:
        return product
    texts = []
    data = _card_data(card_id) if str(card_id or "").isdigit() else None
    for opt in (data or {}).get("options") or []:
        texts += [str(v.get("text") or v.get("value") or "") for v in opt.get("variants") or []]
    blob = " ".join(_strip_price_mod(t) for t in texts)
    pick = next((o for o in opts if blob and re.search(o["detect"], blob, re.I)), opts[0])
    out = dict(product)
    out.update(amount_regex=pick["regex"], voucher_regex=pick["regex"], unit=pick["unit"], _unit_name=pick["unit"],
               _unit_detect=pick["detect"])
    return out


def _card_values(card_id, product):
    """Номиналы вариантов карточки GGSel (через API продавца, кэш 10 мин). -> отсортированный список."""
    hit = _card_values_cache.get(str(card_id))
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    data = _card_data(card_id)
    values = set()
    for opt in (data or {}).get("options") or []:
        label = str(opt.get("label") or opt.get("name") or "")
        is_amount = _option_name_match(label, product.get("amount_option", ""))
        for v in opt.get("variants") or []:
            if str(v.get("visible", 1)) == "0":
                continue
            text = _strip_price_mod(v.get("text") or v.get("value") or "")
            n = _rx_int(_amount_rx(product).search(text)) or (_plain_amount(text) if is_amount else None)
            if n:
                values.add(n)
    values = sorted(values)
    if values:
        _card_values_cache[str(card_id)] = (time.time(), values)
    elif hit:
        return hit[1]   # GGSel не ответил — последние известные номиналы карточки
    return values


def _card_min_value(card_id, product):
    values = _card_values(card_id, product)
    return values[0] if values else None


def voucher_card_check(card_id, product, by_value=None):
    product = _resolve_unit(product, card_id)
    """Каждый вариант номинала в карточке GGSel -> найдётся ли код в EpinBy и почём."""
    fn = _hooks.get("product_data")
    data = fn(card_id) if fn else None
    if not data:
        return f"   ⚠️ карточку {card_id} не удалось прочитать через API GGSel"
    by_value = by_value if by_value is not None else _voucher_catalog(product)
    rows = []
    for opt in data.get("options") or []:
        label = str(opt.get("label") or opt.get("name") or "")
        variants = [v for v in opt.get("variants") or [] if str(v.get("visible", 1)) != "0"]
        if not variants:
            continue
        is_amount = _option_name_match(label, product.get("amount_option", ""))
        for v in variants:
            text = _strip_price_mod(v.get("text") or v.get("value") or "")
            n = _rx_int(_amount_rx(product).search(text)) or (_plain_amount(text) if is_amount else None)
            if not n:
                continue
            plan = _voucher_plan(n, by_value, int(product.get("max_codes", 5)), **_plan_opts(product))
            if plan:
                cost = sum(float(by_value[x][0].get("price") or 0) for x in plan)
                parts = f" ({' + '.join(map(str, plan))})" if len(plan) > 1 else ""
                srcs = {by_value[x][0].get("_src") for x in plan}
                g2 = (" G2Bulk" if "g2" in srcs else "") + (" EpinBy" if product.get("pup_codes") and None in srcs else "")
                rows.append(f"✅ {n}{parts} ${cost:.2f}{g2}")
            else:
                rows.append(f"❌ {n} — нет в EpinBy" + (" и G2Bulk" if product.get("g2_codes") else ""))
    if not rows:
        return (f"   ⚠️ в карточке {card_id} не нашёл вариантов с номиналом "
                f"(опции: {[str(o.get('label') or o.get('name')) for o in data.get('options') or []]})")
    per_line = ""
    if product.get("cheapest_combo") and by_value:
        per = {v: float(its[0].get("price") or 0) / v * 1000 for v, its in by_value.items() if v}
        best = min(per.values()) if per else 0
        per_line = (f"\n   Закупка за 1000 {product.get('unit', '')} (★ — выгоднее всего): " + ", ".join(
            f"{v} — ${p:.2f}{' G2Bulk' if by_value[v][0].get('_src') == 'g2' else ''}{' ★' if p <= best + 1e-9 else ''}"
            for v, p in sorted(per.items())))
    loss = ""
    if _loss_first(product):
        low = _card_min_value(card_id, product)
        if low:
            loss = f"\n   Номинал {low} выдаётся и в минус (до {_loss_first(product):g}× от оплаты)"
    return "   Номиналы карточки: " + ", ".join(rows) + per_line + loss


def _single_startup_report():
    prods = [(k, v) for k, v in (_config or {}).get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "epinby_single"]
    if not prods or not EPINBY_KEY:
        return ""
    lines = []
    for k, v in prods:
        items, err = _single_candidates(v)
        mode = "🧪" if _mix_dry(v) else "🟢"
        if items:
            it = items[0]
            extra = f" (+{len(items) - 1} запасн.)" if len(items) > 1 else ""
            lines.append(f"{mode} {v.get('title', k)} → «{it.get('name')}» [{it.get('category')}], ${float(it.get('price') or 0):.2f}{extra}")
        else:
            lines.append(f"⚠️ {v.get('title', k)}: {err} — заказы пойдут на ручную выдачу")
    seen = set()
    for k, v in prods:
        if not (k.isdigit() and v.get("item_option")):
            continue
        data = _card_data(k)
        for opt in (data or {}).get("options") or []:
            if not _option_name_match(str(opt.get("label") or opt.get("name") or ""), v["item_option"]):
                continue
            texts = tuple(str(x.get("text") or x.get("value") or "") for x in opt.get("variants") or []
                          if str(x.get("visible", 1)) != "0")
            if not texts or texts in seen:
                continue
            seen.add(texts)
            rows = []
            for t in texts:
                key, picked, err = _single_pick(v, t)
                if err:
                    rows.append(f"❌ {_strip_price_mod(t)} — нет настройки, ручная выдача")
                else:
                    q = _single_qty(picked, t)
                    rows.append(f"✅ {_strip_price_mod(t)} → {picked.get('title')}{f' ×{q}' if q > 1 else ''}")
            lines.append(f"Варианты «{opt.get('label') or opt.get('name')}» (карточка {k} и такие же):\n   "
                         + "\n   ".join(rows))
    return "Карточки EpinBy (один товар):\n" + "\n".join(lines)


# ---------------------------------------------------------------- G2Bulk

MSG_BAD_ID_SERVER = (
    "Здравствуйте! Не удалось найти аккаунт с ID {player_id} (сервер {server_id}). "
    "Пожалуйста, проверьте ID и сервер и напишите их в этот чат — менеджер выполнит заказ."
)


def _clean(text):
    """'🔥ПРЕМИУМ 30 ДНЕЙ🔥 (+0.0 RUB)' -> 'премиум 30 дней'. Без смайлов, цены и регистра."""
    text = str(text or "").split("(")[0]
    text = re.sub(r"[^\w\s+]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _parse_number(text):
    """'86 алмазов (+150 RUB)' -> 86, '50+1 ЗОЛОТА' -> 51. Число берётся до скобки с ценой."""
    if not text:
        return None
    # число может быть с пробелом-разделителем тысяч: «10 000», и с бонусом: «50+1»
    num = r"\d{1,3}(?:[ \u00a0]\d{3})+(?!\d)|\d+"
    m = re.search(rf"(?:{num})(?:\s*\+\s*(?:{num}))*", str(text).split("(")[0])
    if not m:
        return None
    return sum(int(re.sub(r"\D", "", x)) for x in re.findall(num, m.group(0)))


def _parse_g2_id(product, text):
    if product.get("id_format") == "raw":
        # ID с буквами и дефисами, например Oxide: 0F-FJW-3N
        value = re.sub(r"\s", "", str(text or "")).strip(".,;:")
        return value.upper() or None
    return parse_player_id(text)


NO_WORDS = ("нет", "не нужен", "не нужно", "без", "no", "none")


def _g2_packs(product):
    """{количество: (название в каталоге, цена)} для товара."""
    return g2bulk.denominations(product["game"], product.get("unit", ""))


def _catalogue_index(game):
    """{очищенное название: название в каталоге}."""
    return {_clean(i.get("name")): str(i.get("name")) for i in g2bulk.catalogue(game)}


def _flat_names(parts):
    for part in parts:
        for n in _alts(part):
            yield n


def _g2_balance_line():
    try:
        bal = g2bulk.balance()
    except Exception as e:
        print("Баланс G2Bulk не получен:", _hide(e)[:150])
        return "\n💰 Баланс G2Bulk: не удалось получить"
    line = f"\n💰 Баланс G2Bulk: ${bal:.2f}"
    if bal < G2_LOW_BALANCE:
        line += f"\n⚠️ Баланс G2Bulk ниже ${G2_LOW_BALANCE:.0f} — пора пополнить!"
    return line


def _g2_startup_report():
    """Проверяет товары G2Bulk при запуске: есть ли игра, нужные поля и пакеты."""
    items = [(k, v) for k, v in _config.get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "g2bulk"]
    if not items:
        return ""
    if not g2bulk.KEY:
        return "⚠️ G2Bulk: не задан G2BULK_API_KEY, товары G2Bulk выдаются вручную."
    mode = "🧪 тест" if G2_DRY_RUN else "🟢 боевой"
    lines = [f"G2Bulk ({mode}):"]
    try:
        lines.append(f"Баланс: ${g2bulk.balance():.2f}")
    except Exception as e:
        lines.append(f"⚠️ Ключ не принят или G2Bulk недоступен: {_hide(e)[:150]}")
    groups = {}
    for gid, p in items:
        if p.get("group"):
            groups.setdefault(p["group"], []).append((gid, p))
    for name, cards in groups.items():
        lines += _g2_group_report(name, cards)
    items = [(gid, p) for gid, p in items if not p.get("group")]
    for gid, p in items:
        title = p.get("title", gid)
        try:
            names = set(_catalogue_index(p["game"]).values())
        except Exception as e:
            lines.append(f"❗ {title}: каталог «{p.get('game')}» не получен: {_hide(e)[:120]}")
            continue
        try:
            need = g2bulk.fields(p["game"])
            if "serverid" in need and not p.get("server_option"):
                lines.append(f"❗ {title}: G2Bulk просит сервер, а в товаре нет поля сервера")
        except Exception:
            pass
        if p.get("mode") == "catalogue":
            text = f"• {title}: товар по названию из каталога ({len(names)} позиций)"
            if p.get("variants"):
                missing = sorted({n for v in p["variants"].values()
                                  for n in _flat_names([v] if isinstance(v, str) else v)
                                  if n not in names})
                text += f"; ❗ нет в каталоге: {', '.join(missing)}" if missing else ""
            lines.append(text)
        else:
            packs = _g2_packs(p)
            if not packs:
                lines.append(f"❗ {title}: в каталоге нет пакетов вида «число {p.get('unit', '')}». "
                             f"Выдача будет ручной.")
                continue
            lines.append(f"• {title}: пакеты {', '.join(str(q) for q in sorted(packs))}")
            alt = {**(p.get("prefer") or {}), **(p.get("fallback") or {})}
            bad = [v for v in alt.values() if v not in names]
            if alt:
                lines.append(f"  запасные/бонусные пакеты: {len(alt) - len(bad)} из {len(alt)}"
                             + (f"; ❗ нет в каталоге: {', '.join(bad)}" if bad else ""))
            for amount in p.get("check_amounts") or []:
                if not g2bulk.split(int(amount), {q: v[1] for q, v in packs.items()}):
                    lines.append(f"  ❗ {amount} нельзя собрать из этих пакетов")
        if p.get("extra_option"):
            lines.append(f"  + доп. товар из поля «{p['extra_option']}»")
    return "\n".join(lines)


def _g2_group_report(name, cards):
    """Отчёт о запуске по игре с несколькими карточками (group): пакеты, товары и поля каждой карточки."""
    game = cards[0][1]["game"]
    try:
        names = set(_catalogue_index(game).values())
        packs = _g2_packs(cards[0][1])
    except Exception as e:
        return [f"❗ {name}: каталог G2Bulk «{game}» не получен: {_hide(e)[:120]}"]
    head = f"• {name} ({len(cards)} карточек): пакеты {', '.join(str(q) for q in sorted(packs)) or 'нет'}"
    items = sorted({p["fixed_item"] for _g, p in cards if p.get("fixed_item")}
                   | {n for _g, p in cards for n in (p.get("named_items") or {}).values()})
    if items:
        head += "; " + ", ".join(f"{i} {'✅' if i in names else '❌'}" for i in items)
    out, prices = [head], {q: v[1] for q, v in packs.items()}
    try:
        if "serverid" in g2bulk.fields(game):
            if any(p.get("server_auto") for _g, p in cards):
                srv = g2bulk.servers(game)
                fu = next((p.get("server_from_uid") for _g, p in cards if p.get("server_from_uid")), None)
                if srv:
                    out.append(f"  сервер — по UID покупателя (G2Bulk ищет игрока на серверах: {', '.join(srv.values())})")
                elif fu:
                    out.append("  сервер — по первой цифре UID: " + ", ".join(f"{d} → {v}" for d, v in sorted(fu.items())))
                else:
                    cands = next((p.get("server_candidates") for _g, p in cards if p.get("server_candidates")), [])
                    notes = g2bulk.fields_info(game)[1]
                    out.append(f"  сервер — по UID покупателя; списка серверов G2Bulk не даёт, пробую: "
                               f"{', '.join(cands) or 'нечего'}" + (f". Подсказка G2Bulk: {notes[:150]}" if notes else ""))
            elif not any(p.get("server_option") for _g, p in cards):
                out.append(f"  ❗ G2Bulk просит сервер, а в карточках {name} нет поля сервера")
    except Exception as e:
        out.append(f"  ⚠️ серверы G2Bulk не получены: {_hide(e)[:100]}")
    for gid, p in cards:
        for problem in _g2_card_problems(gid, p, prices, names):
            out.append(f"  ❗ {p.get('title', gid)} ({gid}): {problem}")
    if len(out) == 1:
        out[0] += " — все карточки ✅"
    return out


def _g2_card_problems(card_id, product, prices, names):
    """Чего не хватит для автовыдачи по карточке GGSel: поля ID, вариантов, пакетов. -> список причин."""
    bad = []
    if product.get("fixed_amount"):
        if product.get("exact_packs") and int(product["fixed_amount"]) not in prices:
            bad.append(f"в G2Bulk нет пакета {product['fixed_amount']}")
        elif not g2bulk.split(int(product["fixed_amount"]), prices):
            bad.append(f"{product['fixed_amount']} нельзя собрать из пакетов G2Bulk")
    if product.get("fixed_item") and product["fixed_item"] not in names:
        bad.append(f"«{product['fixed_item']}» нет в каталоге G2Bulk")
    if not str(card_id).isdigit():
        return bad
    data = _card_data(card_id)
    if not data:
        return bad + ["карточку не удалось прочитать через API GGSel"]
    opts = [(str(o.get("label") or o.get("name") or ""),
             [v for v in o.get("variants") or [] if str(v.get("visible", 1)) != "0"]) for o in data.get("options") or []]
    if not any(_option_name_match(label, product["id_option"]) for label, _v in opts):
        bad.append(f"нет поля для ID игрока (ищу «{product['id_option']}»; поля: "
                   f"{', '.join(label for label, _v in opts) or 'нет'})")
    if product.get("fixed_amount") or product.get("fixed_item"):
        return bad
    item = next(((label, vs) for label, vs in opts if vs and _option_name_match(label, product.get("item_option", ""))),
                None)
    if not item:
        return bad + [f"нет поля с выбором товара (ищу «{product.get('item_option')}»)"]
    for v in item[1]:
        text = _strip_price_mod(v.get("text") or v.get("value") or "")
        named = _g2_named_item(product, text)
        if named:
            if named not in names:
                bad.append(f"вариант «{text}»: «{named}» нет в каталоге G2Bulk")
            continue
        if product.get("exact_packs"):
            nums = _pack_numbers(text)
            if not nums or any(q not in prices for q in nums):
                bad.append(f"вариант «{text}»: нет такого пакета в G2Bulk")
            continue
        n = _parse_number(text)
        if not n or not g2bulk.split(n * int(product.get("multiplier", 1)), prices):
            bad.append(f"вариант «{text}» не собрать из пакетов G2Bulk")
    return bad


class _Manual(Exception):
    """Заказ нельзя выдать автоматически: причина уходит в группу."""


def _g2_plan_amount(product, chosen, info):
    """Режим «количество»: монеты/золото раскладываются на пакеты. -> (план, описание)"""
    if product.get("exact_packs") and product.get("item_option") != "quantity":
        qty = _g2_qty(info)
        if qty > int(product.get("max_qty", 10)):
            raise _Manual(f"количество {qty} — больше обычного, проверьте заказ")
        return _g2_plan_exact(product, _pack_numbers(chosen) * qty)
    if product.get("item_option") == "quantity":
        amount = _parse_number(str((info or {}).get("cnt_goods") or ""))
    else:
        amount = _parse_number(chosen)
    if not amount:
        raise _Manual(f"не понял количество в «{chosen}»")
    amount *= int(product.get("multiplier", 1))
    try:
        packs = _g2_packs(product)
    except Exception as e:
        raise _Manual(f"каталог G2Bulk не получен: {_hide(e)[:150]}")
    sizes = g2bulk.split(amount, {q: v[1] for q, v in packs.items()})
    if not sizes:
        raise _Manual(f"{amount} нельзя собрать из пакетов G2Bulk")
    prefer = product.get("prefer") or {}       # сначала другой пакет, потом этот
    fallback = product.get("fallback") or {}   # сначала этот, потом запасной
    plan = []
    for q in sizes:
        name = packs[q][0]
        if name in prefer:
            plan.append([prefer[name], name])
        elif name in fallback:
            plan.append([name, fallback[name]])
        else:
            plan.append(name)
    return plan, f"{amount} {product.get('unit_title') or product.get('unit', '')}".strip()


def _g2_plan_named(product, chosen):
    """Режим «по названию»: выбранный вариант = товар каталога. -> (план, описание)"""
    text = _clean(chosen)
    variants = product.get("variants") or {}
    best = None
    for key, parts in variants.items():
        k = _clean(key)
        if k and k in text and (best is None or len(k) > len(best[0])):
            best = (k, [parts] if isinstance(parts, str) else list(parts))
    if best:
        return best[1], text
    try:
        index = _catalogue_index(product["game"])
    except Exception as e:
        raise _Manual(f"каталог G2Bulk не получен: {_hide(e)[:150]}")
    if text in index:
        return [index[text]], text
    raise _Manual(f"вариант «{chosen.strip()}» не найден в каталоге G2Bulk")


_SERVER_WORDS = {"америк": "america", "европ": "europe", "ази": "asia", "тайван": "tw", "гонконг": "hk", "макао": "mo"}


def _g2_server_for(product, player_id, chosen=None):
    """server_auto: сервер для G2Bulk — из поля карточки (если есть) или по UID: тот сервер, где G2Bulk находит
    игрока с таким ID. -> значение server_id или None (игре сервер не нужен)."""
    game = product["game"]
    try:
        servers = g2bulk.servers(game)
        need = "serverid" in g2bulk.fields(game)
    except Exception as e:
        raise _Manual(f"список серверов G2Bulk не получен: {_hide(e)[:120]}")
    if not servers and need and product.get("server_from_uid"):
        # G2Bulk требует сервер, списка не даёт и игрока по-настоящему не проверяет (любой сервер — «valid»):
        # сервер по UID, как у игр HoYoverse — первая цифра 9-значного UID (у 10-значного «1…» — вторая)
        by_text = _server_from_text(product, chosen)
        if by_text:
            return by_text
        uid = re.sub(r"\D", "", str(player_id or ""))
        digit = uid[:1] if len(uid) == 9 else (uid[1:2] if len(uid) == 10 and uid.startswith("1") else "")
        server = (product["server_from_uid"] or {}).get(digit)
        if not server:
            raise _Manual(f"не понял сервер по UID {player_id} (ожидаю 9 цифр, первая — "
                          f"{'/'.join(sorted(product['server_from_uid']))}) — уточните у покупателя сервер и UID")
        return server
    if not servers:
        if not need:
            return None
        # G2Bulk требует сервер, но списка не даёт — пробуем названия из настроек (server_candidates)
        servers = {c: c for c in _server_candidates(product, player_id)}
        if not servers:
            raise _Manual("G2Bulk требует сервер, а списка серверов не даёт — выдайте вручную")
    text = _clean(chosen) if chosen else ""
    if text:
        for ru, en in _SERVER_WORDS.items():
            text = text.replace(ru, en)
        hit = [k for k, name in servers.items() if _clean(k) in text or _clean(name) in text or text in _clean(name)]
        if len(hit) == 1:
            return hit[0]
    found, unsure = [], []
    for key in servers:
        valid, nick = g2bulk.check_player(game, player_id, key)
        if valid:
            found.append((key, nick))
        elif valid is None:
            unsure.append(key)
    if len(found) == 1:
        return found[0][0]
    if len(found) > 1 and len({str(n or "").strip().lower() for _k, n in found}) == 1 and found[0][1]:
        return found[0][0]      # один и тот же игрок: разные написания одного сервера — берём первое
    names = ", ".join(servers.values())
    if len(found) > 1:
        raise _Manual(f"игрок {player_id} есть на нескольких серверах G2Bulk: "
                      + ", ".join(f"{servers[k]} ({n or 'без ника'})" for k, n in found) + " — уточните у покупателя")
    if unsure:
        raise _Manual(f"G2Bulk не смог проверить, на каком сервере игрок {player_id} (серверы: {names}) — "
                      f"уточните у покупателя")
    raise _Manual(f"G2Bulk не нашёл игрока {player_id} ни на одном сервере ({names}) — проверьте UID")


def _server_from_text(product, chosen):
    """Сервер из поля карточки «Сервер» (Азия / Америка / Европа / TW…) для server_from_uid. -> значение или None."""
    text = _clean(chosen) if chosen else ""
    if not text:
        return None
    for rx, server in (product.get("server_words") or {}).items():
        if re.search(rx, text, re.I):
            return server
    return None


def _server_candidates(product, player_id):
    """server_candidates из настроек; сначала — подходящие по первой цифре UID (server_by_uid_prefix)."""
    cands = list(product.get("server_candidates") or [])
    first = str(player_id or "")[:1]
    pref = re.compile(product["server_by_uid_prefix"][first], re.I) \
        if first in (product.get("server_by_uid_prefix") or {}) else None
    if pref:
        cands.sort(key=lambda c: 0 if pref.search(c) else 1)
    return cands


def _g2_qty(info):
    """Сколько штук купил покупатель (поле количества GGSel), не меньше 1."""
    try:
        return max(1, int(float(str((info or {}).get("cnt_goods") or 1).replace(",", "."))))
    except (TypeError, ValueError):
        return 1


def _g2_plan_fixed(product, info):
    """Карточка на один номинал (fixed_amount) или один товар каталога (fixed_item) × количество. -> (план, описание)"""
    qty = _g2_qty(info)
    if qty > int(product.get("max_qty", 10)):
        raise _Manual(f"количество {qty} — больше обычного, проверьте заказ")
    if product.get("fixed_item"):
        item = product["fixed_item"]
        return [item] * qty, item + (f" ×{qty}" if qty > 1 else "")
    if product.get("exact_packs"):
        return _g2_plan_exact(product, [int(product["fixed_amount"])] * qty)
    return _g2_plan_amount(product, str(int(product["fixed_amount"]) * qty), {})


_PACK_NUM = r"\d{1,3}(?:[ \u00a0]\d{3})+(?!\d)|\d+"


def _pack_numbers(text):
    """«980 Астроников (+1400 RUB)» -> [980]; «6480 + 980» -> [6480, 980] (числа до скобки с ценой)."""
    return [int(re.sub(r"\D", "", x)) for x in re.findall(_PACK_NUM, _strip_price_mod(str(text or "")).split("(")[0])]


def _g2_plan_exact(product, sizes):
    """exact_packs: каждый номинал — ровно такой пакет каталога (бонусы игры зависят от пакета,
    поэтому 6480 не собирается из 1980 + 980 + …). -> (план, описание)"""
    try:
        packs = _g2_packs(product)
    except Exception as e:
        raise _Manual(f"каталог G2Bulk не получен: {_hide(e)[:150]}")
    missing = [q for q in sizes if q not in packs]
    if not sizes or missing:
        raise _Manual(f"в G2Bulk нет пакета {', '.join(map(str, missing)) or '?'} "
                      f"(есть: {', '.join(map(str, sorted(packs))) or 'нет'})")
    total = sum(sizes)
    return [packs[q][0] for q in sizes], f"{total} {product.get('unit_title') or product.get('unit', '')}".strip()


def _g2_named_item(product, chosen):
    """named_items {"регулярка": "товар каталога"}: вариант карточки — не число, а товар (например, пропуск)."""
    for rx, name in (product.get("named_items") or {}).items():
        if re.search(rx, str(chosen or ""), re.I):
            return name
    return None


def _g2_extra(product, options):
    """Доп. товар из отдельного поля (например, «Нужен пропуск?»). -> список частей плана"""
    if not product.get("extra_option"):
        return []
    chosen = _find_option(options, product["extra_option"])
    text = _clean(chosen)
    if not text or any(text == w or text.startswith(w + " ") for w in NO_WORDS):
        return []
    try:
        index = _catalogue_index(product["game"])
    except Exception as e:
        raise _Manual(f"каталог G2Bulk не получен: {_hide(e)[:150]}")
    if text in index:
        return [index[text]]
    raise _Manual(f"доп. товар «{chosen.strip()}» не найден в каталоге G2Bulk")


def _deliver_g2bulk(invoice_id, product, info, resume=None):
    title = product.get("title", "")
    if resume:
        _g2_execute(invoice_id, product, resume["player_id"], resume.get("server_id"),
                    resume.get("amount"), resume["plan"])
        return
    options = _options(info or {})
    fixed = product.get("fixed_amount") or product.get("fixed_item")   # карточка на один товар/номинал
    item_key = product.get("item_option") or product.get("amount_option")
    chosen = "" if fixed or item_key == "quantity" or not item_key else _find_option(options, item_key)
    player_id = _parse_g2_id(product, _find_option(options, product["id_option"]))
    server_id = None
    if product.get("server_option") and not product.get("server_auto"):
        server_id = parse_player_id(_find_option(options, product["server_option"]))
    try:
        if not player_id or (product.get("server_option") and not product.get("server_auto") and not server_id):
            raise _Manual("не нашёл ID игрока" + (" или сервер" if product.get("server_option") else ""))
        if product.get("server_auto"):
            server_id = _g2_server_for(product, player_id, _find_option(options, product.get("server_option") or ""))
        named = _g2_named_item(product, chosen) if chosen else None
        if fixed:
            plan, what = _g2_plan_fixed(product, info)
        elif named:
            plan, what = [named], named
        elif item_key != "quantity" and not chosen:
            raise _Manual("не нашёл выбранный товар")
        elif product.get("mode") == "catalogue":
            plan, what = _g2_plan_named(product, chosen)
        else:
            plan, what = _g2_plan_amount(product, chosen, info)
        extra = _g2_extra(product, options)
        # доп. валюта из отдельного поля (например, «Нужны МОНЕТЫ?» в товаре с премиумом)
        ea = product.get("extra_amount")
        if ea:
            chosen_ea = _find_option(options, ea["option"])
            text_ea = _clean(chosen_ea)
            if text_ea and not any(text_ea == w or text_ea.startswith(w + " ") for w in NO_WORDS):
                sub = {k: v for k, v in product.items() if k not in ("mode", "variants", "extra_amount")}
                sub.update({k: v for k, v in ea.items() if k != "option"})
                sub["item_option"] = ea["option"]
                ea_plan, ea_what = _g2_plan_amount(sub, chosen_ea, info)
                plan += ea_plan
                what += " + " + ea_what
        if extra:
            plan += extra
            what += " + " + " + ".join(extra)
    except _Manual as e:
        _set_status(invoice_id, status="manual", error=str(e))
        _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): {e}. Выдайте вручную.\n"
                f"Опции: {options or (info or {}).get('options')}")
        return
    _set_status(invoice_id, status="new", player_id=player_id, server_id=server_id,
                amount=what, plan=plan, supplier="g2bulk")
    _g2_execute(invoice_id, product, player_id, server_id, what, plan)


def _g2_execute(invoice_id, product, player_id, server_id, amount, plan):
    title = product.get("title", "")
    game = product["game"]
    plan_text = " + ".join(_alts(n)[0] for n in plan)
    who = f"{player_id}" + (f" / сервер {server_id}" if server_id else "")

    valid, nickname = g2bulk.check_player(game, player_id, server_id)
    if nickname and (str(nickname).strip().upper() == str(player_id).strip().upper()
                     or str(nickname).strip().lower() in ("na", "n/a", "-", "none", "null")):
        nickname = None   # некоторые игры вместо ника возвращают тот же ID или «na»
    if valid is False:
        _set_status(invoice_id, status="manual", error="неверный ID")
        if not G2_DRY_RUN:
            msg = (MSG_BAD_ID_SERVER.format(player_id=player_id, server_id=server_id) if server_id
                   else MSG_BAD_ID.format(player_id=player_id))
            _send_error_chat(invoice_id, msg)
        _notify(f"⚠️ Заказ {invoice_id} ({title}): G2Bulk не нашёл игрока {who}. "
                f"Покупателю не писал, выдайте вручную.")
        return
    if nickname:
        who += f" ({nickname})"

    if G2_DRY_RUN:
        try:
            prices = {str(i.get("name")): float(i.get("amount") or 0) for i in g2bulk.catalogue(game)}
            est = f" (≈ ${sum(prices.get(_alts(n)[0], 0) for n in plan):.2f})"
        except Exception:
            est = ""
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест G2Bulk. Заказ {invoice_id}: {amount} → {who}.\n"
                f"Купил бы: {plan_text}{est}.\nНичего не куплено (G2BULK_DRY_RUN=1)."
                + _g2_balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    done = []
    for idx, names in enumerate(plan):
        ok, got, err = _g2_buy_part(invoice_id, idx, game, _alts(names), player_id, server_id)
        if ok:
            done.append(got)
            continue
        note = (product.get("no_fallback") or {}).get(_alts(names)[0])
        if note:
            err = f"{err}\n{note}"
        _set_status(invoice_id, status="manual", error=err, done=done)
        _send_error_chat(invoice_id, MSG_MANUAL)
        _notify(f"❗ Заказ {invoice_id} ({title}): выдача через G2Bulk остановилась.\n"
                f"Игрок: {who}\nВыдано: {' + '.join(done) or 'ничего'}\n"
                f"Не выдано: {' + '.join(_alts(n)[-1] for n in plan[idx:])}\nПричина: {err}\n"
                f"Доделайте вручную." + _g2_balance_line())
        return

    _set_status(invoice_id, status="done", done=done)
    _send_chat(invoice_id, MSG_DONE)
    _notify(f"✅ Заказ {invoice_id} выдан автоматически (G2Bulk): {amount} ({' + '.join(done)}) → {who}."
            + _profit_line(invoice_id) + _g2_balance_line())


def _alts(entry):
    """Часть плана: одно название или список [предпочтительный, запасной, ...]."""
    return [entry] if isinstance(entry, str) else list(entry)


def _g2_buy_part(invoice_id, idx, game, names, player_id, server_id):
    """
    Покупает одну часть заказа, по очереди пробуя варианты (например, сначала WEB BONUS,
    потом обычный пакет). К следующему варианту переходит, только если предыдущий точно
    не выдан: G2Bulk отказал сразу или заказ FAILED (деньги вернулись).
    -> (успех, что выдано, ошибка)
    """
    err = "нет вариантов"
    for alt, name in enumerate(names):
        ok, err, can_next = _g2_buy_one(invoice_id, f"{idx}-{alt}", game, name, player_id, server_id)
        if ok:
            return True, name, None
        if not can_next or alt == len(names) - 1:
            return False, None, err
        print(f"Заказ {invoice_id}: {err} — пробую запасной вариант {names[alt + 1]}")
        _notify(f"ℹ️ Заказ {invoice_id}: {name} не прошёл, беру {names[alt + 1]}.")
    return False, None, err


def _g2_buy_one(invoice_id, slot, game, name, player_id, server_id):
    """Одна покупка. Повтор после перезапуска не покупает второй раз. -> (успех, ошибка, можно_запасной)"""
    remark = f"ggsel-{_ik(invoice_id)}-{slot}"
    parts = (_get_record(invoice_id) or {}).get("g2_parts") or {}
    idx = slot
    part = parts.get(str(idx)) or {}
    order_id = part.get("order_id")

    if not order_id and part.get("attempted"):
        # бот мог упасть сразу после покупки: ищем заказ в истории G2Bulk
        try:
            found = g2bulk.find_order_by_remark(game, remark)
        except Exception as e:
            return False, f"{name}: не смог проверить историю G2Bulk ({_hide(e)[:120]}), проверьте вручную", False
        if found:
            order_id = found.get("order_id")
        elif time.time() - part.get("ts", 0) > 25 * 60:
            return False, f"{name}: покупка прервалась, проверьте в истории G2Bulk (подпись {remark})", False

    if not order_id:
        parts[str(idx)] = {"attempted": True, "ts": part.get("ts") or time.time()}
        _set_status(invoice_id, g2_parts=parts)
        key = g2bulk.idem_key("ggsel", _ik(invoice_id), slot)
        order, err = None, None
        for attempt in range(3):
            try:
                order = g2bulk.place_order(game, name, player_id, server_id, remark=remark, key=key)
                break
            except g2bulk.G2Error as e:
                if e.no_money:
                    _notify("💸 На балансе G2Bulk не хватает денег! Пополните баланс и повторите заказ: /retry <номер>.")
                    return False, "мало денег на балансе G2Bulk", False
                err = f"{name}: {_hide(e.message)[:200]}"
                if not e.network:
                    # G2Bulk отказал - заказ точно не создан
                    parts[str(idx)] = {}
                    _set_status(invoice_id, g2_parts=parts)
                    return False, err, True
                time.sleep(5)   # повтор с тем же ключом - дубля не будет
        if not order:
            return False, (err or f"{name}: нет ответа") + " (проверьте в истории G2Bulk)", False
        order_id = order.get("order_id")
        parts[str(idx)] = {"attempted": True, "ts": parts[str(idx)]["ts"], "order_id": order_id}
        _set_status(invoice_id, g2_parts=parts)

    status = _g2_wait(order_id)
    if status == "COMPLETED":
        print(f"Заказ {invoice_id}: {name} выдано (G2Bulk #{order_id})")
        _cost_add(invoice_id, f"g2:{slot}", _g2_price(game, name), "G2Bulk")
        return True, None, False
    if status == "TIMEOUT":
        return False, f"{name} (G2Bulk #{order_id}): долго выполняется, проверьте в G2Bulk", False
    return False, f"{name} (G2Bulk #{order_id}): статус {status}, деньги вернулись на баланс G2Bulk", True


def _g2_wait(order_id):
    status = _poll(lambda: g2bulk.get_order(order_id).get("status"), EP_DONE | EP_FAILED, f"G2Bulk #{order_id}")
    return "COMPLETED" if status in EP_DONE else "FAILED" if status in EP_FAILED else status


def _g2_price(game, name):
    """Цена пакета G2Bulk в $ по названию из каталога игры (для подсчёта прибыли). None — не нашёл."""
    try:
        for it in g2bulk.catalogue(game):
            if str(it.get("name")) == str(name) and it.get("amount") is not None:
                return float(it["amount"])
    except Exception as e:
        print(f"Цена G2Bulk «{name}» не получена:", _hide(e)[:120])
    return None


# ---------------------------------------------------------------- EpinBy: UC + наборы по названию

_ep_catalogue = {"ts": 0, "items": []}
EP_CATALOGUE_TTL = 10 * 60
_PRICE_TAIL = re.compile(r"\(\s*[+\-−]?\s*\d[\d\s.,]*\s*(?:rub|руб|₽|usd|\$|eur|€|uah|kzt)?\.?\s*\)\s*$", re.I)
_UC_RE = re.compile(r"^(\d[\d\s]*)\s*(?:uc|юс|юси)$", re.I)


def _ep_clean(text):
    """'⚡Prime (1 Month)⚡ (+10.0 RUB)' -> 'prime (1 month)'. Скобки внутри названия остаются."""
    t = _PRICE_TAIL.sub("", str(text or "").strip())
    t = re.sub(r"[^\w\s()+\-.]", " ", t)
    return re.sub(r"\s+", " ", t).strip().lower()


EP_STALE_OK = 6 * 3600      # если EpinBy не отдаёт каталог — можно пользоваться прошлым, не старше 6 ч
_ep_fetch_lock = threading.Lock()


def _ep_fetch_products(kind):
    """Все товары EpinBy типа kind (topup / voucher) постранично, с повторами при 429/5xx и паузами."""
    items, page = [], 1
    while page <= 50:
        data, last_err = None, None
        for attempt in range(5):
            try:
                r = requests.get(EPINBY_API + "/products", params={"type": kind, "per_page": 100, "page": page},
                                 headers={"X-API-KEY": EPINBY_KEY, "Accept": "application/json"}, timeout=30)
            except Exception as e:
                last_err = EpinbyError("NETWORK", _hide(e)[:150], 0)
                time.sleep(2 * 2 ** attempt)
                continue
            try:
                body = r.json()
            except Exception:
                body = {}
            if isinstance(body, dict) and body.get("success"):
                data = body
                break
            err = (body.get("error") if isinstance(body, dict) else None) or {}
            msg = err.get("message") or (body.get("message") if isinstance(body, dict) else None) or r.text[:150]
            last_err = EpinbyError(err.get("code") or f"HTTP {r.status_code}", f"каталог не получен: {msg}",
                                   r.status_code)
            if r.status_code == 429 or r.status_code >= 500:
                try:
                    wait = float(r.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                time.sleep(min(max(wait, 2 * 2 ** attempt), 60))
                continue
            break
        if data is None:
            raise last_err or EpinbyError("UNKNOWN", "каталог не получен", 0)
        items += data.get("data") or []
        if page >= int((data.get("meta") or {}).get("last_page") or 1):
            break
        page += 1
        time.sleep(0.3)
    return items


def _ep_cached(cache, kind, fresh):
    if not fresh and cache["items"] and time.time() - cache["ts"] < EP_CATALOGUE_TTL:
        return cache["items"]
    with _ep_fetch_lock:   # один запрос каталога за раз — EpinBy не любит пачки запросов
        if not fresh and cache["items"] and time.time() - cache["ts"] < EP_CATALOGUE_TTL:
            return cache["items"]
        try:
            items = _ep_fetch_products(kind)
        except Exception as e:
            if cache["items"] and time.time() - cache["ts"] < EP_STALE_OK:
                print(f"EpinBy: каталог {kind} не обновился ({_hide(e)[:120]}), беру прошлый")
                return cache["items"]
            raise
        cache.update(ts=time.time(), items=items)
        return items


def _cat_norm(text):
    """«PUBG WEB AUTO( Global pubg)» -> «pubg web auto global pubg»."""
    return re.sub(r"[^0-9a-zа-яё]+", " ", str(text or "").lower()).strip()


def _cat_in(category, patterns):
    cat = _cat_norm(category)
    return any(p and p in cat for p in (_cat_norm(x) for x in patterns or []))


def _ep_allowed(items):
    """Без товаров из категорий epinby_blocked_categories (products.json): там бот ничего не берёт."""
    blocked = (_config or {}).get("epinby_blocked_categories") or []
    if not blocked:
        return items
    return [it for it in items or [] if not _cat_in(it.get("category"), blocked)]


def _ep_topups(fresh=False):
    """Все товары-пополнения EpinBy (с кэшем на 10 минут), кроме запрещённых категорий."""
    return _ep_allowed(_ep_cached(_ep_catalogue, "topup", fresh))


_ep_voucher_cache = {"ts": 0, "items": []}


def _ep_vouchers(fresh=False):
    """Все ваучеры (товары-коды) EpinBy, с кэшем на 10 минут, кроме запрещённых категорий."""
    return _ep_allowed(_ep_cached(_ep_voucher_cache, "voucher", fresh))


# ---------------------------------------------------------------- UC: разрешённые категории EpinBy

def _uc_categories():
    return list((_config or {}).get("uc_packs", {}).get("_ep_categories") or [])


def _uc_size(name):
    """Количество UC из названия товара EpinBy: «660 UC», «600+60 UC», «1,800 UC», «60» -> число или None."""
    t = _ep_clean(name)
    t = re.sub(r"(?<=\d)[\s,.](?=\d{3}(?!\d))", "", t)        # «1 800» / «1,800» -> «1800»
    m = (re.search(r"(\d+(?:\s*\+\s*\d+)*)\s*(?:uc|юс|юси|unknown cash)\b", t)
         or re.search(r"\b(?:uc|unknown cash)\s*(\d+(?:\s*\+\s*\d+)*)\b", t)
         or re.fullmatch(r"(\d+(?:\s*\+\s*\d+)*)", t))
    if not m:
        return None
    return sum(int(x) for x in re.findall(r"\d+", m.group(1))) or None


def _uc_ep_items():
    """Пакеты UC в разрешённых категориях EpinBy: {количество: [товары, дешёвые первыми]}."""
    cats = _uc_categories()
    result = {}
    if not cats:
        return result
    for it in _ep_topups():
        if not _cat_in(it.get("category"), cats) or it.get("price") is None:
            continue
        size = _uc_size(it.get("name"))
        if size:
            result.setdefault(size, []).append(it)
    for items in result.values():
        items.sort(key=lambda it: float(it.get("price") or 0))
    return result


def _uc_ep_ids(size):
    """Товары EpinBy для пакета size UC. -> (список id, почему пусто)."""
    try:
        items = _uc_ep_items()
    except Exception as e:
        return [], f"EpinBy: каталог не получен ({_hide(e)[:100]})"
    ids = [int(it["id"]) for it in items.get(int(size), [])][:3]
    if ids:
        return ids, None
    return [], f"EpinBy: пакета {size} UC нет в категориях {', '.join(_uc_categories()) or '(не заданы)'}"


def _uc_check_ids(sizes):
    """Товары разрешённых категорий для проверки ID игрока: сначала нужные пакеты, потом остальные."""
    try:
        items = _uc_ep_items()
    except Exception:
        return []
    out = []
    for size in list(sizes) + sorted(items):
        for it in items.get(int(size), []):
            if int(it["id"]) not in out:
                out.append(int(it["id"]))
    return out


def _uc_ep_report():
    """Строка для отчёта при запуске: какие пакеты UC есть в разрешённых категориях EpinBy."""
    cats = _uc_categories()
    if not cats or not EPINBY_KEY:
        return ""
    try:
        items = _uc_ep_items()
        names = sorted({str(it.get("category")) for v in items.values() for it in v})
        odd = sorted({f"{it.get('name')} [{it.get('category')}]" for it in _ep_topups()
                      if _cat_in(it.get("category"), cats) and not _uc_size(it.get("name"))})
    except Exception as e:
        return f"⚠️ UC в EpinBy: каталог не получен ({_hide(e)[:120]}) — UC пойдут в MZR"
    sizes = [k for k in _config.get("uc_packs", {}) if not k.startswith("_")]
    have = [f"{k} (${float(items[int(k)][0].get('price') or 0):.2f})" for k in sizes if int(k) in items]
    miss = [k for k in sizes if int(k) not in items]
    lines = [f"🎯 UC в EpinBy — только {', '.join(cats)}: " + (", ".join(have) or "❗ пакетов нет")]
    if miss:
        lines.append(f"   нет в EpinBy, сразу MZR → G2Bulk: {', '.join(miss)} UC")
    if names:
        lines.append(f"   категории: {', '.join(names)}")
    if odd:
        lines.append("   ℹ️ не узнал как пакеты UC: " + "; ".join(odd)[:400])
    blocked = _config.get("epinby_blocked_categories") or []
    if blocked:
        lines.append(f"   🚫 не беру у EpinBy: {', '.join(blocked)}")
    return "\n".join(lines)


def _ep_price(pid, order=None):
    """Цена товара EpinBy в $ (для подсчёта прибыли): из каталога, иначе из ответа по заказу. None — не нашёл."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        pid = None

    def find(items):
        for it in items or []:
            try:
                if int(it.get("id") or 0) == pid and it.get("price") is not None:
                    return float(it["price"])
            except (TypeError, ValueError):
                continue
        return None

    if pid:
        # сначала то, что уже в памяти (каталог читался минуты назад, при выборе товара)
        price = find(_ep_catalogue["items"]) or find(_ep_voucher_cache["items"])
        for load in (_ep_topups, _ep_vouchers):
            if price is not None:
                break
            try:
                price = find(load())
            except Exception as e:
                print(f"Цена товара EpinBy {pid} не получена:", _hide(e)[:120])
        if price is not None:
            return price
    for key in ("price", "total_price", "total", "amount"):
        try:
            value = float((order or {}).get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def epinby_search(query, limit=30):
    """Поиск по каталогу EpinBy (ваучеры и пополнения) для команды /epin. -> текст."""
    words = [w for w in re.split(r"\s+", str(query or "").lower().strip()) if w]
    if not words:
        return "Пример: /epin playstation turkey"
    if not EPINBY_KEY:
        return "Не задан EPINBY_API_KEY."
    found, errors = [], []
    for kind, loader in (("код", _ep_vouchers), ("пополнение", _ep_topups)):
        try:
            items = loader()
        except Exception as e:
            errors.append(f"{kind}: {_hide(e)[:100]}")
            continue
        for it in items:
            text = f"{it.get('category') or ''} {it.get('game') or ''} {it.get('name') or ''}".lower()
            if all(w in text for w in words):
                found.append((kind, it))
    lines = [f"🔎 EpinBy: «{query}» — найдено {len(found)}"]
    for kind, it in found[:limit]:
        stock = it.get("stock_count")
        stock = f", в наличии {stock}" if stock not in (None, "") else (
            f", {it.get('stock_status')}" if it.get("stock_status") else "")
        lines.append(f"• id {it.get('id')} · {kind} · {it.get('category') or it.get('game') or ''} — "
                     f"{it.get('name')} · ${it.get('price')}{stock}")
    if len(found) > limit:
        lines.append(f"…и ещё {len(found) - limit}, уточните запрос")
    if errors:
        lines.append("⚠️ Не загрузилось: " + "; ".join(errors))
    return "\n".join(lines)


def _ep_category_candidates(product):
    """Категории EpinBy, в названии которых есть category_match. -> {id: название}"""
    want = str(product.get("category_match") or "").strip().lower()
    if not want:
        return {}
    found = {}
    for it in _ep_topups():
        name = str(it.get("category") or "").strip()
        if want in name.lower():
            found[int(it.get("category_id") or 0)] = name
    return found


def _ep_category(product):
    """Категория EpinBy: category_id, category_name, category_match (часть названия)
    или та же, что у основного пакета UC (PUBG)."""
    if product.get("category_id"):
        return int(product["category_id"])
    if product.get("category_match") and not product.get("category_name"):
        found = _ep_category_candidates(product)
        want = str(product["category_match"]).strip().lower()
        exact = [cid for cid, name in found.items() if name.lower() == want]
        if len(exact) == 1:
            return exact[0]
        # несколько похожих категорий (например, разные регионы) — не угадываем
        return next(iter(found)) if len(found) == 1 else 0
    if product.get("category_name"):
        want = str(product["category_name"]).strip().lower()
        for it in _ep_topups():
            if str(it.get("category") or "").strip().lower() == want:
                return int(it.get("category_id") or 0)
        return 0
    ref = int(product.get("category_from_product") or 0)
    if not ref:
        packs = _config.get("uc_packs", {})
        for k, v in packs.items():
            if not k.startswith("_") and v.get("ids"):
                ref = int(v["ids"][0])
                break
    for it in _ep_topups():
        if int(it.get("id") or 0) == ref:
            return int(it.get("category_id") or 0)
    return 0


def _ep_pubg_default(product):
    """Карточка PUBG без своей категории: ищем в разрешённых категориях UC (PUBG WEB AUTO, PUBG TOPUP CARD)."""
    return bool(_uc_categories()) and not any(product.get(k) for k in (
        "category_name", "category_id", "category_match", "category_from_product"))


def _ep_cats(product):
    """id категорий EpinBy, где искать товары карточки."""
    if _ep_pubg_default(product):
        cats = _uc_categories()
        return {int(it.get("category_id") or 0) for it in _ep_topups() if _cat_in(it.get("category"), cats)}
    cat = _ep_category(product)
    return {cat} if cat else set()


def _ep_find(product, name):
    """Название варианта -> товар EpinBy. Возвращает (товар, ошибка)."""
    want = _ep_clean((product.get("aliases") or {}).get(_ep_clean(name), name))
    for k, v in (product.get("aliases") or {}).items():
        if _ep_clean(k) == _ep_clean(name):
            want = _ep_clean(v)
    found = [it for it in _ep_topups() if _ep_clean(it.get("name")) == want]
    if _ep_pubg_default(product):
        # PUBG: только разрешённые категории; одинаковое название в обеих — берём дешевле
        cats = _ep_cats(product)
        found = sorted([it for it in found if int(it.get("category_id") or 0) in cats],
                       key=lambda it: float(it.get("price") or 0))
        if found:
            return found[0], None
        item = _ep_find_words(product, want)
        if item:
            return item, None
        return None, f"«{_PRICE_TAIL.sub('', str(name)).strip()}» нет в категориях EpinBy {', '.join(_uc_categories())}"
    if product.get("category_name") or product.get("category_id") or product.get("category_match"):
        # категория задана явно — только она (у разных игр бывают одинаковые названия, например «100»)
        cat = _ep_category(product)
        found = [it for it in found if cat and int(it.get("category_id") or 0) == cat]
    if not found:
        item = _ep_find_words(product, want)
        if item:
            return item, None
        return None, f"«{_PRICE_TAIL.sub('', str(name)).strip()}» нет в каталоге EpinBy"
    cat = _ep_category(product)
    same = [it for it in found if cat and int(it.get("category_id") or 0) == cat]
    if len(same) == 1:
        return same[0], None
    if len(found) == 1:
        return found[0], None
    cats = ", ".join(sorted({str(it.get("category")) for it in found}))
    return None, f"«{name}» есть в нескольких категориях EpinBy ({cats}), укажите category_id"


_RU_EN = {"элит": "elite", "премиум": "premium", "пропуск": "pass", "сезон": "season",
          "уров": "level", "боев": "battle", "золот": "gold"}


def _words(text):
    words = set()
    for w in re.findall(r"[a-zа-я0-9]+", _ep_clean(text).replace("ё", "е")):
        for ru, en in _RU_EN.items():
            if w.startswith(ru):
                w = en
        words.add(w)
    return words


def _ep_find_words(product, want):
    """
    Поиск по набору слов в категории товара: «Elite Strike Pass» = «Strike Pass Elite»,
    «Premium Pass» -> «Strike Pass Premium». Только если подходит ровно один товар.
    """
    cats = _ep_cats(product)
    if not cats:
        return None
    w = _words(want)
    if not w or not (w - {"pass", "pack", "the", "of"}):
        return None
    items = [(it, _words(it.get("name"))) for it in _ep_topups() if int(it.get("category_id") or 0) in cats]
    hits = [it for it, iw in items if w <= iw]
    if len(hits) == 1:
        return hits[0]
    # название у покупателя длиннее («Strike Pass Elite 30 дней»): товар, все слова которого есть в заказе
    hits = [(len(iw), it) for it, iw in items if iw and iw <= w and (iw - {"pass", "pack"})]
    if hits:
        best = max(n for n, _ in hits)
        top = [it for n, it in hits if n == best]
        if len(top) == 1:
            return top[0]
    return None


def _mix_dry(product):
    env = product.get("dry_run_env")
    if not env:
        return MIX_DRY_RUN
    default = str(product.get("dry_run_default", "1"))
    return DRY_RUN or os.getenv(env, default).strip().lower() not in ("0", "off", "false", "no")


def _ep_auto_packs(product):
    """Пакеты валюты прямо из каталога EpinBy: «100 + 5 Gold» -> 105.
    Берутся товары категории, где есть одно из слов "words" и нет слов "exclude"."""
    rule = product.get("auto_amount_packs") or {}
    words = [w.lower() for w in rule.get("words") or []]
    exclude = [w.lower() for w in rule.get("exclude") or []]
    cat = _ep_category(product)
    if not cat:
        return {}
    result = {}
    for it in _ep_topups():
        if int(it.get("category_id") or 0) != cat:
            continue
        name = _ep_clean(it.get("name"))
        if words and not any(w in name for w in words):
            continue
        if any(w in name for w in exclude):
            continue
        amount = _parse_number(name)
        if not amount:
            continue
        old = result.get(amount)
        if old is None or float(it.get("price") or 0) < float(old.get("price") or 0):
            result[amount] = it
    return result


def _ep_amount_packs(product):
    """{сколько получает покупатель: товар EpinBy} для пакетов валюты в категории товара."""
    if product.get("auto_amount_packs"):
        return _ep_auto_packs(product)
    result = {}
    for amount, name in (product.get("amount_packs") or {}).items():
        item, err = _ep_find(product, name)
        if item:
            result[int(amount)] = item
    return result


def _mix_startup_report():
    items = [(k, v) for k, v in _config.get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "epinby_mix"]
    if not items or not EPINBY_KEY:
        return ""
    lines = ["EpinBy наборы:"]
    blocks, shown_cats = {}, set()
    for gid, p in items:
        start = len(lines)
        title = p.get("title", gid) + (" (🧪 тест)" if _mix_dry(p) else " (🟢 боевой)")
        try:
            cat = _ep_category(p)
            cats = _ep_cats(p)
            n = len([it for it in _ep_topups() if int(it.get("category_id") or 0) in cats])
        except Exception as e:
            lines.append(f"❗ {title}: каталог EpinBy не получен: {_hide(e)[:150]}")
            continue
        lines.append(f"• {title}: в категории EpinBy {n} товаров"
                     + (f" ({', '.join(_uc_categories())}; чего нет — MZR → G2Bulk)" if _ep_pubg_default(p) else ""))
        if p.get("category_name") and not cat:
            lines.append(f"  ❗ категория «{p['category_name']}» не найдена в EpinBy")
            continue
        if p.get("category_match") and not cat:
            found = _ep_category_candidates(p)
            if found:
                lines.append(f"  ❗ несколько похожих категорий: {', '.join(f'{n} ({i})' for i, n in found.items())}. "
                             f"Укажите нужную в category_id")
            else:
                lines.append(f"  ❗ категория с «{p['category_match']}» в названии не найдена в EpinBy")
            continue
        if p.get("category_match") and cat not in shown_cats:
            shown_cats.add(cat)
            names = sorted(str(it.get("name")) for it in _ep_topups() if int(it.get("category_id") or 0) == cat)
            lines.append(f"  товары EpinBy: {'; '.join(names)[:900]}")
        if p.get("auto_amount_packs"):
            have = _ep_amount_packs(p)
            lines.append(f"  пакеты: {', '.join(str(a) for a in sorted(have)) or '❗ не найдены'}")
            lost = [str(a) for a in p.get("check_amounts") or []
                    if not g2bulk.split(int(a), {q: float(it.get("price") or 0) for q, it in have.items()})]
            if lost:
                lines.append(f"  ❗ нельзя собрать: {', '.join(lost)}")
        elif p.get("amount_packs"):
            have = _ep_amount_packs(p)
            lost = [str(a) for a in p["amount_packs"] if int(a) not in have]
            lines.append(f"  пакеты: {', '.join(str(a) for a in sorted(have)) or 'нет'}"
                         + (f"; ❗ не найдены: {', '.join(lost)}" if lost else ""))
        missing = [nm for nm in p.get("check_names") or [] if _ep_find(p, nm)[0] is None]
        if missing and _ep_pubg_default(p):
            lines.append(f"  нет в EpinBy, пойдут в MZR → G2Bulk: {', '.join(missing)}")
        elif missing:
            lines.append(f"  ❗ не найдены: {', '.join(missing)}")
        elif p.get("check_names"):
            lines.append(f"  проверено названий: {len(p['check_names'])}, все найдены")
        block = "\n".join(lines[start:])
        if block in blocks:
            del lines[start:]
            blocks[block] += 1
        else:
            blocks[block] = 1
    out = []
    for line in lines:
        out.append(line)
    text = "\n".join(out)
    for block, n in blocks.items():
        if n > 1:
            first, _, rest = block.partition("\n")
            text = text.replace(block, f"{first} — ×{n} товаров GGSel" + ("\n" + rest if rest else ""), 1)
    return text


def _mix_plan(product, options, id_name):
    """Опции заказа -> список частей [{"label", "ids", "price"}]. Каждая непустая опция, кроме ID, — товар."""
    ignore = [w.lower() for w in product.get("ignore_options") or []]
    plan = []
    for name, value in options:
        if name == id_name or any(w in name.lower() for w in ignore):
            continue
        text = _ep_clean(value)
        if not text or any(text == w or text.startswith(w + " ") for w in NO_WORDS):
            continue
        item, err = _ep_find(product, value)
        if item:
            size = _uc_size(item.get("name")) or 0     # «660 UC», «600+60 UC»
            if size and str(size) in _config.get("uc_packs", {}):
                # обычный пакет UC: основной и запасные товары, а при отказе EpinBy — G2Bulk
                plan.append({"label": f"{size} UC", "ids": _config["uc_packs"][str(size)]["ids"],
                             "price": float(item.get("price") or 0), "uc": size})
            else:
                part = {"label": str(item.get("name")), "ids": [int(item["id"])],
                        "price": float(item.get("price") or 0), "want": _PRICE_TAIL.sub("", str(value)).strip()}
                # настоящее количество: «500» у Arena = 510 облигаций (amount_packs)
                real = {_ep_clean(n): int(a) for a, n in (product.get("amount_packs") or {}).items()}
                amount = real.get(_ep_clean(item.get("name"))) or _pack_amount(item.get("name"))
                if amount:
                    part["amount"] = amount
                    part["ep_name"] = str(item.get("name"))
                plan.append(part)
            continue
        if product.get("amount_packs") or product.get("auto_amount_packs"):
            amount = _parse_number(value)
            if amount:
                packs = _ep_amount_packs(product)
                base = {int(n): int(a) for a, n in (product.get("amount_packs") or {}).items()
                        if str(n).isdigit()}
                if amount not in packs and amount in base:
                    amount = base[amount]   # «500 облигаций» = пакет 500 (+10 бонус)
                sizes = g2bulk.split(amount, {q: float(it.get("price") or 0) for q, it in packs.items()})
                if not packs:
                    raise _Manual("пакеты не найдены в каталоге EpinBy")
                if not sizes:
                    raise _Manual(f"{amount} нельзя собрать из пакетов EpinBy ({', '.join(map(str, sorted(packs)))})")
                unit = product.get("unit_title", "")
                for size in sizes:
                    it = packs[size]
                    plan.append({"label": f"{size} {unit}".strip(), "ids": [int(it["id"])],
                                 "price": float(it.get("price") or 0), "amount": size,
                                 "ep_name": str(it.get("name"))})
                continue
        m = _UC_RE.match(text)
        if m:
            amount = int(re.sub(r"\s", "", m.group(1)))
            packs = {int(k): v["price"] for k, v in _config["uc_packs"].items() if not k.startswith("_")}
            sizes = split_uc(amount, packs)
            if not sizes:
                raise _Manual(f"{amount} UC нельзя собрать из пакетов")
            for size in sizes:
                plan.append({"label": f"{size} UC", "ids": _config["uc_packs"][str(size)]["ids"],
                             "price": packs[size], "uc": size})
            continue
        if _ep_pubg_default(product) and (product.get("g2_fallback") or {}).get("match") == "pubg mobile":
            # набора нет в разрешённых категориях EpinBy — берём в MZR, затем G2Bulk (только известные наборы)
            known = {_ep_clean(n) for n in product.get("check_names") or []}
            want = _ep_clean((product.get("aliases") or {}).get(_ep_clean(value), value))
            for k, v in (product.get("aliases") or {}).items():
                if _ep_clean(k) == _ep_clean(value):
                    want = _ep_clean(v)
            if want in known:
                label = next(n for n in product["check_names"] if _ep_clean(n) == want)
                plan.append({"label": label, "ids": [], "price": 0,
                             "want": _PRICE_TAIL.sub("", str(value)).strip(), "ep_missing": f"EpinBy: {err}"})
                continue
        raise _Manual(err)
    if not plan and product.get("amount_packs") and product.get("_title"):
        head = str(product["_title"]).split("|")[0]
        nums = re.findall(r"\d[\d\s]*(?:\+\s*\d+)?", head)
        if len(nums) == 1:
            return _mix_plan(product, [("_title", head)], id_name)
    if not plan:
        raise _Manual("в заказе не нашёл выбранных товаров")
    return plan


def _deliver_mix(invoice_id, product, info, resume=None):
    title = product.get("title", "")
    if resume:
        player_id, plan = resume["player_id"], resume["plan"]
    else:
        options = _options(info or {})
        id_name = next((n for n, _ in options if _option_name_match(n, product["id_option"])), None)
        player_id = parse_player_id(dict(options).get(id_name)) if id_name else None
        try:
            cnt = float(str((info or {}).get("cnt_goods") or 1).replace(",", "."))
            if cnt != 1:
                raise _Manual(f"количество в заказе {cnt:g}, автовыдача рассчитана на 1")
            if not player_id:
                raise _Manual("не нашёл ID игрока")
            plan = _mix_plan(dict(product, _title=(info or {}).get("_product_name", "")), options, id_name)
        except _Manual as e:
            _set_status(invoice_id, status="manual", error=str(e))
            _notify(f"❗ Автовыдача, заказ {invoice_id} ({title}): {e}. Выдайте вручную.\n"
                    f"Опции: {options or (info or {}).get('options')}")
            return
        except Exception as e:
            _set_status(invoice_id, status="manual", error="каталог EpinBy недоступен")
            _notify(f"❗ Заказ {invoice_id} ({title}): каталог EpinBy не получен, выдайте вручную.\n"
                    f"{_hide(e)[:200]}")
            return
        _set_status(invoice_id, status="new", player_id=player_id, plan=plan)

    plan_text = " + ".join(p["label"] for p in plan)
    est = sum(p.get("price") or 0 for p in plan)
    cands = [i for p in plan for i in p["ids"]]
    if any(p.get("uc") for p in plan) or (product.get("g2_fallback") or {}).get("match") == "pubg mobile":
        cands = _uc_check_ids([p["uc"] for p in plan if p.get("uc")]) + cands
        cands += [i for k, v in _config["uc_packs"].items() if not k.startswith("_") for i in v.get("ids", [])]
    rule = product.get("g2_fallback") or {}
    verdict, nickname, answer = _check_player(cands, player_id, rule.get("match") or rule.get("game"))
    if verdict == "bad":
        _set_status(invoice_id, status="manual", error="неверный ID")
        _notify(f"⚠️ Заказ {invoice_id} ({title}): игрок с ID {player_id} не найден. "
                f"Покупателю не писал, выдайте вручную.\nОтвет: {answer}")
        return
    who = f"{player_id}" + (f" ({nickname})" if nickname else "")

    if _mix_dry(product):
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. Заказ {invoice_id} ({title}) → игрок {who}.\n"
                f"Купил бы: {plan_text} (≈ ${est:.2f}).\nНичего не куплено ({product.get('dry_run_env') or 'PACKS_DRY_RUN'}=1)."
                + _balance_line())
        return

    _set_status(invoice_id, status="in_progress")
    done, got, failed = [], [], []
    for idx, part in enumerate(plan):
        rule = product.get("g2_fallback")
        if part.get("uc"):
            ok, err, via = _buy_uc_part(invoice_id, idx, part["uc"], part["ids"], player_id)
        elif rule:
            pubg = rule.get("match") == "pubg mobile" and not part.get("amount")
            mzr_rule = product.get("mzr")
            if pubg:
                mzr_fn = lambda part=part, idx=idx: _mzr_part_buy(invoice_id, idx, part, player_id)
            elif mzr_rule:
                mzr_fn = lambda part=part, idx=idx: _mzr_game_part_buy(invoice_id, idx, part, mzr_rule, player_id)
            else:
                mzr_fn = None
            ok, err, via = _buy_with_fallback(
                invoice_id, idx, part["label"], _part_ids(invoice_id, idx, part["ids"]), player_id,
                lambda part=part, idx=idx: _g2_part_buy(invoice_id, idx, part, rule, player_id), mzr_fn,
                ep_missing=part.get("ep_missing"))
        else:
            ok, _, err, definitive = _buy_ids_ex(invoice_id, idx, part["label"], part["ids"], player_id)
            err = None if ok else _ep_human(err, definitive)
            via = "EpinBy" if ok else None
        if ok:
            done.append(part["label"] + (f" ({via})" if via in ("G2Bulk", "MZR") else ""))
            got.append((part["label"], via or "EpinBy"))
        else:
            failed.append((part["label"], err))
    if failed:
        _set_status(invoice_id, status="manual", error="; ".join(f"{w}: {e}" for w, e in failed), done=done)
        _notify(_partial_report(invoice_id, title, who, plan_text, got, failed)
                + _balance_line() + (_mzr_balance_line() if any(v == "MZR" for _, v in got)
                                     or any("MZR" in e for _, e in failed) else "")
                + (_g2_balance_line() if any(v == "G2Bulk" for _, v in got)
                                     or any("G2Bulk" in e for _, e in failed) else ""))
        return

    _set_status(invoice_id, status="done", done=done)
    _send_chat(invoice_id, MSG_DONE)
    via_g2 = any(d.endswith("(G2Bulk)") for d in done)
    via_mzr = any(d.endswith("(MZR)") for d in done)
    _notify(f"✅ Заказ {invoice_id} выдан автоматически: {' + '.join(done) or plan_text} → {who}."
            + _profit_line(invoice_id) + _balance_line()
            + (_mzr_balance_line() if via_mzr else "") + (_g2_balance_line() if via_g2 else ""))


# ---------------------------------------------------------------- OpenRouter (оплачиваем ссылку сами)
#
# "kind": "openrouter" — 1 единица товара = $1 кредитов OpenRouter. Покупатель присылает ссылку оплаты
# Coinbase (поле заказа или чат). Бот через ROZO оплачивает её в USDC (Base) со своего кошелька —
# подробности и защита от двойной оплаты в openrouter.py.

OR_FEE = float(os.getenv("OPENROUTER_FEE", "0.05") or 0.05)   # комиссия OpenRouter, уже в сумме ссылки
# Кто платит 5% OpenRouter. "1" (по умолчанию, как в описании карточки): 1 единица = $1 суммы в ссылке Coinbase,
# т.е. количество в заказе = сумма к оплате в ссылке (кредитов на 5% меньше). "0": 1 единица = $1 кредитов.
OR_FEE_ON_BUYER = os.getenv("OPENROUTER_FEE_ON_BUYER", "1").strip().lower() not in ("0", "off", "false", "no")
OR_OVERPAY_NOTE = 1.0           # покупатель оплатил больше суммы ссылки на $1+ — сообщить в группу
OR_LINK_WAIT_DAYS = 2           # сколько ждать ссылку от покупателя
OR_RECEIPT_WAIT = 10 * 60       # ждать подтверждения перевода в сети
OR_SETTLE_WAIT = 60 * 60        # ждать, пока ROZO оплатит счёт Coinbase
OR_PAID_STAGES = ("signed", "sent", "paid")

MSG_OR_LINK_FEE = (
    "Здравствуйте! {reason}\n\n"
    "Вы оплатили ${units:g}. Пришлите сюда, в чат, ссылку на оплату на эту сумму:\n"
    "1. Зайдите на openrouter.ai → Settings → Credits\n"
    "2. Выберите пополнение криптовалютой (Crypto) на ${credits:g} — Coinbase покажет к оплате ${units:g} "
    "(OpenRouter добавляет 5% комиссии)\n"
    "3. Скопируйте ссылку открывшейся страницы оплаты Coinbase (начинается с payments.coinbase.com) "
    "и отправьте её сюда.\n\n"
    "Сумма в ссылке Coinbase не должна быть больше суммы заказа. Сами ссылку не оплачивайте — оплатим мы."
)
MSG_OR_LINK = (
    "Здравствуйте! {reason}\n\n"
    "Чтобы пополнить OpenRouter на ${units:g}, пришлите сюда, в чат, ссылку на оплату:\n"
    "1. Зайдите на openrouter.ai → Settings → Credits\n"
    "2. Выберите пополнение криптовалютой (Crypto) на сумму ${units:g}\n"
    "3. Откроется страница оплаты Coinbase (адрес начинается с payments.coinbase.com) — "
    "скопируйте ссылку и отправьте её сюда.\n\n"
    "Сами ссылку не оплачивайте — оплатим мы. Coinbase покажет сумму на 5% больше — это комиссия "
    "OpenRouter, так и должно быть."
)


def _or_link_credits(units):
    """Сколько кредитов взять в ссылке, чтобы сумма к оплате не превысила units (при комиссии на покупателе)."""
    import math
    return math.floor(float(units) / (1 + OR_FEE) * 100) / 100
MSG_OR_DONE = (
    "✅ Ссылка оплачена! ${credits:g} зачислятся на ваш аккаунт OpenRouter в течение нескольких минут.\n"
    "Проверить баланс: openrouter.ai/settings/credits"
)


def _or_credits(info):
    try:
        return round(float(str((info or {}).get("cnt_goods") or "").replace(",", ".")), 2) or None
    except ValueError:
        return None


def _or_link_from_options(info):
    for _, value in _options(info or {}):
        link = openrouter.find_link(value)
        if link:
            return link
    return openrouter.find_link(str((info or {}).get("options") or ""))


def _or_test():
    return DRY_RUN or openrouter.DRY_RUN


def _deliver_openrouter(invoice_id, product, info, resume=None):
    if resume:
        credits = resume.get("amount")
        if resume.get("or_stage") in OR_PAID_STAGES:
            _or_after_send(invoice_id, credits)        # перевод уже подписан/ушёл — только досматриваем
            return
        link = resume.get("or_link")
    else:
        credits = _or_credits(info)
        link = _or_link_from_options(info)
        if not credits:
            _set_status(invoice_id, status="manual", error="не понял количество")
            _notify(f"❗ OpenRouter, заказ {invoice_id}: не понял, на сколько $ пополнять "
                    f"(количество: {(info or {}).get('cnt_goods')}). Выдайте вручную.")
            return
        _set_status(invoice_id, status="new", amount=credits, plan=[credits], or_link=link,
                    player_id=openrouter.link_id(link) or "")
    if not link:
        _or_ask_link(invoice_id, credits, "Мы не нашли в заказе ссылку на оплату OpenRouter.")
        return
    _or_pay(invoice_id, credits, link)


def _or_ask_link(invoice_id, credits, reason, group_note=""):
    """Просим у покупателя (новую) ссылку и ждём её в чате."""
    if _or_test():
        _set_status(invoice_id, status="dry_run", error=reason)
        _notify(f"🧪 Тест. OpenRouter, заказ {invoice_id} (${credits:g}): {reason} {group_note}\n"
                f"В боевом режиме бот попросил бы у покупателя ссылку и ждал её в чате.")
        return
    try:
        msgs = (_hooks.get("read_chat") or (lambda _i: []))(invoice_id) or []
    except Exception:
        msgs = []
    seen = max((int(m["id"]) for m in msgs if str(m.get("id") or "").isdigit()), default=0)
    _set_status(invoice_id, status="await_link", error=reason, warned_at=time.time(), seen_id=seen)
    if OR_FEE_ON_BUYER:
        _send_chat(invoice_id, MSG_OR_LINK_FEE.format(reason=reason, units=credits, credits=_or_link_credits(credits)))
    else:
        _send_chat(invoice_id, MSG_OR_LINK.format(reason=reason, units=credits))
    _notify(f"🔗 OpenRouter, заказ {invoice_id} (${credits:g}): {reason} {group_note}\n"
            f"Попросил у покупателя ссылку — оплачу, как только пришлёт.")


def _or_link_watch_once():
    """Заказы OpenRouter, ждущие ссылку: ищем её в новых сообщениях покупателя."""
    fn = _hooks.get("read_chat")
    if not fn:
        return
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        if rec.get("status") != "await_link":
            continue
        if time.time() - float(rec.get("warned_at") or time.time()) > OR_LINK_WAIT_DAYS * 86400:
            _set_status(inv, status="manual", error="покупатель не прислал ссылку")
            _notify(f"⚠️ OpenRouter, заказ {inv}: покупатель {OR_LINK_WAIT_DAYS} дн. не прислал ссылку. "
                    f"Ничего не оплачено, решите вручную.")
            continue
        msgs = fn(inv)
        if not msgs:
            continue
        seen = int(rec.get("seen_id") or 0)
        new = sorted((m for m in msgs if _is_buyer(m) and str(m.get("id") or "").isdigit() and int(m["id"]) > seen),
                     key=lambda m: int(m["id"]))
        if not new:
            continue
        _set_status(inv, seen_id=int(new[-1]["id"]))
        link = next((openrouter.find_link(m.get("message")) for m in reversed(new)
                     if openrouter.find_link(m.get("message"))), None)
        if not link:
            continue
        _set_status(inv, status="new", or_link=link, player_id=openrouter.link_id(link) or "", error="")
        threading.Thread(target=_or_pay_safe, args=(inv, rec.get("amount"), link), daemon=True).start()


def _or_pay_safe(invoice_id, credits, link):
    try:
        _or_pay(invoice_id, credits, link)
    except Exception as e:
        _set_status(invoice_id, status="error", error=_hide(e)[:300])
        _notify(f"❗ OpenRouter, заказ {invoice_id}: внутренняя ошибка, проверьте вручную.\n{_hide(e)[:300]}")


def _or_manual(invoice_id, why, extra=""):
    _set_status(invoice_id, status="manual", error=why)
    _notify(f"❗ OpenRouter, заказ {invoice_id}: {why}{extra}")


_OR_BAD_LINK = {"LINK_USED_OR_EXPIRED", "LINK_NOT_FOUND", "LINK_NOT_PAYABLE", "PAYMENT_EXPIRED"}


def _or_pay(invoice_id, credits, link):
    credits = float(credits)
    lid = openrouter.link_id(link)
    # одна ссылка — один заказ: если её уже оплачивали (или платим) по другому заказу — не трогаем
    with _lock:
        state = _load_state()
    for other, r in state.items():
        if other != str(invoice_id) and r.get("player_id") == lid and lid and \
                (r.get("or_stage") in OR_PAID_STAGES or r.get("status") == "done"):
            _or_manual(invoice_id, f"эта ссылка уже оплачивалась по заказу {other} — второй раз не плачу. "
                                   f"Свяжитесь с покупателем.")
            return

    try:
        q = openrouter.quote(link)
    except openrouter.OrError as e:
        if e.code in _OR_BAD_LINK or e.http in (404, 410, 422):
            _or_ask_link(invoice_id, credits, "Ссылка на оплату не работает: она уже оплачена или устарела.",
                         f"(ROZO: {e})")
        else:
            _or_manual(invoice_id, f"ROZO не прочитал ссылку: {_hide(e)[:200]}. Ничего не оплачено.")
        return
    merchant, original, total = q["merchant"], q["original"], q["total"]
    link_credits = round(original / (1 + OR_FEE), 2) if original else None
    head = (f"OpenRouter, заказ {invoice_id}: оплачено {credits:g} ед. "
            f"({'= $ в ссылке, 5% на покупателе' if OR_FEE_ON_BUYER else '= $ кредитов'}).\n"
            f"Ссылка: {merchant or 'получатель не указан'}, счёт ${original} "
            f"(≈ ${link_credits} кредитов), с комиссией ROZO к оплате ${total}.")
    if merchant and "openrouter" not in merchant.lower():
        _or_manual(invoice_id, f"ссылка не от OpenRouter ({merchant}) — не плачу.", "\n" + head)
        return
    if not original or not total:
        _or_manual(invoice_id, "ROZO не назвал сумму ссылки — не плачу.", f"\n{str(q['raw'])[:300]}")
        return
    overpaid = ""
    if OR_FEE_ON_BUYER:
        if original - credits > 0.10:
            _or_ask_link(invoice_id, credits, f"Ссылка на оплату — на ${original:g}, а заказ оплачен на ${credits:g}. "
                                              f"Сумма в ссылке не должна быть больше суммы заказа.", "\n" + head)
            return
        if credits - original >= OR_OVERPAY_NOTE:
            overpaid = (f"\n⚠️ Покупатель оплатил ${credits:g}, а ссылка на ${original:g} — переплата "
                        f"${credits - original:.2f}. Оплачиваю ссылку; разницу решите с покупателем.")
        cap = credits * 1.03 + 0.5
    else:
        if abs(link_credits - credits) > 0.06:
            _or_ask_link(invoice_id, credits, f"Ссылка на оплату создана на ${link_credits:g}, а в заказе "
                                              f"${credits:g}. Нужна ссылка ровно на ${credits:g}.", "\n" + head)
            return
        cap = credits * (1 + OR_FEE) * 1.03 + 0.5
    _set_status(invoice_id, or_original=original, or_credits=link_credits, or_note=overpaid)
    head += overpaid
    if total > openrouter.MAX_USD or total > cap:
        _or_manual(invoice_id, f"сумма к оплате ${total} больше допустимой — не плачу.", "\n" + head)
        return
    try:
        ok, why = openrouter.payable(openrouter.invoice_status(lid=q["link_id"]))
    except openrouter.OrError as e:
        ok, why = None, f"ROZO не ответил о статусе ссылки ({e})"
    if ok is False:
        _or_ask_link(invoice_id, credits, "Ссылка на оплату уже не действует (оплачена или истекла).",
                     f"({why})\n{head}")
        return
    if ok is None and not _or_test():
        _or_manual(invoice_id, f"{why} — не плачу.", "\n" + head)
        return

    if not openrouter.configured():
        if _or_test():
            _set_status(invoice_id, status="dry_run")
            _notify(f"🧪 Тест. {head}\nСтатус ссылки: {'можно платить' if ok else why}.\n"
                    f"Кошелёк не задан — дальше не иду. Ничего не оплачено.")
        else:
            _or_manual(invoice_id, "кошелёк не задан (OPENROUTER_WALLET_SEED) — оплатите вручную.", "\n" + head)
        return

    with openrouter._pay_lock:
        _or_pay_locked(invoice_id, credits, link, q, head)
    rec = _get_record(invoice_id) or {}
    if rec.get("or_stage") in OR_PAID_STAGES:
        _or_after_send(invoice_id, credits)


def _or_pay_locked(invoice_id, credits, link, q, head, force_test=False):
    test = force_test or _or_test()
    try:
        c = openrouter.create(link, q.get("receipt"))
    except openrouter.OrError as e:
        if e.code == "QUOTE_RECEIPT_INVALID_OR_EXPIRED":
            try:
                c = openrouter.create(link, openrouter.quote(link).get("receipt"))
            except openrouter.OrError as e2:
                e = e2
                c = None
        else:
            c = None
        if c is None:
            if e.code == "ORDER_ALREADY_ACTIVE":
                _or_manual(invoice_id, "по этой ссылке уже идёт оплата (кто-то заплатил) — не плачу.",
                           f"\n{head}\nROZO: {e}")
            elif e.code in _OR_BAD_LINK or e.http in (404, 410):
                _or_ask_link(invoice_id, credits, "Ссылка на оплату уже не действует (оплачена или истекла).",
                             f"(ROZO: {e})")
            else:
                _or_manual(invoice_id, f"ROZO не создал заказ: {_hide(e)[:200]}. Ничего не оплачено.", "\n" + head)
            return
    rozo_id = c.get("rozoPaymentId")
    src_c = c.get("source") or {}
    if not rozo_id:
        _or_manual(invoice_id, "ROZO не вернул номер заказа — не плачу.", f"\n{str(c)[:300]}")
        return
    _set_status(invoice_id, or_rozo=rozo_id)
    if str(src_c.get("chainId") or "8453") != "8453" or str(src_c.get("tokenSymbol") or "USDC").upper() != "USDC" \
            or c.get("sourceMismatch"):
        _or_manual(invoice_id, f"ROZO открыл заказ не в USDC Base ({src_c}) — не плачу.", "\n" + head)
        return
    try:
        pay = openrouter.payment(rozo_id)
    except openrouter.OrError as e:
        _or_manual(invoice_id, f"ROZO не показал реквизиты: {e}. Ничего не оплачено.", "\n" + head)
        return
    src = pay.get("source") or {}
    to = str(src.get("receiverAddress") or "").strip()
    try:
        amount = Decimal(str(src.get("amount")))
    except Exception:
        amount = None
    exp = openrouter._ts(pay.get("expiresAt") or c.get("expiresAt"))
    left = (exp - time.time()) / 60 if exp else None
    plan = (f"\nЗаказ ROZO {rozo_id}: перевести {amount} USDC (Base) на {to or '—'}"
            + (f", срок ещё {left:.0f} мин" if left is not None else ""))
    problems = []
    if not openrouter.unpaid(pay):
        problems.append(f"заказ ROZO уже не «не оплачен» ({pay.get('status')}) — возможно, деньги уже ушли")
    if str(src.get("chainId")) != "8453" or str(src.get("tokenSymbol") or "").upper() != "USDC":
        problems.append(f"реквизиты не в USDC Base ({src.get('chainId')}/{src.get('tokenSymbol')})")
    if not openrouter.ADDR_RE.match(to):
        problems.append("нет адреса получателя")
    if amount is None or amount <= 0 or amount < Decimal(str(q["total"])) - Decimal("0.01") \
            or amount > Decimal(str(q["total"])) * Decimal("1.03") + Decimal("0.5") \
            or amount > Decimal(str(openrouter.MAX_USD)):
        problems.append(f"сумма {amount} USDC не сходится с ценой ${q['total']}")
    if left is not None and left * 60 < openrouter.EXPIRY_MARGIN:
        problems.append("заказ ROZO скоро истечёт")
    try:
        ok, why = openrouter.payable(openrouter.invoice_status(rozo_id=rozo_id))
    except openrouter.OrError as e:
        ok, why = None, str(e)
    if ok is not True:
        problems.append(f"ссылку нельзя оплатить: {why}")
    try:
        bal, eth = openrouter.usdc_balance(), openrouter.eth_balance()
        wallet = f"\n👛 На кошельке {float(bal):.2f} USDC, {float(eth):.5f} ETH"
    except Exception as e:
        bal = eth = None
        wallet = f"\n👛 Баланс кошелька не узнал: {_hide(e)[:100]}"
    if bal is not None and amount is not None and bal < amount:
        problems.append(f"на кошельке мало USDC ({float(bal):.2f} < {amount})")
    if eth is not None and eth < Decimal("0.00002"):
        problems.append("на кошельке нет ETH на комиссию сети")

    if test:
        _set_status(invoice_id, status="dry_run")
        _notify(f"🧪 Тест. {head}{plan}{wallet}\n"
                + ("Проверки пройдены — в боевом режиме оплатил бы." if not problems
                   else "В боевом режиме НЕ оплатил бы: " + "; ".join(problems))
                + ("\nНичего не оплачено (проверка /or test)." if force_test
                   else "\nНичего не оплачено (OPENROUTER_DRY_RUN=1)."))
        return
    if problems:
        _or_manual(invoice_id, "не плачу: " + "; ".join(problems) + ".", f"\n{head}{plan}{wallet}")
        return

    try:
        tx_hash, raw, nonce, gas_eth = openrouter.build_transfer(to, amount)
    except Exception as e:
        _or_manual(invoice_id, f"перевод не собрался: {_hide(e)[:200]}. Ничего не оплачено.", f"\n{head}{plan}")
        return
    if eth is not None and eth < gas_eth:
        _or_manual(invoice_id, f"мало ETH на комиссию сети (нужно до {float(gas_eth):.6f}). Ничего не оплачено.",
                   wallet)
        return
    # сначала в журнал, потом в сеть: после перезапуска бот повторит ЭТУ ЖЕ транзакцию, а не новую
    _set_status(invoice_id, status="in_progress", or_stage="signed", or_tx=tx_hash, or_raw=raw, or_nonce=nonce,
                or_to=to, or_amount=str(amount), or_total=q["total"], or_signed_at=time.time())
    _cost_add(invoice_id, "openrouter", float(amount), "ROZO")
    sent, errs = openrouter.broadcast(raw)
    _set_status(invoice_id, or_stage="sent" if sent else "signed")
    if not sent:
        print(f"OpenRouter {invoice_id}: сеть не приняла перевод сразу:", errs)
    # ждём попадания в блок здесь же, под замком — следующий платёж возьмёт правильный nonce
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            if openrouter.receipt(tx_hash) is not None:
                break
        except Exception:
            pass
        time.sleep(4)


def _or_after_send(invoice_id, credits):
    """Перевод подписан: убеждаемся, что он в сети, и ждём, пока ROZO оплатит счёт."""
    rec = _get_record(invoice_id) or {}
    tx, raw, rozo_id = rec.get("or_tx"), rec.get("or_raw"), rec.get("or_rozo")
    credits = float(credits or rec.get("amount") or 0)
    info = f"\nПеревод: {openrouter.tx_link(tx)}\nЗаказ ROZO: {rozo_id}"
    if rec.get("or_stage") != "paid":
        start = time.time()                     # после перезапуска — снова ждём полный срок
        got = None
        last_push = 0
        while time.time() - start < OR_RECEIPT_WAIT:
            try:
                got = openrouter.receipt(tx)
            except Exception:
                got = None
            if got is not None:
                break
            try:
                if openrouter.nonce_used(rec.get("or_nonce")):
                    for _ in range(4):          # узлы сети могут отставать друг от друга
                        time.sleep(10)
                        got = openrouter.receipt(tx)
                        if got is not None:
                            break
                    if got is None:
                        _or_manual(invoice_id, "перевод не прошёл: его место заняла другая транзакция "
                                               "кошелька. Деньги по этому заказу, скорее всего, НЕ ушли — "
                                               "проверьте кошелёк перед повтором.", info)
                        return
                    break
            except Exception:
                pass
            if raw and time.time() - last_push > 60:
                openrouter.broadcast(raw)          # та же транзакция — повтор безопасен
                last_push = time.time()
            time.sleep(6)
        if got is None:
            _or_manual(invoice_id, f"перевод {OR_RECEIPT_WAIT // 60} мин не подтверждается сетью. "
                                   f"НЕ платите повторно — проверьте ссылку ниже.", info)
            return
        if got is False:
            _or_manual(invoice_id, "сеть отклонила перевод — USDC не ушли (списана только комиссия сети). "
                                   "Проверьте и при необходимости оплатите вручную.", info)
            _cost_add(invoice_id, "openrouter", 0, "ROZO")
            return
        _set_status(invoice_id, or_stage="paid", or_paid_at=time.time())
        rec = _get_record(invoice_id) or {}

    start = time.time()
    state = "wait"
    while time.time() - start < OR_SETTLE_WAIT:
        try:
            st = openrouter.invoice_status(rozo_id=rozo_id)
            pay = openrouter.payment(rozo_id)
            state = openrouter.settle_state(st, pay)
        except Exception:
            state = "wait"
        if state != "wait":
            break
        time.sleep(20)
    if state == "settled":
        got = rec.get("or_credits") or credits
        _set_status(invoice_id, status="done", done=[f"${got:g}"])
        _send_chat(invoice_id, MSG_OR_DONE.format(credits=got))
        _send_chat(invoice_id, MSG_DONE)
        _notify(f"✅ OpenRouter, заказ {invoice_id}: оплатил ссылку ${rec.get('or_original') or '?'}, "
                f"${got:g} кредитов у покупателя.{info}{rec.get('or_note') or ''}"
                + _profit_line(invoice_id) + openrouter.balance_line())
        return
    why = {"failed": "ROZO получил деньги, но не смог оплатить счёт Coinbase",
           "expired": "заказ ROZO истёк"}.get(state, f"ROZO {OR_SETTLE_WAIT // 60} мин не подтверждает оплату счёта")
    _or_manual(invoice_id, f"{why}. USDC ушли — НЕ платите повторно; напишите в поддержку ROZO "
                           f"(hi@rozo.ai) с номером заказа и переводом.", info)


def openrouter_check(link):
    """/or <ссылка> — прочитать ссылку (ничего не платит). /or — кошелёк.
    /or test <ссылка> — весь путь до оплаты: заказ ROZO, реквизиты, баланс; деньги НЕ отправляет."""
    if not link:
        return openrouter.startup_report()
    m = re.match(r"\s*(?:retry|повтор)\s+(\d+)\s*$", link, re.I)
    if m:
        return openrouter_retry(m.group(1))
    full = bool(re.match(r"\s*(test|тест)\b", link, re.I))
    link = openrouter.find_link(link)
    if link and full:
        q = openrouter.quote(link)
        credits = (q["original"] if OR_FEE_ON_BUYER else round(q["original"] / (1 + OR_FEE), 2)) \
            if q["original"] else 0
        head = (f"Проверка /or test: ссылка {q['merchant'] or 'получатель не указан'}, счёт ${q['original']} "
                f"(≈ ${credits} кредитов), к оплате ${q['total']}.")
        with openrouter._pay_lock:
            _or_pay_locked(f"ortest-{int(time.time())}", credits, link, q, head, force_test=True)
        return "Готово — результат проверки выше отдельным сообщением. Ничего не оплачено."
    if not link:
        return "Не вижу ссылку payments.coinbase.com/…"
    q = openrouter.quote(link)
    try:
        ok, why = openrouter.payable(openrouter.invoice_status(lid=q["link_id"]))
    except openrouter.OrError as e:
        ok, why = None, str(e)
    credits = round(q["original"] / (1 + OR_FEE), 2) if q["original"] else None
    return (f"🔗 {q['merchant'] or 'получатель не указан'}: счёт ${q['original']} (≈ ${credits} кредитов), "
            f"комиссия ROZO ${q['fee']}, к оплате ${q['total']}.\n"
            f"Статус: {'можно платить' if ok else why}.\nНичего не оплачено.")


# ---------------------------------------------------------------- Telegram Premium (Fragment)
#
# "kind": "tg_premium" — подарок Premium на 3, 6 или 12 месяцев на username покупателя через Fragment
# (тот же кошелёк, что для звёзд). Срок — из варианта заказа (или "months" в настройке карточки).

PREMIUM_USER_OPT = "username|юзер|ник|telegram|телеграм|тг|аккаунт|логин|получател"
PREMIUM_MONTHS_OPT = "срок|период|длител|подписк|месяц|тариф|вариант|premium|премиум"
PREMIUM_RECHECK_HOURS = 2

MSG_PREMIUM_ALREADY = (
    "Здравствуйте! У аккаунта {username} уже активен Telegram Premium, а подарить подписку поверх "
    "действующей Telegram не позволяет. Пришлите, пожалуйста, сюда другой username (вида @username) — "
    "Premium активируется автоматически."
)
MSG_PREMIUM_BAD = (
    "Здравствуйте! Не нашёл Telegram-аккаунт {username}. Проверьте, пожалуйста, username и пришлите его сюда "
    "одним сообщением (вида @username) — Premium активируется автоматически.\n"
    "Username можно посмотреть в Telegram: Настройки → под именем (начинается с @)."
)
MSG_PREMIUM_NONE = (
    "Здравствуйте! В заказе не указан username Telegram. Пришлите, пожалуйста, сюда username получателя "
    "одним сообщением (вида @username) — Premium активируется автоматически."
)
PREMIUM_ASK_MAX = 5           # столько раз просим username; дальше — менеджер
PREMIUM_ASK_HOURS = 48        # столько ждём username в чате
PREMIUM_WATCH_EVERY = 6       # сек между проверками чата таких заказов


def parse_premium_months(text):
    """'6 месяцев (+500 RUB)' -> 6, '1 год' -> 12, 'полгода' -> 6. Только 3, 6 или 12."""
    low = str(text or "").lower().replace("ё", "е")
    low = re.sub(r"\(\s*[+-][^)]*\)", " ", low)          # «(+500 RUB)» — надбавка к цене
    if "полгода" in low or "пол года" in low:
        return 6
    m = re.search(r"(\d+)\s*(?:мес|month|mo\b|м\b)", low)
    if m and int(m.group(1)) in (3, 6, 12):
        return int(m.group(1))
    if re.search(r"\b(?:1\s*)?(?:год|year)\b", low) or re.search(r"\b12\b", low):
        return 12
    m = re.fullmatch(r"\s*(3|6|12)\s*", low)
    return int(m.group(1)) if m else None


def _premium_parse(product, info):
    """-> (username, months, ошибка)"""
    options = _options(info or {})
    username = parse_username(_find_option(options, product.get("username_option", PREMIUM_USER_OPT)))
    if not username:
        for _, value in options:
            if "@" in value or "t.me/" in value.lower():
                username = parse_username(value)
                if username:
                    break
    months = None
    for name, value in options:
        if _option_name_match(name, product.get("username_option", PREMIUM_USER_OPT)) and \
                not _option_name_match(name, product.get("months_option", PREMIUM_MONTHS_OPT)):
            continue
        months = parse_premium_months(value) or (parse_premium_months(name) if not value else None)
        if months:
            break
    if not months:
        months = product.get("months")      # по названию карточки не гадаем: там часто «3/6/12 месяцев»
    try:
        cnt = int(float(str((info or {}).get("cnt_goods") or 1).replace(",", ".")))
    except ValueError:
        cnt = 1
    missing = [w for w, v in (("username", username), ("срок подписки", months)) if not v]
    if cnt > 1:
        missing.append(f"количество {cnt} шт. (подарить можно только одну подписку)")
    return username, (int(months) if months else None), (", ".join(missing) if missing else None)


def _deliver_premium(invoice_id, product, info, resume=None):
    title = "Telegram Premium"
    if resume:
        username, months = resume.get("player_id"), int(resume.get("amount") or 0)
        if resume.get("fragment_stage") == "paying":
            got = fragment_stars.premium_recheck(username, months, resume.get("frag_before"))
            if got:
                _premium_done(invoice_id, username, months, "после перезапуска — найдено в истории Fragment")
                return
            _set_status(invoice_id, status="manual", error="перезапуск во время оплаты Premium")
            _notify(f"❗ Заказ {invoice_id}: {title} {months} мес. для {username} — бот перезапустился во время "
                    f"оплаты через Fragment. Проверьте историю Fragment и кошелёк: {fragment_stars.wallet_link()}\n"
                    f"Повторно НЕ покупал.")
            return
    else:
        username, months, err = _premium_parse(product, info)
        if err == "username" and months:
            _set_status(invoice_id, status="new", amount=months, plan=[months])
            _premium_ask(invoice_id, months, None, "none")
            return
        if err:
            _set_status(invoice_id, status="manual", error=f"не разобраны опции: {err}")
            _notify(f"❗ Заказ {invoice_id} ({title}): не понял {err}. Выдайте вручную.\n"
                    f"Опции: {_options(info or {}) or (info or {}).get('options')}\n"
                    f"Количество: {(info or {}).get('cnt_goods')}")
            return
        _set_status(invoice_id, status="new", player_id=username, amount=months, plan=[months])

    _premium_buy_step(invoice_id, username, months)


def _premium_buy_step(invoice_id, username, months):
    """Покупка подарка Premium на username (после разбора заказа или когда покупатель прислал новый ник)."""
    title = "Telegram Premium"
    if not fragment_stars.configured():
        _set_status(invoice_id, status="manual", error="Fragment не подключён")
        _notify(f"❗ Заказ {invoice_id}: {title} {months} мес. для {username} — Fragment не подключён, выдайте вручную.")
        return

    if DRY_RUN or fragment_stars.DRY_RUN:
        q = fragment_stars.premium_quote(username, months)
        _set_status(invoice_id, status="dry_run")
        if q.get("ok"):
            pay = f"{q['to_pay']:.2f} GRAM" if q.get("to_pay") is not None else f"≈ ${q.get('usd')}"
            _notify(f"🧪 Тест. Заказ {invoice_id}: {title} {months} мес. → {username}.\n"
                    f"Fragment: к оплате {pay} (≈ ${q.get('usd')}). "
                    + (f"⚠️ {q['short']}" if q.get("short") else "Денег хватает.")
                    + "\nНичего не куплено (тестовый режим).")
        else:
            _notify(f"🧪 Тест. Заказ {invoice_id}: {title} {months} мес. → {username}: {q.get('error')}.\n"
                    f"Ничего не куплено (тестовый режим).")
        return

    def on_paying(msg_hash, before):
        _set_status(invoice_id, status="in_progress", fragment_stage="paying", frag_msg=str(msg_hash),
                    frag_before=before, route="fragment")

    r = fragment_stars.premium_buy(username, months, on_paying)
    st = r.get("status")
    if r.get("usd") is not None and st in ("done", "unconfirmed", "unknown"):
        _cost_add(invoice_id, "fragment_premium", r.get("usd"), "Fragment")
    if st == "done":
        _premium_done(invoice_id, username, months, "по истории Fragment" if r.get("via_history") else "")
        return
    if st == "bad_username":
        _premium_ask(invoice_id, months, username, "bad")
        return
    if st == "already":
        _premium_ask(invoice_id, months, username, "already")
        return
    if st in ("unconfirmed", "unknown"):
        _set_status(invoice_id, status="manual", fragment_stage="unconfirmed", frag_msg=str(r.get("msg_hash")),
                    frag_before=r.get("before"), error=r.get("error") or "Fragment не подтвердил")
        _notify(f"⏳ Заказ {invoice_id}: {title} {months} мес. для {username} — оплата ушла, но Fragment пока "
                f"не подтвердил ({r.get('error') or 'нет подтверждения'}). Повторно НЕ покупаю, "
                f"проверяю историю Fragment ещё {PREMIUM_RECHECK_HOURS} ч.\n{fragment_stars.wallet_link()}")
        threading.Thread(target=_premium_recheck_loop, args=(invoice_id, username, months, r.get("before")),
                         daemon=True).start()
        return
    _set_status(invoice_id, status="manual", error=r.get("error") or "Fragment не купил")
    _notify(f"❗ Заказ {invoice_id}: {title} {months} мес. для {username} — не купил: {r.get('error')}. "
            f"Денег не тратил — выдайте вручную или повторите: /retry {invoice_id}" + fragment_stars.balance_line())


def _premium_ask(invoice_id, months, username, why):
    """Ник не найден / уже есть Premium / ника нет — просим покупателя прислать username в чат (денег не тратили)."""
    rec = _get_record(invoice_id) or {}
    tries = int(rec.get("pu_tries") or 0) + 1
    bad = list(dict.fromkeys(list(rec.get("pu_bad") or []) + ([username.lower()] if username else [])))
    what = {"bad": f"Fragment не нашёл {username}", "already": f"у {username} уже активен Premium",
            "none": "в заказе нет username"}[why]
    if tries > PREMIUM_ASK_MAX:
        _set_status(invoice_id, status="manual", error=f"{what}; username просили {PREMIUM_ASK_MAX} раз")
        _send_chat(invoice_id, MSG_MANUAL)
        _notify(f"❗ Заказ {invoice_id}: Telegram Premium {months} мес. — {what}, покупатель уже "
                f"{PREMIUM_ASK_MAX} раз присылал неподходящий username. Ничего не куплено, выдайте вручную.")
        return
    _set_status(invoice_id, status="await_username", amount=months, player_id=username, pu_tries=tries, pu_bad=bad,
                pu_why=why, pu_since=rec.get("pu_since") or time.time(), pu_seen=_chat_max_id(invoice_id),
                error=what)
    text = {"bad": MSG_PREMIUM_BAD, "already": MSG_PREMIUM_ALREADY, "none": MSG_PREMIUM_NONE}[why]
    _send_chat(invoice_id, text.format(username=username or ""))
    _notify(f"⚠️ Заказ {invoice_id}: Telegram Premium {months} мес. — {what}. Ничего не куплено. Попросил покупателя "
            f"прислать username в чат — проверю и активирую сам" + (f" (попытка {tries})" if tries > 1 else "") + ".")


def _chat_username(text):
    """Username из сообщения покупателя: @name, t.me/name или сообщение из одного слова-ника."""
    t = str(text or "").strip()
    m = re.search(r"(?:t\.me/|telegram\.me/)([A-Za-z][A-Za-z0-9_]{4,31})\b", t, re.I) or \
        re.search(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{4,31})\b", t)
    if m:
        return "@" + m.group(1)
    m = re.fullmatch(r"[«\"']?([A-Za-z][A-Za-z0-9_]{4,31})[»\"'.!]?", t)
    return "@" + m.group(1) if m else None


def _premium_watch_once():
    """Заказы Premium, которые ждут username в чате: новый ник — проверяем и покупаем."""
    with _lock:
        state = _load_state()
    for inv, rec in state.items():
        if rec.get("status") != "await_username" or "#" in str(inv):
            continue
        product = _config.get("ggsel_products", {}).get(rec.get("config_key") or rec.get("product_id", "")) or {}
        if product.get("kind") != "tg_premium":
            continue
        if time.time() - float(rec.get("pu_checked") or 0) < PREMIUM_WATCH_EVERY:
            continue
        _set_status(inv, pu_checked=time.time())
        months = int(rec.get("amount") or 0)
        if time.time() - float(rec.get("pu_since") or time.time()) > PREMIUM_ASK_HOURS * 3600:
            _set_status(inv, status="manual", error=f"username не прислали за {PREMIUM_ASK_HOURS} ч")
            _notify(f"❗ Заказ {inv}: Telegram Premium {months} мес. — покупатель за {PREMIUM_ASK_HOURS} ч "
                    f"не прислал username. Ничего не куплено, выдайте вручную.")
            continue
        fn = _hooks.get("read_chat")
        msgs = fn(inv) if fn else None
        if not msgs:
            continue
        seen = int(rec.get("pu_seen") or 0)
        new = sorted((m for m in msgs if _is_buyer(m) and str(m.get("id") or "").isdigit() and int(m["id"]) > seen),
                     key=lambda m: int(m["id"]))
        if not new:
            continue
        _set_status(inv, pu_seen=int(new[-1]["id"]))
        name = next((u for u in (_chat_username(m.get("message")) for m in reversed(new)) if u), None)
        if not name:
            continue
        if name.lower() in (rec.get("pu_bad") or []):
            _send_chat(inv, f"{name} уже проверял — Telegram его не нашёл или на нём уже есть Premium. "
                            f"Пришлите, пожалуйста, другой username (вида @username).")
            continue
        _set_status(inv, status="new", player_id=name)
        _notify(f"🔁 Заказ {inv}: покупатель прислал username {name} — активирую Telegram Premium {months} мес.")
        threading.Thread(target=_premium_buy_step, args=(inv, name, months), daemon=True).start()


def premium_for_order(invoice_id, username, months=None):
    """/premium <заказ> @ник [3|6|12] — подарить Premium по заказу на присланный покупателем ник.
    Только если по заказу ещё ничего не оплачено. -> текст ответа."""
    invoice_id = str(invoice_id)
    if _config is None:
        load_config()
    username = _chat_username(username) or parse_username(username)
    if not username:
        return "Напишите username: /premium 12345678 @username"
    rec = _get_record(invoice_id) or {}
    key = rec.get("config_key") or rec.get("product_id")
    info = None
    if not key or not rec.get("amount"):
        try:
            import pending
            get = pending._h.get("get_order_info")
            info = get(invoice_id) if get else None
        except Exception:
            info = None
        if info:
            key = key or str(info.get("item_id") or info.get("id_goods") or "")
    product = _config.get("ggsel_products", {}).get(str(key or "")) or {}
    if product.get("kind") != "tg_premium":
        return f"Заказ {invoice_id}: это не карточка Telegram Premium на автовыдаче (товар {key or '?'})."
    status, stage = rec.get("status"), rec.get("fragment_stage")
    if status == "done":
        return f"Заказ {invoice_id} уже выдан ({rec.get('player_id')}) — повторно не покупаю."
    if stage in ("paying", "unconfirmed", "sent", "unknown") or rec.get("costs"):
        return (f"Заказ {invoice_id}: оплата через Fragment уже могла уйти ({stage or 'есть закупка'}) — повторно не покупаю. "
                f"Проверьте историю Fragment: {fragment_stars.wallet_link()}")
    if status in ("new", "in_progress"):
        return f"Заказ {invoice_id} сейчас в работе ({status}) — подождите результат."
    order_months = int(rec.get("amount") or 0) or (_premium_parse(product, info)[1] if info else None)
    if months and order_months and int(months) != int(order_months):
        return (f"Заказ {invoice_id}: в заказе {order_months} мес., а в команде {months} — проверьте. "
                f"Если всё верно, напишите без срока: /premium {invoice_id} {username}")
    months = int(months or order_months or 0)
    if months not in (3, 6, 12):
        return f"Заказ {invoice_id}: не понял срок подписки — добавьте его: /premium {invoice_id} {username} 6"
    _set_status(invoice_id, status="new", player_id=username, amount=months, plan=[months],
                config_key=str(key), product_id=str(key), error=None)
    _notify(f"🔁 Заказ {invoice_id}: Telegram Premium {months} мес. → {username} (по команде /premium) — покупаю.")
    threading.Thread(target=_premium_buy_step, args=(invoice_id, username, months), daemon=True).start()
    return f"▶️ Заказ {invoice_id}: Premium {months} мес. → {username} — покупаю через Fragment, результат придёт сообщением."


def _premium_done(invoice_id, username, months, note=""):
    _set_status(invoice_id, status="done", fragment_stage="done", done=[f"Premium {months} мес."])
    _send_chat(invoice_id, MSG_DONE)
    _notify(f"✅ Заказ {invoice_id} выдан автоматически: Telegram Premium {months} мес. → {username} (Fragment)"
            + (f", {note}" if note else "") + "." + _profit_line(invoice_id) + fragment_stars.balance_line())


def _premium_recheck_loop(invoice_id, username, months, before):
    deadline = time.time() + PREMIUM_RECHECK_HOURS * 3600
    while time.time() < deadline:
        time.sleep(120)
        rec = _get_record(invoice_id) or {}
        if rec.get("status") == "done":
            return
        if fragment_stars.premium_recheck(username, months, before):
            _premium_done(invoice_id, username, months, "подтвердилось по истории Fragment")
            return
    _notify(f"❗ Заказ {invoice_id}: Telegram Premium {months} мес. для {username} — за {PREMIUM_RECHECK_HOURS} ч. "
            f"подарок так и не появился в истории Fragment. Проверьте вручную, повторно НЕ покупал.")


def _premium_startup_report():
    cards = [k for k, v in _config.get("ggsel_products", {}).items()
             if not k.startswith("_") and v.get("kind") == "tg_premium"]
    if not cards:
        return None
    if not fragment_stars.configured():
        return "👑 Telegram Premium: Fragment не подключён — заказы пойдут на ручную выдачу"
    prices = fragment_stars.premium_prices()
    line = "👑 Telegram Premium через Fragment (карточки " + ", ".join(cards) + ")"
    if prices:
        line += "\nЦены Fragment: " + ", ".join(f"{m} мес. ${float(p[1]):.2f}" for m, p in sorted(prices.items()))
    for k in cards:
        data = _card_data(k) if "_card_data" in globals() else None
        found = []
        for opt in (data or {}).get("options") or []:
            for v in opt.get("variants") or []:
                if str(v.get("visible", 1)) == "0":
                    continue
                m = parse_premium_months(v.get("text") or v.get("value"))
                found.append(f"{m} мес." if m else f"❓«{str(v.get('text') or v.get('value'))[:30]}»")
        if found:
            line += f"\nКарточка {k}: варианты → " + ", ".join(found)
        elif data:
            line += f"\nКарточка {k}: опции {[str(o.get('label') or o.get('name')) for o in data.get('options') or []]}"
    return line


def openrouter_retry(invoice_id):
    """/or retry <заказ> — заново оплатить заказ OpenRouter, по которому деньги НЕ уходили
    (например, не хватило баланса или был лимит суммы). Все проверки ROZO — как в первый раз."""
    rec = _get_record(invoice_id)
    if not rec:
        return f"Заказа {invoice_id} нет в журнале автовыдачи."
    product = _config.get("ggsel_products", {}).get(str(rec.get("product_id")), {})
    if product.get("kind") != "openrouter":
        return f"Заказ {invoice_id} — не OpenRouter."
    if rec.get("status") == "done":
        return f"Заказ {invoice_id} уже выполнен."
    if rec.get("or_stage") in OR_PAID_STAGES or rec.get("or_tx"):
        return (f"По заказу {invoice_id} перевод уже подписан или отправлен ({rec.get('or_tx')}) — "
                f"повторно не плачу. Проверьте: {openrouter.tx_link(rec.get('or_tx'))}")
    if rec.get("status") in ("new", "in_progress"):
        return f"Заказ {invoice_id} уже в работе."
    link, credits = rec.get("or_link"), rec.get("amount")
    if not link or not credits:
        return f"В заказе {invoice_id} нет ссылки или суммы — нужна новая ссылка от покупателя."
    _set_status(invoice_id, status="new", error="")
    threading.Thread(target=_or_pay_safe, args=(invoice_id, credits, link), daemon=True).start()
    return f"Запустил оплату заказа {invoice_id} (${float(credits):g}) заново — результат придёт отдельным сообщением."
