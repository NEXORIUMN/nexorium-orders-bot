"""
ByPrice Digital Goods Portal (bypriceactivate.pro) — Store API v1: покупка ключей с баланса кабинета.
Ключи Fortnite Crew активируются на том же сайте (bypriceactivate.pro/fortnite).

Переменная окружения (только в Railway):
    BPA_API_KEY  - API-токен из кабинета ByPrice (stk_…), раздел API-токенов.
                   Подходят и другие имена (BYPRICE_API_KEY, BPA_TOKEN…), а также любая переменная со значением stk_….
    BPA_BASE     - необязательно: адрес сайта, если не bypriceactivate.pro (например https://287.bypriceactivate.pro)

API: авторизация «Authorization: Bearer stk_…», ответы в обёртке {"data": …}, суммы — в миллионных долях USDT
(*_micro), покупка — POST /api/v1/store/orders с заголовком Idempotency-Key (тот же ключ — тот же заказ, без дубля).
"""

import os
import re
import threading
import time

import requests

DEFAULT_BASES = ["https://287.bypriceactivate.pro", "https://bypriceactivate.pro"]
PRODUCTS_TTL = 5 * 60
MICRO = 1_000_000


def _token():
    for name in ("BPA_API_KEY", "BYPRICE_API_KEY", "BPA_TOKEN", "BYPRICE_TOKEN", "BPA_KEY", "BYPRICE_KEY",
                 "BYPRICEACTIVATE_API_KEY", "BYPRICEACTIVATE_TOKEN", "BYPRICE_STORE_TOKEN", "STORE_API_TOKEN"):
        value = os.getenv(name, "").strip().strip('"').strip("'").strip()
        if value:
            return value.split()[-1], name          # «Bearer stk_…» -> «stk_…»
    for name, value in os.environ.items():           # переменная с любым именем, но значением stk_…
        value = value.strip().strip('"').strip("'").strip()
        if value.startswith("stk_") and " " not in value:
            return value, name
    return "", None


TOKEN, TOKEN_VAR = _token()
_base = {"url": os.getenv("BPA_BASE", "").strip().rstrip("/") or None}
_cache = {"products": (0, None)}
_moved = {}
_lock = threading.Lock()


class ByPriceError(Exception):
    def __init__(self, code, message, status=0):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def configured():
    return bool(TOKEN)


def hide(text):
    text = str(text)
    if TOKEN and len(TOKEN) > 8:
        text = text.replace(TOKEN, "stk_***")
    return text


def _http(method, url, headers, body=None, params=None):
    try:
        from curl_cffi import requests as creq     # как браузер: сайт может стоять за защитой от ботов
        return creq.request(method, url, headers=headers, json=body, params=params, impersonate="chrome", timeout=30)
    except ImportError:
        return requests.request(method, url, headers=headers, json=body, params=params, timeout=30)


def _request(method, path, body=None, params=None, idem=None):
    if not TOKEN:
        raise ByPriceError("NO_TOKEN", "нет API-токена ByPrice (BPA_API_KEY)")
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}
    if idem:
        headers["Idempotency-Key"] = idem
    bases = [_base["url"]] if _base["url"] else DEFAULT_BASES
    last = None
    for base in bases:
        try:
            r = _http(method, base + path, headers, body, params)
        except Exception as e:
            last = ByPriceError("NETWORK", hide(e)[:200])
            continue
        if r.status_code in (401, 403, 404) and not _base["url"] and base != bases[-1]:
            last = ByPriceError(str(r.status_code), hide(r.text)[:200], r.status_code)
            continue                                   # токен мог быть выдан на другом адресе сайта
        try:
            data = r.json()
        except Exception:
            data = None
        if r.status_code >= 400 or data is None:
            code, msg = r.status_code, r.text
            if isinstance(data, dict):
                detail = data.get("detail") or data.get("error") or data.get("message")
                if isinstance(detail, dict):
                    code, msg = detail.get("code") or r.status_code, detail.get("message") or detail
                elif detail:
                    msg = detail
            moved = re.search(r"(https?://[^/\s\"']+)/api/v1/store", str(msg))
            if (str(code).upper() == "API_MOVED" or moved) and moved and moved.group(1) != base and not _moved.get(path):
                # «API_MOVED Use https://287.bypriceactivate.pro/api/v1/store» — API этого аккаунта на другом адресе
                _base["url"] = moved.group(1)
                _moved[path] = True
                try:
                    return _request(method, path, body, params, idem)
                finally:
                    _moved.pop(path, None)
            raise ByPriceError(str(code), hide(msg)[:300], r.status_code)
        _base["url"] = base
        return data.get("data", data) if isinstance(data, dict) else data
    raise last or ByPriceError("NETWORK", "сайт ByPrice не ответил")


def micro(value):
    try:
        return int(value) / MICRO
    except (TypeError, ValueError):
        return None


def me():
    return _request("GET", "/api/v1/store/me") or {}


def wallet():
    return _request("GET", "/api/v1/store/wallet") or {}


def balance():
    """Сколько можно потратить, USDT (с учётом кредита)."""
    w = wallet()
    return micro(w.get("purchasing_power_micro", w.get("balance_micro")))


def _get_retry(path, params=None, tries=4):
    """GET с повтором, пока ByPrice обновляет склад («SERVICE_UNAVAILABLE: Stock is updating; retry shortly»)."""
    for n in range(tries):
        try:
            return _request("GET", path, params=params)
        except ByPriceError as e:
            busy = (e.status or 0) >= 500 or e.code in ("NETWORK", "SERVICE_UNAVAILABLE") or "retry" in e.message.lower()
            if not busy or n == tries - 1:
                raise
            time.sleep(3 * 2 ** n)       # 3, 6, 12 с


def products(fresh=False):
    with _lock:
        ts, items = _cache["products"]
        if items is not None and not fresh and time.time() - ts < PRODUCTS_TTL:
            return items
    try:
        data = _get_retry("/api/v1/store/products", params={"limit": 200, "offset": 0})
    except ByPriceError:
        with _lock:
            ts, items = _cache["products"]
        if items is not None and time.time() - ts < 6 * 3600:
            return items                  # склад обновляется — берём прошлый список (наличие проверит сам заказ)
        raise
    items = data if isinstance(data, list) else (data or {}).get("items") or (data or {}).get("products") or []
    with _lock:
        _cache["products"] = (time.time(), items)
    return items


def product(product_key):
    return _get_retry(f"/api/v1/store/products/{product_key}", tries=2) or {}


def price(item):
    return micro(item.get("price_micro_usdt"))


def available(item, qty=1):
    if item.get("active") is False:
        return False
    if item.get("availability") == "in_stock":
        return int(item.get("available_quantity") or 0) >= qty
    return item.get("availability") in ("on_demand", "backorder", None)


def create_order(product_key, quantity, idem):
    return _request("POST", "/api/v1/store/orders", idem=idem,
                    body={"items": [{"product_key": product_key, "quantity": int(quantity)}]}) or {}


def create_order_items(items, idem):
    """Несколько товаров одним заказом: {product_key: количество}."""
    return _request("POST", "/api/v1/store/orders", idem=idem,
                    body={"items": [{"product_key": k, "quantity": int(n)} for k, n in items.items()]}) or {}


def get_order(public_id):
    return _get_retry(f"/api/v1/store/orders/{public_id}", tries=2) or {}


def deliveries(public_id):
    data = _request("GET", f"/api/v1/store/orders/{public_id}/deliveries")
    return data if isinstance(data, list) else (data or {}).get("deliveries") or (data or {}).get("items") or []


FAILED = {"FAILED", "CANCELED", "CANCELLED", "REFUNDED", "REJECTED", "EXPIRED", "ERROR"}


def status_line():
    """Строка для отчёта о запуске."""
    if not TOKEN:
        return None
    try:
        who = me()
        bal = balance()
        return (f"ByPrice (bypriceactivate.pro): подключён ({who.get('email') or 'аккаунт'}), "
                f"баланс {bal:.2f} USDT" if bal is not None else "ByPrice: подключён")
    except ByPriceError as e:
        return f"⚠️ ByPrice: токен из {TOKEN_VAR} не принят ({e.code} {e.message[:120]})"
    except Exception as e:
        return f"⚠️ ByPrice: сайт не ответил ({hide(e)[:120]})"
