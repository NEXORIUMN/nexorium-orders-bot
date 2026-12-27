"""
Пополнение OpenRouter: бот сам оплачивает ссылку Coinbase покупателя.

Как это работает:
  1. Покупатель в OpenRouter создаёт ссылку оплаты криптой (payments.coinbase.com/...) и присылает её.
  2. ROZO Checkout (публичное API, без ключа) читает ссылку: чей счёт, на какую сумму, не оплачен ли.
  3. ROZO создаёт заказ: одноразовый адрес и точная сумма в USDC (сеть Base).
  4. Бот переводит USDC со своего кошелька (Trust Wallet), ROZO оплачивает счёт Coinbase — кредиты у покупателя.

Защита от двойной оплаты:
  • перед подписью — заказ ROZO «не оплачен», денег на адрес не приходило, ссылка Coinbase ещё платёжна;
  • подписанная транзакция и её хеш сохраняются в журнал ДО отправки в сеть; после перезапуска бот
    отправляет ТУ ЖЕ транзакцию (тот же nonce — второй раз списаться не может) и ждёт подтверждения;
  • все платежи с кошелька — строго по одному (общий замок).

Переменные Railway:
  OPENROUTER_WALLET_SEED  — сид-фраза Trust Wallet (12 слов). Или OPENROUTER_WALLET_KEY — приватный ключ.
  OPENROUTER_DRY_RUN      — "1" (по умолчанию): тест — ссылку читает, заказ ROZO создаёт, но НЕ платит.
  OPENROUTER_MAX_USD      — больше этой суммы за один заказ не платить (по умолчанию 300).
  BASE_RPC_URL            — свой RPC сети Base (по умолчанию публичные).
"""
import os
import re
import threading
import time
from decimal import Decimal, ROUND_DOWN

import requests

MPP_BASE = "https://apiserver.mpprouter.dev/v1/services/rozo-agent-api"
INTENTS_BASE = "https://intentapiv4.rozo.ai/functions/v1/payment-api"
CLIENT = "nexorium-orders-bot/1.0"

SEED = os.getenv("OPENROUTER_WALLET_SEED", "").strip()
PRIVATE_KEY = os.getenv("OPENROUTER_WALLET_KEY", "").strip()
DRY_RUN = os.getenv("OPENROUTER_DRY_RUN", "1").strip().lower() not in ("0", "off", "false", "no")
MAX_USD = float(os.getenv("OPENROUTER_MAX_USD", "300") or 300)
LOW_BALANCE = float(os.getenv("OPENROUTER_LOW_BALANCE", "20") or 20)

CHAIN_ID = 8453
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"     # USDC в сети Base, 6 знаков
USDC_DECIMALS = 6
RPCS = [u.strip() for u in (os.getenv("BASE_RPC_URL", "") + ",https://mainnet.base.org,"
                            "https://base-rpc.publicnode.com,https://base.llamarpc.com").split(",") if u.strip()]

LINK_RE = re.compile(r"(?:https?://)?payments\.coinbase\.com/(?:payment-sessions/paymentSession_[A-Za-z0-9-]+|"
                     r"payment-links/pl_[A-Za-z0-9_-]+)", re.I)
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
EXPIRY_MARGIN = 10 * 60          # не платить, если до конца срока заказа/ссылки меньше 10 минут

_pay_lock = threading.Lock()     # платежи с кошелька — по одному
_account = None


class OrError(Exception):
    """code — код ошибки ROZO (если есть), http — статус ответа."""
    def __init__(self, message, code=None, http=None, data=None):
        super().__init__(message)
        self.code, self.http, self.data = code, http, data or {}


# ---------------------------------------------------------------- ссылка

def find_link(text):
    """Ссылка Coinbase из текста -> 'https://payments.coinbase.com/...' или None."""
    m = LINK_RE.search(str(text or ""))
    if not m:
        return None
    link = m.group(0)
    return link if link.lower().startswith("http") else "https://" + link


def link_id(link):
    m = re.search(r"(paymentSession_[A-Za-z0-9-]+|pl_[A-Za-z0-9_-]+)", str(link or ""))
    return m.group(1) if m else None


# ---------------------------------------------------------------- ROZO

def _call(method, url, body=None, tries=4):
    last = None
    for i in range(tries):
        try:
            r = requests.request(method, url, json=body, timeout=30,
                                 headers={"content-type": "application/json", "accept": "application/json"})
        except requests.RequestException as e:
            last = OrError(f"нет связи с ROZO: {e}")
            time.sleep(3 * (i + 1))
            continue
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code == 429 or r.status_code >= 500:
            last = OrError(f"ROZO ответил {r.status_code}", http=r.status_code, data=data)
            wait = r.headers.get("Retry-After")
            time.sleep(min(float(wait) if wait and wait.replace(".", "").isdigit() else 5 * (i + 1), 60))
            continue
        if not r.ok or (isinstance(data, dict) and data.get("ok") is False):
            err = data.get("error") if isinstance(data, dict) else None
            code = (err.get("code") if isinstance(err, dict) else None) or (data.get("code") if isinstance(data, dict) else None)
            msg = (err.get("message") if isinstance(err, dict) else err) or (data.get("message") if isinstance(data, dict) else None)
            raise OrError(f"{code or r.status_code}: {msg or r.text[:200]}", code=code, http=r.status_code, data=data)
        return data
    raise last


def quote(link):
    """Цена ссылки. -> dict: merchant, original (сумма счёта $), fee, total (с комиссией ROZO), link_id, coinbase."""
    q = _call("POST", f"{MPP_BASE}/quote-invoice", {"url": link})
    cb = q.get("coinbasePayment") or q.get("paymentLink") or q.get("coinbase") or {}
    return {
        "merchant": merchant_name(q.get("merchant")),
        "original": _num(q.get("original") if q.get("original") is not None else (q.get("invoice") or {}).get("amount")),
        "fee": _num(q.get("serviceFee")),
        "total": _num(q.get("callerPays")),
        "link_id": q.get("linkId") or q.get("paymentId") or link_id(link),
        "receipt": q.get("quoteReceipt"),
        "coinbase": cb,
        "raw": q,
    }


def create(link, receipt=None):
    body = {"url": link, "source": {"chainId": str(CHAIN_ID), "tokenSymbol": "USDC"}, "client": CLIENT}
    if receipt:
        body["quoteReceipt"] = receipt
    return _call("POST", f"{MPP_BASE}/create-invoice", body, tries=2)


def payment(rozo_id):
    return _call("GET", f"{INTENTS_BASE}/payments/{requests.utils.quote(str(rozo_id), safe='')}")


def invoice_status(rozo_id=None, lid=None):
    qs = f"rozo_payment_id={requests.utils.quote(str(rozo_id))}" if rozo_id else \
        f"payment_id={requests.utils.quote(str(lid))}"
    return _call("GET", f"{MPP_BASE}/invoice-status?{qs}")


def merchant_name(m):
    if isinstance(m, dict):
        m = m.get("name") or m.get("merchantName") or m.get("displayName")
    return str(m or "").strip()


def _num(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _ts(v):
    """ISO-время или число -> unix-время (или None)."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v) / (1000 if v > 1e11 else 1)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def payable(status):
    """Можно ли ещё платить ссылку (по invoice-status). -> (True|False|None, причина)."""
    cb = (status or {}).get("coinbase")
    if not cb:
        return None, "ROZO не показал состояние ссылки Coinbase"
    if cb.get("settled") is True:
        return False, "ссылка уже оплачена"
    ver = cb.get("protocolVersion") or (status or {}).get("protocolVersion")
    if ver == "v3" or cb.get("status"):
        st = cb.get("status")
        if not st:
            return None, "нет статуса ссылки"
        if st != "PAYMENT_SESSION_STATUS_CREATED":
            return False, f"ссылка в статусе {st}"
    else:
        try:
            if int(cb.get("usageCount")) >= int(cb.get("maxUsage")):
                return False, "ссылка уже использована"
        except (TypeError, ValueError):
            return None, "не видно, использована ли ссылка"
    exp = _ts(cb.get("preApprovalExpiry") or cb.get("expiresAt"))
    if exp and exp - time.time() < EXPIRY_MARGIN:
        return False, "срок ссылки истекает или истёк"
    return True, ""


def settle_state(status, pay):
    """Состояние оплаты счёта. -> 'settled' | 'failed' | 'expired' | 'wait'."""
    router = ((status or {}).get("routerState") or {}).get("status")
    cb = (status or {}).get("coinbase") or {}
    if router in ("failed_pay_invoice", "failed_insufficient_balance"):
        return "failed"
    if cb.get("settled") is True and router in (None, "paid"):
        return "settled"
    src = (pay or {}).get("source") or {}
    if (pay or {}).get("status") in ("payment_expired",) and not src.get("txHash"):
        return "expired"
    return "wait"


def unpaid(pay):
    """Заказ ROZO не оплачен и денег на адрес не приходило."""
    src = (pay or {}).get("source") or {}
    return (pay or {}).get("status") == "payment_unpaid" and not src.get("txHash") and not src.get("confirmedAt") \
        and str(src.get("amountReceived") or "0") in ("0", "0.0", "None", "")


# ---------------------------------------------------------------- кошелёк Base

def configured():
    return bool(SEED or PRIVATE_KEY)


def account():
    global _account
    if _account is None:
        from eth_account import Account
        if PRIVATE_KEY:
            _account = Account.from_key(PRIVATE_KEY if PRIVATE_KEY.startswith("0x") else "0x" + PRIVATE_KEY)
        elif SEED:
            Account.enable_unaudited_hdwallet_features()
            _account = Account.from_mnemonic(" ".join(SEED.split()), account_path="m/44'/60'/0'/0/0")
        else:
            raise OrError("кошелёк не задан: нет OPENROUTER_WALLET_SEED")
    return _account


def address():
    return account().address


def _rpc(method, params, all_nodes=False):
    last = None
    results = []
    for url in RPCS:
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20)
            data = r.json()
            if "error" in data:
                last = OrError(f"{method}: {data['error'].get('message') if isinstance(data['error'], dict) else data['error']}")
                if all_nodes:
                    results.append(last)
                    continue
                raise last
            if not all_nodes:
                return data.get("result")
            results.append(data.get("result"))
        except OrError:
            raise
        except Exception as e:
            last = OrError(f"RPC {url.split('/')[2]}: {e}")
    if all_nodes and results:
        return results
    raise last or OrError("нет RPC")


def usdc_balance(addr=None):
    addr = (addr or address()).lower().replace("0x", "")
    raw = _rpc("eth_call", [{"to": USDC, "data": "0x70a08231" + addr.rjust(64, "0")}, "latest"])
    return Decimal(int(raw or "0x0", 16)) / Decimal(10 ** USDC_DECIMALS)


def eth_balance(addr=None):
    return Decimal(int(_rpc("eth_getBalance", [addr or address(), "latest"]) or "0x0", 16)) / Decimal(10 ** 18)


def balance_line():
    try:
        return f"\n👛 Кошелёк OpenRouter: {float(usdc_balance()):.2f} USDC, {float(eth_balance()):.5f} ETH (Base)"
    except Exception as e:
        return f"\n👛 Кошелёк OpenRouter: баланс не узнал ({str(e)[:100]})"


def to_atomic(amount):
    d = Decimal(str(amount))
    atomic = d * (10 ** USDC_DECIMALS)
    if atomic != atomic.to_integral_value(rounding=ROUND_DOWN):
        raise OrError(f"сумма {amount} точнее 6 знаков — не плачу")
    return int(atomic)


def build_transfer(to, amount):
    """Подписанный перевод USDC. -> (tx_hash, raw_hex, nonce, max_gas_eth)."""
    if not ADDR_RE.match(str(to or "")):
        raise OrError(f"странный адрес получателя: {to}")
    acct = account()
    if to.lower() == acct.address.lower():
        raise OrError("адрес получателя — наш же кошелёк")
    value = to_atomic(amount)
    data = "0xa9059cbb" + to.lower().replace("0x", "").rjust(64, "0") + hex(value)[2:].rjust(64, "0")
    nonce = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
    try:
        gas = int(int(_rpc("eth_estimateGas", [{"from": acct.address, "to": USDC, "data": data}]), 16) * 1.3)
    except OrError as e:
        raise OrError(f"сеть не даёт провести перевод (мало USDC/ETH?): {e}")
    base = int((_rpc("eth_getBlockByNumber", ["latest", False]) or {}).get("baseFeePerGas") or "0x0", 16)
    try:
        prio = int(_rpc("eth_maxPriorityFeePerGas", []), 16)
    except OrError:
        prio = 1_000_000          # 0.001 gwei
    prio = max(prio, 1_000_000)
    max_fee = base * 2 + prio
    tx = {"type": 2, "chainId": CHAIN_ID, "nonce": nonce, "to": USDC, "value": 0, "data": data,
          "gas": gas, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": prio}
    signed = acct.sign_transaction(tx)
    raw = signed.raw_transaction if hasattr(signed, "raw_transaction") else signed.rawTransaction
    return "0x" + bytes(signed.hash).hex(), "0x" + bytes(raw).hex(), nonce, Decimal(gas * max_fee) / Decimal(10 ** 18)


def broadcast(raw_hex):
    """Отправить подписанную транзакцию во все RPC (повтор той же транзакции безопасен)."""
    ok, errs = False, []
    for url in RPCS:
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction",
                                         "params": [raw_hex]}, timeout=20).json()
            if "error" in r:
                msg = str(r["error"].get("message") if isinstance(r["error"], dict) else r["error"])
                if "known" in msg.lower() or "already" in msg.lower():
                    ok = True
                else:
                    errs.append(msg[:120])
            else:
                ok = True
        except Exception as e:
            errs.append(str(e)[:120])
    return ok, errs


def receipt(tx_hash):
    """-> True (прошла), False (отклонена сетью), None (ещё нет)."""
    r = _rpc("eth_getTransactionReceipt", [tx_hash])
    if not r:
        return None
    return int(r.get("status") or "0x0", 16) == 1


def nonce_used(nonce):
    """Использован ли nonce (какой-то транзакцией) — значит, наша с этим nonce уже не пройдёт, если её нет."""
    return int(_rpc("eth_getTransactionCount", [address(), "latest"]), 16) > int(nonce)


def tx_link(tx_hash):
    return f"https://basescan.org/tx/{tx_hash}"


def startup_report():
    if not configured():
        return ("💳 OpenRouter: кошелёк не задан (OPENROUTER_WALLET_SEED) — заказы проверяю, "
                "но платить нечем" if DRY_RUN else "⚠️ OpenRouter: кошелёк не задан, заказы уйдут в ручную выдачу")
    mode = "🧪 тест — ссылки читаю, НЕ плачу" if DRY_RUN else "🟢 боевой — плачу сам"
    try:
        addr = address()
    except Exception as e:
        return f"⚠️ OpenRouter: кошелёк не открылся ({str(e)[:100]})"
    text = f"💳 OpenRouter: {mode}\nКошелёк {addr}" + balance_line()
    try:
        if float(usdc_balance()) < LOW_BALANCE:
            text += f"\n⚠️ USDC меньше ${LOW_BALANCE:g} — пополните кошелёк"
    except Exception:
        pass
    return text
