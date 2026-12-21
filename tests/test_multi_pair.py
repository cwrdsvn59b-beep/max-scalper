"""Several pairs on one account: per-pair share, whole-account checks, separate state."""
import sys
from pathlib import Path

import pytest
import yaml

from bybit_scalper.config import load_settings
from bybit_scalper.decimals import D
from bybit_scalper.live_gate import live_blockers

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))


def _cfg(tmp_path, base, **over):
    raw = yaml.safe_load(open(ROOT / base))
    raw.update(over)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    return p


def test_new_pairs_allowed_unknown_rejected(tmp_path):
    assert load_settings(_cfg(tmp_path, "config/default.yaml", symbol="SOLUSDT")).symbol_allowed()
    assert not load_settings(_cfg(tmp_path, "config/default.yaml", symbol="FAKEUSDT")).symbol_allowed()


def test_account_capital_not_below_share(tmp_path):
    with pytest.raises(ValueError):
        load_settings(_cfg(tmp_path, "config/live.yaml", allocated_capital="500", account_capital="100"), mode="live")


def test_live_gate_compares_account_with_whole_deposit(tmp_path):
    cfg = load_settings(_cfg(tmp_path, "config/live.yaml", allocated_capital="1000", account_capital="3000"), mode="live")
    kw = dict(margin_verified=True, margin_mode="cross", leverage=D("2"), equity=D("3000"), available=D("1500"),
              funding_ok=True, clock_skew_ms=0, position_open=False)
    # equity equals the whole bot deposit; other pairs' margin lowers 'available' — both are fine
    assert live_blockers(cfg, **kw) == []
    kw["equity"] = D("10000")
    assert any("субсчёт" in r for r in live_blockers(cfg, **kw))


def test_supervisor_splits_deposit_and_databases(tmp_path, monkeypatch):
    import supervisor as S
    monkeypatch.setattr(S, "DATA", str(tmp_path) + "/")
    user = {"symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"], "allocated_capital": 9000, "direction": "short"}
    pairs = S.symbols(user)
    assert pairs == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]  # at most three
    dbs = set()
    for s in pairs:
        cfg = load_settings(S.build_config("demo", s, pairs, user), mode="live")
        assert (cfg.symbol, cfg.d("allocated_capital"), cfg.account_d(), cfg.direction) == (s, D("3000"), D("9000"), "short")
        dbs.add(cfg.state_db)
    assert dbs == {"data/state-demo.db", "data/state-demo-eth.db", "data/state-demo-sol.db"}


def test_supervisor_ignores_protected_keys(tmp_path, monkeypatch):
    import supervisor as S
    monkeypatch.setattr(S, "DATA", str(tmp_path) + "/")
    user = {"symbols": ["BTCUSDT"], "allocated_capital": 1000, "state_db": "data/state.db", "testnet": True}
    cfg = load_settings(S.build_config("live", "BTCUSDT", ["BTCUSDT"], user), mode="live")
    assert cfg.state_db == "data/state-live.db" and cfg.testnet is False


def test_opposite_filter_off_lets_target_pass_the_level(tmp_path, monkeypatch):
    import supervisor as S
    monkeypatch.setattr(S, "DATA", str(tmp_path) + "/")
    on = load_settings(S.build_config("paper", "BTCUSDT", ["BTCUSDT"], {"allocated_capital": 1000}))
    off = load_settings(S.build_config("paper", "BTCUSDT", ["BTCUSDT"], {"allocated_capital": 1000, "opposite_filter": "off"}))
    assert on.respect_opposite is True and off.respect_opposite is False
