"""Max scalper supervisor: runs one bot process per selected pair on one account.

    python runner/supervisor.py            -> supervisor (systemd runs this)
    python runner/supervisor.py BTCUSDT    -> one pair (started by the supervisor)

The panel writes data/mode.json, data/settings.json and the key files. The supervisor
reads them, starts a child per pair with its own config, database and share of the
deposit, prefixes every child log line with the pair, restarts a crashed child, and
exits when the panel changes anything so systemd restarts it with the new setup.
Mode: paper (no keys), demo (Bybit demo trading) or live (Bybit main account, only
after a profitable demo).
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from decimal import Decimal

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(APP, "data") + "/"
MODE_FILE = DATA + "mode.json"
KEYS = {"demo": DATA + "demo-keys.json", "live": DATA + "live-keys.json"}
SETTINGS_FILE = DATA + "settings.json"
STATS_FILE = DATA + "demo-stats.json"
WATCHED = (MODE_FILE, KEYS["demo"], KEYS["live"], SETTINGS_FILE)
BASE = {"paper": "config/default.yaml", "demo": "config/demo.yaml", "live": "config/live.yaml"}
NAMES = {"paper": "бумага (paper)", "demo": "демо-счёт Bybit", "live": "ОСНОВНОЙ счёт Bybit — реальные деньги"}
LIVE_MIN_TRADES = 20
MAX_PAIRS = 3
# Keys the panel may not override: they define where state and money live.
PROTECTED = {"mode", "state_db", "testnet", "demo", "symbol", "category", "eth_enabled", "account_capital"}

sys.path.insert(0, os.path.join(APP, "src"))


def _say(level, *msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), level, *msg, flush=True)


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _stamp(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def db_for(base_db, symbol):
    """Each pair keeps its own trade history: data/state.db -> data/state-eth.db. BTC keeps the old name."""
    if symbol == "BTCUSDT":
        return base_db
    stem, _, ext = base_db.rpartition(".")
    return f"{stem}-{symbol[:-4].lower()}.{ext}"


def symbols(user):
    from bybit_scalper.config import ALLOWED_SYMBOLS
    raw = user.get("symbols") or [user.get("symbol") or "BTCUSDT"]
    out = [s for s in dict.fromkeys(raw) if s in ALLOWED_SYMBOLS][:MAX_PAIRS]
    return out or ["BTCUSDT"]


def live_unlocked():
    st = _load(STATS_FILE, {})
    try:
        return int(st.get("trades", 0)) >= LIVE_MIN_TRADES and float(st.get("pnl", 0)) > 0
    except (TypeError, ValueError):
        return False


def _keys(mode):
    k = _load(KEYS[mode], {})
    return str(k.get("apiKey", "")).strip(), str(k.get("apiSecret", "")).strip()


def choose_mode():
    mode = _load(MODE_FILE, {}).get("mode", "paper")
    if mode not in BASE:
        mode = "paper"
    if mode == "live" and not live_unlocked():
        _say("WARNING", f"основной счёт ещё не разблокирован (нужно {LIVE_MIN_TRADES}+ сделок на демо в плюс) — запускаю paper")
        mode = "paper"
    if mode in KEYS and not all(_keys(mode)):
        _say("WARNING", "режим", mode, "выбран, но ключей нет — запускаю paper")
        mode = "paper"
    return mode


def build_config(mode, symbol, pairs, user):
    """Base config of the mode + panel settings + this pair's share of the deposit."""
    import yaml
    from bybit_scalper.config import load_settings
    with open(os.path.join(APP, BASE[mode]), encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    merged = dict(raw)
    for k, v in user.items():
        if k == "opposite_filter":
            merged["respect_opposite"] = v != "off"
            continue
        if k in raw or k == "direction":
            if k not in PROTECTED:
                merged[k] = v
    total = Decimal(str(user.get("allocated_capital", raw.get("allocated_capital"))))
    share = (total / len(pairs)).quantize(Decimal("0.01"))
    merged["allocated_capital"] = str(share)
    merged["account_capital"] = str(total)
    if mode == "paper":
        merged["offline_equity"] = str(share)
    merged["symbol"] = symbol
    merged["eth_enabled"] = symbol == "ETHUSDT"
    merged["state_db"] = db_for(raw["state_db"], symbol)
    if symbol != "BTCUSDT":  # placeholders; the bot reads real tick and lot sizes from Bybit at start
        merged.update({"tick_size": "0.0001", "qty_step": "0.001", "min_qty": "0.001"})
    path = f"{DATA}run-{symbol}.yaml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, allow_unicode=True, sort_keys=False)
    load_settings(path, mode="live" if mode == "demo" else mode)  # raises on invalid settings
    return path


# ---------------------------------------------------------------- child: one pair
def run_child(symbol):
    import logging
    import runpy
    from bybit_scalper import engine as E

    log = logging.getLogger("bybit_scalper")
    period = 300
    state = {"last": 0.0, "updates": 0, "reasons": __import__("collections").Counter()}
    orig_on_market, orig_evaluate = E.Engine.on_market, E.evaluate

    def evaluate(bars, cfg):
        decision = orig_evaluate(bars, cfg)
        try:
            state["reasons"][decision.reason] += 1
        except Exception:
            pass
        return decision

    def on_market(self, market):
        result = orig_on_market(self, market)
        state["updates"] += 1
        now = time.time()
        if now - state["last"] >= period:
            try:
                top = ", ".join(f"{r} ×{n}" for r, n in state["reasons"].most_common(3)) or "оценок не было"
                log.info(
                    "пульс: цена %s · обновлений рынка %d · связь %s · данные %s · блок %s · позиция %s · причины без входа: %s",
                    market.mark, state["updates"], "да" if market.connected else "НЕТ",
                    "устарели" if market.stale else "свежие",
                    getattr(self.block, "value", self.block) or "нет",
                    "есть" if self.position.is_open() else "нет", top)
            except Exception as exc:  # the heartbeat must never break trading
                log.warning("пульс не записан: %s", exc)
            state.update(last=now, updates=0)
            state["reasons"].clear()
        return result

    E.evaluate = evaluate
    E.Engine.on_market = on_market
    mode = os.environ["SCALPER_MODE"]
    os.chdir(APP)
    sys.argv = ["bybit_scalper", mode, "--config", os.environ["SCALPER_CONFIG"]]
    runpy.run_module("bybit_scalper", run_name="__main__", alter_sys=True)


# ---------------------------------------------------------------- supervisor
class Supervisor:
    def __init__(self):
        self.stop = False
        self.children = {}

    def _pump(self, symbol, proc):
        for line in proc.stdout:
            sys.stdout.write(f"[{symbol}] {line}")
            sys.stdout.flush()

    def start(self, symbol, env):
        proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), symbol], env=env, cwd=APP,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self._pump, args=(symbol, proc), daemon=True).start()
        self.children[symbol] = proc

    def shutdown(self, *_):
        self.stop = True
        for proc in self.children.values():
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)  # graceful: the bot keeps exchange stops in place
        deadline = time.time() + 25
        for proc in self.children.values():
            try:
                proc.wait(max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                proc.kill()

    def run(self):
        start = tuple(_stamp(p) for p in WATCHED)
        user = _load(SETTINGS_FILE, {})
        if not isinstance(user, dict):
            user = {}
        mode = choose_mode()
        pairs = symbols(user)
        env = {k: v for k, v in os.environ.items() if k not in ("BYBIT_API_KEY", "BYBIT_API_SECRET", "LIVE_CONFIRM")}
        env["PYTHONPATH"] = os.path.join(APP, "src")
        env["PYTHONUNBUFFERED"] = "1"
        if mode in KEYS:
            env["BYBIT_API_KEY"], env["BYBIT_API_SECRET"] = _keys(mode)
        if mode == "live":
            env["LIVE_CONFIRM"] = "YES"
        configs = {}
        for s in pairs:
            try:
                configs[s] = build_config(mode, s, pairs, user)
            except Exception as exc:
                _say("WARNING", f"[{s}] настройки из панели не приняты ({exc}) — пара работает на стандартных")
                configs[s] = build_config(mode, s, pairs, {"allocated_capital": user.get("allocated_capital", 10000)})
        _say("INFO", "режим запуска:", NAMES[mode], "| пары:", ", ".join(pairs),
             "| депозит", user.get("allocated_capital", "по конфигу"), "делится поровну")
        signal.signal(signal.SIGTERM, lambda *_: (self.shutdown(), sys.exit(0)))
        signal.signal(signal.SIGINT, lambda *_: (self.shutdown(), sys.exit(0)))
        for s in pairs:
            self.start(s, dict(env, SCALPER_MODE=mode, SCALPER_CONFIG=configs[s]))
        restarts = {s: [] for s in pairs}
        due = {}
        while not self.stop:
            time.sleep(5)
            if tuple(_stamp(p) for p in WATCHED) != start:
                _say("INFO", "режим, ключи или настройки изменены в панели — перезапуск всех пар")
                self.shutdown()
                return 0
            now = time.time()
            for s, proc in list(self.children.items()):
                if s in due:
                    if now >= due[s]:
                        del due[s]
                        self.start(s, dict(env, SCALPER_MODE=mode, SCALPER_CONFIG=configs[s]))
                    continue
                code = proc.poll()
                if code is None:
                    continue
                restarts[s] = [t for t in restarts[s] if now - t < 600] + [now]
                wait = 30 if len(restarts[s]) < 5 else 300
                _say("WARNING", f"[{s}] процесс остановился (код {code}), перезапуск через {wait} с")
                due[s] = now + wait
        return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_child(sys.argv[1])
    else:
        sys.exit(Supervisor().run())
