"""Readable account report for the panel: whole account first, then every pair.

Reads the pair databases read-only and never touches trading. Also writes
data/demo-stats.json (all demo pairs together): the main account unlocks only after
a profitable demo.
    python runner/summary.py [--no-report]
"""
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    TZ = dt.timezone(dt.timedelta(hours=2))

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D_ = os.path.join(APP, "data") + "/"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from supervisor import BASE, KEYS, db_for, symbols  # noqa: E402

TITLES = {"paper": "бумажные деньги", "demo": "демо-счёт Bybit, виртуальные деньги",
          "live": "ОСНОВНОЙ счёт Bybit, РЕАЛЬНЫЕ деньги"}
DBS = {"paper": "data/state.db", "demo": "data/state-demo.db", "live": "data/state-live.db"}
ALL_PAIRS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "ADAUSDT", "LINKUSDT", "AVAXUSDT", "LTCUSDT")
Z = Decimal("0")


def _json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def current_mode():
    mode = _json(D_ + "mode.json", {}).get("mode", "paper")
    if mode in KEYS:
        k = _json(KEYS[mode], {})
        if k.get("apiKey") and k.get("apiSecret"):
            return mode
    return "paper"


def money(x):
    sign = "+" if x > 0 else ("−" if x < 0 else "")
    return f"{sign}{abs(x):,.2f}".replace(",", " ")


def plain(x):
    return f"{x:,.2f}".replace(",", " ")


def read_pair(mode, symbol):
    """Trades and funding of one pair; empty when the pair has not traded yet."""
    path = os.path.join(APP, db_for(DBS[mode], symbol))
    if not os.path.exists(path):
        return [], Z, None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        rows = con.execute("SELECT ts, side, qty, entry, exit, pnl, fees, reason FROM trades ORDER BY id").fetchall()
        try:
            funding = sum((Decimal(r[0]) for r in con.execute("SELECT cash FROM cashflows WHERE kind LIKE '%fund%'")), Z)
        except sqlite3.Error:
            funding = Z
        start = None
        if mode == "live":
            try:
                row = con.execute("SELECT start_equity FROM daily ORDER BY day LIMIT 1").fetchone()
                start = Decimal(row[0]) if row else None
            except sqlite3.Error:
                pass
    finally:
        con.close()
    return [(symbol,) + tuple(r) for r in rows], funding, start


def stats(rows, funding):
    pnls = [Decimal(r[6]) for r in rows]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    return {
        "total": sum(pnls, Z) + funding, "n": len(rows), "wins": wins, "losses": losses,
        "fees": sum((Decimal(r[7]) for r in rows), Z), "funding": funding,
        "best": max(pnls) if pnls else Z, "worst": min(pnls) if pnls else Z,
    }


def deposit(mode, user):
    if user.get("allocated_capital"):
        return Decimal(str(user["allocated_capital"]))
    import yaml
    with open(os.path.join(APP, BASE[mode]), encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return Decimal(str(raw.get("allocated_capital", "10000")))


def block(title, dep, st):
    out = [title]
    if dep > 0:
        pct = st["total"] / dep * 100
        out.append(f"  Депозит:            {plain(dep)} USDT")
        out.append(f"  Сейчас:             {plain(dep + st['total'])} USDT")
        out.append(f"  Итог:               {money(st['total'])} USDT ({money(pct)}%)   "
                   + ("ПРИБЫЛЬ" if st["total"] > 0 else ("УБЫТОК" if st["total"] < 0 else "в ноль")))
    n, w, l = st["n"], st["wins"], st["losses"]
    out.append(f"  Сделок: {n}   прибыльных: {len(w)}   убыточных: {len(l)}" + (f"   доля прибыльных: {len(w) * 100 // n}%" if n else ""))
    if w:
        out.append(f"  Заработано: {money(sum(w, Z))} (в среднем {money(sum(w, Z) / len(w))}, лучшая {money(st['best'])})")
    if l:
        out.append(f"  Потеряно:   {money(sum(l, Z))} (в среднем {money(sum(l, Z) / len(l))}, худшая {money(st['worst'])})")
    out.append(f"  Комиссии (уже в итоге): {plain(st['fees'])}" + (f"   funding: {money(st['funding'])}" if st["funding"] else ""))
    return out


def write_demo_stats():
    rows, funding = [], Z
    for s in ALL_PAIRS:
        try:
            r, f, _ = read_pair("demo", s)
        except sqlite3.Error:
            continue
        rows += r
        funding += f
    st = stats(rows, funding)
    out = {"trades": st["n"], "pnl": float(st["total"]), "wins": len(st["wins"])}
    try:
        with open(D_ + "demo-stats.tmp", "w") as f:
            json.dump(out, f)
        os.replace(D_ + "demo-stats.tmp", D_ + "demo-stats.json")
    except OSError:
        pass


def main():
    mode = current_mode()
    user = _json(D_ + "settings.json", {})
    pairs = symbols(user)
    dep = deposit(mode, user)
    share = dep / len(pairs)
    per, all_rows, all_funding, errors = {}, [], Z, []
    for s in pairs:
        try:
            rows, funding, start = read_pair(mode, s)
        except sqlite3.Error as exc:
            errors.append(f"{s}: база недоступна ({exc})")
            rows, funding, start = [], Z, None
        per[s] = (rows, funding)
        all_rows += rows
        all_funding += funding
    print(f"=== СЧЁТ СКАЛЬПЕРА ({TITLES[mode]}) ===")
    print(f"Пары: {', '.join(pairs)}   депозит делится поровну: по {plain(share)} USDT")
    print("\n".join(block("\nВЕСЬ СЧЁТ", dep, stats(all_rows, all_funding))))
    for s in pairs:
        print("\n".join(block(f"\n{s}", share, stats(*per[s]))))
    for e in errors:
        print("!", e)
    if all_rows:
        all_rows.sort(key=lambda r: int(r[1]))
        print("\nПоследние сделки (новые сверху), время израильское:")
        print("     время        пара       сторона  вход → выход                результат   причина")
        for sym, ts, side, qty, entry, exit_, pnl, fee, reason in reversed(all_rows[-40:]):
            p = Decimal(pnl)
            t = dt.datetime.fromtimestamp(int(ts) / 1000, TZ).strftime("%d.%m %H:%M")
            sd = "ЛОНГ" if str(side).lower().startswith(("buy", "long")) else "ШОРТ"
            print(f"{'✅' if p > 0 else '❌'} {t}  {sym:<9}  {sd:<5}  {Decimal(entry):g} → {Decimal(exit_):g}   {money(p):>9}   {reason}")
    else:
        print("\nЗакрытых сделок пока нет.")
    print()
    return mode, pairs


def tech_report(mode, pairs):
    """The bot's own detailed report per pair, below the summary."""
    for s in pairs:
        cfg = os.path.join(D_, f"run-{s}.yaml")
        if not os.path.exists(cfg):
            continue
        try:
            out = subprocess.run([sys.executable, "-m", "bybit_scalper", "report", "--config", cfg], cwd=APP,
                                 env={"PYTHONPATH": os.path.join(APP, "src"), "PATH": "/usr/bin:/bin"},
                                 capture_output=True, text=True, timeout=60)
            print(f"--- технический отчёт {s} ---")
            print((out.stdout or "") + (out.stderr or ""))
        except Exception as exc:
            print(f"технический отчёт {s} недоступен: {exc}")


if __name__ == "__main__":
    write_demo_stats()
    m, p = main()
    if "--no-report" not in sys.argv:
        tech_report(m, p)
