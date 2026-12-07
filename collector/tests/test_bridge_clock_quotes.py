"""Bridge 0.10.0 (K61, owner 2026-12-06): lot limits and the latest quote in symbol records, the
symbol that converts a profit currency to the account currency, and the broker server clock
evidence (sync audit A16) corrected by this PC's clock error. Fake MT5 only; the Bridge never adds
symbols to the trader's Market Watch."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tanren_collector.application_workers import LazyTerminal
from tanren_collector.device_sync import AccountSync
from tanren_collector.engine import CLOCK_EVERY, CLOCK_RETRY, Engine
from tanren_collector.protocol import batches
from tanren_collector.terminal_v2 import RawTerminal, server_offset
from tanren_collector.v2_store import Store
from test_collector import IDENTITY, TestProtector

NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)


def symbol(name, base, quote, **fields):
    return SimpleNamespace(
        name=name,
        visible=fields.pop("visible", True),
        digits=5,
        currency_base=base,
        currency_profit=quote,
        currency_margin=base,
        trade_calc_mode=fields.pop("trade_calc_mode", 0),
        point=0.00001,
        trade_tick_size=0.00001,
        trade_tick_value=1.0,
        trade_contract_size=100000.0,
        **fields,
    )


class MT5:
    """A terminal with one EURGBP deal on a USD account, GBPUSD listed, live clock symbols."""

    def __init__(self, server_ms=None, moving=True, with_lists=True):
        self.server_ms = server_ms
        self.moving = moving
        self.tick_reads = {}
        self.selected = []
        self.symbols = {
            "EURGBP.r": symbol(
                "EURGBP.r", "EUR", "GBP", volume_step=0.01, volume_min=0.01, volume_max=50.0,
                bid=0.85, ask=0.8502, time=1792843200, time_msc=1792843200123,
            ),
            "GBPUSD.r": symbol(
                "GBPUSD.r", "GBP", "USD", volume_step=0.01, volume_min=0.01, volume_max=100.0,
                bid=1.25, ask=1.2502, time=1792843199, time_msc=0,
            ),
            "GBPUSD.cfd": symbol("GBPUSD.cfd", "GBP", "USD", trade_calc_mode=2),
            "GBPUSDm": symbol("GBPUSDm", "GBP", "USD", visible=False),
            "EURUSD.r": symbol("EURUSD.r", "EUR", "USD"),
            "BTCUSD": symbol("BTCUSD", "BTC", "USD", trade_calc_mode=2),
        }  # fmt: skip
        if not with_lists:
            self.symbols_get = None
            self.symbol_info_tick = None

    def initialize(self, path, /, **kwargs):
        return True

    def account_info(self):
        return SimpleNamespace(
            login=123, server=IDENTITY["server"], company=IDENTITY["broker"], currency="USD",
            margin_mode=2, balance=1000.0, equity=1000.0, profit=0.0, margin=0.0,
            margin_free=1000.0,
        )  # fmt: skip

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def last_error(self):
        return (1, "ok")

    def history_deals_get(self, *_):
        return [
            SimpleNamespace(
                type=0, entry=0, ticket=5, symbol="EURGBP.r", time_msc=1792843200123,
                position_id=77, order=4, volume=0.5, price=0.85, profit=0.0, commission=0.0,
                swap=0.0, fee=0.0,
            )
        ]  # fmt: skip

    def history_orders_get(self, *_):
        return []

    def orders_get(self):
        return []

    def positions_get(self):
        return []

    def symbol_info(self, name):
        return self.symbols.get(name)

    def symbols_get(self, group):
        key = group.strip("*")
        return [s for n, s in self.symbols.items() if key in n.replace(".", "")]

    def symbol_info_tick(self, name):
        if self.server_ms is None:
            return None
        reads = self.tick_reads[name] = self.tick_reads.get(name, 0) + 1
        step = (reads - 1) * 1000 if self.moving else 0
        return SimpleNamespace(time=0, time_msc=self.server_ms + step)

    def symbol_select(self, name, enable):  # must never be called by the Bridge
        self.selected.append((name, enable))
        return True


def read(api, measure=False):
    terminal = RawTerminal("C:/MT5/terminal64.exe", IDENTITY, api)
    terminal.sleep = lambda seconds: None
    terminal.measure_clock = measure
    terminal.connect()
    return terminal, terminal.read(NOW - timedelta(days=1), NOW)


def test_symbol_records_carry_lot_limits_quotes_and_the_conversion_symbol():
    api = MT5()
    terminal, records = read(api)
    specs = {r["symbol"]: r for r in records if r["kind"] == "symbol"}
    # The traded EURGBP and GBPUSD.r, which prices GBP in USD (a forex pair, listed, visible).
    assert sorted(specs) == ["EURGBP.r", "GBPUSD.r"]
    eurgbp = specs["EURGBP.r"]
    assert (eurgbp["volume_step"], eurgbp["volume_min"], eurgbp["volume_max"]) == (
        "0.01",
        "0.01",
        "50.0",
    )
    assert eurgbp["bid"] == "0.85" and eurgbp["ask"] == "0.8502"
    # The quote time is the broker server's wall clock written as UTC (like deal times).
    assert eurgbp["quote_time"] == "2026-10-24T12:00:00.123000+00:00"
    assert specs["GBPUSD.r"]["quote_time"] == "2026-10-24T11:59:59+00:00"  # seconds only
    assert api.selected == []  # the trader's Market Watch is never changed
    assert terminal.clock_evidence == []  # not asked to measure the clock


def test_unknown_values_stay_out_and_an_old_api_still_reads():
    api = MT5(with_lists=False)  # no symbols_get / symbol_info_tick: no conversion, no clock
    api.symbols["EURGBP.r"] = symbol("EURGBP.r", "EUR", "GBP", volume_step=0.0, bid=0.0, ask=0.0,
                                     time=1792843200)  # fmt: skip
    terminal, records = read(api, measure=True)
    specs = [r for r in records if r["kind"] == "symbol"]
    assert [s["symbol"] for s in specs] == ["EURGBP.r"]
    for field in ("volume_step", "volume_min", "volume_max", "bid", "ask", "quote_time"):
        assert field not in specs[0], field  # unknown or zero: left out, never 0
    assert terminal.clock_evidence == []


def test_a_traded_pair_of_the_two_currencies_needs_no_extra_symbol():
    api = MT5()
    api.symbols["USDJPY"] = symbol("USDJPY", "USD", "JPY", bid=150.0, ask=150.02, time=1792843200)

    def deals(*_):
        return [SimpleNamespace(**{**vars(MT5().history_deals_get()[0]), "symbol": "USDJPY"})]

    api.history_deals_get = deals
    _, records = read(api)
    assert [r["symbol"] for r in records if r["kind"] == "symbol"] == ["USDJPY"]


def test_clock_evidence_needs_moving_ticks_of_symbols_already_in_market_watch(monkeypatch):
    import tanren_collector.terminal_v2 as terminal_v2

    monkeypatch.setattr(terminal_v2.time, "time", lambda: NOW.timestamp() + 1)
    server = int((NOW.timestamp() + 10800) * 1000)
    api = MT5(server_ms=server)
    terminal, _ = read(api, measure=True)
    # EURUSD.r, GBPUSD.r, GBPUSD.cfd and BTCUSD are visible and moved; GBPUSDm is not in
    # Market Watch, so its ticks are never read.
    assert len(terminal.clock_evidence) == 4 and "GBPUSDm" not in api.tick_reads
    assert all(abs(delta - 10800) < 1 for delta in terminal.clock_evidence)
    assert server_offset(terminal.clock_evidence, 0.0) == 10800
    assert api.selected == []
    still = MT5(server_ms=server, moving=False)  # a closed market: no evidence
    terminal, _ = read(still, measure=True)
    assert terminal.clock_evidence == []


def test_server_offset_is_corrected_by_the_pc_clock_error():
    # Ticks 3 h ahead of a PC clock that is 70 s behind Tanrenway: still exactly 10800.
    assert server_offset([10870.0, 10869.5], 70.0) == 10800
    # Without the correction the same PC clock error of 1 h would shift the clock by 1 h.
    assert server_offset([7200.0, 7200.4], -3600.0) == 10800
    assert server_offset([10800.0], 0.0) is None  # one symbol is not enough
    assert server_offset([10800.0, 7200.0], 0.0) is None  # they disagree
    assert server_offset([10800.0, 11100.0], 0.0) is None  # a stale tick off the step
    assert server_offset([60000.0, 60000.0], 0.0) is None  # beyond 14 h


def test_batches_put_the_clock_on_the_last_fragment_only():
    clock = {"offset": 10800, "measured_at": NOW.isoformat()}
    parts = batches(IDENTITY, [{"kind": "x"}] * 501, NOW.isoformat(), NOW.isoformat(), None, clock)
    assert "server_clock" not in parts[0] and parts[1]["server_clock"] == clock
    assert "server_clock" not in batches(IDENTITY, [], NOW.isoformat(), NOW.isoformat())[0]


class ClockTerminal:
    def __init__(self, evidence):
        self.evidence, self.measured = evidence, []

    def connect(self):
        self.clock_evidence = []

    def verify(self):
        pass

    def available_start(self, now):
        return now - timedelta(days=2), True

    def rows(self, *args):
        return 0

    def read(self, start, end):
        self.measured.append(self.measure_clock)
        self.clock_evidence = list(self.evidence) if self.measure_clock else []
        return []


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "queue.sqlite", TestProtector())
    config = {"token": "synthetic", "identity": IDENTITY, "account_id": str(uuid.uuid4())}
    result.save("config", {**config, "device_id": str(uuid.uuid4())})
    yield result
    result.close()


def captured(store):
    bodies = []
    while True:
        due = store.due(now=NOW.timestamp() + 10**6)
        if not due:
            return bodies
        key, body = due
        bodies.append(body)
        ids = {"receipt_id": str(uuid.uuid4()), "job_id": str(uuid.uuid4())}
        store.received(key, {"batch_id": key, **ids, "delivery_status": "received"})


def test_engine_measures_hourly_only_with_a_recent_pc_clock_check(store):
    terminal = ClockTerminal([10800.3, 10799.8])
    now = [NOW]
    engine = Engine(store, terminal, clock=lambda: now[0])
    engine.capture(store.get("config"))  # no clock check against Tanrenway yet: not measured
    assert terminal.measured == [False] and "server_clock" not in captured(store)[-1]
    store.save("clock_skew", {"seconds": 0.5, "at": NOW.timestamp()})
    now[0] += timedelta(seconds=301)
    engine.capture(store.get("config"))
    assert terminal.measured[-1] is True
    clock = captured(store)[-1]["server_clock"]
    assert clock["offset"] == 10800
    assert clock["measured_at"] == (now[0] + timedelta(seconds=0.5)).isoformat()
    assert store.get("clock_after") == now[0].timestamp() + CLOCK_EVERY
    now[0] += timedelta(seconds=301)  # within the hour: not measured again
    engine.capture(store.get("config"))
    assert terminal.measured[-1] is False and "server_clock" not in captured(store)[-1]
    # After the hour, a read without live evidence retries 15 minutes later.
    now[0] += timedelta(seconds=CLOCK_EVERY)
    terminal.evidence = []
    engine.capture(store.get("config"))
    assert terminal.measured[-1] is True and "server_clock" not in captured(store)[-1]
    assert store.get("clock_after") == now[0].timestamp() + CLOCK_RETRY
    # A clock check older than a day is not trusted.
    now[0] += timedelta(days=2)
    engine.capture(store.get("config"))
    assert terminal.measured[-1] is False


def test_the_pc_clock_error_comes_from_a_fresh_lease_answer_only():
    saved = {}
    sync = SimpleNamespace(store=SimpleNamespace(save=lambda k, v: saved.__setitem__(k, v)))
    server = datetime(2026, 10, 24, 12, 0, 30, tzinfo=UTC)
    AccountSync.note_skew(sync, server.isoformat(), NOW.timestamp(), NOW.timestamp() + 2)
    assert saved["clock_skew"] == {"seconds": 29.0, "at": NOW.timestamp() + 2}
    saved.clear()
    AccountSync.note_skew(sync, server.isoformat(), NOW.timestamp(), NOW.timestamp() + 30)
    AccountSync.note_skew(sync, None, NOW.timestamp(), NOW.timestamp() + 1)
    AccountSync.note_skew(sync, "not a time", NOW.timestamp(), NOW.timestamp() + 1)
    assert saved == {}  # a slow or missing answer cannot place the server time


def test_lazy_terminal_forwards_the_request_and_keeps_the_evidence_after_closing(tmp_path):
    made = []

    class Inner:
        def __init__(self, path, identity):
            made.append(self)

        def connect(self):
            pass

        def read(self, start, end):
            self.clock_evidence = [10800.0, 10800.1] if self.measure_clock else []
            return []

        def close(self):
            pass

    lazy = LazyTerminal(tmp_path, str(tmp_path / "terminal64.exe"), IDENTITY, factory=Inner)
    lazy.measure_clock = True
    lazy.connect()
    lazy.read(NOW, NOW)
    assert made[0].measure_clock is True and lazy.clock_evidence == [10800.0, 10800.1]
    assert lazy.terminal is None  # closed after the read, evidence kept
