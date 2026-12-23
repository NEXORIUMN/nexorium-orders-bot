"""
Проверка статуса ключа на bypriceactivate.pro (страница «Проверка кода»), без активации.

Страница отправляет форму POST /query/lookup и возвращает HTML с результатом:
«Fortnite Crew · Готово · Покупка начислена на Epic Games аккаунт · Ник игрока …».
Название поля формы бот узнаёт сам: сервер на неверное поле отвечает 422 со списком нужных полей.
"""

import html as html_lib
import json
import re

BASE = "https://bypriceactivate.pro"
LOOKUP = BASE + "/query/lookup"
CANDIDATE_FIELDS = ["codes", "code", "keys", "key", "activation_codes", "query"]
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_state = {"field": None}


def _post(data, base=None):
    base = (base or BASE).rstrip("/")
    headers = {"Referer": base + "/query", "Origin": base,
               "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"}
    url = base + "/query/lookup"
    try:
        from curl_cffi import requests as creq   # как настоящий Chrome (на случай защиты от ботов)
        return creq.post(url, data=data, headers=headers, impersonate="chrome", timeout=30)
    except ImportError:
        import requests
        return requests.post(url, data=data, headers={**headers, "User-Agent": UA}, timeout=30)


def _required_fields(resp):
    """Из ответа 422 сервера: какие поля формы он ждёт."""
    try:
        detail = resp.json().get("detail")
    except Exception:
        return []
    names = []
    for item in detail if isinstance(detail, list) else []:
        loc = item.get("loc") if isinstance(item, dict) else None
        if isinstance(loc, list) and loc and str(loc[-1]) not in names and str(loc[-1]) != "body":
            names.append(str(loc[-1]))
    return names


def _text(page):
    page = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", page)
    page = re.sub(r"(?s)<[^>]+>", "\n", page)
    page = html_lib.unescape(page)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in page.split("\n")]
    return "\n".join(ln for ln in lines if ln)


_LABELS = ("активационный код", "activation code", "aktivasyon kodu", "激活码")
_NICK = r"(?:Ник игрока|Player name|Oyuncu adı|玩家名称)"
_DONE_WORDS = ("готово", "выполнено", "активирован", "активировано", "done", "completed", "activated", "success")


def parse(page, key):
    """HTML результата -> {done, status, nick, snippet}. Страница бывает на русском и на английском."""
    text = _text(page)
    low = text.lower()
    pos = low.find(key.lower())
    lines = text.split("\n")
    # карточка результата: [товар, статус, описание, «Активационный код / Activation code», КЛЮЧ, …].
    # Над формой ввода тоже есть «Activation code» + ключ — берём последнее такое место, где выше есть статус.
    label = None
    for i, ln in enumerate(lines[:-1]):
        if ln.lower().startswith(_LABELS) and lines[i + 1].strip().lower() == key.lower():
            before = " ".join(lines[max(0, i - 3):i]).lower()
            if "check another code" in before or "проверить другой код" in before:
                continue          # это поле формы, а не результат
            label = i
    status, desc = "", ""
    if label is not None:
        before = lines[max(0, label - 3):label]
        if len(before) == 3:
            status, desc = before[1], before[2]
        elif len(before) == 2:
            status, desc = before[0], before[1]
        elif before:
            status = before[0]
    nick = None
    tail = "\n".join(lines[label:label + 12]) if label is not None else text
    m = re.search(_NICK + r"\s*\n\s*([^\n]{1,40})", tail)
    if m:
        nick = m.group(1).strip()
    card = f"{status} {desc}".lower()
    done = (any(w in card for w in ("начислен", "credited")) or status.lower() in _DONE_WORDS) \
        and not any(w in card for w in ("не начислен", "не активирован", "not credited", "not activated"))
    snippet = " · ".join(ln for ln in (status, desc) if ln)[:300]
    if not snippet:
        # карточку результата не нашли (сайт поменял страницу) — покажем текст вокруг ключа, чтобы поправить разбор
        around = text[max(0, pos - 300):pos + 500] if pos >= 0 else text[-800:]
        snippet = " · ".join(ln for ln in around.split("\n") if ln)[:700]
    return {"done": bool(done), "status": status, "desc": desc, "nick": nick, "snippet": snippet,
            "key_found": pos >= 0, "parsed": bool(status)}


def check_key(key, base=None):
    """
    -> {"ok": True, "done": bool, "status": str, "nick": str|None, "snippet": str, "field": str}
       или {"ok": False, "error": str}
    """
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "пустой ключ"}
    fields = [_state["field"]] if _state["field"] else list(CANDIDATE_FIELDS)
    tried = set()
    last_err = "нет ответа"
    while fields:
        field = fields.pop(0)
        if not field or field in tried:
            continue
        tried.add(field)
        try:
            resp = _post({field: key}, base)
        except Exception as e:
            return {"ok": False, "error": f"сайт не ответил: {str(e)[:150]}"}
        if resp.status_code == 422:
            need = [f for f in _required_fields(resp) if f not in tried]
            fields = need + fields
            last_err = f"422 (поле «{field}» не подошло)"
            continue
        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}: {resp.text[:150]}"
            if resp.status_code in (403, 429, 503):
                break
            continue
        body = resp.text or ""
        ctype = str(resp.headers.get("content-type") or "")
        if "json" in ctype:
            # на случай, если сайт отдаёт JSON
            try:
                data = resp.json()
            except Exception:
                data = {}
            text = json.dumps(data, ensure_ascii=False)
            done = bool(re.search(r"\"(done|completed|activated|used)\"|начислен", text, re.I))
            _state["field"] = field
            return {"ok": True, "done": done, "status": text[:80], "nick": None, "snippet": text[:300], "field": field}
        result = parse(body, key)
        if not result["key_found"] and not result["status"]:
            last_err = f"поле «{field}»: в ответе нет результата по ключу"
            continue
        _state["field"] = field
        return {"ok": True, "field": field, **result}
    return {"ok": False, "error": last_err}
