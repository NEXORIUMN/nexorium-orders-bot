"""
Клиент MZR Games Public API (https://mzr-doc.upgrow.uz) — второй поставщик для PUBG UC и наборов.

Что важно про MZR:
  * Ключ передаётся в заголовке X-API-Key. Много запросов с неверным ключом = вечный бан IP,
    поэтому после первого ответа «Invalid API Key» клиент выключается до перезапуска бота.
  * Ключа идемпотентности нет. Вместо него каждая покупка подписывается полем comment
    (номер заказа GGSel + номер части), а перед повтором бот ищет заказ по этой подписи
    (GET /v1/orders?comment=...). Если исход неясен — второй раз не покупаем.
  * UC (PUBG Mobile) покупаются синхронно: запрос ждёт результата до 10 минут.
    PUBG Web и прочие игры отвечают сразу, результат смотрим по GET /v1/orders/:id.
  * Статусы заказа: NEW, PROCESSING, COMPLETED, CANCELED (CANCELED = деньги вернулись).

Переменные окружения:
    MZR_API_KEY       - ключ из бота MZR Games
    MZR_CALLBACK_URL  - адрес для их уведомлений (обязателен у PUBG Web и других игр).
                        Бот уведомления не читает, а сам проверяет статус заказа,
                        поэтому по умолчанию стоит безопасный служебный адрес.
"""

import os
import re
import time

import requests

API = "https://mzr-games.upgrow.uz/v1"
KEY = os.getenv("MZR_API_KEY", "").strip()
CALLBACK_URL = os.getenv("MZR_CALLBACK_URL", "").strip() or "https://example.com/nexorium-mzr-callback"

_disabled = {"why": None}      # неверный ключ — больше не стучимся (иначе бан IP)
_cache = {}                     # список -> (время, товары)
CACHE_TTL = 60


class MzrError(Exception):
    """definitive=True — MZR точно ничего не списал и заказ не создан."""

    def __init__(self, message, http_status=None, definitive=True, order_id=None):
        super().__init__(f"{http_status}: {message}" if http_status else str(message))
        self.message = str(message)
        self.http_status = http_status
        self.definitive = definitive
        self.order_id = order_id

    @property
    def no_money(self):
        return "balance" in self.message.lower() and "refund" not in self.message.lower()


def configured():
    return bool(KEY) and not _disabled["why"]


def disabled_reason():
    return _disabled["why"]


def secrets():
    return [KEY] if KEY else []


def _message(data):
    if isinstance(data, list):
        return "; ".join(map(str, data))
    if isinstance(data, dict):
        for k in ("error", "message", "detail", "non_field_errors"):
            v = data.get(k)
            if v:
                return "; ".join(map(str, v)) if isinstance(v, list) else str(v)
        return "; ".join(f"{k}: {v}" for k, v in data.items())[:300]
    return str(data)[:300]


def _request(method, path, body=None, params=None, timeout=30):
    if not KEY:
        raise MzrError("не задан MZR_API_KEY")
    if _disabled["why"]:
        raise MzrError(_disabled["why"])
    headers = {"X-API-Key": KEY, "Accept": "application/json"}
    for attempt in range(4):
        try:
            r = requests.request(method, API + path, json=body, params=params,
                                 headers=headers, timeout=timeout)
        except requests.RequestException as e:
            # сеть: запрос мог дойти — для покупок это «исход неизвестен»
            raise MzrError(f"сеть: {type(e).__name__}", None, definitive=False) from None
        if r.status_code == 429 and attempt < 3:
            time.sleep(min(int(r.headers.get("Retry-After") or 5 * 2 ** attempt), 60))
            continue
        break
    try:
        data = r.json()
    except Exception:
        data = r.text[:300]
    if r.status_code in (401, 403):
        _disabled["why"] = f"MZR отклонил ключ ({_message(data)}) — MZR выключен до перезапуска, проверьте MZR_API_KEY"
        raise MzrError(_disabled["why"], r.status_code)
    if r.status_code >= 500 or r.status_code == 429:
        raise MzrError(_message(data) or "ошибка сервера", r.status_code, definitive=False)
    if r.status_code >= 400:
        oid = data.get("order_id") if isinstance(data, dict) else None
        raise MzrError(_message(data), r.status_code, definitive=True, order_id=oid)
    return data


# ---------------------------------------------------------------- каталог

def _offers(kind, fresh=False):
    now = time.time()
    if not fresh and kind in _cache and now - _cache[kind][0] < CACHE_TTL:
        return _cache[kind][1]
    data = _request("GET", f"/topup/{kind}/offers")
    items = data if isinstance(data, list) else []
    _cache[kind] = (now, items)
    return items


def pubg_offers(fresh=False):
    """Пакеты UC (PUBG Mobile): [{id, title, unit_price, stock}]"""
    return _offers("pubgMobile", fresh)


def web_offers(fresh=False):
    """PUBG Web Purchase: наборы, Prime и т.п."""
    return _offers("pubgWeb", fresh)


def recharge_offers(fresh=False):
    """Пакеты прочих игр."""
    return _offers("recharge", fresh)


def categories(fresh=False):
    """Все категории: [{id, name, is_auto, ...}]"""
    now = time.time()
    if not fresh and "cat" in _cache and now - _cache["cat"][0] < CACHE_TTL * 10:
        return _cache["cat"][1]
    data = _request("GET", "/category")
    items = data if isinstance(data, list) else []
    _cache["cat"] = (now, items)
    return items


def game_guide(category_id, fresh=False):
    """Как купить игру через API: {"purchase": {"url": ...}, "fields": [...], "packages": [...]}"""
    key = f"guide:{category_id}"
    now = time.time()
    if not fresh and key in _cache and now - _cache[key][0] < CACHE_TTL:
        return _cache[key][1]
    data = _request("GET", f"/topup/recharge/docs/{int(category_id)}")
    data = data if isinstance(data, dict) else {}
    _cache[key] = (now, data)
    return data


def guide_kind(guide):
    """Какой список покупки у игры: pubgMobile / pubgWeb / recharge / freeFire / jawaker; коды -> None."""
    url = str((guide.get("purchase") or {}).get("url") or "")
    m = re.search(r"/topup/([A-Za-z]+)/offers/", url)
    return m.group(1) if m else None


def balance():
    return float(_request("GET", "/getMe").get("balance") or 0)


# ---------------------------------------------------------------- заказы

def find_order(comment):
    """Заказ с этой подписью или None."""
    data = _request("GET", "/orders", params={"comment": comment})
    items = data if isinstance(data, list) else []
    items = [o for o in items if str(o.get("comment") or "") == comment]
    return items[0] if items else None


def get_order(order_id):
    return _request("GET", f"/orders/{int(order_id)}")


def buy_uc(offer_id, player_id, comment):
    """
    Синхронная покупка UC. -> (order_id, "COMPLETED" | "PROCESSING" | "CANCELED", текст)
    MzrError(definitive=False) — исход неизвестен.
    """
    data = _request("POST", f"/topup/pubgMobile/offers/{int(offer_id)}/purchase",
                    {"player_id": str(player_id), "comment": comment}, timeout=660)
    if not isinstance(data, dict):
        raise MzrError(f"непонятный ответ: {str(data)[:200]}", definitive=False)
    oid = data.get("order_id")
    if data.get("success") is False:
        return oid, "CANCELED", str(data.get("error") or data.get("message") or "не выдано")
    if str(data.get("order_status") or "").lower() == "processing":
        return oid, "PROCESSING", ""
    if data.get("success") is True:
        return oid, "COMPLETED", ""
    raise MzrError(f"непонятный ответ: {str(data)[:200]}", definitive=False, order_id=oid)


def buy_topup(kind, offer_id, player_id, comment, extra=None):
    """PUBG Web / прочие игры: ответ сразу. -> (order_id, "PROCESSING" | "CANCELED", текст)"""
    body = {"player_id": str(player_id), "callback_url": CALLBACK_URL, "comment": comment}
    body.update(extra or {})
    try:
        data = _request("POST", f"/topup/{kind}/offers/{int(offer_id)}/purchase", body)
    except MzrError as e:
        if e.order_id and e.definitive:
            return e.order_id, "CANCELED", e.message     # отказ сразу, деньги вернулись
        raise
    if not isinstance(data, dict) or not data.get("order_id"):
        raise MzrError(f"непонятный ответ: {str(data)[:200]}", definitive=False)
    if data.get("success") is False:
        return data["order_id"], "CANCELED", str(data.get("message") or "не выдано")
    return data["order_id"], "PROCESSING", ""


# ---------------------------------------------------------------- разбор названий

def uc_amount(title):
    """«60 UC» -> 60, «8100 UC» -> 8100; WOW Coins, наборы и прочее -> None."""
    t = str(title or "").lower()
    m = re.fullmatch(r"\s*(?:pubg\s*(?:mobile)?\s*)?(\d[\d,\s]*)\s*uc\s*(?:global)?\s*", t)
    return int(re.sub(r"[,\s]", "", m.group(1))) if m else None


def status_line():
    if not KEY:
        return ""
    if _disabled["why"]:
        return "⚠️ " + _disabled["why"]
    try:
        return f"💳 MZR Games: баланс ${balance():.2f}"
    except MzrError as e:
        return f"⚠️ MZR Games: {e.message[:150]}"
