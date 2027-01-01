"""
Telegram Stars напрямую через Fragment (fragment.com): бот сам платит со своего TON-кошелька.

Используется в autodelivery.py для товаров "kind": "tg_stars". EpinBy остаётся запасным:
если Fragment отказал ДО оплаты (куки устарели, не хватает денег на кошельке, нужен KYC,
EpinBy дешевле), заказ уходит в EpinBy. Если транзакция уже подписана и отправлена —
запасного нет, только сообщение в группу: иначе можно выдать звёзды дважды.

Переменные окружения (сид и куки — только в Railway Variables, не в коде и не в чатах):
    TON_SEED             - сид-фраза кошелька (слова через пробел)
    TON_WALLET_ADDRESS   - адрес этого кошелька (UQ...). По нему бот сам определяет версию
                           кошелька и тип сид-фразы и проверяет, что сид от того же кошелька.
    FRAGMENT_COOKIES     - куки fragment.com: строка заголовка Cookie (или JSON из Cookie-Editor).
                           Нужны stel_token и stel_ton_token (появляется после «Connect TON»).
    TONCENTER_API_KEY    - ключ из бота @toncenter (сеть Mainnet)
    FRAGMENT_DRY_RUN     - "0" (по умолчанию): боевой режим. "1": тест — бот проверяет получателя,
                           создаёт счёт на Fragment и показывает цену, но ничего не платит; заказ
                           выдаётся через EpinBy. Общий DRY_RUN=1 тоже включает тест.
    FRAGMENT_PAY         - "ton" (по умолчанию, платить GRAM) или "usdt" (USDT в сети TON;
                           немного GRAM всё равно нужно на комиссию сети)
    FRAGMENT_CHEAPEST    - "on" (по умолчанию): если EpinBy в этот момент дешевле — выдать через EpinBy
    FRAGMENT_LOW_BALANCE - порог баланса кошелька (в GRAM, при FRAGMENT_PAY=usdt — в USDT), по умолчанию 10
    FRAGMENT_SHOW_SENDER - "on": показывать получателю, от кого звёзды (по умолчанию анонимно)
    TON_WALLET_VERSION, TON_MNEMONIC_TYPE - задать вручную вместо автоопределения (обычно не нужно)
"""

import asyncio
import concurrent.futures
import contextvars
import functools
import json
import os
import re
import threading
import time
from decimal import Decimal

print = functools.partial(print, flush=True)


def _flag(name, default):
    value = os.getenv(name, "").strip().lower() or default
    return value not in ("0", "off", "false", "no")


def _decimal(name, default):
    try:
        return Decimal(os.getenv(name, "").strip() or default)
    except Exception:
        return Decimal(default)


def parse_seed(raw):
    """Слова сид-фразы: без номеров («1.», «2)»), запятых, переносов строк; в нижнем регистре."""
    return " ".join(re.findall(r"[a-z]+", str(raw or "").lower()))


SEED = parse_seed(os.getenv("TON_SEED", ""))
WALLET_ADDRESS = os.getenv("TON_WALLET_ADDRESS", "").strip()
API_KEY = os.getenv("TONCENTER_API_KEY", "").strip()
COOKIES_RAW = os.getenv("FRAGMENT_COOKIES", "").strip()
DRY_RUN = _flag("FRAGMENT_DRY_RUN", "0")
PAY_USDT = os.getenv("FRAGMENT_PAY", "ton").strip().lower() in ("usdt", "usdt_ton")
CHEAPEST = _flag("FRAGMENT_CHEAPEST", "on")
SHOW_SENDER = _flag("FRAGMENT_SHOW_SENDER", "off")
LOW_BALANCE = _decimal("FRAGMENT_LOW_BALANCE", "10")
WALLET_VERSION = os.getenv("TON_WALLET_VERSION", "").strip()
MNEMONIC_TYPE = os.getenv("TON_MNEMONIC_TYPE", "").strip().lower()

GAS_RESERVE = Decimal("0.1")   # GRAM на комиссию сети сверх цены звёзд
CONFIRM_WAIT = 180             # сек ждём подтверждения Fragment после оплаты
HISTORY_WAIT = 10 * 60         # потом ещё столько проверяем историю покупок на Fragment
BUY_TIMEOUT = 20 * 60          # дольше одна покупка идти не может
# (версия кошелька, тип сид-фразы): Keeper/Tonkeeper — W5 или v4r2, обычная TON-фраза или
# мультичейн (BIP-39); Gram Wallet / кошелёк в Telegram — TG
WALLET_COMBOS = [("V5R1", "ton"), ("V4R2", "ton"), ("V5R1", "multichain"),
                 ("V4R2", "multichain"), ("TG", "multichain")]


def parse_cookies(raw):
    """Строка заголовка Cookie, JSON-объект или JSON-список Cookie-Editor -> {имя: значение} (только stel_*)."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    data = None
    if raw[:1] in "[{":
        try:
            data = json.loads(raw)
        except Exception:
            data = None
    cookies = {}
    if isinstance(data, dict):
        cookies = {str(k): str(v) for k, v in data.items()}
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("name"):
                cookies[str(item["name"])] = str(item.get("value", ""))
    else:
        text = raw[7:] if raw.lower().startswith("cookie:") else raw
        for part in text.split(";"):
            if "=" in part:
                name, value = part.split("=", 1)
                cookies[name.strip()] = value.strip()
    # чужие куки (Cloudflare и т.п.) привязаны к браузеру — не отправляем
    return {k: v for k, v in cookies.items() if k.startswith("stel_") and v}


COOKIES = parse_cookies(COOKIES_RAW)


def missing():
    """Каких переменных не хватает (пусто — всё задано)."""
    miss = []
    if not SEED:
        miss.append("TON_SEED")
    if not WALLET_ADDRESS and not WALLET_VERSION:
        miss.append("TON_WALLET_ADDRESS")
    if not API_KEY:
        miss.append("TONCENTER_API_KEY")
    if not COOKIES_RAW:
        miss.append("FRAGMENT_COOKIES")
    else:
        lost = [k for k in ("stel_token", "stel_ton_token") if k not in COOKIES]
        if lost:
            miss.append("FRAGMENT_COOKIES (нет " + ", ".join(lost) + ")")
    return miss


def configured():
    return not missing()


def touched():
    """Начата ли настройка Fragment (хоть одна переменная задана)."""
    return bool(SEED or WALLET_ADDRESS or API_KEY or COOKIES_RAW)


def secrets():
    return [s for s in [SEED, API_KEY, *COOKIES.values()] if s and len(s) >= 8]


def _hide(text):
    text = str(text)
    for secret in secrets():
        text = text.replace(secret, "***")
    return text


# ---------------------------------------------------------------- фоновый цикл asyncio

_loop = None
_loop_lock = threading.Lock()
_buy_lock = threading.Lock()   # одна покупка за раз (seqno кошелька) — режим FRAGMENT_PARALLEL=0

# Параллельные покупки (FRAGMENT_PARALLEL=1, по умолчанию): pyfragment сам выстраивает в очередь только подпись
# и отправку платежа (seqno кошелька), а ожидание подтверждения Fragment идёт одновременно для всех покупок.
PARALLEL = os.getenv("FRAGMENT_PARALLEL", "1").strip().lower() not in ("0", "off", "false", "no")
MAX_PARALLEL = max(1, int(os.getenv("FRAGMENT_MAX_PARALLEL", "4") or 4))
_slots = threading.BoundedSemaphore(MAX_PARALLEL)
_same_lock = threading.Lock()
_same = {}                     # (получатель, количество) -> Lock: такие покупки по одной, чтобы не путать историю
_money_lock = threading.Lock()
_reserved = {"gram": Decimal(0), "usd": Decimal(0)}   # деньги покупок, которые ещё идут
_cur_hook = contextvars.ContextVar("fragment_paying_hook", default=None)


async def _dispatch_hook(intent):
    """Общий хук клиента: находит, какой покупке принадлежит платёж (pyfragment вызывает его в её контексте)."""
    hook = _cur_hook.get()
    if hook is None:
        # не знаем, чей это платёж, — не платим (ошибка хука отменяет отправку денег)
        raise RuntimeError("платёж без заказа — отменён")
    await hook(intent)
_client = None
_wallet = None                 # (версия, тип фразы)
_address = None                # адрес кошелька UQ...


def _run(coro, timeout):
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="fragment-loop", daemon=True).start()
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


def _raw(addr):
    from ton_core import Address
    return Address(str(addr).strip()).to_str(False, False)


def _friendly(addr):
    from ton_core import Address
    return Address(str(addr).strip()).to_str(True, True, False)


def _new_client(version, mnemonic_type):
    from pyfragment import FragmentClient
    return FragmentClient(seed=SEED, api_key=API_KEY, cookies=COOKIES, wallet_version=version,
                          mnemonic_type=mnemonic_type or None, api_provider="toncenter",
                          confirm_timeout=CONFIRM_WAIT, on_transfer_prepared=_dispatch_hook)


class SetupError(Exception):
    pass


def detect_wallet():
    """(версия, тип фразы), при которых сид-фраза даёт адрес TON_WALLET_ADDRESS."""
    if WALLET_VERSION:
        return WALLET_VERSION, MNEMONIC_TYPE or None
    try:
        target = _raw(WALLET_ADDRESS)
    except Exception:
        raise SetupError("TON_WALLET_ADDRESS не похож на адрес TON — скопируйте адрес GRAM из кошелька")
    derived = []
    for version, phrase in WALLET_COMBOS:
        if MNEMONIC_TYPE and phrase != MNEMONIC_TYPE:
            continue
        try:
            addr = _new_client(version, phrase).ton_wallet.address
        except Exception:
            continue
        if _raw(addr) == target:
            return version, phrase
        derived.append((version, phrase, _friendly(addr)))
    raise SetupError(seed_diagnosis(derived))


def seed_diagnosis(derived):
    """Почему сид-фраза не подошла. Слова фразы в текст не попадают — только номера."""
    from ton_core.contrib.utils import multichain_mnemonic_is_valid, ton_mnemonic_is_valid, words
    seed = SEED.split()
    if len(seed) not in (12, 18, 24):
        return (f"в TON_SEED {len(seed)} слов, а должно быть 12 или 24 — "
                f"вставьте фразу целиком, слова через пробел")
    bad = [str(i) for i, w in enumerate(seed, 1) if w not in words]
    if bad:
        return (f"в TON_SEED слова №{', №'.join(bad)} написаны с ошибкой (их нет в словаре) — "
                f"сверьте с Keeper: Настройки → Recovery phrase")
    if not ton_mnemonic_is_valid(seed) and not multichain_mnemonic_is_valid(seed):
        return ("все слова TON_SEED есть в словаре, но фраза не сходится — скорее всего, "
                "одно слово перепутано или порядок слов другой. Сверьте с Keeper по номерам")
    names = {"V5R1": "W5", "V4R2": "v4r2", "TG": "Telegram"}
    seen, shown = set(), []
    for version, _phrase, addr in derived:
        if addr not in seen:
            seen.add(addr)
            shown.append(f"{addr[:6]}…{addr[-4:]} ({names.get(version, version)})")
    return ("сид-фраза правильная, но это фраза другого кошелька: из неё получаются адреса "
            + ", ".join(shown[:4]) + f", а в TON_WALLET_ADDRESS — {WALLET_ADDRESS[:6]}…{WALLET_ADDRESS[-4:]}. "
            "Если в Keeper несколько кошельков — возьмите фразу и адрес GRAM одного и того же")


async def _get_client():
    global _client, _wallet, _address
    if _client is None:
        if _wallet is None:
            _wallet = detect_wallet()
        client = _new_client(*_wallet)
        _address = _friendly(client.ton_wallet.address)
        _client = client
    return _client


def wallet_link():
    return f"https://tonviewer.com/{_address or WALLET_ADDRESS}"


def wallet_label():
    version = (_wallet or ("", ""))[0]
    name = {"V5R1": "W5", "V4R2": "v4r2", "TG": "кошелёк Telegram"}.get(version, version)
    addr = _address or WALLET_ADDRESS
    short = f"{addr[:4]}…{addr[-4:]}" if len(addr) > 10 else addr
    return f"{short} ({name})" if name else short


def _reason(e):
    """Понятная причина ошибки Fragment по-русски."""
    try:
        import pyfragment.exceptions as E
    except Exception:
        return _hide(f"{type(e).__name__}: {e}")[:300]
    if isinstance(e, (E.SessionExpiredError, E.CookieError)):
        return "куки Fragment устарели или кошелёк отключён от Fragment — обновите FRAGMENT_COOKIES"
    if isinstance(e, E.VerificationError):
        return "Fragment требует KYC-верификацию аккаунта"
    if isinstance(e, SetupError):
        return str(e)
    if isinstance(e, E.UserNotFoundError):
        return "получатель не найден на Fragment"
    if isinstance(e, E.AmountError):
        return _hide(f"Fragment не принимает такое количество: {e}")[:300]
    if isinstance(e, (E.NetworkError, E.HTTPStatusError, E.ServerError)):
        return _hide(f"Fragment не отвечает: {e}")[:300]
    if isinstance(e, E.ProviderError):
        return _hide(f"toncenter не ответил: {e}")[:300]
    return _hide(f"{type(e).__name__}: {e}")[:300]


def _pay_method():
    from pyfragment.enums import PaymentMethod
    return PaymentMethod.USDT_GRAM if PAY_USDT else PaymentMethod.GRAM


def _same_user(a, b):
    return str(a or "").lstrip("@").lower() == str(b or "").lstrip("@").lower()


async def _price(client, amount):
    """(цена в GRAM, примерно в $) за amount звёзд по данным Fragment."""
    from pyfragment.domains.purchases.parser import parse_gram_price, parse_stars_packages
    from pyfragment.domains.purchases.stars import STARS_FLOW
    result = await STARS_FLOW.prices(client, quantity=amount)
    gram = parse_gram_price(str(result.get("cur_price", "")))
    usd = None
    packages = parse_stars_packages(str(result.get("options_html", "")))
    sum_gram = sum((p.gram for p in packages), Decimal(0))
    sum_usd = sum((p.usd for p in packages), Decimal(0))
    if gram and sum_gram > 0:
        usd = (gram * sum_usd / sum_gram).quantize(Decimal("0.01"))
    return gram, usd


async def _balance(client):
    wallet = await client.get_wallet()
    return wallet.gram_balance, wallet.usdt_balance, wallet.state


def _enough(gram_balance, usdt_balance, gram, usd):
    """None — денег хватает, иначе текст причины."""
    if PAY_USDT:
        if usdt_balance is None:
            return "не удалось узнать баланс USDT"
        if usd is not None and usdt_balance < usd * Decimal("1.02"):
            return f"на кошельке {usdt_balance} USDT, нужно ≈{usd}"
        if gram_balance < GAS_RESERVE:
            return f"на кошельке {gram_balance} GRAM — не хватит на комиссию сети"
        return None
    if gram is None:
        return "Fragment не показал цену"
    if gram_balance < gram + GAS_RESERVE:
        return f"на кошельке {gram_balance:.2f} GRAM, нужно {gram + GAS_RESERVE:.2f}"
    return None


async def _history_count(client, username, amount):
    try:
        history = await client.get_stars_history()
    except Exception:
        return None
    return sum(1 for h in history if _same_user(h.username, username) and h.stars == amount)


async def _wait_history(client, username, amount, before):
    """После оплаты без подтверждения: появилась ли покупка в истории Fragment."""
    if before is None:
        return False
    deadline = time.monotonic() + HISTORY_WAIT
    while time.monotonic() < deadline:
        count = await _history_count(client, username, amount)
        if count is not None and count > before:
            return True
        await asyncio.sleep(30)
    return False


def history_rows():
    """Покупки звёзд из истории Fragment: [(username без @ в нижнем регистре, звёзд, время unix)] или None."""
    async def go():
        return await (await _get_client()).get_stars_history()
    try:
        rows = _run(go(), timeout=120)
    except Exception as e:
        print("История Fragment не получена:", _reason(e))
        return None
    out = []
    for h in rows:
        try:
            out.append((str(h.username or "").lower().lstrip("@"), int(h.stars), h.date.timestamp()))
        except Exception:
            continue
    return out


def recheck(username, amount, before):
    """Появилась ли покупка в истории Fragment: True / False / None (история не получена)."""
    async def go():
        return await _history_count(await _get_client(), username, amount)
    try:
        count = _run(go(), timeout=90)
    except Exception:
        return None
    if count is None:
        return None
    return count > int(before)


# ---------------------------------------------------------------- тест без оплаты

async def _quote(username, amount):
    from pyfragment.domains.payments.invoice import create_invoice, request_transaction
    from pyfragment.domains.purchases.stars import STARS_FLOW
    from pyfragment.exceptions import UserNotFoundError
    from pyfragment.utils.transaction import extract_message, unsigned_int
    client = await _get_client()
    try:
        recipient = await client.check_stars_recipient(username)
    except UserNotFoundError:
        return {"ok": False, "bad_username": True, "error": "получатель не найден на Fragment"}
    gram, usd = await _price(client, amount)
    gram_bal, usdt_bal, state = await _balance(client)
    # Счёт на Fragment создаётся, но не оплачивается (сам истечёт): так видно, что куки,
    # кошелёк и KYC в порядке и сколько именно спишется.
    await STARS_FLOW.open(client)
    req_id = await create_invoice(client, STARS_FLOW, {"recipient": recipient.recipient, "quantity": amount,
                                                       "payment_method": _pay_method()})
    tx = await request_transaction(client, STARS_FLOW, req_id, {"show_sender": int(SHOW_SENDER)})
    to_pay = None
    if not PAY_USDT:
        to_pay = Decimal(unsigned_int(extract_message(tx).get("amount"))) / Decimal(10 ** 9)
    return {"ok": True, "gram": gram, "usd": usd, "to_pay": to_pay, "gram_balance": gram_bal,
            "usdt_balance": usdt_bal, "state": state,
            "short": _enough(gram_bal, usdt_bal, to_pay or gram, usd)}


def quote(username, amount):
    """Всё, кроме оплаты. {"ok": True, gram, usd, to_pay, gram_balance, ...} или {"ok": False, "error"}."""
    lock = _NoLock() if PARALLEL else _buy_lock
    with lock:
        try:
            return _run(_quote(username, amount), timeout=180)
        except Exception as e:
            return {"ok": False, "error": _reason(e)}


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------------------------------------------------------------- покупка

async def _buy(username, amount, on_paying, compare_usd, stage):
    from pyfragment.exceptions import UserNotFoundError
    client = await _get_client()
    res = {"status": "skip", "username": username, "amount": amount}

    try:
        await client.check_stars_recipient(username)
    except UserNotFoundError:
        return {**res, "status": "bad_username", "error": "получатель не найден на Fragment"}
    except Exception as e:
        return {**res, "error": _reason(e)}

    try:
        gram, usd = await _price(client, amount)
        gram_bal, usdt_bal, _state = await _balance(client)
    except Exception as e:
        return {**res, "error": _reason(e)}
    res.update(gram=gram, usd=usd)
    if CHEAPEST and compare_usd is not None and usd is not None and Decimal(str(compare_usd)) < usd:
        return {**res, "error": f"EpinBy дешевле (${compare_usd} против ≈${usd} на Fragment)", "cheaper": True}
    # деньги, уже занятые другими идущими покупками, считаем потраченными — чтобы не уйти в минус
    need_gram, need_usd = Decimal(str(gram or 0)), Decimal(str(usd or 0))
    with _money_lock:
        short = _enough(gram_bal - _reserved["gram"],
                        (usdt_bal - _reserved["usd"]) if usdt_bal is not None else None, gram, usd)
        if short:
            return {**res, "error": "не хватает денег: " + short, "low_funds": True}
        _reserved["gram"] += need_gram
        _reserved["usd"] += need_usd
    try:
        before = await _history_count(client, username, amount)

        async def hook(intent):
            # вызывается после подписи, перед отправкой: сначала записываем, потом платим
            on_paying(intent.msg_hash)
            stage["msg"] = intent.msg_hash

        token = _cur_hook.set(hook)
        try:
            result = await client.purchase_stars(username, amount, show_sender=SHOW_SENDER,
                                                 payment_method=_pay_method())
        except Exception as e:
            if stage.get("msg"):
                return {**res, "status": "unknown", "msg_hash": stage["msg"], "error": _reason(e)}
            if isinstance(e, UserNotFoundError):
                return {**res, "status": "bad_username", "error": "получатель не найден на Fragment"}
            return {**res, "error": _reason(e)}
        finally:
            _cur_hook.reset(token)
    finally:
        with _money_lock:
            _reserved["gram"] -= need_gram
            _reserved["usd"] -= need_usd

    res.update(msg_hash=result.transaction_id)
    try:
        res["balance_after"] = (await _balance(client))[1 if PAY_USDT else 0]
    except Exception:
        pass
    if result.confirmed:
        return {**res, "status": "done"}
    if await _wait_history(client, username, amount, before):
        return {**res, "status": "done", "via_history": True}
    return {**res, "status": "unconfirmed", "before": before}


QUEUE_WAIT = float(os.getenv("FRAGMENT_QUEUE_WAIT", "60") or 60)   # сек ждём, пока Fragment занят другой покупкой


def buy(username, amount, on_paying, compare_usd=None, queue_wait=None):
    """
    Покупка amount звёзд для username. on_paying(msg_hash) вызывается прямо перед отправкой денег.
    status: done | bad_username | skip (денег не тратили — можно через EpinBy) |
            unconfirmed (оплачено, Fragment не подтвердил) | unknown (непонятно, ушли ли деньги).
    """
    stage = {"msg": None}
    # покупки через Fragment идут строго по одной (один кошелёк). Если очередь занята — не ждём часами,
    # а отдаём заказ EpinBy: денег ещё не тратили, дубля быть не может
    wait = QUEUE_WAIT if queue_wait is None else queue_wait
    deadline = time.monotonic() + wait
    if PARALLEL:
        with _same_lock:
            same = _same.setdefault((str(username).lower().lstrip("@"), int(amount)), threading.Lock())
        locks = [same, _slots]    # сначала «такой же заказ», потом общий лимит одновременных покупок
    else:
        locks = [_buy_lock]
    taken = []
    for lk in locks:
        left = max(0.0, deadline - time.monotonic())
        if not lk.acquire(timeout=left):
            for t in reversed(taken):
                t.release()
            return {"status": "skip", "username": username, "amount": amount, "busy": True,
                    "error": "Fragment занят другими покупками"}
        taken.append(lk)
    try:
        return _run(_buy(username, amount, on_paying, compare_usd, stage), timeout=BUY_TIMEOUT)
    except concurrent.futures.TimeoutError:
        return {"status": "unknown", "msg_hash": stage["msg"], "username": username, "amount": amount,
                "error": "Fragment не ответил вовремя"}
    except Exception as e:
        status = "unknown" if stage["msg"] else "skip"
        return {"status": status, "msg_hash": stage["msg"], "username": username, "amount": amount,
                "error": _reason(e)}
    finally:
        for t in reversed(taken):
            t.release()


async def _history_all(client):
    return await client.get_stars_history()


def history_matches(pairs):
    """{(username, amount): сколько таких покупок в истории Fragment} или None, если история не получена."""
    try:
        history = _run(_history_all_with_client(), timeout=120)
    except Exception:
        return None
    return {(u, a): sum(1 for h in history if _same_user(h.username, u) and h.stars == a) for u, a in pairs}


async def _history_all_with_client():
    return await _history_all(await _get_client())


# ---------------------------------------------------------------- отчёт при запуске

async def _status():
    from pyfragment.constants.fragment import STARS_PAGE
    client = await _get_client()
    gram_bal, usdt_bal, state = await _balance(client)
    login_error = None
    try:
        await client.fetch_page(STARS_PAGE)
    except Exception as e:
        login_error = _reason(e)
    return gram_bal, usdt_bal, state, login_error


def balance_line():
    """Строка с балансом кошелька для отчётов в группу."""
    try:
        gram_bal, usdt_bal, _state = _run(_get_client_balance(), timeout=60)
    except Exception as e:
        return f"\n💎 Кошелёк Fragment: баланс не получен ({_reason(e)[:100]})"
    return _balance_text(gram_bal, usdt_bal)


async def _get_client_balance():
    return await _balance(await _get_client())


def _balance_text(gram_bal, usdt_bal):
    line = f"\n💎 Кошелёк Fragment: {gram_bal:.2f} GRAM"
    if PAY_USDT:
        line += f", {usdt_bal if usdt_bal is not None else '?'} USDT"
    low = (usdt_bal if PAY_USDT else gram_bal)
    if low is not None and low < LOW_BALANCE:
        line += f"\n⚠️ На кошельке меньше {LOW_BALANCE} {'USDT' if PAY_USDT else 'GRAM'} — пора пополнить!"
    return line


def startup_report(global_dry_run):
    if not touched():
        return None
    miss = missing()
    if miss:
        return "⭐ Fragment не подключён — не хватает: " + ", ".join(miss) + ". Звёзды выдаю через EpinBy."
    try:
        import pyfragment  # noqa: F401
    except Exception as e:
        return f"⚠️ Fragment: библиотека pyfragment не загрузилась ({e}). Звёзды выдаю через EpinBy."
    test = DRY_RUN or global_dry_run
    mode = ("🧪 тест: считаю цену на Fragment, выдаю через EpinBy (FRAGMENT_DRY_RUN=1)"
            if test else "🟢 боевой: звёзды через Fragment, EpinBy запасной")
    try:
        gram_bal, usdt_bal, state, login_error = _run(_status(), timeout=90)
    except Exception as e:
        return f"⭐ Fragment: {mode}\n⚠️ Проверка не удалась: {_reason(e)}"
    text = f"⭐ Fragment: {mode}\nКошелёк: {wallet_label()}" + _balance_text(gram_bal, usdt_bal)
    text += (f"\nПокупки: параллельно, до {MAX_PARALLEL} одновременно (FRAGMENT_PARALLEL=1)" if PARALLEL
             else "\nПокупки: по одной (FRAGMENT_PARALLEL=0)")
    if state and str(state).lower() not in ("active",):
        text += f"\nСостояние кошелька: {state} (активируется при первой оплате)"
    text += "\nВход на Fragment: " + ("✅" if not login_error else f"❌ {login_error}")
    return text


# ---------------------------------------------------------------- Telegram Premium (подарок через Fragment)
#
# Тот же кошелёк, куки и защита, что у звёзд: подпись → on_paying (запись в журнал) → отправка денег.
# EpinBy Premium через API не продаёт, поэтому запасного поставщика нет.

PREMIUM_QUEUE_WAIT = float(os.getenv("FRAGMENT_PREMIUM_QUEUE_WAIT", "900") or 900)


def _reason_premium(e):
    try:
        import pyfragment.exceptions as E
        if isinstance(e, E.AlreadySubscribedError):
            return "у получателя уже активен Telegram Premium — Fragment не даёт подарить поверх"
    except Exception:
        pass
    return _reason(e)


# Цены Premium pyfragment берёт со страницы fragment.com/premium. Если Fragment поменял вёрстку, библиотека
# падает с «Fragment returned no Premium packages» — и раньше из-за этого заказ уходил на ручную выдачу, хотя
# сама покупка (поиск получателя → счёт → оплата) от страницы не зависит. Теперь по порядку:
# библиотека → свой разбор страницы (терпимый к вёрстке) → точная сумма из счёта Fragment (GRAM) + $ по последней
# известной цене. Последние удачные цены храним в файле, сбойную страницу — тоже (для разбора).
PREMIUM_PRICES_FILE = os.path.join(os.getenv("STATE_DIR", ".").strip() or ".", "fragment_premium_prices.json")
PREMIUM_PAGE_DUMP = os.path.join(os.getenv("STATE_DIR", ".").strip() or ".", "fragment_premium_page.html")


def _premium_cache_load():
    try:
        with open(PREMIUM_PRICES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {int(k): (Decimal(str(v[0])), Decimal(str(v[1])), float(v[2])) for k, v in data.items()}
    except Exception:
        return {}


def _premium_cache_save(prices):
    if not prices:
        return
    try:
        data = {str(m): [str(g), str(u), time.time()] for m, (g, u) in prices.items() if g and u}
        tmp = PREMIUM_PRICES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, PREMIUM_PRICES_FILE)
    except Exception as e:
        print("Цены Premium не сохранены:", e)


def _num(int_part, frac=""):
    try:
        v = Decimal(re.sub(r"[\s,\u00a0\u202f]", "", str(int_part or "")) + str(frac or ""))
        return v if v > 0 else None
    except Exception:
        return None


def parse_premium_html(html):
    """Свой разбор страницы Premium: {месяцы: (GRAM, $)}. Не зависит от порядка атрибутов и мелкой вёрстки."""
    html = str(html or "")
    out = {}
    inputs = list(re.finditer(r"<input\b[^>]*\bname=[\"']months[\"'][^>]*>", html, re.I))
    for i, m in enumerate(inputs):
        v = re.search(r"\bvalue=[\"'](\d+)[\"']", m.group(0))
        if not v:
            continue
        end = inputs[i + 1].start() if i + 1 < len(inputs) else min(len(html), m.end() + 3000)
        wide = html[m.end():end]
        close = wide.lower().find("</label>")
        for block in ([wide[:close]] if close > 0 else []) + [wide]:
            grams = [_num(a, b) for a, b in re.findall(
                r"icon-(?:ton|gram)[^\"']*[\"'][^>]*>\s*([\d][\d,\s\u00a0\u202f]*)\s*"
                r"(?:<span[^>]*>\s*(\.\d+)\s*</span>)?", block, re.I)]
            usds = [_num(a) for a in re.findall(r"(?:&#0*36;|&#x0*24;|&dollar;|\$)\s*([\d][\d,]*(?:\.\d+)?)",
                                                block, re.I)]
            grams, usds = [g for g in grams if g], [u for u in usds if u]
            if grams and usds:
                # при скидке рядом может стоять зачёркнутая старая цена — берём меньшую
                out[int(v.group(1))] = (min(grams), min(usds))
                break
    return out


async def _premium_packages(client):
    """{месяцы: (GRAM, $)} с витрины Fragment или {} (страница не разобрана — её копия в файле)."""
    try:
        prices = {int(p.months): (p.gram, p.usd) for p in await client.get_premium_packages()}
        if prices:
            _premium_cache_save(prices)
            return prices
    except Exception as e:
        print("pyfragment не разобрал цены Premium:", _reason(e))
    try:
        from pyfragment.constants.fragment import PREMIUM_PAGE
        html = await client.fetch_page(PREMIUM_PAGE)
    except Exception as e:
        print("Страница Premium на Fragment не загрузилась:", _reason(e))
        return {}
    prices = parse_premium_html(html)
    if prices:
        _premium_cache_save(prices)
        return prices
    try:
        with open(PREMIUM_PAGE_DUMP, "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass
    i = html.find("months")
    print("Цены Premium на странице Fragment не найдены. Кусок страницы:",
          _hide(re.sub(r"\s+", " ", html[max(0, i - 300):i + 900] if i >= 0 else html[:1200])))
    return {}


async def _premium_invoice_gram(client, recipient_token, months):
    """Точная сумма к оплате в GRAM из счёта Fragment (счёт не оплачивается и истекает сам)."""
    from pyfragment.domains.payments.invoice import create_invoice, request_transaction
    from pyfragment.domains.purchases.premium import PREMIUM_FLOW
    from pyfragment.utils.transaction import extract_message, unsigned_int
    await PREMIUM_FLOW.open(client)
    req_id = await create_invoice(client, PREMIUM_FLOW, {"recipient": recipient_token, "months": months,
                                                         "payment_method": _pay_method()})
    tx = await request_transaction(client, PREMIUM_FLOW, req_id, {"show_sender": int(SHOW_SENDER)})
    return Decimal(unsigned_int(extract_message(tx).get("amount"))) / Decimal(10 ** 9)


async def _premium_price(client, months, recipient_token=None):
    """(цена в GRAM, в $) за подписку на months месяцев. Витрина не разобрана → GRAM из счёта (если знаем
    получателя), $ — по последней известной цене (или по курсу из прошлой цены). Ничего не узнали → (None, None)."""
    months = int(months)
    prices = await _premium_packages(client)
    if months in prices:
        return prices[months]
    cache = _premium_cache_load()
    gram = usd = None
    if recipient_token and not PAY_USDT:
        try:
            gram = await _premium_invoice_gram(client, recipient_token, months)
        except Exception as e:
            print("Сумма счёта Premium не получена:", _reason_premium(e))
    if months in cache:
        usd = cache[months][1]
        if gram is None:
            gram = cache[months][0]
    elif gram is not None and cache:
        g, u, _t = next(iter(cache.values()))
        usd = (gram * u / g).quantize(Decimal("0.01")) if g else None
    if gram is not None and usd is None:
        try:                                   # курс GRAM→$ по цене звёзд (их цены идут через API, не страницу)
            sg, su = await _price(client, 1000)
            if sg and su:
                usd = (gram * su / sg).quantize(Decimal("0.01"))
        except Exception:
            pass
    return gram, usd


def premium_prices():
    """{месяцы: (GRAM, $)} или None."""
    async def go():
        return await _premium_packages(await _get_client())
    try:
        got = _run(go(), timeout=90)
    except Exception as e:
        print("Цены Premium на Fragment не получены:", _reason(e))
        got = None
    if got:
        return got
    cache = _premium_cache_load()
    return {m: (g, u) for m, (g, u, _t) in cache.items()} or None


async def _premium_history_count(client, username, months):
    try:
        history = await client.get_premium_history()
    except Exception:
        return None
    return sum(1 for h in history if _same_user(h.username, username) and int(h.months) == int(months))


async def _wait_premium_history(client, username, months, before):
    if before is None:
        return False
    deadline = time.monotonic() + HISTORY_WAIT
    while time.monotonic() < deadline:
        count = await _premium_history_count(client, username, months)
        if count is not None and count > before:
            return True
        await asyncio.sleep(30)
    return False


def premium_recheck(username, months, before):
    """Появился ли подарок в истории Fragment: True / False / None (история не получена)."""
    async def go():
        return await _premium_history_count(await _get_client(), username, months)
    try:
        count = _run(go(), timeout=90)
    except Exception:
        return None
    if count is None or before is None:
        return None
    return count > int(before)


async def _premium_quote(username, months):
    from pyfragment.domains.payments.invoice import create_invoice, request_transaction
    from pyfragment.domains.purchases.premium import PREMIUM_FLOW
    from pyfragment.exceptions import UserNotFoundError, AlreadySubscribedError
    from pyfragment.utils.transaction import extract_message, unsigned_int
    client = await _get_client()
    try:
        recipient = await client.check_premium_recipient(username, months)
    except UserNotFoundError:
        return {"ok": False, "bad_username": True, "error": "получатель не найден на Fragment"}
    except AlreadySubscribedError as e:
        return {"ok": False, "already": True, "error": _reason_premium(e)}
    gram, usd = await _premium_price(client, months)
    gram_bal, usdt_bal, state = await _balance(client)
    await PREMIUM_FLOW.open(client)
    req_id = await create_invoice(client, PREMIUM_FLOW, {"recipient": recipient.recipient, "months": months,
                                                         "payment_method": _pay_method()})
    tx = await request_transaction(client, PREMIUM_FLOW, req_id, {"show_sender": int(SHOW_SENDER)})
    to_pay = None
    if not PAY_USDT:
        to_pay = Decimal(unsigned_int(extract_message(tx).get("amount"))) / Decimal(10 ** 9)
    return {"ok": True, "gram": gram, "usd": usd, "to_pay": to_pay, "gram_balance": gram_bal,
            "usdt_balance": usdt_bal, "short": _enough(gram_bal, usdt_bal, to_pay or gram, usd)}


def premium_quote(username, months):
    """Всё, кроме оплаты (счёт на Fragment создаётся и сам истекает)."""
    lock = _NoLock() if PARALLEL else _buy_lock
    with lock:
        try:
            return _run(_premium_quote(username, int(months)), timeout=180)
        except Exception as e:
            return {"ok": False, "error": _reason_premium(e)}


async def _premium_buy(username, months, on_paying, stage):
    from pyfragment.exceptions import UserNotFoundError, AlreadySubscribedError
    client = await _get_client()
    res = {"status": "skip", "username": username, "months": months}
    try:
        recipient = await client.check_premium_recipient(username, months)
    except UserNotFoundError:
        return {**res, "status": "bad_username", "error": "получатель не найден на Fragment"}
    except AlreadySubscribedError as e:
        return {**res, "status": "already", "error": _reason_premium(e)}
    except Exception as e:
        return {**res, "error": _reason(e)}
    try:
        gram, usd = await _premium_price(client, months, getattr(recipient, "recipient", None))
        gram_bal, usdt_bal, _state = await _balance(client)
    except Exception as e:
        return {**res, "error": _reason(e)}
    if gram is None and usd is None:
        return {**res, "error": "Fragment не показал цену Premium (ни на странице, ни в счёте)"}
    res.update(gram=gram, usd=usd)
    need_gram, need_usd = Decimal(str(gram or 0)), Decimal(str(usd or 0))
    with _money_lock:
        short = _enough(gram_bal - _reserved["gram"],
                        (usdt_bal - _reserved["usd"]) if usdt_bal is not None else None, gram, usd)
        if short:
            return {**res, "error": "не хватает денег: " + short, "low_funds": True}
        _reserved["gram"] += need_gram
        _reserved["usd"] += need_usd
    try:
        before = await _premium_history_count(client, username, months)
        stage["before"] = before

        async def hook(intent):
            on_paying(intent.msg_hash, before)
            stage["msg"] = intent.msg_hash

        token = _cur_hook.set(hook)
        try:
            result = await client.purchase_premium(username, months, show_sender=SHOW_SENDER,
                                                   payment_method=_pay_method())
        except Exception as e:
            if stage.get("msg"):
                return {**res, "status": "unknown", "msg_hash": stage["msg"], "before": before,
                        "error": _reason_premium(e)}
            if isinstance(e, UserNotFoundError):
                return {**res, "status": "bad_username", "error": "получатель не найден на Fragment"}
            if isinstance(e, AlreadySubscribedError):
                return {**res, "status": "already", "error": _reason_premium(e)}
            return {**res, "error": _reason(e)}
        finally:
            _cur_hook.reset(token)
    finally:
        with _money_lock:
            _reserved["gram"] -= need_gram
            _reserved["usd"] -= need_usd
    res.update(msg_hash=result.transaction_id, before=before)
    try:
        res["balance_after"] = (await _balance(client))[1 if PAY_USDT else 0]
    except Exception:
        pass
    if result.confirmed:
        return {**res, "status": "done"}
    if await _wait_premium_history(client, username, months, before):
        return {**res, "status": "done", "via_history": True}
    return {**res, "status": "unconfirmed"}


def premium_buy(username, months, on_paying, queue_wait=None):
    """
    Подарить Premium на months месяцев. on_paying(msg_hash, before) — прямо перед отправкой денег.
    status: done | bad_username | already | skip (денег не тратили) | unconfirmed | unknown.
    """
    months = int(months)
    stage = {"msg": None, "before": None}
    wait = PREMIUM_QUEUE_WAIT if queue_wait is None else queue_wait
    deadline = time.monotonic() + wait
    if PARALLEL:
        with _same_lock:
            same = _same.setdefault(("premium", str(username).lower().lstrip("@"), months), threading.Lock())
        locks = [same, _slots]
    else:
        locks = [_buy_lock]
    taken = []
    for lk in locks:
        if not lk.acquire(timeout=max(0.0, deadline - time.monotonic())):
            for t in reversed(taken):
                t.release()
            return {"status": "skip", "username": username, "months": months, "busy": True,
                    "error": "Fragment занят другими покупками"}
        taken.append(lk)
    try:
        return _run(_premium_buy(username, months, on_paying, stage), timeout=BUY_TIMEOUT)
    except concurrent.futures.TimeoutError:
        return {"status": "unknown", "msg_hash": stage["msg"], "before": stage["before"], "username": username,
                "months": months, "error": "Fragment не ответил вовремя"}
    except Exception as e:
        return {"status": "unknown" if stage["msg"] else "skip", "msg_hash": stage["msg"], "before": stage["before"],
                "username": username, "months": months, "error": _reason_premium(e)}
    finally:
        for t in reversed(taken):
            t.release()
