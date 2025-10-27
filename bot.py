import ccxt
import time
import json
import sqlite3
import os
import requests
import threading
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timedelta
from colorama import Fore, init

init(autoreset=True)

# =========================
# CONFIG & CONSTANTS
# =========================
CONFIG_FILE = 'config.json'
STATUS_FILE = 'status.json'
DB_FILE = 'trades.db'

with open(CONFIG_FILE) as f:
    cfg = json.load(f)

SIMULATE = cfg.get("SIMULATE", False)
CHECK_INTERVAL = cfg.get("CHECK_INTERVAL", 60)
MIN_USDT_TO_TRADE = cfg.get("MIN_USDT_TO_TRADE", 5.0)
FEE_RATE = cfg.get("FEE_RATE", 0.001)
MAX_DRAWDOWN = cfg.get("MAX_DRAWDOWN", 0.15)
COINS = cfg["COINS"]
LEVELS = 5  # numărul de steps

# =========================
# INIT EXCHANGE
# =========================
exchange = ccxt.binance({
    'apiKey': cfg['API_KEY'],
    'secret': cfg['API_SECRET'],
    'enableRateLimit': True
})
exchange.load_markets()

# =========================
# TELEGRAM
# =========================
TELEGRAM_TOKEN = cfg.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = cfg.get("TELEGRAM_CHAT_ID")
API_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

def send_telegram(msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"{API_URL}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"}
        requests.post(url, json=payload, timeout=5)
    except Exception as e:
        print(Fore.YELLOW + f"⚠️ Telegram error: {e}")

# =========================
# DATABASE SETUP
# =========================
conn = sqlite3.connect(DB_FILE, check_same_thread=False)
c = conn.cursor()
c.execute("""CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT,
    type TEXT,
    amount REAL,
    price REAL,
    profit REAL,
    timestamp TEXT
)""")
c.execute("""CREATE TABLE IF NOT EXISTS state (
    symbol TEXT PRIMARY KEY,
    data TEXT
)""")
c.execute("""CREATE TABLE IF NOT EXISTS portfolio_history (
    date TEXT PRIMARY KEY,
    total_value REAL
)""")
conn.commit()

# =========================
# HELPERS
# =========================
def trunc(value, digits):
    q = Decimal(1).scaleb(-digits)
    return float(Decimal(value).quantize(q, rounding=ROUND_DOWN))

def get_balance_total():
    """Returnează valoarea totală a portofoliului (USDT + monede)"""
    balance = exchange.fetch_balance()
    total = float(balance['USDT']['free'])
    for sym in COINS:
        base = sym.split('/')[0]
        qty = balance.get(base, {}).get('free', 0.0)
        if qty > 0:
            try:
                price = float(exchange.fetch_ticker(sym)['last'])
                total += qty * price
            except Exception:
                pass
    return round(total, 2), balance

def get_price(symbol):
    return float(exchange.fetch_ticker(symbol)['last'])

def get_dynamic_step(symbol):
    """Calculează volatilitatea pe 24h și o limitează între 1%-4%"""
    try:
        ohlcv = exchange.fetch_ohlcv(symbol, '1h', limit=24)
        highs = [x[2] for x in ohlcv]
        lows = [x[3] for x in ohlcv]
        volatility = sum((h - l) / l for h, l in zip(highs, lows)) / len(highs)
        step = max(0.01, min(0.04, volatility * 1.2))
        return step
    except Exception:
        return 0.025

def load_state(symbol):
    c.execute("SELECT data FROM state WHERE symbol=?", (symbol,))
    row = c.fetchone()
    if not row:
        return {"levels": [], "avg_price": None}
    return json.loads(row[0])

def save_state(symbol, data):
    c.execute("REPLACE INTO state (symbol, data) VALUES (?, ?)", (symbol, json.dumps(data)))
    conn.commit()

def poll_order(symbol, order_id):
    for _ in range(10):
        try:
            o = exchange.fetch_order(order_id, symbol)
            if o['status'] == 'closed' and float(o['filled']) > 0:
                return float(o['filled'])
        except Exception:
            pass
        time.sleep(2)
    return 0.0

def log_trade(symbol, side, amount, price, profit=0.0):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    c.execute("INSERT INTO trades (symbol, type, amount, price, profit, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
              (symbol, side, amount, price, profit, ts))
    conn.commit()
    print(f"[{ts}] {symbol} {side.upper()} {amount:.6f} @ {price:.4f}")

# =========================
# TRADING ACTIONS
# =========================
def buy_coin(symbol, usdt_amount, price, step_num):
    if usdt_amount < MIN_USDT_TO_TRADE:
        return 0.0
    qty = usdt_amount / price
    if SIMULATE:
        log_trade(symbol, "buy", qty, price)
        send_telegram(f"🟢 BUY Step {step_num}/{LEVELS} {symbol} @ {price:.4f} (≈{usdt_amount:.2f} USDT)")
        return qty
    try:
        order = exchange.create_order(symbol, 'market', 'buy', None, None, {'quoteOrderQty': usdt_amount})
        order_id = order.get('id') or order['info'].get('orderId')
        filled = poll_order(symbol, order_id)
        if filled > 0:
            log_trade(symbol, "buy", filled, price)
            send_telegram(f"🟢 BUY Step {step_num}/{LEVELS} {symbol} @ {price:.4f}")
        return filled
    except Exception as e:
        send_telegram(f"❌ BUY error {symbol}: {e}")
        return 0.0

def sell_coin(symbol, qty, price, buy_price, step_num):
    if qty <= 0:
        return
    profit = ((price - buy_price) * qty) * (1 - FEE_RATE)
    profit_pct = (price / buy_price - 1) * 100
    if profit <= 0:
        return
    if SIMULATE:
        log_trade(symbol, "sell", qty, price, profit)
    else:
        try:
            order = exchange.create_market_sell_order(symbol, trunc(qty, 6))
            poll_order(symbol, order.get('id'))
            log_trade(symbol, "sell", qty, price, profit)
        except Exception as e:
            send_telegram(f"❌ SELL error {symbol}: {e}")
            return
    msg = f"🔴 SELL {symbol} {profit_pct:.2f}% | Profit {profit:.2f} USDT"
    send_telegram(msg)
    print(Fore.GREEN + msg)

# =========================
# TELEGRAM DASHBOARD (/status)
# =========================
def telegram_listener():
    last_update = 0
    while True:
        try:
            updates = requests.get(f"{API_URL}/getUpdates?offset={last_update+1}", timeout=10).json()
            if not updates.get("ok"):
                time.sleep(5)
                continue

            for update in updates["result"]:
                last_update = update["update_id"]
                message = update.get("message", {})
                chat_id = message.get("chat", {}).get("id")
                text = (message.get("text") or "").strip().lower()

                if str(chat_id) != str(TELEGRAM_CHAT_ID):
                    continue

                if text == "/status":
                    # Status
                    running = True
                    if os.path.exists(STATUS_FILE):
                        with open(STATUS_FILE) as f:
                            running = json.load(f).get("running", True)
                    status = "✅ Running" if running else "⏸ Paused"

                    # Balance total (USDT + coins)
                    total_value, bal = get_balance_total()

                    # Profit 24h și 7 zile
                    now = datetime.now()
                    day_ago = now - timedelta(hours=24)
                    week_ago = now - timedelta(days=7)
                    c.execute("SELECT SUM(profit) FROM trades WHERE timestamp > ?", (day_ago.strftime("%Y-%m-%d %H:%M:%S"),))
                    profit_24h = c.fetchone()[0] or 0
                    c.execute("SELECT SUM(profit) FROM trades WHERE timestamp > ?", (week_ago.strftime("%Y-%m-%d %H:%M:%S"),))
                    profit_7d = c.fetchone()[0] or 0

                    # Ultimele 5 tranzacții
                    c.execute("SELECT symbol, type, price, profit, timestamp FROM trades ORDER BY id DESC LIMIT 5")
                    rows = c.fetchall()
                    trades_txt = ""
                    for sym, typ, pr, pf, ts in rows:
                        trades_txt += f"{ts} | {sym} {typ.upper()} @ {pr:.4f} | P: {pf:.2f}\n"

                    msg = (
                        f"🤖 <b>Bot Status</b>: {status}\n"
                        f"💰 <b>Portofoliu total</b>: {total_value:.2f} USDT\n"
                        f"📊 <b>Profit 24h</b>: {profit_24h:.2f} USDT\n"
                        f"📈 <b>Profit 7d</b>: {profit_7d:.2f} USDT\n"
                        f"\n📜 <b>Ultimele tranzacții</b>:\n{trades_txt if trades_txt else 'Nicio tranzacție'}"
                    )
                    send_telegram(msg)

            time.sleep(3)
        except Exception:
            time.sleep(5)

# =========================
# MAIN LOOP
# =========================
threading.Thread(target=telegram_listener, daemon=True).start()
send_telegram("🤖 MultiGrid AI v2.5 started (24h & 7d dashboard)")

peak_value = 0.0

while True:
    try:
        if os.path.exists(STATUS_FILE):
            with open(STATUS_FILE) as f:
                status = json.load(f)
            if not status.get("running", True):
                print(Fore.YELLOW + "⏸ Bot paused via dashboard.")
                time.sleep(10)
                continue

        total_value, full_balance = get_balance_total()

        # Salvează evoluția zilnică
        today = datetime.now().strftime("%Y-%m-%d")
        c.execute("INSERT OR REPLACE INTO portfolio_history (date, total_value) VALUES (?, ?)", (today, total_value))
        conn.commit()

        # Drawdown check
        peak_value = max(peak_value, total_value)
        if total_value < (1 - MAX_DRAWDOWN) * peak_value:
            send_telegram("⚠️ Drawdown limit reached. Bot paused 24 h.")
            with open(STATUS_FILE, "w") as f:
                json.dump({"running": False}, f)
            time.sleep(86400)
            continue

        # --- Trading logic ---
        for sym, conf in COINS.items():
            price = get_price(sym)
            step = get_dynamic_step(sym)
            state = load_state(sym)
            alloc = conf['alloc']
            usdt_balance = float(full_balance['USDT']['free'])
            portion = (usdt_balance * alloc) / LEVELS

            # SELL
            for i, lvl in enumerate(state['levels'], start=1):
                if not lvl['sold'] and price >= lvl['buy'] * (1 + step):
                    sell_coin(sym, lvl['qty'], price, lvl['buy'], i)
                    lvl['sold'] = True
                    save_state(sym, state)

            # BUY
            unsold = [l for l in state['levels'] if not l['sold']]
            step_num = len(state['levels']) + 1
            if step_num <= LEVELS:
                if not state['levels']:
                    qty = buy_coin(sym, portion, price, step_num)
                    if qty > 0:
                        state['levels'] = [{"buy": price, "qty": qty, "sold": False}]
                        state['avg_price'] = price
                        save_state(sym, state)
                else:
                    if unsold:
                        last_buy = min(l['buy'] for l in unsold)
                        if price <= last_buy * (1 - step):
                            qty = buy_coin(sym, portion, price, step_num)
                            if qty > 0:
                                state['levels'].append({"buy": price, "qty": qty, "sold": False})
                                state['avg_price'] = sum(l['buy'] for l in state['levels']) / len(state['levels'])
                                save_state(sym, state)
                    else:
                        # toate nivelele sunt vândute ⇒ reset
                        state = {"levels": [], "avg_price": None}
                        save_state(sym, state)

            print(Fore.CYAN + f"{sym} | Price {price:.4f} | Levels {len(state['levels'])}/{LEVELS} | Step {step*100:.2f}%")

        print(Fore.MAGENTA + f"Total portfolio ≈ {total_value:.2f} USDT\n")
        time.sleep(CHECK_INTERVAL)

    except Exception as e:
        print(Fore.RED + f"⚠️ General error: {e}")
        send_telegram(f"⚠️ General error: {e}")
        time.sleep(15)
