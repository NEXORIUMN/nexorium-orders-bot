"""
Промокод за отзыв 5⭐: бот находит в кабинете GGSel заказы с оценкой 5, создаёт новый одноразовый
промокод (3%, бессрочный, ко всем товарам) и отправляет его покупателю в чат заказа.

С need_request (по умолчанию включено) промокод получает только тот, кто сам попросил его в чате заказа:
«ХОЧУ ПРОМО», «промик», «промокод» и т. п. Заказ с отзывом 5⭐ ждёт такого сообщения wait_days дней,
порядок не важен — просьба, написанная до отзыва, тоже считается.
Просьбу без отзыва бот тоже видит (список чатов GGSel): отвечает «оставьте отзыв — промокод придёт сам»
и выдаёт промокод, когда появится отзыв 5⭐; отзыв ниже — вопрос в группу (см. watch_chats).

Работает через кабинет продавца (нужен GGSEL_CABINET_COOKIES, как для /pending).
Настройки — products.json → review_promo.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import ggsel_cabinet as cab

STATE_DIR = os.getenv("STATE_DIR", ".").strip() or "."
STATE_FILE = os.path.join(STATE_DIR, "review_promo.json")
MSK = timezone(timedelta(hours=3))
DONE_LIMIT = 5000

DEFAULTS = {
    "enabled": True,
    "discount_percent": 3,
    "activation_limit": 1,
    "min_score": 5,
    "min_text": 0,          # минимум букв/цифр в тексте отзыва (0 — промокод и за отзыв без текста)
    "check_every": 180,     # сек между проверками отзывов
    "scan": 100,            # сколько последних заказов с оценкой 5 смотреть
    "max_per_cycle": 10,    # больше новых отзывов за раз — подозрительно (сбой), не рассылаем
    "need_request": True,   # промокод только тем, кто написал в чат «ХОЧУ ПРОМО» и т. п.
    "wait_days": 14,        # сколько дней после отзыва ждать такой просьбы
    "chat_per_cycle": 20,   # не больше стольких чатов читать за одну проверку
}

MSG_PROMO = (
    "🎁 Спасибо за отзыв! Ваш персональный промокод на скидку {discount}% на следующую покупку в нашем магазине:\n"
    "{code}\n\n"
    "Промокод одноразовый, без срока действия и подходит ко всем нашим товарам — введите его при оплате заказа.\n"
    "Будем рады видеть вас снова 💙"
)
PROMO_MARK = "@@PROMO@@"     # в сообщениях покупателю заменяется на PROMO_LINE (см. fill)
# просьба покупателя: «хочу промо», «промик», «промокод», «promo», «хочу скидку»…
_REQUEST_RE = re.compile(r"(?<![а-яa-z])пр[оа]м|promo|хочу\s*скидк", re.I)

MSG_NEED_REVIEW = (
    "🎁 Промокод будет! Осталось оставить отзыв о заказе ⭐ — после этого промокод придёт в этот чат "
    "автоматически в течение нескольких минут."
)

_hooks = {"notify": None, "send_chat": None, "read_chat": None, "list_chats": None}
_cfg = dict(DEFAULTS)
_lock = threading.Lock()
_status = {"auth_broken": False, "last_ok": None, "last_error": None, "started": False}


# ---------------------------------------------------------------- настройка и состояние

def setup(notify, send_chat, config=None, read_chat=None, list_chats=None):
    _hooks.update(notify=notify, send_chat=send_chat, read_chat=read_chat, list_chats=list_chats)
    _cfg.clear()
    _cfg.update(DEFAULTS)
    _cfg.update(config or {})
    # жёсткие пределы: не больше 3% и ровно 1 активация на код, что бы ни стояло в настройках
    try:
        disc = float(_cfg.get("discount_percent") or 0)
    except (TypeError, ValueError):
        disc = 0
    if not 0 < disc <= cab.MAX_PROMO_DISCOUNT:
        disc = cab.MAX_PROMO_DISCOUNT
    _cfg["discount_percent"] = int(disc) if disc == int(disc) else disc
    _cfg["activation_limit"] = cab.MAX_PROMO_ACTIVATIONS
    if _cfg.get("need_request") and not read_chat:
        print("Промокоды за отзывы: нет чтения чата — промокоды только по команде /promo.")
    if not _cfg.get("enabled"):
        print("Промокоды за отзывы выключены (products.json → review_promo.enabled).")
        return
    if not cab.configured():
        print("Промокоды за отзывы: нет GGSEL_CABINET_COOKIES — не запускаю.")
        return
    if not _status["started"]:
        _status["started"] = True
        threading.Thread(target=_loop, name="review-promo", daemon=True).start()


def active():
    """Работает ли автоматическая выдача прямо сейчас (для текста покупателю)."""
    return bool(_cfg.get("enabled")) and cab.configured() and not _status["auth_broken"] \
        and (not _cfg.get("need_request") or bool(_hooks.get("read_chat")))


# Текст магазина про промокод — один для всех сообщений покупателю (готовый заказ, код, ключ Crew),
# в любом режиме: «ХОЧУ ПРОМО» в чате бот обработает сам, а если кабинет GGSel недоступен — ответит менеджер.
PROMO_LINE = ("🎁 За оставленный отзыв вы получите промокод на следующую покупку со скидкой от 3% до 10% — "
              "постоянным клиентам максимальная скидка🔥\n"
              "❗️Для того чтобы его получить - оставьте отзыв и напишите менеджеру в чат \"ХОЧУ ПРОМО\"")


def fill(text):
    """Подставляет в сообщение покупателю строку про промокод (PROMO_LINE)."""
    if PROMO_MARK not in str(text):
        return text
    return str(text).replace(PROMO_MARK, PROMO_LINE)


def _load():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("done", {})
            data.setdefault("pending", {})
            return data
    except Exception:
        pass
    return {"done": {}, "pending": {}}


def _save(data):
    os.makedirs(STATE_DIR, exist_ok=True)
    if len(data["done"]) > DONE_LIMIT:
        items = sorted(data["done"].items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))
        data["done"] = dict(items[-DONE_LIMIT:])
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def _notify(text):
    fn = _hooks.get("notify")
    if fn:
        try:
            fn(text)
        except Exception as e:
            print("Промокоды за отзывы: уведомление не отправилось", e)


def _starts_at():
    return datetime.now(MSK).strftime("%Y-%m-%d 00:00")


def _text_ok(text):
    return len(re.findall(r"\w", str(text or ""))) >= int(_cfg.get("min_text", 2))


def _short(text, n=80):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def wants_promo(text):
    """Похоже ли сообщение покупателя на просьбу о промокоде."""
    return bool(_REQUEST_RE.search(str(text or "").lower().replace("ё", "е")))


def _is_buyer(msg):
    return str(msg.get("buyer")).lower() in ("1", "true", "yes") and \
        str(msg.get("deleted") or "0").lower() in ("0", "false", "none", "")


def _find_request(msgs):
    """Первое сообщение покупателя с просьбой о промокоде или None."""
    for m in sorted(msgs or [], key=lambda m: int(m.get("id")) if str(m.get("id") or "").isdigit() else 0):
        if _is_buyer(m) and wants_promo(m.get("message")):
            return m
    return None


def _next_delay(age):
    """Как часто перечитывать чат заказа, который ждёт просьбы: первые сутки — каждую проверку, потом реже."""
    base = max(60, int(_cfg.get("check_every", 180)))
    if age < 86400:
        return base
    if age < 3 * 86400:
        return max(base, 900)
    return max(base, 3600)


# ---------------------------------------------------------------- проверка отзывов

def _loop():
    time.sleep(30)
    while True:
        try:
            once()
        except Exception as e:
            print("Промокоды за отзывы: ошибка", cab._hide(e)[:200])
        try:
            if not _status["auth_broken"]:
                watch_chats()
        except cab.CabinetAuthError as e:
            _auth_failed(e)
        except Exception as e:
            _status["chats_error"] = cab._hide(e)[:150]
            print("Промокоды: чаты не проверены —", _status["chats_error"])
        time.sleep(max(60, int(_cfg.get("check_every", 180))))


def _auth_failed(e):
    if not _status["auth_broken"]:
        _status["auth_broken"] = True
        _notify(f"⚠️ Промокоды за отзывы остановлены: {e}. Пока куки не обновлены, на «ХОЧУ ПРОМО» в чатах "
                f"бот не ответит — промокоды выдавайте вручную (или /promo НОМЕР_ЗАКАЗА).")


def once():
    """Одна проверка: новые отзывы 5⭐ с текстом -> промокод покупателю."""
    try:
        items = cab.reviewed_orders(score=int(_cfg["min_score"]), limit=int(_cfg["scan"]))
    except cab.CabinetAuthError as e:
        _auth_failed(e)
        return
    except cab.CabinetError as e:
        _status["last_error"] = str(e)
        return
    if _status["auth_broken"]:
        _status["auth_broken"] = False
        _notify("✅ Промокоды за отзывы снова работают — доступ к кабинету GGSel восстановлен.")
    _status["last_ok"], _status["last_error"] = time.time(), None
    nums = [str(o.get("number") or o.get("id")) for o in items if o.get("number") or o.get("id")]
    with _lock:
        state = _load()
        if not state.get("baseline"):
            # первый запуск: по уже оставленным отзывам промокоды не рассылаем
            for n in nums:
                state["done"].setdefault(n, {"skip": "отзыв был до включения", "ts": time.time()})
            state["baseline"] = time.time()
            _save(state)
            _notify(f"🎁 Промокоды за отзывы 5⭐ включены: {_cfg['discount_percent']}%, одноразовые, ко всем товарам. "
                    f"Уже оставленные отзывы ({len(nums)}) пропускаю — за них промокод можно выдать командой "
                    f"/promo НОМЕР_ЗАКАЗА.")
            return
        done = dict(state["done"])
        pending = dict(state["pending"])
    if int(_cfg.get("min_text") or 0) <= 0:   # отзывы без текста тоже получают промокод
        done = {k: v for k, v in done.items() if (v or {}).get("skip") != "отзыв без текста"}
    # любой оплаченный статус (paid, completed, …), кроме отмен и возвратов — как в /pending
    new = [o for o in items
           if str(o.get("number") or o.get("id")) not in done
           and int(o.get("review_score") or 0) >= int(_cfg["min_score"])
           and str(o.get("status") or "paid").lower() not in cab.NOT_PAID]
    new.sort(key=lambda o: str(o.get("payment_date") or o.get("created_at") or ""))
    if _cfg.get("need_request"):
        _once_request(new, pending)
        return
    if len(new) > int(_cfg["max_per_cycle"]) and not pending:
        with _lock:
            state = _load()
            for o in new:
                state["done"].setdefault(str(o.get("number") or o.get("id")),
                                         {"skip": "слишком много сразу", "ts": time.time()})
            _save(state)
        _notify(f"⚠️ Промокоды за отзывы: сразу {len(new)} новых отзывов 5⭐ — похоже на сбой, промокоды по ним "
                f"не отправлял. Если нужно — /promo НОМЕР_ЗАКАЗА.")
        return
    for num in list(pending):
        if num not in {str(o.get("number") or o.get("id")) for o in new}:
            new.append({"number": num, "review_score": 5})
    for order in new:
        num = str(order.get("number") or order.get("id"))
        try:
            _handle(num)
        except cab.CabinetAuthError as e:
            _auth_failed(e)
            return
        except Exception as e:
            _status["last_error"] = f"заказ {num}: {cab._hide(e)[:150]}"
            print("Промокоды за отзывы:", _status["last_error"])
            _fail(num, e)


def _once_request(new, pending):
    """Режим «по просьбе»: отзывы 5⭐ ждут сообщения «ХОЧУ ПРОМО» в чате заказа."""
    now = time.time()
    with _lock:
        state = _load()
        wait = state.setdefault("wait", {})
        newly = [str(o.get("number") or o.get("id")) for o in new]
        newly = [n for n in newly if n not in wait and n not in state["pending"]]
        if len(newly) > int(_cfg["max_per_cycle"]):
            for n in newly:
                state["done"].setdefault(n, {"skip": "слишком много сразу", "ts": now})
            _save(state)
            _notify(f"⚠️ Промокоды за отзывы: сразу {len(newly)} новых отзывов 5⭐ — похоже на сбой, их чаты не "
                    f"проверяю. Если кто-то просит промокод — /promo НОМЕР_ЗАКАЗА.")
            newly = []
        for n in newly:
            wait[n] = {"first": now, "next": now}
        days = float(_cfg.get("wait_days", 14))
        expired = [n for n, w in wait.items() if now - float((w or {}).get("first") or now) > days * 86400]
        for n in expired:
            wait.pop(n, None)
            state["done"].setdefault(n, {"skip": "не просил промокод", "ts": now})
        _save(state)
        wait = dict(wait)

    # промокод уже создан, но не отправлен — довести до конца
    for num in list(pending):
        try:
            _handle(num, why=(pending[num] or {}).get("why"))
        except cab.CabinetAuthError as e:
            _auth_failed(e)
            return
        except Exception as e:
            _status["last_error"] = f"заказ {num}: {cab._hide(e)[:150]}"
            print("Промокоды за отзывы:", _status["last_error"])
            _fail(num, e)

    read = _hooks.get("read_chat")
    if not read:
        return
    with _lock:
        in_work = set(_load()["pending"])
    due = sorted((n for n, w in wait.items() if n not in in_work and float((w or {}).get("next") or 0) <= now),
                 key=lambda n: float((wait[n] or {}).get("next") or 0))[:int(_cfg.get("chat_per_cycle", 20))]
    for num in due:
        first = float((wait[num] or {}).get("first") or now)
        msgs = read(num)
        req = _find_request(msgs) if msgs is not None else None
        if not req:
            delay = max(60, int(_cfg.get("check_every", 180))) if msgs is None else _next_delay(now - first)
            with _lock:
                state = _load()
                if num in state.get("wait", {}):
                    state["wait"][num]["next"] = now + delay
                    _save(state)
            continue
        try:
            _handle(num, why=f"отзыв 5⭐ и просьба в чате «{_short(req.get('message'), 40)}»")
        except cab.CabinetAuthError as e:
            _auth_failed(e)
            return
        except Exception as e:
            _status["last_error"] = f"заказ {num}: {cab._hide(e)[:150]}"
            print("Промокоды за отзывы:", _status["last_error"])
            _fail(num, e)


# ---------------------------------------------------------------- «ХОЧУ ПРОМО» в чатах (в том числе без отзыва)
#
# Раньше бот читал чаты только у заказов, где уже стоит отзыв 5⭐: просьба без отзыва оставалась без ответа.
# Теперь каждую проверку бот берёт список последних чатов GGSel (1 запрос) и читает только те, где появились
# новые сообщения. Неотвеченная просьба о промокоде (после неё продавец/бот ещё ничего не писал):
#   • отзыв 5⭐ есть        -> промокод сразу;
#   • отзыва нет            -> покупателю «оставьте отзыв — промокод придёт сам», бот следит за отзывом;
#   • отзыв ниже 5⭐        -> вопрос в группу (выдать вручную: /promo НОМЕР);
#   • промокод уже выдавали -> тот же промокод отправляется ещё раз.

CHAT_SEEN_LIMIT = 1000
FOLLOW_PER_CYCLE = 5


def _msg_id(m):
    return int(m.get("id")) if str(m.get("id") or "").isdigit() else 0


def _is_seller(msg):
    return str(msg.get("seller")).lower() in ("1", "true", "yes")


# промокод в сообщении продавца: 8–12 заглавных латинских букв и цифр, есть и буква, и цифра (182E5F39C7).
# Коды PSN/Steam (с дефисами) и App Store (16 знаков) под это не подходят.
_CODE_RE = re.compile(r"(?<![A-Za-z0-9-])(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8,12}(?![A-Za-z0-9-])")


def _answers_request(text):
    """Сообщение продавца закрывает просьбу: в нём промокод или речь про отзыв/промокод (ответил человек или бот).
    «Минуту», «сейчас проверю» и т. п. не закрывают — бот всё равно ответит."""
    text = str(text or "")
    return bool(_CODE_RE.search(text)) or "отзыв" in text.lower() or "промо" in text.lower()


def _unanswered_request(msgs):
    """Первая просьба о промокоде, на которую продавец (или бот) ещё не ответил по существу, или None."""
    req = None
    for m in sorted(msgs or [], key=_msg_id):
        if _is_seller(m):
            if _answers_request(m.get("message")):
                req = None                  # уже ответили: дали код или попросили отзыв
        elif _is_buyer(m) and wants_promo(m.get("message")) and req is None:
            req = m
    return req


def _manual_code(msgs):
    """Промокод, который продавец сам прислал в чат после просьбы покупателя (выдан вручную), или None."""
    asked = False
    for m in sorted(msgs or [], key=_msg_id):
        if _is_buyer(m) and wants_promo(m.get("message")):
            asked = True
        elif asked and _is_seller(m):
            found = _CODE_RE.search(str(m.get("message") or ""))
            if found:
                return found.group(0)
    return None


def watch_chats():
    """Одна проверка чатов: новые сообщения -> обработать неотвеченные «ХОЧУ ПРОМО». Плюс слежка за отзывом."""
    lst, read = _hooks.get("list_chats"), _hooks.get("read_chat")
    if not (_cfg.get("enabled") and _cfg.get("need_request") and lst and read and cab.configured()):
        return
    _follow_up()
    items = lst()
    if items is None:
        _status["chats_error"] = "GGSel не отдал список чатов"
        return
    _status["chats_error"], _status["chats_ok"] = None, time.time()
    with _lock:
        seen = dict(_load().get("chat_seen") or {})
    changed = []
    for it in items:
        num = str(it.get("id_i") or "").strip()
        mark = f"{it.get('last_message')}|{it.get('cnt_msg')}"
        if num.isdigit() and seen.get(num) != mark:
            changed.append((num, mark))
    for num, mark in changed[:int(_cfg.get("chat_per_cycle", 20))]:
        msgs = read(num)
        if msgs is None:
            continue                         # не прочитали — попробуем в следующую проверку
        req = _unanswered_request(msgs)
        if req:
            try:
                _answer_request(num, req)
            except cab.CabinetAuthError:
                raise
            except Exception as e:           # отметку не ставим — повторим в следующую проверку
                _status["chats_error"] = f"заказ {num}: {cab._hide(e)[:150]}"
                print("Промокоды: просьба в чате не обработана —", _status["chats_error"])
                continue
        with _lock:
            state = _load()
            cs = state.setdefault("chat_seen", {})
            cs.pop(num, None)
            cs[num] = mark
            for old in list(cs)[:max(0, len(cs) - CHAT_SEEN_LIMIT)]:
                cs.pop(old, None)
            _save(state)


def _answer_request(num, req):
    with _lock:
        state = _load()
        asked = state.get("asked", {}).get(num) or {}
        prev = state["done"].get(num) or {}
        in_work = num in state["pending"]
    if in_work or str(asked.get("msg_id")) == str(req.get("id")):
        return                               # уже выдаём или на эту просьбу уже отвечали
    why = f"просьба в чате «{_short(req.get('message'), 40)}»"
    result, follow = None, False
    if prev.get("code") or prev.get("manual_code"):
        code = prev.get("code") or prev["manual_code"]
        _hooks["send_chat"](num, MSG_PROMO.format(code=code, discount=_cfg["discount_percent"]))
        result = f"промокод {code} уже был — отправил его ещё раз"
    else:
        detail = cab.order_detail(num)
        score = int(detail.get("review_score") or 0)
        status = str(detail.get("status") or "").lower()
        if status in cab.NOT_PAID:
            print(f"Промокоды: заказ {num} ({status}) просит промокод — не положен.")
        elif score >= int(_cfg["min_score"]):
            try:
                _handle(num, why=f"отзыв {score}⭐ и {why}")
            except cab.CabinetAuthError:
                raise
            except Exception as e:
                _fail(num, e)                # сообщит в группу; повторы — через слежку ниже
                follow = True
        elif score:
            result = (f"отзыв {score}⭐ — автоматически промокод только за {_cfg['min_score']}⭐. "
                      f"Выдать вручную: /promo {num}")
        else:
            _hooks["send_chat"](num, MSG_NEED_REVIEW)
            result = "отзыва ещё нет — попросил оставить отзыв, промокод уйдёт сам, когда отзыв появится"
            follow = True
    now = time.time()
    with _lock:
        state = _load()
        rec = {"msg_id": req.get("id"), "ts": now}
        if follow:
            rec.update(wait_review=True, next=now + 300)
        state.setdefault("asked", {})[num] = rec
        days = float(_cfg.get("wait_days", 14)) + 1
        state["asked"] = {k: v for k, v in state["asked"].items()
                          if now - float((v or {}).get("ts") or now) < days * 86400}
        _save(state)
    if result:
        _notify(f"🎁 Заказ {num}: {why} — {result}.")


def _follow_up():
    """Просили промокод без отзыва: проверять, появился ли отзыв (первые сутки — раз в 5 мин, потом реже)."""
    now = time.time()
    days = float(_cfg.get("wait_days", 14))
    with _lock:
        asked = dict(_load().get("asked") or {})
    due = sorted((n for n, a in asked.items() if (a or {}).get("wait_review")
                  and float(a.get("next") or 0) <= now), key=lambda n: float(asked[n].get("next") or 0))
    for num in due[:FOLLOW_PER_CYCLE]:
        a = asked[num]
        age = now - float(a.get("ts") or now)
        stop, note = False, None
        try:
            score = int(cab.order_detail(num).get("review_score") or 0)
        except cab.CabinetAuthError:
            raise
        except Exception as e:
            print(f"Промокоды: заказ {num} — отзыв не проверен:", cab._hide(e)[:150])
            score = None
        if age > days * 86400:
            stop = True
        elif score is None:
            pass
        elif score >= int(_cfg["min_score"]):
            try:
                _handle(num, why=f"отзыв {score}⭐ после просьбы в чате")
                stop = True
            except cab.CabinetAuthError:
                raise
            except Exception as e:
                _fail(num, e)
                with _lock:                  # после FAIL_LIMIT попыток _fail сам отдаёт заказ вручную
                    stop = (_load()["done"].get(num) or {}).get("skip") == "ошибка"
        elif score:
            note = (f"🎁 Заказ {num}: после просьбы о промокоде покупатель поставил {score}⭐ — автоматически "
                    f"промокод только за {_cfg['min_score']}⭐. Выдать вручную: /promo {num}")
            stop = True
        with _lock:
            state = _load()
            cur = state.setdefault("asked", {}).get(num)
            if cur:
                if stop:
                    cur["wait_review"] = False
                else:
                    cur["next"] = now + (300 if age < 86400 else 1800 if age < 3 * 86400 else 3600)
                _save(state)
        if note:
            _notify(note)


FAIL_LIMIT = 3


def _fail(num, e):
    """Промокод по заказу не выдался: сообщить в группу; после FAIL_LIMIT попыток — бросить, выдать вручную."""
    err = cab._hide(e)[:200]
    with _lock:
        state = _load()
        fails = state.setdefault("fails", {})
        n = int(fails.get(num) or 0) + 1
        pend = state["pending"].get(num) or {}
        if n >= FAIL_LIMIT:
            fails.pop(num, None)
            state["pending"].pop(num, None)
            state.get("wait", {}).pop(num, None)
            rec = {"skip": "ошибка", "error": err, "ts": time.time()}
            if pend.get("active"):
                rec.update(code=pend["code"], promo_id=pend.get("id"), sent=False)
            state["done"][num] = rec
        else:
            fails[num] = n
        _save(state)
    if n >= FAIL_LIMIT:
        if pend.get("active"):
            _notify(f"❗ Заказ {num}: промокод {pend['code']} создан, но покупателю не отправился ({err}). "
                    f"Отправьте ему вручную.")
        else:
            _notify(f"❗ Заказ {num}: промокод за отзыв так и не выдан ({err}). Выдайте вручную: /promo {num}")
    elif n == 1:
        _notify(f"⚠️ Заказ {num}: промокод за отзыв не выдан ({err}). Повторю через "
                f"{int(_cfg.get('check_every', 180)) // 60} мин.")


def _handle(num, force=False, why=None):
    """Проверить отзыв заказа и выдать промокод. -> текст итога (для /promo)."""
    with _lock:
        state = _load()
        prev = state["done"].get(num) or {}
        pend = state["pending"].get(num)
    if prev.get("code"):
        return f"Заказ {num}: промокод уже выдан — {prev['code']}."
    if not pend and not force and _hooks.get("read_chat"):
        # продавец мог уже ответить на «ХОЧУ ПРОМО» своим промокодом — второй не нужен
        manual = _manual_code(_hooks["read_chat"](num))
        if manual:
            now = time.time()
            with _lock:
                state = _load()
                state.get("wait", {}).pop(num, None)
                if (state.get("asked") or {}).get(num):
                    state["asked"][num]["wait_review"] = False
                state["done"][num] = {"skip": "выдан вручную", "manual_code": manual, "ts": now}
                _save(state)
            print(f"Промокоды: заказ {num} — продавец уже выдал промокод вручную ({manual}), второй не отправляю.")
            return f"Заказ {num}: промокод уже выдан вручную ({manual}) — второй не отправляю."
    text = None
    if not pend:
        detail = cab.order_detail(num)
        score, text = int(detail.get("review_score") or 0), str(detail.get("review_text") or "").strip()
        if not force:
            if score < int(_cfg["min_score"]):
                with _lock:
                    state = _load()
                    if state.get("wait", {}).pop(num, None) is not None:
                        state["done"][num] = {"skip": f"оценка {score or 'нет'}", "ts": time.time()}
                        _save(state)
                return f"Заказ {num}: оценка {score or 'нет'} — промокод не положен."
            if int(_cfg.get("min_text") or 0) > 0 and not _text_ok(text):
                with _lock:
                    state = _load()
                    state["done"][num] = {"skip": "отзыв без текста", "ts": time.time()}
                    _save(state)
                return f"Заказ {num}: отзыв 5⭐ без текста — промокод не выдаю."
        pend = cab.promo_prepare(_cfg["discount_percent"], _cfg["activation_limit"], _starts_at())
        pend.update(text=text, ts=time.time(), why=why)
        with _lock:
            state = _load()
            state["pending"][num] = pend
            _save(state)
    if not pend.get("active"):
        try:
            data = cab.promo_activate(pend["id"], _cfg["discount_percent"], _cfg["activation_limit"])
            if data.get("code") and data["code"] != pend["code"]:
                off = cab.promo_deactivate(pend["id"])
                raise cab.CabinetError(f"код промокода сменился ({pend['code']} → {data['code']}) — похоже, его "
                                       f"одновременно правили в кабинете; " + ("бот его отключил" if off else
                                                                             "отключите его в кабинете вручную"))
        except cab.CabinetAuthError:
            raise
        except cab.CabinetError:
            with _lock:             # этот черновик не годится — в следующий раз создаём заново
                state = _load()
                state["pending"].pop(num, None)
                _save(state)
            raise
        pend["active"] = True
        with _lock:
            state = _load()
            state["pending"][num] = pend
            _save(state)
    code, text = pend["code"], pend.get("text") if text is None else text
    _hooks["send_chat"](num, MSG_PROMO.format(code=code, discount=_cfg["discount_percent"]))
    with _lock:
        state = _load()
        state["pending"].pop(num, None)
        state.get("fails", {}).pop(num, None)
        state.get("wait", {}).pop(num, None)
        state["done"][num] = {"code": code, "promo_id": pend["id"], "ts": time.time(), "text": _short(text, 200)}
        _save(state)
    reason = why or pend.get("why") or (f"отзыв 5⭐ «{_short(text)}»" if text else "отзыв 5⭐ без текста")
    _notify(f"🎁 Заказ {num}: {reason} — создан промокод {code} ({_cfg['discount_percent']}%, "
            f"{_cfg['activation_limit']} активация) и отправлен покупателю в чат.")
    return f"✅ Заказ {num}: промокод {code} создан и отправлен покупателю."


def force(num):
    """/promo НОМЕР: выдать промокод вручную (в том числе за отзывы до включения или без текста)."""
    num = re.sub(r"\D", "", str(num))
    if not num:
        return "Напишите номер заказа: /promo 12345678"
    if not cab.configured():
        return "Промокоды не работают: в Railway нет GGSEL_CABINET_COOKIES."
    try:
        return _handle(num, force=True, why="промокод по команде /promo")
    except cab.CabinetError as e:
        return f"❌ Заказ {num}: {e}"
    except Exception as e:
        return f"❌ Заказ {num}: {cab._hide(e)[:200]}"


def status_line():
    """Строка для отчёта о запуске."""
    if not _cfg.get("enabled"):
        return "🎁 Промокоды за отзывы: выключены"
    if not cab.configured():
        return "🎁 Промокоды за отзывы: не работают — в Railway нет GGSEL_CABINET_COOKIES"
    if _cfg.get("need_request") and not _hooks.get("read_chat"):
        return "🎁 Промокоды за отзывы: только вручную (/promo) — бот не может читать чаты"
    how = " по просьбе «ХОЧУ ПРОМО» в чате" if _cfg.get("need_request") else ""
    return (f"🎁 Промокоды за отзывы 5⭐{how}: включены ({_cfg['discount_percent']}%, {_cfg['activation_limit']} "
            f"активация, проверка каждые {int(_cfg['check_every']) // 60} мин)")


def status():
    """/promo без номера: как работает выдача и последние промокоды."""
    lines = [status_line()]
    if _status["auth_broken"]:
        lines.append("⚠️ Кабинет не пускает — обновите GGSEL_CABINET_COOKIES.")
    elif _status["last_ok"]:
        ago = int((time.time() - _status["last_ok"]) // 60)
        lines.append(f"Последняя проверка отзывов: {ago} мин назад.")
    if _status["last_error"]:
        lines.append(f"Последняя ошибка: {_status['last_error']}")
    with _lock:
        state = _load()
    given = sorted(((k, v) for k, v in state["done"].items() if v.get("code")),
                   key=lambda kv: float(kv[1].get("ts") or 0))[-5:][::-1]
    if given:
        lines.append("Последние промокоды: " + ", ".join(f"{v['code']} → заказ {k}" for k, v in given))
    if state["pending"]:
        lines.append("В работе: " + ", ".join(state["pending"]))
    if _cfg.get("need_request") and state.get("wait"):
        lines.append(f"Отзыв 5⭐ есть, ждут просьбы «ХОЧУ ПРОМО»: {len(state['wait'])} заказ(ов)")
    if _cfg.get("need_request"):
        if not _hooks.get("list_chats"):
            lines.append("Чаты без отзыва: не проверяются (нет списка чатов)")
        elif _status.get("chats_error"):
            lines.append(f"Чаты: ошибка — {_status['chats_error']}")
        elif _status.get("chats_ok"):
            ago = int((time.time() - _status["chats_ok"]) // 60)
            lines.append(f"Чаты с «ХОЧУ ПРОМО» проверены {ago} мин назад")
        waiting = [n for n, a in (state.get("asked") or {}).items() if (a or {}).get("wait_review")]
        if waiting:
            lines.append(f"Просили промокод, ждём их отзыв: {len(waiting)} заказ(ов) — " + ", ".join(waiting[-10:]))
    lines.append("Выдать вручную: /promo НОМЕР_ЗАКАЗА")
    return "\n".join(lines)
