"""
Внутренний API кабинета продавца GGSel (seller.ggsel.com/api/v1) — тот же, что использует сам кабинет.

Официальный API продавца не отдаёт статус из колонки «Доставка» (Ожидает / Авто / Доставлен),
а кабинет отдаёт: поле delivery_status = pending / auto / shipped. Нужны куки кабинета:

    GGSEL_CABINET_COOKIES - значение заголовка cookie у запроса orders?q=… в DevTools кабинета
    GGSEL_CABINET_AUTH    - значение заголовка authorization у того же запроса, если он там есть
                            (необязательно)

Куки — как пароль от кабинета: только в Railway Variables. Если кабинет разлогинит —
бот напишет, что куки устарели, их нужно скопировать заново.
"""

import os
import time

BASE = "https://seller.ggsel.com/api/v1"
COOKIES = os.getenv("GGSEL_CABINET_COOKIES", "").strip()
AUTH = os.getenv("GGSEL_CABINET_AUTH", "").strip()
PAGE_LIMIT = 100       # заказов за запрос (если кабинет даёт меньше — листаем дальше)
MAX_PAGES = 300
PAUSE = 0.3
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

DELIVERY_NAMES = {"pending": "Ожидает", "auto": "Авто", "shipped": "Доставлен"}
NOT_PAID = {"created", "new", "unpaid", "canceled", "cancelled", "expired", "failed", "refunded", "returned"}


class CabinetError(Exception):
    pass


class CabinetAuthError(CabinetError):
    pass


def _cookie_header(raw):
    raw = (raw or "").strip()
    return raw[7:].strip() if raw.lower().startswith("cookie:") else raw


def _auth_header(raw):
    raw = (raw or "").strip()
    return raw[14:].strip() if raw.lower().startswith("authorization:") else raw


def configured():
    return bool(COOKIES or AUTH)


def secrets():
    out = [s for s in (_cookie_header(COOKIES), _auth_header(AUTH)) if s]
    for part in _cookie_header(COOKIES).split(";"):
        value = part.split("=", 1)[-1].strip()
        if len(value) >= 12:
            out.append(value)
    return out


def _hide(text):
    text = str(text)
    for secret in secrets():
        text = text.replace(secret, "***")
    return text


def _request(method, path, params=None, body=None, referer="https://seller.ggsel.com/orders"):
    headers = {"accept": "application/json, text/plain, */*", "referer": referer}
    if method != "GET":
        headers["origin"] = "https://seller.ggsel.com"
    if body is not None:
        headers["content-type"] = "application/json"
    if COOKIES:
        headers["cookie"] = _cookie_header(COOKIES)
    if AUTH:
        headers["authorization"] = _auth_header(AUTH)
    url = BASE + path
    try:
        try:
            from curl_cffi import requests as creq   # притворяется Chrome (как браузер кабинета)
            r = creq.request(method, url, params=params, json=body, headers=headers, impersonate="chrome",
                             timeout=30)
        except ImportError:
            import requests
            r = requests.request(method, url, params=params, json=body, headers={**headers, "user-agent": UA},
                                 timeout=30)
    except Exception as e:
        raise CabinetError(_hide(f"кабинет GGSel не ответил: {e}")[:200])
    if r.status_code in (401, 403, 419):
        raise CabinetAuthError("кабинет GGSel не пустил — куки устарели, скопируйте GGSEL_CABINET_COOKIES заново")
    if r.status_code not in (200, 201):
        raise CabinetError(_hide(f"кабинет GGSel ответил кодом {r.status_code}: {r.text[:200]}"))
    try:
        return r.json()
    except Exception:
        # вместо данных пришла страница входа — сессия кончилась
        raise CabinetAuthError("кабинет GGSel вернул страницу вместо данных — куки устарели, "
                               "скопируйте GGSEL_CABINET_COOKIES заново")


def _get(path, params):
    return _request("GET", path, params)


def orders_page(page, limit=PAGE_LIMIT, q=""):
    data = _get("/orders", {"q": q, "limit": limit, "page": page})
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise CabinetError("кабинет вернул неожиданный ответ на список заказов")
    return items, (data.get("pagination") or {})


def order_date(order, parse):
    """Дата заказа как в таблице кабинета — дата оплаты (если нет — создания)."""
    return parse(order.get("payment_date")) or parse(order.get("created_at"))


def iter_orders(since, parse, progress=None):
    """
    Заказы от новых к старым (кабинет сортирует по дате оплаты), пока не станут старше since.
    since — datetime в том же виде, что возвращает parse; None — все заказы.
    """
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        items, pag = orders_page(page)
        if not items:
            return
        fresh, oldest = 0, None
        for order in items:
            key = order.get("number") or order.get("id")
            if key in seen:
                continue
            seen.add(key)
            fresh += 1
            dt = order_date(order, parse)
            if dt is not None and (oldest is None or dt < oldest):
                oldest = dt
            yield order
        if progress:
            progress(page, len(seen))
        if fresh == 0:
            return                      # кабинет не листает дальше
        if since is not None and oldest is not None and oldest < since:
            return
        try:
            if page >= int(pag.get("total_pages") or 0) > 0:
                return
        except (TypeError, ValueError):
            pass
        time.sleep(PAUSE)


def find_order(number):
    """Заказ по номеру (поиск кабинета) или None."""
    items, _ = orders_page(1, limit=10, q=str(number))
    for order in items:
        if str(order.get("number") or order.get("id")) == str(number):
            return order
    return None


def check():
    """Проверка доступа: (True, текст) или (False, причина)."""
    if not configured():
        return False, "не задан GGSEL_CABINET_COOKIES"
    try:
        items, _ = orders_page(1, limit=1)
    except CabinetError as e:
        return False, str(e)
    return True, f"доступ есть (последний заказ {items[0].get('number') if items else '—'})"


# ---------------------------------------------------------------- отзывы и промокоды

PROMO_REFERER = "https://seller.ggsel.com/promo-codes/create"


def reviewed_orders(score=5, limit=100):
    """Заказы с оценкой score (как фильтр «5 ★» в кабинете), от новых к старым."""
    data = _get("/orders", {"filter[review_score]": score, "q": "", "limit": limit, "page": 1})
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise CabinetError("кабинет вернул неожиданный ответ на список заказов с отзывами")
    return items


def order_detail(number):
    """Карточка заказа: review_score, review_text, chat_id и т.д."""
    data = _get(f"/orders/{number}", None)
    item = data.get("data") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        raise CabinetError(f"кабинет вернул неожиданный ответ по заказу {number}")
    return item


def promo_prepare(discount_percent, activation_limit, starts_at):
    """Шаг 1: черновик промокода с нашими настройками (ещё не активен). -> {"id", "code"}."""
    draft = (_request("GET", "/promo_codes/draft", referer=PROMO_REFERER) or {}).get("data") or {}
    pid, code = draft.get("id"), draft.get("code")
    if not pid:
        raise CabinetError("кабинет не выдал черновик промокода")
    if not code:
        code = (_request("GET", "/promo_codes/generate_code", referer=PROMO_REFERER) or {}).get("code")
    if not code:
        raise CabinetError("кабинет не сгенерировал код промокода")
    body = {"promo_code": {"code": code, "discount_percent": str(discount_percent), "starts_at": starts_at,
                           "ends_at": None, "activation_limit": activation_limit, "applies_to_all_offers": True}}
    saved = (_request("PUT", f"/promo_codes/{pid}", body=body, referer=PROMO_REFERER) or {}).get("data") or {}
    return {"id": pid, "code": saved.get("code") or code}


def promo_activate(pid):
    """Шаг 2: опубликовать промокод. -> данные промокода (status.slug == "active")."""
    data = (_request("PATCH", f"/promo_codes/{pid}/activate", referer=PROMO_REFERER) or {}).get("data") or {}
    slug = (data.get("status") or {}).get("slug")
    if slug != "active":
        raise CabinetError(f"промокод {pid} не активировался (статус {slug or '?'})")
    return data
