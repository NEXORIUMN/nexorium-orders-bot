"""
Проверка статуса ключа на bypriceactivate.pro (страница «Проверка кода»), без активации.

Страница отправляет форму POST /query/lookup и возвращает HTML с результатом:
«Fortnite Crew · Готово · Покупка начислена на Epic Games аккаунт · Ник игрока …».
Название поля формы бот узнаёт сам: сервер на неверное поле отвечает 422 со списком нужных полей.
"""

import html as html_lib
import json
import re
import time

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


# ================================================================ активация Fortnite через чат (код Epic от покупателя)
#
# Бот делает то же, что покупатель на странице /fortnite: отправляет форму «ключи + код Epic» (POST /fortnite),
# получает страницу подтверждения с ником (/fortnite/{id}/confirm), подтверждает (POST …/confirm с csrf_token)
# и следит за статусом (GET /fortnite/{id}/status.json). Названия полей формы берутся со страницы,
# поэтому смена названий на сайте не ломает активацию. Код Epic нигде не сохраняется и не печатается.

from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

_EPIC_CODE_RE = re.compile(r'authorization_?code"?\s*[:=]\s*"?([0-9a-f]{32})', re.I)
_EPIC_NULL_RE = re.compile(r'authorization_?code"?\s*[:=]\s*null', re.I)
_PUBLIC_ID_RE = re.compile(r"/fortnite/([A-Za-z0-9_-]{6,64})(?=/confirm|/status|/retry|/reauth|[\"'?#\s]|$)")
_NOT_IDS = {"form-token", "session", "stock", "orders", "activate", "prepare"}


def extract_epic_code(text):
    """Код Epic из сообщения покупателя: весь текст страницы {"authorizationCode": "…"}, ссылка с ?code=… или сам код."""
    t = str(text or "")
    m = _EPIC_CODE_RE.search(t) or re.search(r"[?&]code=([0-9a-f]{32})\b", t, re.I)
    if m:
        return m.group(1).lower()
    m = re.fullmatch(r"\s*[«\"']?([0-9a-f]{32})[»\"']?\s*", t, re.I)
    return m.group(1).lower() if m else None


def epic_not_signed_in(text):
    """Покупатель прислал страницу Epic без кода (authorizationCode: null) — вход не выполнен."""
    return bool(_EPIC_NULL_RE.search(str(text or "")))


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.loose, self.labels = [], [], {}
        self._form = self._area = self._label = None
        self._label_text = ""

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._form = {"action": a.get("action", ""), "method": a.get("method", "get").lower(), "fields": []}
            self.forms.append(self._form)
        elif tag in ("input", "textarea", "select", "button"):
            f = {"tag": tag, "name": a.get("name", ""), "type": a.get("type", "").lower(), "id": a.get("id", ""),
                 "value": "" if tag == "textarea" else a.get("value", ""), "placeholder": a.get("placeholder", ""),
                 "aria": a.get("aria-label", "")}
            (self._form["fields"] if self._form is not None else self.loose).append(f)
            if tag == "textarea":
                self._area = f
        elif tag == "label":
            self._label, self._label_text = a.get("for", ""), ""

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea":
            self._area = None
        elif tag == "label":
            if self._label:
                self.labels[self._label] = re.sub(r"\s+", " ", self._label_text).strip()
            self._label = None

    def handle_data(self, data):
        if self._area is not None:
            self._area["value"] += data
        if self._label is not None:
            self._label_text += data


def _forms(page):
    p = _Forms()
    try:
        p.feed(page or "")
    except Exception:
        pass
    for f in p.forms + [{"fields": p.loose}]:
        for x in f["fields"]:
            x["label"] = p.labels.get(x["id"], "")
    return p.forms, p.loose


def _desc(f):
    return " ".join(str(f.get(k) or "") for k in ("name", "id", "placeholder", "label", "aria")).lower()


def _activation_form(page):
    """Форма активации на /fortnite -> (action, поле ключей, поле кода Epic, скрытые поля, кнопки) или ошибка."""
    forms, loose = _forms(page)
    for form in forms + [{"action": "", "method": "post", "fields": loose}]:
        fields = [f for f in form["fields"] if f.get("name")]
        codes = next((f for f in fields if f["tag"] == "textarea" and re.search(r"vb800|fncrew|code|код", _desc(f))
                      and not re.search(r"epic|auth|ответ|response", _desc(f))), None)
        epic = next((f for f in fields if f is not codes and f["type"] not in ("hidden", "submit", "checkbox", "radio")
                     and f["tag"] in ("textarea", "input") and re.search(r"epic|auth|ответ|response|redirect", _desc(f))),
                    None)
        if codes and epic:
            hidden = {f["name"]: f["value"] for f in fields if f["type"] == "hidden"}
            buttons = {f["name"]: f["value"] for f in fields if f["tag"] == "button" and f.get("value")}
            return {"action": form.get("action") or "/fortnite", "codes": codes["name"], "epic": epic["name"],
                    "hidden": hidden, "buttons": buttons}, None
    names = sorted({f.get("name") for fm in forms for f in fm["fields"] if f.get("name")}
                   | {f.get("name") for f in loose if f.get("name")})
    return None, "на странице не нашёл форму «ключи + код Epic» (поля: " + (", ".join(names) or "нет") + ")"


def _page_error(page):
    """Текст ошибки со страницы ByPrice (если есть)."""
    for m in re.finditer(r'(?is)<([a-z0-9]+)[^>]*class="[^"]*(?:error|alert|danger|invalid|flash|toast|notice)[^"]*"[^>]*>'
                         r"(.*?)</\1>", page or ""):
        t = re.sub(r"\s+", " ", _text(m.group(2))).strip()
        if len(t) > 3:
            return t[:300]
    text = _text(page or "")
    for ln in text.split("\n"):
        if re.search(r"ошибк|error|неверн|invalid|устар|истек|истёк|expired|не найден|not found|использован|"
                     r"already used|недостаточно|out of stock|нет в наличии|failed|не удалось", ln, re.I):
            return ln[:300]
    return None


_NICK_LABELS = r"(?:Ник(?: игрока| в Epic| аккаунта)?|Никнейм|Nickname|Display name|Player name|Epic(?:-| )?аккаунт|" \
               r"Аккаунт Epic|Epic account|Аккаунт|Account)"


def _nick(page):
    text = _text(page or "")
    m = re.search(_NICK_LABELS + r"\s*[:：]?\s*\n\s*([^\n]{2,40})", text) or \
        re.search(_NICK_LABELS + r"\s*[:：]\s*([^\n]{2,40})", text)
    return m.group(1).strip() if m else None


def epic_issue(error):
    """Ошибка про код Epic (устарел / неверный / вход) — у покупателя нужно попросить новый код."""
    e = str(error or "").lower()
    return bool(re.search(r"epic|авториз|authoriz|вход|sign.?in|login|одноразов|one-?time|устар|истек|истёк|expired", e))


class Activation:
    """Одна активация: сессия сайта (куки) живёт в памяти бота, пока заказ не подтверждён."""

    def __init__(self, base=None):
        self.base = (base or BASE).rstrip("/")
        self.public_id = None
        self.confirm_action = None
        self.confirm_data = {}
        self.nick = None
        try:
            from curl_cffi import requests as creq
            self.s = creq.Session(impersonate="chrome")
        except ImportError:
            import requests
            self.s = requests.Session()
            self.s.headers["User-Agent"] = UA

    def _get(self, path):
        return self.s.get(urljoin(self.base + "/", path.lstrip("/")), timeout=30)

    def _post(self, path, data, referer):
        headers = {"Referer": referer, "Origin": self.base}
        return self.s.post(urljoin(self.base + "/", path.lstrip("/")), data=data, headers=headers, timeout=60)

    def form_info(self):
        """Только прочитать форму (для /crewtest без кода). -> (описание, ошибка)."""
        r = self._get("/fortnite")
        if r.status_code != 200:
            return None, f"/fortnite: HTTP {r.status_code}"
        form, err = _activation_form(r.text)
        return form, err

    def prepare(self, keys, epic_code):
        """
        Ключи + код Epic -> страница подтверждения. Ничего не покупает и не активирует.
        -> {"ok": True, "nick", "public_id"} или {"ok": False, "error", "epic": bool (нужен новый код)}
        """
        try:
            r = self._get("/fortnite")
        except Exception as e:
            return {"ok": False, "error": f"сайт активации не ответил: {str(e)[:120]}", "epic": False}
        if r.status_code != 200:
            return {"ok": False, "error": f"страница активации: HTTP {r.status_code}", "epic": False}
        form, err = _activation_form(r.text)
        if not form:
            return {"ok": False, "error": err, "epic": False}
        data = dict(form["hidden"])
        data.update(form["buttons"])
        data[form["codes"]] = "\n".join(keys)
        data[form["epic"]] = epic_code
        try:
            r = self._post(form["action"], data, self.base + "/fortnite")
        except Exception as e:
            return {"ok": False, "error": f"сайт активации не ответил: {str(e)[:120]}", "epic": False}
        page, url = r.text or "", str(getattr(r, "url", "") or "")
        if "json" in str(r.headers.get("content-type") or ""):
            try:
                data = r.json()
            except Exception:
                data = {}
            pid = str(data.get("public_id") or data.get("order_id") or data.get("id") or "") or None
            if pid and r.status_code < 400:
                self.public_id, self.nick = pid, data.get("nickname") or data.get("display_name") or data.get("nick")
                self.confirm_action = f"/fortnite/{pid}/confirm"
                return {"ok": True, "nick": self.nick, "public_id": pid}
            msg = str(data.get("detail") or data.get("error") or data.get("message") or data)[:300]
            return {"ok": False, "error": f"HTTP {r.status_code}: {msg}", "epic": epic_issue(msg)}
        ids = [m.group(1) for m in _PUBLIC_ID_RE.finditer(url + " " + page) if m.group(1) not in _NOT_IDS]
        forms, _ = _forms(page)
        confirm = next((f for f in forms if "/confirm" in str(f.get("action"))), None)
        if confirm or (ids and r.status_code < 400 and "/confirm" in url):
            action = str(confirm.get("action")) if confirm else urlparse(url).path
            pid = next((m.group(1) for m in _PUBLIC_ID_RE.finditer(action)), None) or (ids[0] if ids else None)
            self.public_id = pid
            self.confirm_action = action
            self.confirm_data = {f["name"]: f["value"] for f in (confirm or {}).get("fields", [])
                                 if f.get("name") and f["type"] in ("hidden", "")}
            self.nick = _nick(page)
            return {"ok": True, "nick": self.nick, "public_id": pid}
        error = _page_error(page) or f"HTTP {r.status_code}: страница подтверждения не открылась"
        return {"ok": False, "error": error, "epic": epic_issue(error)}

    def confirm(self):
        """Подтвердить активацию (после проверки ника). -> {"ok": True, "public_id"} или {"ok": False, "error"}."""
        if not self.confirm_action:
            return {"ok": False, "error": "нет страницы подтверждения"}
        referer = urljoin(self.base + "/", self.confirm_action.lstrip("/"))
        try:
            r = self._post(self.confirm_action, dict(self.confirm_data), referer)
        except Exception as e:
            return {"ok": False, "error": f"сайт активации не ответил: {str(e)[:120]}", "unknown": True}
        url, page = str(getattr(r, "url", "") or ""), r.text or ""
        if r.status_code >= 500:     # шлюз/сервер упал — подтверждение могло и пройти: «неизвестно», не отказ
            return {"ok": False, "error": _page_error(page) or f"HTTP {r.status_code}", "unknown": True}
        if r.status_code >= 400:
            return {"ok": False, "error": _page_error(page) or f"HTTP {r.status_code}"}
        if not self.public_id:
            self.public_id = next((m.group(1) for m in _PUBLIC_ID_RE.finditer(url + " " + page)
                                   if m.group(1) not in _NOT_IDS), None)
        err = _page_error(page) if "/confirm" in url else None
        if err and not re.search(r"очеред|queue|обработ|process", err, re.I):
            return {"ok": False, "error": err}
        return {"ok": True, "public_id": self.public_id}

    def status(self):
        return order_status(self.public_id, self.base, self.s)


def site_issue(err):
    """Сбой связи с сайтом активации (таймаут, 5xx), а не ответ про код или ключ."""
    return bool(re.search(r"не ответил|timed? ?out|timeout|connection|HTTP 5\d\d|curl: \(\d+\)", str(err or ""), re.I))


def site_ok(base=None):
    """Сайт активации отвечает и форма на месте? -> (True/False, ошибка)."""
    try:
        form, err = Activation(base).form_info()
    except Exception as e:
        return False, str(e)[:150]
    return bool(form), err


_DONE_ST = {"done", "completed", "complete", "success", "succeeded", "credited", "fulfilled", "finished", "delivered"}
_FAIL_ST = {"failed", "error", "cancelled", "canceled", "rejected", "refunded", "expired"}


def order_status(public_id, base=None, session=None):
    """
    Статус активации -> {"ok": True, "state": "done"|"failed"|"login"|"work", "nick", "raw"} или {"ok": False, "error"}.
    """
    if not public_id:
        return {"ok": False, "error": "нет номера активации"}
    base = (base or BASE).rstrip("/")
    try:
        if session is None:
            import requests
            session = requests
        r = session.get(f"{base}/fortnite/{public_id}/status.json", timeout=30)
    except Exception as e:
        return {"ok": False, "error": f"сайт не ответил: {str(e)[:120]}"}
    if r.status_code != 200:
        return {"ok": False, "error": f"HTTP {r.status_code}"}
    try:
        data = r.json()
    except Exception:
        return {"ok": False, "error": "ответ не JSON"}
    raw = json.dumps(data, ensure_ascii=False)[:400]
    st = str(data.get("status") or data.get("state") or "").lower()
    items = data.get("items") or data.get("purchases") or []
    item_st = [str((i or {}).get("status") or (i or {}).get("state") or "").lower() for i in items if isinstance(i, dict)]
    nick = data.get("nickname") or data.get("display_name") or data.get("epic_display_name")
    if "login" in st or any("login" in s for s in item_st):
        state = "login"
    elif st in _DONE_ST or (item_st and all(s in _DONE_ST for s in item_st)):
        state = "done"
    elif st in _FAIL_ST or (item_st and all(s in _FAIL_ST for s in item_st)):
        state = "failed"
    elif item_st and all(s in _DONE_ST | _FAIL_ST for s in item_st):
        state = "partial"
    else:
        state = "work"
    return {"ok": True, "state": state, "nick": nick, "raw": raw}


# ---------------------------------------------------------------- наличие активаций (Apple-сток) на странице /fortnite

_STOCK_CACHE = {"t": 0.0, "data": None, "base": None}


def _stock_kind(name):
    """«4 500 V-Bucks» -> ("vb", 4500); «Fortnite Crew» -> ("crew", 1); остальное -> None."""
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    m = re.search(r"(\d[\d\s.,]*)\s*(?:v-?bucks|в-?бакс)", n, re.I)
    if m and not re.search(r"pack|набор|pass|пропуск", n, re.I):
        return "vb", int(re.sub(r"[\s.,]", "", m.group(1)))
    if re.search(r"\bcrew\b|отряд", n, re.I) and not re.search(r"pack|набор", n, re.I):
        return "crew", 1
    return None


def activation_stock(base=None, max_age=120):
    """Сколько активаций сайт может сделать сейчас: {("vb", 4500): 0, ("crew", 1): 410, …} или None (не прочитали).
    Это блок «Available stock» на странице /fortnite (там же сайт пишет «временно нет свободного Apple-стока»)."""
    base = (base or BASE).rstrip("/")
    if _STOCK_CACHE["data"] is not None and _STOCK_CACHE["base"] == base and time.time() - _STOCK_CACHE["t"] < max_age:
        return _STOCK_CACHE["data"]
    try:
        r = Activation(base)._get("/fortnite")
        if r.status_code != 200:
            return None
        lines = [ln.strip() for ln in _text(r.text).split("\n") if ln.strip()]
    except Exception:
        return None
    out = {}
    for i, ln in enumerate(lines[:-1]):
        kind = _stock_kind(ln)
        nxt = lines[i + 1].replace(" ", "")
        if kind and kind not in out and re.fullmatch(r"\d{1,7}", nxt):
            out[kind] = int(nxt)
    if not out:
        return None
    _STOCK_CACHE.update(t=time.time(), data=out, base=base)
    return out


def stock_issue(error):
    """Ответ сайта «временно нет свободного Apple-стока, коды не использованы» — подождать, а не отдавать ключ."""
    e = str(error or "").lower()
    return bool(re.search(r"(нет свободного|no free|out of|not enough|недостаточно).{0,40}(сток|stock)|"
                          r"временно нет|temporar|сток[а-я]* нет|stock.{0,20}(unavailable|empty)", e))


def _epic_field(fields):
    return next((f for f in fields if f.get("name") and f["type"] not in ("hidden", "submit", "checkbox", "radio")
                 and f["tag"] in ("textarea", "input") and re.search(r"epic|auth|ответ|response|redirect", _desc(f))),
                None)


def _codes_field(fields):
    return next((f for f in fields if f.get("name") and f["tag"] in ("textarea", "input")
                 and f["type"] not in ("hidden", "submit", "checkbox", "radio")
                 and re.search(r"vb\d|fncrew|activation code|code|код", _desc(f))
                 and not re.search(r"epic|auth|ответ|response", _desc(f))), None)


def reauth(public_id, keys, epic_code, base=None):
    """
    Заказ активации в статусе needs_login («New sign-in needed»): открыть его по ключу (страница «Open my order»,
    новая покупка не делается) и отправить свежий код Epic того же аккаунта. -> {"ok": True} | {"ok": False, "error", "epic"}
    Надписи на странице заказа до отправки кода (например «Epic authorization expired» — это статус заказа)
    ошибкой не считаются: ответ сайта оцениваем только после отправки кода Epic.
    """
    act = Activation(base)
    path = f"/fortnite/{public_id}"
    try:
        r = act._get(path)
    except Exception as e:
        return {"ok": False, "error": f"сайт не ответил: {str(e)[:120]}", "epic": False}
    page, url = r.text or "", str(getattr(r, "url", "") or "")
    opened, visited, status_note = False, set(), None
    for _ in range(5):
        forms, loose = _forms(page)
        cands = forms + [{"action": "", "fields": loose}]
        epic_form = next((f for f in cands if _epic_field(f["fields"])), None)
        codes_form = next((f for f in cands if _codes_field(f["fields"]) and not _epic_field(f["fields"])), None)
        form = epic_form or (codes_form if not opened else None)
        if form is None:
            # кнопка/ссылка «обновить вход» на отдельную страницу
            link = next((m.group(1) for m in re.finditer(r'href="([^"]*(?:reauth|re-?login|sign-?in|login)[^"]*)"', page, re.I)
                         if m.group(1) not in visited and "epicgames.com" not in m.group(1)), None)
            status_note = status_note or _page_error(page)
            if not link:
                break
            visited.add(link)
            try:
                r = act._get(link)
            except Exception as e:
                return {"ok": False, "error": f"сайт не ответил: {str(e)[:120]}", "epic": False}
            page, url = r.text or "", str(getattr(r, "url", "") or "")
            continue
        fields = form["fields"]
        epic, codes = _epic_field(fields), _codes_field(fields)
        data = {f["name"]: f["value"] for f in fields if f.get("name") and f["type"] == "hidden"}
        data.update({f["name"]: f["value"] for f in fields if f["tag"] == "button" and f.get("name") and f.get("value")})
        if codes:
            data[codes["name"]] = "\n".join(keys)
        if epic:
            data[epic["name"]] = epic_code
        action = form.get("action") or urlparse(url).path or path
        try:
            r = act._post(action, data, url or act.base + path)
        except Exception as e:
            return {"ok": False, "error": f"сайт не ответил: {str(e)[:120]}", "epic": False}
        page, url = r.text or "", str(getattr(r, "url", "") or "")
        if not epic:
            # открыли заказ по ключу; ошибкой считаем только отказ сайта или ту же форму ключа снова
            opened = True
            if r.status_code >= 400:
                msg = _page_error(page) or f"HTTP {r.status_code}"
                return {"ok": False, "error": f"заказ не открылся по ключу: {msg}", "epic": False}
            status_note = _page_error(page)
            continue
        err = _page_error(page)
        if r.status_code >= 400 or (err and not re.search(r"очеред|queue|обработ|process|continu|продолж|success|успеш",
                                                         err, re.I)):
            st = order_status(public_id, base, act.s)      # надпись могла остаться со старого статуса — проверяем
            if st.get("ok") and st["state"] in ("work", "done"):
                return {"ok": True}
            msg = err or f"HTTP {r.status_code}"
            return {"ok": False, "error": msg, "epic": epic_issue(msg)}
        return {"ok": True}
    st = order_status(public_id, base, act.s)
    if st.get("ok") and st["state"] in ("work", "done"):
        return {"ok": True}
    return {"ok": False, "error": "на странице заказа не нашёл поле для нового входа Epic"
                                  + (f" (на странице: {status_note[:150]})" if status_note else ""), "epic": False}
