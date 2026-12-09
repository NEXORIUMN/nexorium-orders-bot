"""
PacketUP HUB (packetuphub.com) — оптовая платформа: коды, пополнения по ID и claim-ссылки
(покупатель открывает личную ссылку и выполняет инструкции — например, Fortnite Crew).

REST API v1, каждый запрос подписан HMAC-SHA256. Переменные окружения (только в Railway):
    PACKETUP_KEY     - id API-ключа (kh_…), создаётся в кабинете PacketUP HUB
    PACKETUP_SECRET  - секрет ключа (sk_…)
Нужные права ключа: catalog:read, orders:write, orders:read, balance:read.
"""

import hashlib
import hmac
import json
import os
import threading
import time
from urllib.parse import urlencode

import requests

BASE = "https://packetuphub.com"
CATALOG_TTL = 10 * 60


def _env(*names):
    for name in names:
        value = os.getenv(name, "").strip().strip('"').strip("'").strip()
        if value:
            return value, name
    return "", None


KEY, KEY_VAR = _env("PACKETUP_KEY", "PACKETUP_KEY_ID", "PACKETUP_API_KEY", "PACKETUP_ID", "PACKETUPHUB_KEY")
SECRET, SECRET_VAR = _env("PACKETUP_SECRET", "PACKETUP_API_SECRET", "PACKETUP_SECRET_KEY", "PACKETUPHUB_SECRET")
# обе части в одной переменной («kh_… sk_…» или «kh_…:sk_…»)
for _blob in (KEY, SECRET):
    _kh = next((t for t in _blob.replace(":", " ").replace(",", " ").split() if t.startswith("kh_")), "")
    _sk = next((t for t in _blob.replace(":", " ").replace(",", " ").split() if t.startswith("sk_")), "")
    if _kh and _sk:
        KEY, SECRET = _kh, _sk
if KEY.startswith("sk_") and SECRET.startswith("kh_"):   # перепутаны местами
    KEY, SECRET = SECRET, KEY


def missing():
    out = []
    if not KEY:
        out.append("PACKETUP_KEY (id ключа kh_…)")
    if not SECRET:
        out.append("PACKETUP_SECRET (секрет sk_…)")
    return out


class PacketUpError(Exception):
    def __init__(self, code, message, status=0):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def configured():
    return bool(KEY and SECRET)


def secrets():
    return [s for s in (KEY, SECRET) if s]


def _hide(text):
    text = str(text)
    for s in secrets():
        text = text.replace(s, "***")
    return text


def _request(method, path, body=None, idem=None, params=None):
    """Подписанный запрос: подпись = HMAC(secret, ts \\n METHOD \\n path?query \\n sha256(body) [\\n idem])."""
    if not configured():
        raise PacketUpError("NOT_CONFIGURED", "не заданы PACKETUP_KEY / PACKETUP_SECRET")
    query = ("?" + urlencode(params)) if params else ""
    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if body is not None else b""
    ts = str(int(time.time()))
    lines = [ts, method.upper(), path + query, hashlib.sha256(raw).hexdigest()]
    if idem:
        lines.append(idem)
    sig = hmac.new(SECRET.encode("utf-8"), "\n".join(lines).encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {"X-Api-Key": KEY, "X-Timestamp": ts, "X-Signature": sig, "Accept": "application/json"}
    if raw:
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    try:
        r = requests.request(method, BASE + path + query, data=raw or None, headers=headers, timeout=30)
    except Exception as e:
        raise PacketUpError("NETWORK", _hide(e)[:150])
    try:
        data = r.json()
    except Exception:
        data = {}
    if r.status_code >= 400:
        # ошибки в формате RFC 9457: type / title / detail / code
        code = data.get("code") or str(data.get("type") or "").rsplit("/", 1)[-1] or f"HTTP {r.status_code}"
        raise PacketUpError(code, _hide(data.get("detail") or data.get("title") or r.text[:200]), r.status_code)
    return data


_cache = {"ts": 0, "items": []}
_cache_lock = threading.Lock()


def products(fresh=False):
    """Все товары с вашими ценами: [{sku, name, product, denomination, category, region, kind, price, available, …}]."""
    with _cache_lock:
        if not fresh and _cache["items"] and time.time() - _cache["ts"] < CATALOG_TTL:
            return _cache["items"]
        items, params = [], {}
        for _ in range(50):
            data = _request("GET", "/v1/products", params=params or None)
            items += data.get("items") or data.get("data") or []
            cursor = data.get("next_cursor") or data.get("cursor") or (data.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
            params = {"cursor": cursor}
        _cache.update(ts=time.time(), items=items)
        return items


def balance():
    return _request("GET", "/v1/balance")


def create_order(sku, idem, quantity=1, uid=None, zone=None):
    body = {"sku": sku, "quantity": quantity}
    if uid:
        body["uid"] = uid
    if zone:
        body["zone"] = zone
    return _request("POST", "/v1/orders", body=body, idem=idem)


def get_order(order_id):
    return _request("GET", f"/v1/orders/{order_id}")


def search(query, limit=30):
    """Поиск по каталогу для команды /pup. -> текст."""
    words = [w for w in str(query or "").lower().split() if w]
    if not words:
        return "Пример: /pup fortnite crew"
    if not configured():
        return "PacketUP HUB не подключён: добавьте в Railway PACKETUP_KEY и PACKETUP_SECRET."
    try:
        items = products()
    except PacketUpError as e:
        return f"❌ Каталог PacketUP HUB не получен: {e.code} {e.message}"
    found = [it for it in items
             if all(w in " ".join(str(it.get(k) or "") for k in ("name", "product", "category", "region",
                                                                  "denomination", "sku")).lower() for w in words)]
    lines = [f"🔎 PacketUP HUB: «{query}» — найдено {len(found)}"]
    for it in found[:limit]:
        avail = "" if it.get("available", True) else " · ❌ нет в наличии"
        lines.append(f"• {it.get('name')} [{it.get('kind')}/{it.get('category')}, {it.get('region') or '—'}] "
                     f"· ${it.get('price')} · sku {it.get('sku')}{avail}")
    if len(found) > limit:
        lines.append(f"…и ещё {len(found) - limit}, уточните запрос")
    return "\n".join(lines)


def status_line():
    """Строка для стартового сообщения бота."""
    if not configured():
        if KEY or SECRET:
            return "⚠️ PacketUP HUB: не хватает переменной " + ", ".join(missing())
        return None
    try:
        b = balance()
        return f"📦 PacketUP HUB: подключён, баланс ${b.get('available')} (в резерве ${b.get('held')})"
    except PacketUpError as e:
        return f"⚠️ PacketUP HUB: не подключился — {e.code} {e.message}"
