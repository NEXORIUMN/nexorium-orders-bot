"""
Статистика продаж GGSel по запросу в Telegram: /stats

    /stats                — кнопки: выбор товара (товары с заказами за последние 30 дней), затем периода
    /stats 105391677      — товар по номеру карточки GGSel → кнопки периода
    /stats 105391677 7    — сразу отчёт за 7 дней (3, 7, 14, 30 или «неделя», «2 недели», «месяц»)
    /stats 105391677 сегодня / вчера / 27.12 — отчёт за одни сутки (00:00–24:00 по Ижевску) с разбивкой по часам
    /stats crew           — поиск товара по названию
    /stats все 30         — все товары за 30 дней (то же: /stats 30); /stats вчера — все товары за вчера

Время — Ижевск (UTC+4), что бы ни стояло в REPORT_TZ_HOURS: сутки с 00:00 до 24:00 по Ижевску.

Что в отчёте: число заказов и сравнение с прошлым таким же периодом, оплата покупателей,
выплата GGSel, средний чек, возвраты, автовыдача / вручную, чистая прибыль по автовыдаче
(в USDT, как в отчёте о выдаче) и заказы по дням (за одни сутки — по часам).

Откуда данные:
  • заказы, даты и товары — журнал заказов бота (orders_log.json, его ведёт pending.py);
  • суммы — из подробностей заказа GGSel: новые заказы записываются сразу (main.py),
    старые бот подгружает в фоне (1 запрос в секунду) и при подсчёте;
  • возвраты и отмены — из кабинета GGSel (если заданы GGSEL_CABINET_COOKIES) и из статуса счёта;
  • чистая прибыль — по заказам автовыдачи, где известна закупка у поставщика (deliveries.json).
    Ручные заказы в прибыль не входят: их закупку бот не знает.
"""

import functools
import html
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pending

print = functools.partial(print, flush=True)

PERIODS = [("3", "3 дня"), ("7", "Неделя"), ("14", "2 недели"), ("30", "Месяц")]
MAX_DAYS = 90
PICK_DAYS = 30            # за сколько дней показывать товары в выборе
PICK_LIMIT = 14           # сколько товаров кнопками
FETCH_PRODUCT = 400       # максимум подгрузок сумм за один отчёт по товару
FETCH_ALL = 150           # … по всем товарам (остальное догружается в фоне)
FETCH_PAUSE = 0.3
BACKFILL_DAYS = 35        # фоновая подгрузка сумм: заказы за столько дней
BACKFILL_PAUSE = 1.0
BACKFILL_EVERY = 6 * 3600
RECHECK_AFTER = 2 * 86400  # незавершённые заказы фон перепроверяет раз в 2 дня (возвраты)
MAX_FAILS = 3             # заказ, по которому GGSel трижды не отдал подробности, больше не запрашиваем
TOP_LIMIT = 15
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

_busy = threading.Lock()

IZH_HOURS = 4                            # Ижевск, UTC+4
IZH = timezone(timedelta(hours=IZH_HOURS))
TZ_NAME = "Ижевск, UTC+4"
_SHIFT = timedelta(hours=IZH_HOURS - pending.TZ_HOURS)   # даты журнала (пояс отчётов) -> Ижевск


def _dt(value):
    """Дата из GGSel -> datetime без пояса по Ижевску."""
    dt = pending.parse_dt(value)
    return dt + _SHIFT if dt is not None else None


def _now():
    return datetime.now(IZH).replace(tzinfo=None)


def _today():
    return _now().date()


# ---------------------------------------------------------------- мелочи

def _esc(text):
    return html.escape(str(text))


def _short(text, n=40):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def _cur(code):
    import autodelivery
    return autodelivery._cur(code)


def _fmt_money(value, cur):
    cur = _cur(cur)
    if cur == "RUB":
        return f"{value:,.0f}".replace(",", " ") + " ₽"
    if cur == "USD":
        return f"{value:,.2f}".replace(",", " ") + " $"
    return f"{value:,.2f}".replace(",", " ") + f" {cur}"


def _fmt_sums(sums):
    return ", ".join(_fmt_money(v, c) for c, v in sorted(sums.items(), key=lambda kv: -kv[1]))


def _titles():
    """Короткие названия карточек из products.json: {номер карточки: название}."""
    import autodelivery
    cfg = (autodelivery._config or {}).get("ggsel_products") or {}
    return {str(k): str(v.get("title")) for k, v in cfg.items()
            if not str(k).startswith("_") and isinstance(v, dict) and v.get("title")}


def _need_money(rec):
    """Суммы заказа ещё не подгружены (и GGSel не отказал MAX_FAILS раз)."""
    return rec.get("ft") is None and int(rec.get("mf") or 0) < MAX_FAILS


def _recheck(rec):
    """Заказ ещё не завершён (не выполнен, не отменён и не возвращён) и проверялся давно — вдруг возврат."""
    if rec.get("ft") is None or int(rec.get("mf") or 0) >= MAX_FAILS:
        return False
    try:
        final = int(rec.get("s")) in (2, 4, 5)
    except (TypeError, ValueError):
        final = False
    return not final and time.time() - float(rec.get("ft") or 0) > RECHECK_AFTER


def _orders_between(log, start, end, pid=None):
    """[(datetime, номер заказа, запись журнала)] за [start, end], по товару pid (None / "all" — все)."""
    out = []
    for inv, rec in log.items():
        dt = _dt(rec.get("d"))
        if dt is None or not (start <= dt.date() <= end):
            continue
        if pid not in (None, "all") and str(rec.get("p") or "") != pid:
            continue
        out.append((dt, inv, rec))
    out.sort(key=lambda x: x[0])
    return out


def _earliest(log):
    dates = [_dt(r.get("d")) for r in log.values()]
    dates = [d for d in dates if d is not None]
    return min(dates) if dates else None


def _products(log, days=PICK_DAYS, query=None):
    """Товары с заказами за days дней: [(номер карточки, название, заказов)], сначала популярные.
    query — поиск по названию (в журнале и в products.json)."""
    since = _today() - timedelta(days=days - 1)
    titles = _titles()
    stat = {}
    for inv, rec in log.items():
        pid = str(rec.get("p") or "")
        dt = _dt(rec.get("d"))
        if not pid or dt is None or dt.date() < since:
            continue
        cnt, name, last = stat.get(pid, (0, "", None))
        if last is None or dt > last:
            name, last = rec.get("n") or name, dt
        stat[pid] = (cnt + 1, name, last)
    items = [(pid, titles.get(pid) or name or f"Карточка {pid}", cnt) for pid, (cnt, name, _) in stat.items()]
    if query:
        q = query.lower()
        items = [it for it in items if q in it[1].lower() or q in str(stat[it[0]][1]).lower() or q == it[0]]
    items.sort(key=lambda it: (-it[2], it[1]))
    return items


def _product_name(pid, log=None):
    if pid == "all":
        return "Все товары"
    title = _titles().get(pid)
    if title:
        return title
    best, last = None, None
    for rec in (log if log is not None else pending._load_log()).values():
        if str(rec.get("p") or "") == pid and rec.get("n"):
            dt = _dt(rec.get("d"))
            if last is None or (dt and dt > last):
                best, last = rec.get("n"), dt
    return _short(best, 60) if best else f"Карточка {pid}"


# ---------------------------------------------------------------- суммы заказов

def _fetch_money(invs, limit, pause=FETCH_PAUSE, progress=None):
    """Подгружает суммы заказов из подробностей GGSel в журнал. -> (получено, не удалось)."""
    get = pending._h.get("get_order_info")
    if not get:
        return 0, 0
    todo = list(invs)[:limit]
    got, failed, batch, fails, errors_in_row = 0, 0, {}, [], 0
    for i, inv in enumerate(todo, 1):
        if progress:
            progress(i, len(todo))
        info = get(inv)
        time.sleep(pause)
        if info is None:
            failed += 1
            fails.append(inv)
            errors_in_row += 1
            if errors_in_row >= 10:          # GGSel не отвечает — не долбим
                break
            continue
        errors_in_row = 0
        batch[inv] = info
        got += 1
        if len(batch) >= 25:
            pending.store_infos(batch)
            batch = {}
    if batch or fails:
        pending.store_infos(batch, failed=fails)
    return got, failed


def _backfill_loop():
    """Фон: суммы заказов за последние BACKFILL_DAYS дней, которых нет в журнале (1 запрос в секунду)."""
    time.sleep(120)                          # бот только что запустился — сначала основная работа
    while True:
        try:
            log = pending._load_log()
            since = _today() - timedelta(days=BACKFILL_DAYS)
            todo = []
            for inv, rec in log.items():
                dt = _dt(rec.get("d"))
                if dt is not None and dt.date() >= since and (_need_money(rec) or _recheck(rec)):
                    todo.append((dt, inv))
            todo.sort(reverse=True)          # сначала свежие
            if todo:
                print(f"Статистика: подгружаю суммы {len(todo)} заказов.")
                got, failed = _fetch_money([inv for _, inv in todo], len(todo), pause=BACKFILL_PAUSE)
                print(f"Статистика: суммы подгружены: {got}, не удалось: {failed}.")
        except Exception as e:
            print("Статистика: фоновая подгрузка сумм не удалась:", pending._hide(e)[:200])
        time.sleep(BACKFILL_EVERY)


# ---------------------------------------------------------------- возвраты и прибыль

def _cabinet_states(start):
    """Статусы заказов из кабинета GGSel с даты start: ({номер: статус}, ошибка) или (None, None) без кабинета."""
    import ggsel_cabinet as cab
    if not cab.configured():
        return None, None
    since = datetime.combine(start, datetime.min.time())
    states = {}
    try:
        for order in cab.iter_orders(since, _dt):
            num = str(order.get("number") or order.get("id") or "")
            if num:
                states[num] = str(order.get("status") or "").lower()
        return states, None
    except Exception as e:
        return None, pending._hide(e)[:150]


def _order_state(inv, rec, cab_states, final_cache):
    """paid / refunded / cancelled."""
    import ggsel_cabinet as cab
    st = (cab_states or {}).get(inv)
    if st:
        if st in ("refunded", "returned"):
            return "refunded"
        if st in cab.NOT_PAID:
            return "cancelled"
        return "paid"
    try:
        s = int(rec.get("s"))
    except (TypeError, ValueError):
        s = None
    if s == 5:
        return "refunded"
    if s in (1, 2):
        return "cancelled"
    raw = final_cache.get(inv)
    if raw:
        status = pending.classify(raw)
        if status == "refunded":
            return "refunded"
        if status in ("cancelled", "unpaid"):
            return "cancelled"
    return "paid"


def _profit_usdt(rec, rate):
    """Чистая прибыль заказа автовыдачи в USDT, как в отчёте о выдаче: (прибыль, закупка) или None."""
    import autodelivery
    costs = list((rec.get("costs") or {}).values())
    if not costs or any(c.get("usd") is None for c in costs) or not rate:
        return None
    cost = sum(float(c["usd"]) for c in costs)
    payout, cur = rec.get("payout"), _cur(rec.get("payout_cur") or "RUB")
    if payout is None and rec.get("paid_usd"):
        payout, cur = rec["paid_usd"], "USD"
    if payout is None:
        return None
    payout = float(payout)
    if cur == "RUB":
        payout_usdt = payout / rate
    elif cur == "USD":
        payout_usdt = payout
    else:
        per = autodelivery._rub_rates()[0].get(cur)
        if not per:
            return None
        payout_usdt = payout * per / rate
    return payout_usdt - cost, cost


def _delivery_kind(rec):
    """Как прошёл заказ: auto (выдан ботом) / work (бот ещё выдаёт) / manual / None (не автовыдача)."""
    if not rec:
        return None
    status = rec.get("status")
    if status == "done":
        return "auto"
    if status in ("new", "in_progress", "await_buyer"):
        return "work"
    return "manual"


# ---------------------------------------------------------------- отчёт

def _delta(now, before):
    if not before:
        return ""
    pct = (now - before) / before * 100
    return f", {pct:+.0f}%".replace("-", "−")


def _label(start, end):
    today = _today()
    fmt = "%d.%m.%Y" if start.year != today.year or end.year != today.year else "%d.%m"
    if start == end:
        word = "сегодня" if start == today else "вчера" if start == today - timedelta(days=1) else \
            WEEKDAYS[start.weekday()].lower()
        return f"{start:%d.%m.%Y}, {word}"
    return f"{start.strftime(fmt)}–{end.strftime(fmt)}"


def last_days(days):
    """Последние days дней, включая сегодня (по Ижевску)."""
    today = _today()
    return today - timedelta(days=days - 1), today


def build_report(pid, days, progress=None, start=None, end=None):
    """Текст отчёта по товару pid ("all" — все товары) за последние days дней или за даты start..end."""
    import autodelivery
    p = pending
    p._fetch_history()                       # свежие продажи из GGSel в журнал
    if start is None:
        start, end = last_days(days)
    days = (end - start).days + 1
    single = days == 1
    now = _now()
    live = end >= now.date()                 # период ещё идёт: сравниваем с тем же временем прошлого
    prev_start, prev_end = start - timedelta(days=days), start - timedelta(days=1)

    log = p._load_log()
    cur = _orders_between(log, start, end, pid)
    missing = [inv for _, inv, rec in reversed(cur) if _need_money(rec)]
    if missing:
        _fetch_money(missing, FETCH_ALL if pid == "all" else FETCH_PRODUCT, progress=progress)
        log = p._load_log()
        cur = _orders_between(log, start, end, pid)
    prev = _orders_between(log, prev_start, prev_end, pid)
    prev_all = prev
    if live:                                 # прошлый период — только до того же часа и минуты
        cut = now - timedelta(days=days)
        prev = [x for x in prev if x[0] <= cut]

    cab_states, cab_err = _cabinet_states(start) if cur else (None, None)
    final_cache = p._load_cache().get("orders") or {}
    deliveries = autodelivery._load_state()
    rate, rate_src = autodelivery._usd_rub()

    paid, refunded, cancelled = [], 0, 0
    for dt, inv, rec in cur:
        st = _order_state(inv, rec, cab_states, final_cache)
        if st == "paid":
            paid.append((dt, inv, rec))
        elif st == "refunded":
            refunded += 1
        else:
            cancelled += 1
    prev_paid = sum(1 for _, inv, rec in prev if _order_state(inv, rec, None, final_cache) == "paid")
    prev_paid_all = sum(1 for _, inv, rec in prev_all if _order_state(inv, rec, None, final_cache) == "paid")

    amount, payout, known = {}, {}, 0
    auto = work = manual = 0
    profit = cost = 0.0
    profit_n = loss_n = 0
    by_day, by_hour, by_product = {}, {}, {}
    for dt, inv, rec in paid:
        a, pp, c = rec.get("a"), rec.get("pp"), _cur(rec.get("c") or "RUB")
        d = deliveries.get(inv) or {}
        if a is None and pp is None and d.get("payout") is not None:
            pp, c = d.get("payout"), _cur(d.get("payout_cur") or "RUB")
        if a is not None:
            amount[c] = amount.get(c, 0.0) + float(a)
        if pp is not None:
            payout[c] = payout.get(c, 0.0) + float(pp)
        if a is not None or pp is not None:
            known += 1
        kind = _delivery_kind(d)
        if kind == "auto":
            auto += 1
            pr = _profit_usdt(d, rate)
            if pr is not None:
                profit += pr[0]
                cost += pr[1]
                profit_n += 1
                loss_n += pr[0] < 0
        elif kind == "work":
            work += 1
        else:
            manual += 1
        by_day[dt.date()] = by_day.get(dt.date(), 0) + 1
        by_hour[dt.hour] = by_hour.get(dt.hour, 0) + 1
        key = str(rec.get("p") or "") or f"name:{rec.get('n')}"
        cnt, rub, name = by_product.get(key, (0, 0.0, rec.get("n")))
        if a is not None and c == "RUB":
            rub += float(a)
        by_product[key] = (cnt + 1, rub, name)

    name = _product_name(pid, log)
    label = _label(start, end)
    if single:
        span = f"00:00–{now:%H:%M}" if live else "00:00–24:00"
        when = f"{_esc(label)}, {span} ({TZ_NAME})"
    else:
        when = f"{_esc(label)} ({days} дн." + (f", по {now:%H:%M}" if live else "") + f", {TZ_NAME})"
    lines = [f"📊 <b>{_esc(name)}</b>"]
    lines.append((f"Карточка {_esc(pid)} · " if pid != "all" else "") + when)
    lines.append("")
    early = _earliest(log)
    no_prev = early is not None and early.date() > prev_start
    before = "вчера" if single and start == now.date() else (f"{prev_start:%d.%m}" if single else f"прошлые {days} дн.")
    if no_prev:
        compare = f" ({before}: данных нет)"
    elif live:
        compare = (f" ({before} к {now:%H:%M}: {prev_paid}{_delta(len(paid), prev_paid)}"
                   + (f"; {'за весь день' if single else 'всего'}: {prev_paid_all}" if prev_paid_all != prev_paid else "")
                   + ")")
    else:
        compare = f" ({before}: {prev_paid}{_delta(len(paid), prev_paid)})"
    lines.append(f"🛒 Заказов: <b>{len(paid)}</b>{compare}")
    if amount:
        lines.append(f"💳 Оплатили покупатели: {_fmt_sums(amount)}")
    if payout:
        lines.append(f"💵 Выплата GGSel: {_fmt_sums(payout)}")
    if len(amount) == 1 and known:
        (c, total), = amount.items()
        with_amount = sum(1 for _, _, r in paid if r.get("a") is not None)
        if with_amount:
            lines.append(f"🧾 Средний чек: {_fmt_money(total / with_amount, c)}")
    if paid and known < len(paid):
        lines.append(f"ℹ️ Суммы известны для {known} из {len(paid)} заказов — остальные бот подгружает в фоне.")
    if refunded or cancelled:
        lines.append("↩️ " + ", ".join(x for x in (f"возвраты: {refunded}" if refunded else "",
                                                 f"отмены: {cancelled}" if cancelled else "") if x)
                     + " — в заказы и суммы не входят")
    if paid:
        lines.append(f"🤖 Автовыдача: {auto} · вручную: {manual}" + (f" · выдаётся: {work}" if work else ""))
    if profit_n:
        sign = "+" if profit >= 0 else "−"
        head = "💰 Чистая прибыль" if profit >= 0 else "🔻 Чистый убыток"
        lines.append(f"{head}: <b>{sign}{abs(profit):.2f} USDT</b> по {profit_n} заказ(ам) автовыдачи"
                     + (f", в минус: {loss_n}" if loss_n else ""))
        lines.append(f"   закупка {cost:.2f} USDT · курс{' ' + rate_src if rate_src else ''} {rate:.2f} ₽ за USDT")
        if auto > profit_n:
            lines.append(f"   ещё {auto - profit_n} выдано без известной закупки — не посчитаны")
    elif auto:
        lines.append("💰 Прибыль: не посчитана — нет цен закупки по этим заказам" if rate
                     else "💰 Прибыль: не посчитана — нет курса USDT")
    if manual and (profit_n or auto):
        lines.append("   ручные заказы в прибыль не входят — их закупку бот не знает")

    tail = []
    if pid == "all" and by_product:
        titles = _titles()
        top = sorted(by_product.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
        tail.append("")
        tail.append("🏆 <b>Товары</b>")
        for key, (cnt, rub, nm) in top[:TOP_LIMIT]:
            title = titles.get(key) or _short(nm or key, 38)
            share = cnt / len(paid) * 100
            tail.append(f"• {_esc(title)} — {cnt} ({share:.0f}%)" + (f", {_fmt_money(rub, 'RUB')}" if rub else ""))
        if len(top) > TOP_LIMIT:
            rest = top[TOP_LIMIT:]
            tail.append(f"…и ещё {len(rest)} товар(ов): {sum(v[0] for _, v in rest)} заказ(ов)")

    chart = []
    if paid and single:
        chart.append("")
        chart.append("🕐 <b>По часам</b>")
        top_hour = max(by_hour.values())
        last = now.hour if live else 23
        h = 0
        while h <= last:
            cnt = by_hour.get(h, 0)
            if cnt:
                chart.append(f"<code>{h:02d}:00</code> {'▇' * max(1, round(cnt / top_hour * 12))} {cnt}")
                h += 1
                continue
            run = h                          # часы подряд без заказов — одной строкой
            while run + 1 <= last and not by_hour.get(run + 1):
                run += 1
            span = f"{h:02d}:00" if run == h else f"{h:02d}–{run:02d}"
            chart.append(f"<code>{span}</code> · 0")
            h = run + 1
    elif paid:
        chart.append("")
        chart.append("📅 <b>По дням</b>")
        top_day = max(by_day.values())
        for i in range(days):
            day = start + timedelta(days=i)
            cnt = by_day.get(day, 0)
            bar = "▇" * max(1, round(cnt / top_day * 12)) if cnt else "·"
            chart.append(f"<code>{day:%d.%m} {WEEKDAYS[day.weekday()]}</code> {bar} {cnt}")

    notes = []
    if early is not None and early.date() > start:
        notes.append(f"ℹ️ Бот знает заказы с {early:%d.%m.%Y}, более ранние не учтены.")
    if cab_err:
        notes.append(f"ℹ️ Возвраты из кабинета не получены: {_esc(cab_err)}")
    if not cur:
        notes.append("Заказов за этот день нет." if single else "Заказов за этот период нет.")

    text = "\n".join(lines + tail + chart + ([""] + notes if notes else []))
    if len(text) > 4000:                     # длинный месяц со всеми товарами — сокращаем
        text = "\n".join(lines + tail[:10] + ([""] + notes if notes else []))
    return text[:4090]


# ---------------------------------------------------------------- кнопки

def _btn(text, data):
    return {"text": text, "callback_data": data}


def _product_menu(items):
    rows = [[_btn("📦 Все товары", "st:p:all")]]
    for pid, name, cnt in items[:PICK_LIMIT]:
        rows.append([_btn(f"{_short(name, 34)} · {cnt}", f"st:p:{pid}")])
    return {"inline_keyboard": rows}


def _day_btn(pid, day, text=None):
    return _btn(text or f"{day:%d.%m}", f"st:d:{pid}:{day:%Y%m%d}")


def _period_rows(pid):
    today = _today()
    keys = [_btn(label, f"st:r:{pid}:{key}") for key, label in PERIODS]
    return [[_day_btn(pid, today, "Сегодня"), _day_btn(pid, today - timedelta(days=1), "Вчера")],
            keys[:2], keys[2:]]


def _period_menu(pid):
    return {"inline_keyboard": _period_rows(pid) + [[_btn("↩️ Другой товар", "st:menu")]]}


def _report_markup(pid, days, day=None):
    rows = _period_rows(pid)
    if day is not None:                      # отчёт за сутки: соседние дни
        nav = [_day_btn(pid, day - timedelta(days=1), f"◀ {day - timedelta(days=1):%d.%m}")]
        if day < _today():
            nav.append(_day_btn(pid, day + timedelta(days=1), f"{day + timedelta(days=1):%d.%m} ▶"))
        rows = [nav] + rows
        again = _day_btn(pid, day, "🔄 Обновить")
    else:
        again = _btn("🔄 Обновить", f"st:r:{pid}:{days}")
    return {"inline_keyboard": rows + [[again, _btn("↩️ Другой товар", "st:menu")]]}


def _picker_text(note=""):
    return (note + "\n\n" if note else "") + (f"По какому товару статистика? Внизу — товары с заказами "
                                                f"за последние {PICK_DAYS} дней (число — заказов).")


def _period_text(pid):
    return (f"📊 <b>{_esc(_product_name(pid))}</b>\nЗа какой период? Время — {TZ_NAME}, "
            f"сутки с 00:00 до 24:00.\nДругой день: <code>/stats {_esc(pid if pid != 'all' else 'все')} 27.12</code>")


def _show_picker(chat_id, mid=None, note=""):
    items = _products(pending._load_log())
    text = _picker_text(note)
    if not (mid and pending._edit(chat_id, mid, text, _product_menu(items))):
        pending._send(chat_id, text, _product_menu(items))


def _run(chat_id, mid, pid, days, day=None):
    """days — последние N дней; day — одни сутки (дата по Ижевску)."""
    if not _busy.acquire(blocking=False):
        pending._send(chat_id, "⏳ Уже считаю статистику, подождите минуту.")
        return
    what = f"{day:%d.%m.%Y}" if day else f"{days} дн."
    head = f"⏳ Считаю статистику: {_esc(_product_name(pid))}, {what}…"
    if mid:
        pending._edit(chat_id, mid, head)
    else:
        msg = pending._send(chat_id, head)
        mid = msg and msg.get("message_id")

    def work():
        try:
            last = [0.0]

            def progress(done, total):
                if mid and time.time() - last[0] > 3:
                    last[0] = time.time()
                    pending._edit(chat_id, mid, f"{head}\nПодгружаю суммы заказов из GGSel: {done} из {total}")

            if day:
                text = build_report(pid, 1, progress, start=day, end=day)
            else:
                text = build_report(pid, days, progress)
            markup = _report_markup(pid, days, day)
            if not (mid and pending._edit(chat_id, mid, text, markup)):
                pending._send(chat_id, text, markup)
        except Exception as e:
            print("Статистика: не удалось посчитать:", pending._hide(e)[:300])
            err = f"❗ Не удалось посчитать статистику: {_esc(pending._hide(e)[:200])}"
            if not (mid and pending._edit(chat_id, mid, err, _period_menu(pid))):
                pending._send(chat_id, err)
        finally:
            _busy.release()

    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- команда и кнопки

def _parse_date(text, today):
    """«27.12», «27.12.2026», «27/12» -> дата (без года — ближайшая прошедшая) или None."""
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", text)
    if not m:
        return None
    d, mth = int(m.group(1)), int(m.group(2))
    try:
        if m.group(3):
            y = int(m.group(3))
            return datetime(y + 2000 if y < 100 else y, mth, d).date()
        day = datetime(today.year, mth, d).date()
        return day if day <= today else datetime(today.year - 1, mth, d).date()
    except ValueError:
        return None


def parse_args(args):
    """'/stats …' -> (товар, дней, сутки, поиск). Товар: номер карточки, "all" или None;
    дней: число или None; сутки: дата или None."""
    today = _today()
    a = " " + re.sub(r"\s+", " ", (args or "").lower()) + " "
    days = day = None
    for pattern, value in ((r" (?:сегодня|today) ", 0), (r" (?:позавчера) ", 2), (r" (?:вчера|yesterday) ", 1),
                           (r" (?:1 ?(?:день|дн|д|сутки)|день|сутки) ", 0)):
        if re.search(pattern, a):
            day, a = today - timedelta(days=value), re.sub(pattern, " ", a, count=1)
            break
    if day is None:
        for token in a.split():
            got = _parse_date(token, today)
            if got:
                day, a = got, a.replace(f" {token} ", " ", 1)
                break
    if day is None:
        for pattern, value in ((r" (2|две|два) ?недел[иья] ", 14), (r" недел[яюи] ", 7), (r" месяц[а]? ", 30),
                               (r" week ", 7), (r" month ", 30)):
            if re.search(pattern, a):
                days, a = value, re.sub(pattern, " ", a)
                break
    if day is None and days is None:
        m = re.search(r" (\d{1,2}) ?(?:дн[яейь]*|д)? ", a)
        if m and 1 <= int(m.group(1)) <= MAX_DAYS:
            days, a = int(m.group(1)), a[:m.start()] + " " + a[m.end():]
            if days == 1:
                days, day = None, today
    a = a.strip()
    m = re.search(r"\d{5,}", a)
    if m:
        return m.group(0), days, day, None
    if a in ("все", "всё", "all", "все товары", "всё товары"):
        return "all", days, day, None
    if not a:
        return ("all" if days or day else None), days, day, None
    return None, days, day, a


def handle_command(chat_id, args, reply_to=None):
    pid, days, day, query = parse_args(args)
    if query:
        items = _products(pending._load_log(), days=MAX_DAYS, query=query)
        if not items:
            _show_picker(chat_id, note=f"Не нашёл товар «{_esc(query)}» среди заказов за {MAX_DAYS} дней.")
            return
        if len(items) > 1:
            text = f"Нашлось несколько товаров по «{_esc(query)}» — выберите:"
            pending._send(chat_id, text, _product_menu(items))
            return
        pid = items[0][0]
    if pid is None:
        _show_picker(chat_id)
        return
    if day is not None:
        if day > _today():
            pending._send(chat_id, f"{day:%d.%m.%Y} ещё не наступило (по Ижевску сегодня {_today():%d.%m}).")
            return
        _run(chat_id, None, pid, 1, day)
        return
    if days is None:
        pending._send(chat_id, _period_text(pid), _period_menu(pid))
        return
    _run(chat_id, None, pid, days)


def handle_callback(chat_id, mid, parts):
    """Кнопки st:… — parts = data.split(":")."""
    kind = parts[1] if len(parts) > 1 else ""
    if kind == "menu":
        _show_picker(chat_id, mid)
    elif kind == "p" and len(parts) > 2:
        pid = parts[2]
        if not pending._edit(chat_id, mid, _period_text(pid), _period_menu(pid)):
            pending._send(chat_id, _period_text(pid), _period_menu(pid))
    elif kind == "r" and len(parts) > 3 and parts[3].isdigit():
        _run(chat_id, mid, parts[2], min(int(parts[3]), MAX_DAYS))
    elif kind == "d" and len(parts) > 3 and re.fullmatch(r"\d{8}", parts[3]):
        day = datetime.strptime(parts[3], "%Y%m%d").date()
        _run(chat_id, mid, parts[2], 1, min(day, _today()))


def setup():
    """Вызывается из main.py после pending.setup: фоновая подгрузка сумм старых заказов."""
    threading.Thread(target=_backfill_loop, daemon=True).start()
