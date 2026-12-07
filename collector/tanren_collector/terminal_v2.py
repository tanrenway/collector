"""MT5 v2 read allowlist. Sequential per-process IPC, no login/trade/modify calls."""

import math
import time
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation

from .observability import stage
from .terminal import Terminal, initialize_readonly, money, timestamp

# Storage contract of every MT5 number on the backend: Numeric(38,12) / Money (12 decimal places,
# integer part below 10**26). Three kinds of source numbers meet it differently:
#
# * Trade facts (deal, order and position source values: volume, price, deal P/L components,
#   SL/TP, ...) - numeric(): the double's shortest decimal, exactly. A double carries 15 significant
#   decimal digits (DBL_DIG); digits beyond that are binary noise of a value the server computed in
#   floating point (a commission of 7 x 0.03 arrives as 0.21000000000000002). This artefact is
#   the server's short value (0.21) and is kept as that (production 2026-11-18: two connections
#   stopped on one artefact). A fact with more real decimals than the contract keeps (a deal price
#   that is the broker's average of partial fills, 1.0852333333333333 - production 2026-11-19,
#   CFT/RLCrates) is rounded half-even to 12 decimal places, an error below 5e-13, far under any
#   quote, cent or ratio shown (owner decision 2026-11-19: round, a sync must not stop on it). Each
#   such value is counted per field (ROUNDED_TO_CONTRACT, never the value). Only a fact outside the
#   contract's range fails the read (SOURCE_PRECISION_UNSUPPORTED, field named); none is dropped.
# * Live computed values (account equity, floating profit, margin, free margin; open-position
#   profit, swap, current price and opening price - on a netting account the volume-weighted average
#   of its deals; tick value) - measured(): the terminal recomputes them on every
#   tick in binary floating point, so float artefacts such as 0.30000000000000004 or a tick value of
#   0.6779661016949152 are normal. An artefact (the 15-significant-digit decimal, DBL_DIG, lies
#   within ARTEFACT_ULPS units in the last place of the double) is removed; otherwise the exact
#   value is rounded half-even to 12 decimal places (error at most 5e-13). A value that cannot be
#   kept without distortion (out of range, or so small that rounding would make it 0 or move it by
#   more than a billionth of itself) becomes null: unknown, never 0.
# * Reference values (account balance; symbol point, tick size and contract size) - reference():
#   short decimals configured on the server. Kept exactly; a float artefact is removed as above;
#   anything that would need rounding becomes null (unknown) instead of a guessed value.
#
# A null never fails the sync; each one is recorded in `issues` (field and reason, no values) so the
# caller can log it.
LIMIT = Decimal(10) ** 26
QUANTUM = Decimal(1).scaleb(-12)
DOUBLE_DIGITS = Context(prec=15, rounding=ROUND_HALF_EVEN)
ARTEFACT_ULPS = 4
MAX_RELATIVE_ROUNDING = Decimal("1e-9")


def fits(decimal):
    return abs(decimal) < LIMIT and decimal.as_tuple().exponent >= -12


def text(decimal):
    # Plain notation without trailing zeros ("0.3", "100"), never an exponent.
    value = decimal.normalize()
    return format(value if value != 0 else Decimal(0), "f")


class SourcePrecisionError(RuntimeError):
    """A trade fact that does not fit the storage contract; `field` names it (never the value)."""

    def __init__(self, field=None):
        super().__init__("SOURCE_PRECISION_UNSUPPORTED")
        self.field = field


def numeric(value, field=None, issues=None):
    """Trade fact: exact; a float artefact is the server's short value; longer decimals are
    rounded to the contract's 12 places; only an out-of-range fact fails the read."""
    text_value = money(value)
    if text_value is None:
        return None
    decimal = Decimal(text_value)
    if fits(decimal):
        return text_value
    if abs(decimal) >= LIMIT:
        raise SourcePrecisionError(field)
    found = issues if issues is not None else []
    short = artefact_free(decimal)
    if short is not None:
        found.append((field or "fact", "FLOAT_ARTEFACT_REMOVED"))
        return text(short)
    found.append((field or "fact", "ROUNDED_TO_CONTRACT"))
    return text(decimal.quantize(QUANTUM, rounding=ROUND_HALF_EVEN))


def _source(value, field, issues):
    """The exact decimal of a source number, or None (recorded) when it is not a finite number."""
    if value is None:
        return None, None
    try:
        exact = money(value)
        return exact, Decimal(exact)
    except (RuntimeError, InvalidOperation, ValueError, TypeError):
        issues.append((field, "INVALID_SOURCE_NUMBER"))
        return None, None


def artefact_free(decimal):
    """The short decimal behind a float artefact, or None when the digits are real."""
    short = DOUBLE_DIGITS.plus(decimal).normalize()
    if not fits(short):
        return None
    ulp = Decimal(math.ulp(float(decimal)))
    return short if abs(short - decimal) <= ARTEFACT_ULPS * ulp else None


def measured(value, field, issues):
    """Live computed value: float artefacts normalized to the storage contract, else unknown."""
    exact, decimal = _source(value, field, issues)
    if decimal is None or fits(decimal):
        return exact
    if abs(decimal) >= LIMIT:
        issues.append((field, "SOURCE_OUT_OF_RANGE"))
        return None
    short = artefact_free(decimal)
    if short is not None:
        issues.append((field, "FLOAT_ARTEFACT_REMOVED"))
        return text(short)
    rounded = decimal.quantize(QUANTUM, rounding=ROUND_HALF_EVEN)
    if rounded == 0 or abs(rounded - decimal) / abs(decimal) > MAX_RELATIVE_ROUNDING:
        # Below the contract's resolution: rounding would turn the value into 0 or distort it.
        issues.append((field, "SOURCE_BELOW_RESOLUTION"))
        return None
    issues.append((field, "ROUNDED_TO_CONTRACT"))
    return text(rounded)


def reference(value, field, issues):
    """Server-configured value: exact (up to a double's own precision), else unknown."""
    exact, decimal = _source(value, field, issues)
    if decimal is None or fits(decimal):
        return exact
    if abs(decimal) >= LIMIT:
        issues.append((field, "SOURCE_OUT_OF_RANGE"))
        return None
    short = artefact_free(decimal)
    if short is not None:
        issues.append((field, "FLOAT_ARTEFACT_REMOVED"))
        return text(short)
    issues.append((field, "SOURCE_PRECISION_UNSUPPORTED"))
    return None


# Broker server clock evidence (K61, sync audit A16). Live ticks of these symbols, ONLY when they
# are already in the trader's Market Watch (the Bridge never adds symbols to the trader's terminal),
# read at the start and again at the end of a read: a tick counts only when it moved in between
# (a closed or idle market says nothing about the clock). Same rule as the web sync node.
CLOCK_GROUPS = ("*EURUSD*", "*GBPUSD*", "*USDJPY*", "*XAUUSD*", "*BTCUSD*", "*ETHUSD*", "*US30*")
CLOCK_SYMBOLS = 8  # at most this many symbols are sampled
CLOCK_GAP = 2.0  # seconds between the two tick reads, at least
CLOCK_STEP = 900
CLOCK_TOLERANCE = 120  # seconds a corrected tick may be off a 15-minute step
CLOCK_SAMPLES = 2  # distinct symbols that must agree
MAX_CLOCK = 14 * 3600
FX_MODES = (0, 5)  # SYMBOL_CALC_MODE forex and forex without leverage: margin currency = base
CONVERSION_SYMBOLS = 8


def server_offset(deltas, skew):
    """The broker server clock offset (seconds, 15-minute steps) or None.

    `deltas` are (moved tick time - this PC's UTC) in seconds, `skew` how far this PC's clock is
    behind Tanrenway's (server time - PC time, from the capture lease). Every corrected delta must
    land within CLOCK_TOLERANCE of a step and at least CLOCK_SAMPLES of them must give one step."""
    steps = []
    for delta in deltas:
        corrected = delta - skew
        rounded = int(round(corrected / CLOCK_STEP) * CLOCK_STEP)
        if abs(corrected - rounded) > CLOCK_TOLERANCE or abs(rounded) > MAX_CLOCK:
            return None
        steps.append(rounded)
    if len(steps) >= CLOCK_SAMPLES and len(set(steps)) == 1:
        return steps[0]
    return None


def positive_text(value):
    try:
        return value if value is not None and Decimal(value) > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


# Per record kind: which observation fields are live values (everything else is a trade fact).
# An open position's price_open is the terminal's average on a netting account (deals stay facts).
LIVE_FIELDS = {
    "position": ("profit", "swap", "price_current", "price_open"),
    "order": ("price_current",),
}


def observation(kind, row, issues=None):
    actual_type = row.type
    side = (
        "long" if actual_type in (0, 2, 4, 6) else "short" if actual_type in (1, 3, 5, 7) else None
    )
    if kind != "order":
        side = "long" if actual_type == 0 else "short" if actual_type == 1 else None
    milliseconds = (
        getattr(row, "time_setup_msc", 0) if kind == "order" else getattr(row, "time_msc", 0)
    )
    milliseconds = (
        milliseconds or int(getattr(row, "time_setup" if kind == "order" else "time", 0)) * 1000
    )
    if milliseconds <= 0:
        raise RuntimeError("SOURCE_TIMESTAMP_UNAVAILABLE")
    result = {
        "kind": kind,
        "ticket": str(row.ticket),
        "symbol": row.symbol,
        "direction": side,
        "position_id": str(row.identifier)
        if kind == "position"
        else str(row.position_id)
        if getattr(row, "position_id", 0)
        else None,
        "identifier": str(row.identifier) if kind == "position" else None,
        "order_id": str(row.order) if kind == "deal" and row.order else None,
        "position_by_id": str(row.position_by_id) if getattr(row, "position_by_id", 0) else None,
        "entry_kind": (
            {0: "in", 1: "out", 2: "inout", 3: "out_by"}.get(row.entry, "other") if side else "cash"
        )
        if kind == "deal"
        else "other",
        "raw_type": actual_type,
        "time": timestamp(milliseconds),
        "time_msc": milliseconds,
        "reason": getattr(row, "reason", None),
        "magic": str(row.magic) if hasattr(row, "magic") else None,
        "comment": getattr(row, "comment", None),
        "state": str(row.state) if hasattr(row, "state") else None,
    }
    for field in (
        "volume",
        "price",
        "profit",
        "commission",
        "swap",
        "fee",
        "sl",
        "tp",
        "volume_initial",
        "volume_current",
        "price_open",
        "price_current",
    ):
        source = getattr(row, field, None)
        found = issues if issues is not None else []
        if field in LIVE_FIELDS.get(kind, ()):
            result[field] = measured(source, f"{kind}.{field}", found)
        else:
            result[field] = numeric(source, f"{kind}.{field}", found)
    if kind == "order":
        result["volume"] = result["volume_initial"]
        result["price"] = result["price_open"]
    elif kind == "position":
        result["price"] = result["price_open"]
    for field in ("time_setup", "time_done", "time_update", "time_expiration"):
        ms = getattr(row, field + "_msc", 0) or int(getattr(row, field, 0)) * 1000
        result[field] = timestamp(ms) if ms else None
        if field != "time_expiration":
            result[field + "_msc"] = ms or None
    result["source_version"] = (
        result.get("time_update_msc")
        if kind == "position"
        else (result.get("time_done_msc") or result.get("time_setup_msc"))
        if kind == "order"
        else None
    )
    return result


class RawTerminal(Terminal):
    # Set by the caller before connect(): measure the server clock during the next read. The web
    # sync node measures it itself (adding symbols to its own terminal), so it stays off there.
    measure_clock = False
    sleep = staticmethod(time.sleep)

    def connect(self):
        initialize_readonly(self.api, self.path, timeout=10000)
        if self.expected is not None:
            self.verify()

    def info_identity(self, info):
        if info is None:
            raise RuntimeError("ACCOUNT_INFO_UNAVAILABLE")
        if info.margin_mode not in (0, 1, 2):
            raise RuntimeError("UNSUPPORTED_ACCOUNT_MODE")
        return {
            "login": str(info.login),
            "server": info.server,
            "broker": info.company,
            "currency": info.currency,
            "mode": "hedging" if info.margin_mode == 2 else "netting",
        }

    def identity(self):
        with stage("account_identity"):
            info = self.api.account_info()
            if info is None:
                raise RuntimeError("ACCOUNT_INFO_UNAVAILABLE")
        with stage("terminal_identity"):
            terminal = self.api.terminal_info()
        if terminal is None or not terminal.connected:
            raise RuntimeError("TERMINAL_DISCONNECTED")
        return self.info_identity(info)

    def rows(self, name, *args):
        if name not in {
            "history_deals_total",
            "history_orders_total",
            "history_deals_get",
            "history_orders_get",
            "orders_get",
            "positions_get",
        }:
            raise RuntimeError("READ_METHOD_NOT_ALLOWED")
        self.verify()
        values = getattr(self.api, name)(*args)
        if values is None or self.api.last_error()[0] != 1:
            raise RuntimeError("TERMINAL_READ_FAILED")
        self.verify()
        if name.endswith("_total"):
            if not isinstance(values, int) or isinstance(values, bool) or values < 0:
                raise RuntimeError("TERMINAL_READ_FAILED")
        elif len(values) > 10000:
            raise RuntimeError("SOURCE_DENSITY_LIMIT")
        return values

    def starting_balance(self):
        """Deposits that precede the first trade, or None when the history does not prove them.

        The current balance is never used. Any other leading deal (credit, bonus, withdrawal) means
        the starting amount is unknown, and unknown stays unknown.
        """
        deals = sorted(
            self.rows(
                "history_deals_get",
                datetime(1970, 1, 1, tzinfo=UTC),
                datetime.now(UTC) + timedelta(days=2),
            ),
            key=lambda deal: (deal.time_msc, deal.ticket),
        )
        if not deals:  # Nothing has happened on the account, so its balance is the starting one.
            balance = Decimal(str(self.api.account_info().balance))
            return format(balance.normalize(), "f") if balance.is_finite() and balance > 0 else None
        total = Decimal(0)
        for deal in deals:
            if deal.type in (0, 1):  # First buy or sell.
                break
            amount = Decimal(str(deal.profit))
            if deal.type != 2 or not amount.is_finite() or amount <= 0:  # 2 is a balance operation.
                return None
            total += amount
        return format(total.normalize(), "f") if total > 0 else None

    TIMEFRAMES = ("M5", "M15", "M30", "H1", "H4", "D1", "W1")

    def rates(self, symbol, timeframe, start, end):
        """Read-only market data for a trade chart: broker candles, never ticks or orders.

        Prices are quantised to the symbol's own digits and returned as decimal strings so the
        server renders exactly what the broker published.
        """
        if timeframe not in self.TIMEFRAMES or not isinstance(symbol, str) or not symbol:
            raise RuntimeError("READ_METHOD_NOT_ALLOWED")
        self.verify()
        info = self.api.symbol_info(symbol)
        if info is None:
            raise RuntimeError("SYMBOL_NOT_FOUND")
        digits = int(info.digits)
        values = self.api.copy_rates_range(
            symbol, getattr(self.api, "TIMEFRAME_" + timeframe), start, end
        )
        if values is None or len(values) == 0:
            raise RuntimeError("NO_HISTORY")
        if self.api.last_error()[0] != 1:
            raise RuntimeError("TERMINAL_READ_FAILED")
        self.verify()
        quantum = Decimal(1).scaleb(-digits)
        candles = []
        for row in values[-600:]:
            candle = {"t": int(row["time"])}
            for key in ("open", "high", "low", "close"):
                number = Decimal(str(row[key]))
                if not number.is_finite() or number <= 0:
                    raise RuntimeError("INVALID_SOURCE_NUMBER")
                candle[key[0]] = format(number.quantize(quantum), "f")
            candles.append(candle)
        return digits, candles

    def available_start(self, now):
        """Find earliest UTC day exposed by totals; no inferred initial balance."""
        self.verify()
        floor = datetime(1970, 1, 1, tzinfo=UTC)

        def count(end):
            values = [
                self.rows(name, floor, end)
                for name in ("history_deals_total", "history_orders_total")
            ]
            return sum(values)

        if not count(now):
            return now - timedelta(days=1), False
        low, high = floor, now
        while high - low > timedelta(days=1):
            middle = low + (high - low) / 2
            if count(middle):
                high = middle
            else:
                low = middle
        self.verify()
        return low.replace(hour=0, minute=0, second=0, microsecond=0), True

    def watch(self, names):
        """Hook: make sure the terminal streams quotes for these symbols. The Bridge never changes
        the trader's Market Watch, so here it does nothing (the web sync node overrides it)."""
        return False

    def clock_ticks(self):
        """{symbol: latest tick time_msc} of clock symbols already in Market Watch; {} if none."""
        listing = getattr(self.api, "symbols_get", None)
        tick = getattr(self.api, "symbol_info_tick", None)
        found = {}
        if listing is None or tick is None:
            return found
        for group in CLOCK_GROUPS:
            try:
                symbols = [s for s in (listing(group=group) or ()) if getattr(s, "visible", False)]
                for symbol in symbols[:2]:
                    if len(found) >= CLOCK_SYMBOLS or symbol.name in found:
                        continue
                    latest = tick(symbol.name)
                    if latest is not None and getattr(latest, "time_msc", 0):
                        found[symbol.name] = int(latest.time_msc)
            except Exception:  # noqa: BLE001, S112 - clock evidence is optional; never fails a read
                continue
        return found

    def moved_ticks(self, first, started):
        """(tick time - this PC's UTC) in seconds for each clock symbol whose tick moved."""
        if not first:
            return []
        wait = CLOCK_GAP - (time.monotonic() - started)
        if wait > 0:
            self.sleep(wait)
        deltas = []
        for name, before in first.items():
            try:
                latest = self.api.symbol_info_tick(name)
            except Exception:  # noqa: BLE001, S112 - clock evidence is optional
                continue
            moved = int(getattr(latest, "time_msc", 0) or 0) if latest is not None else 0
            if moved > before:
                deltas.append(moved / 1000 - time.time())
        return deltas

    def conversion_symbols(self, specs, account):
        """Symbols that price a traded symbol's profit currency in the account currency (EURGBP on
        a USD account: GBPUSD or USDGBP), so the calculator can offer the MT5 rate. Only symbols the
        broker lists; none is guessed. A traded pair of the two currencies (USDJPY) is enough."""
        listing = getattr(self.api, "symbols_get", None)
        if listing is None:
            return []

        def pair(spec):
            base = getattr(spec, "currency_base", None) or getattr(spec, "currency_margin", None)
            return {base, getattr(spec, "currency_profit", None)}

        wanted = sorted(
            {
                spec.currency_profit
                for spec in specs.values()
                if isinstance(getattr(spec, "currency_profit", None), str)
                and len(spec.currency_profit) == 3
                and spec.currency_profit != account
            }
        )
        names = []
        for currency in wanted:
            if any(
                getattr(spec, "trade_calc_mode", None) in FX_MODES
                and pair(spec) == {currency, account}
                for spec in specs.values()
            ):
                continue
            best = None
            for group in (f"*{currency}{account}*", f"*{account}{currency}*"):
                try:
                    found = listing(group=group) or ()
                except Exception:  # noqa: BLE001, S112 - optional; never fails a read
                    continue
                for symbol in found:
                    if (
                        getattr(symbol, "trade_calc_mode", None) not in FX_MODES
                        or pair(symbol) != {currency, account}
                        or symbol.name in specs
                    ):
                        continue
                    key = (not getattr(symbol, "visible", False), len(symbol.name), symbol.name)
                    if best is None or key < best:
                        best = key
            if best is not None and best[2] not in names:
                names.append(best[2])
        return names[:CONVERSION_SYMBOLS]

    @staticmethod
    def quote(spec, issues):
        """The latest bid/ask the terminal holds and its time on the server wall clock; {} when the
        terminal has no quote (a value it cannot give exactly stays out: unknown, never 0)."""
        milliseconds = int(getattr(spec, "time_msc", 0) or 0)
        milliseconds = milliseconds or int(getattr(spec, "time", 0) or 0) * 1000
        if milliseconds <= 0:
            return {}
        bid = positive_text(measured(getattr(spec, "bid", None), "symbol.bid", issues))
        ask = positive_text(measured(getattr(spec, "ask", None), "symbol.ask", issues))
        if bid is None and ask is None:
            return {}
        return {
            k: v
            for k, v in (("bid", bid), ("ask", ask), ("quote_time", timestamp(milliseconds)))
            if v is not None
        }

    def symbol_record(self, symbol, spec, observed, issues):
        record = {
            "kind": "symbol",
            "time": observed,
            "symbol": symbol,
            "digits": spec.digits,
            "profit_currency": spec.currency_profit,
            "margin_currency": spec.currency_margin,
            "calculation_mode": spec.trade_calc_mode,
            "point": reference(getattr(spec, "point", None), "symbol.point", issues),
            "tick_size": reference(
                getattr(spec, "trade_tick_size", None), "symbol.tick_size", issues
            ),
            # Recomputed from current exchange rates on every tick: a live value.
            "tick_value": measured(
                getattr(spec, "trade_tick_value", None), "symbol.tick_value", issues
            ),
            "contract_size": reference(
                getattr(spec, "trade_contract_size", None), "symbol.contract_size", issues
            ),
        }
        # K61, optional: the broker's lot limits (server-configured, exact or unknown) and the
        # latest quote. Unknown values are left out, so an older server never sees an empty field.
        for field in ("volume_step", "volume_min", "volume_max"):
            value = positive_text(reference(getattr(spec, field, None), "symbol." + field, issues))
            if value is not None:
                record[field] = value
        record.update(self.quote(spec, issues))
        return record

    def read(self, start, end):
        self.verify()
        # Normalized or unknown live/reference values of this read: (field, reason), no values.
        self.issues = issues = []
        self.clock_evidence = []
        clock_started = time.monotonic()
        clock_first = self.clock_ticks() if self.measure_clock else {}
        result = []
        for kind, name, args in (
            ("deal", "history_deals_get", (start, end)),
            ("order", "history_orders_get", (start, end)),
            ("order", "orders_get", ()),
            ("position", "positions_get", ()),
        ):
            result.extend(observation(kind, row, issues) for row in self.rows(name, *args))
        info = self.api.account_info()
        if self.info_identity(info) != self.expected:
            raise RuntimeError("TERMINAL_IDENTITY_MISMATCH")
        observed = datetime.now(UTC).isoformat()
        result.append(
            {
                "kind": "account",
                "time": observed,
                "time_source": "collector_utc",
                "currency": info.currency,
                "balance": reference(getattr(info, "balance", None), "account.balance", issues),
                **{
                    field: measured(getattr(info, attr, None), "account." + field, issues)
                    for field, attr in (
                        ("equity", "equity"),
                        ("profit", "profit"),
                        ("margin", "margin"),
                        ("free_margin", "margin_free"),
                    )
                },
            }
        )
        specs = {}
        for symbol in sorted({row["symbol"] for row in result if row.get("symbol")}):
            spec = self.api.symbol_info(symbol)
            if spec is None:
                raise RuntimeError("SYMBOL_SPECIFICATION_UNAVAILABLE")
            specs[symbol] = spec
        # Optional conversion symbols: one that cannot be read is skipped, never a failed read.
        extra = self.conversion_symbols(specs, info.currency)
        quoted = [
            name
            for name, spec in specs.items()
            if getattr(spec, "currency_profit", None) != info.currency
        ] + extra
        refresh = self.watch(quoted)
        for name in extra + (quoted if refresh else []):
            spec = self.api.symbol_info(name)
            if spec is not None:
                specs[name] = spec
        for symbol in sorted(specs):
            result.append(self.symbol_record(symbol, specs[symbol], observed, issues))
        if clock_first:
            self.clock_evidence = self.moved_ticks(clock_first, clock_started)
        self.verify()
        # Across all reads of this terminal object (a sync job may read several windows).
        counts = getattr(self, "issue_counts", None)
        if counts is None:
            counts = self.issue_counts = {}
        for field, reason in issues:
            key = f"{field}:{reason}"
            counts[key] = counts.get(key, 0) + 1
        kinds = getattr(self, "record_counts", None)
        if kinds is None:
            kinds = self.record_counts = {}
        for record in result:
            kinds[record["kind"]] = kinds.get(record["kind"], 0) + 1
        return result
