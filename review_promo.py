"""
Промокод за отзыв 5⭐: бот находит в кабинете GGSel заказы с оценкой 5, создаёт новый одноразовый
промокод (3%, бессрочный, ко всем товарам) и отправляет его покупателю в чат заказа.

С need_request (по умолчанию включено) промокод получает только тот, кто сам попросил его в чате заказа:
«ХОЧУ ПРОМО», «промик», «промокод» и т. п. Заказ с отзывом 5⭐ ждёт такого сообщения wait_days дней,
порядок не важен — просьба, написанная до отзыва, тоже считается.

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
PROMO_MARK = "@@PROMO@@"
LINE_AUTO = ("🎁 За отзыв на 5⭐ — промокод на скидку {discount}% на следующую покупку. "
             "Он придёт в этот чат автоматически.")
LINE_REQUEST = ("🎁 Промокод на скидку {discount}% на следующую покупку: оставьте отзыв на 5⭐ и напишите в этот чат "
                "«ХОЧУ ПРОМО» — промокод придёт автоматически.")
# просьба покупателя: «хочу промо», «промик», «промокод», «promo», «хочу скидку»…
_REQUEST_RE = re.compile(r"(?<![а-яa-z])пр[оа]м|promo|хочу\s*скидк", re.I)
LINE_MANUAL = ("🎁 За отзыв — промокод на скидку {discount}% на следующую покупку: оставьте отзыв и напишите "
               "менеджеру в чат «ХОЧУ ПРОМО».")

_hooks = {"notify": None, "send_chat": None, "read_chat": None}
_cfg = dict(DEFAULTS)
_lock = threading.Lock()
_status = {"auth_broken": False, "last_ok": None, "last_error": None, "started": False}


# ---------------------------------------------------------------- настройка и состояние

def setup(notify, send_chat, config=None, read_chat=None):
    _hooks.update(notify=notify, send_chat=send_chat, read_chat=read_chat)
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


def fill(text):
    """Подставляет в сообщение покупателю строку про промокод: «придёт автоматически» или «напишите менеджеру»."""
    if PROMO_MARK not in str(text):
        return text
    auto = LINE_REQUEST if _cfg.get("need_request") else LINE_AUTO
    line = (auto if active() else LINE_MANUAL).format(discount=_cfg.get("discount_percent", 3))
    return str(text).replace(PROMO_MARK, line)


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
        time.sleep(max(60, int(_cfg.get("check_every", 180))))


def _auth_failed(e):
    if not _status["auth_broken"]:
        _status["auth_broken"] = True
        _notify(f"⚠️ Промокоды за отзывы остановлены: {e}. Пока куки не обновлены, покупателям пишется "
                f"«напишите менеджеру ХОЧУ ПРОМО».")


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
    new = [o for o in items
           if str(o.get("number") or o.get("id")) not in done
           and int(o.get("review_score") or 0) >= int(_cfg["min_score"])
           and str(o.get("status") or "paid") == "paid"]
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
    lines.append("Выдать вручную: /promo НОМЕР_ЗАКАЗА")
    return "\n".join(lines)
