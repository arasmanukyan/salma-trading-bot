import os, time, threading, logging, json, sqlite3, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
import ccxt, yfinance as yf, pandas as pd
from bot import TradingBot
from indicators import calculate_all_indicators
from formatting import fmt_price
from exit_rules import evaluate_position_exit, detect_stop_slippage
import strategies

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("LIVE_BOT")

# Genis BIST hisse evreni (BIST100 + Ana Pazar aktif hisseler)
BIST_ALL_URL = "https://raw.githubusercontent.com/AhmetOzer/bist-hisseleri/main/hisseler.json"
FALLBACK_BIST = [
    "THYAO.IS","ASELS.IS","GARAN.IS","AKBNK.IS","SISE.IS","TUPRS.IS","KCHOL.IS","EREGL.IS","FROTO.IS","BIMAS.IS",
    "YKBNK.IS","ISCTR.IS","SAHOL.IS","TCELL.IS","TTKOM.IS","ENKAI.IS","PGSUS.IS","TAVHL.IS","TOASO.IS","ARCLK.IS",
    "PETKM.IS","KOZAL.IS","KOZAA.IS","IPEKE.IS","SASA.IS","HEKTS.IS","ASTOR.IS","KONTR.IS","SMRTG.IS","EUPWR.IS",
    "GESAN.IS","ALFAS.IS","MIATK.IS","REEDR.IS","VESTL.IS","ZOREN.IS","ODAS.IS","AKSEN.IS","ALARK.IS","OYAKC.IS",
    "CIMSA.IS","AKCNS.IS","MGROS.IS","SOKM.IS","AEFES.IS","CCOLA.IS","ULKER.IS","DOAS.IS","OTKAR.IS","TTRAK.IS",
    "EKGYO.IS","ISGYO.IS","TRGYO.IS","HALKB.IS","VAKBN.IS","TSKB.IS","SKBNK.IS","GUBRF.IS","BAGFS.IS","BRSAN.IS",
    "BRYAT.IS","BORLS.IS","MAVI.IS","LOGO.IS","ARDYZ.IS","YEOTK.IS","CWENE.IS","ENERY.IS","IZENR.IS","KLSER.IS"
]

def get_all_bist_symbols():
    try:
        req = urllib.request.urlopen(BIST_ALL_URL, timeout=10)
        data = json.loads(req.read().decode("utf-8"))
        syms = [f"{x['kod'] if isinstance(x, dict) else x}.IS" for x in data]
        if len(syms) > 50:
            return sorted(list(set(syms)))
    except Exception:
        pass
    return FALLBACK_BIST

def get_all_binance_usdt_symbols(min_vol_usdt=0, top_n=60):
    """Binance Spot /USDT evreni (harici kullanim icin ince sarmalayici).

    Dogrudan hafif REST yolunu (DataFeed.fetch_binance_usdt_symbols) kullanir;
    ccxt/api.binance.com kullanmaz, boylece 451 kisitli IP'lerde calisir.
    """
    from data_feed import DataFeed
    try:
        with open("config.json", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    return DataFeed(cfg).fetch_binance_usdt_symbols(min_vol_usdt=min_vol_usdt, top_n=top_n)


class LiveEngine:
    def __init__(self):
        self.cfg = json.load(open("config.json", encoding="utf-8"))
        self.bot = TradingBot("config.json")
        self.token = (os.environ.get("TELEGRAM_TOKEN")
                      or os.environ.get("TELEGRAM_BOT_TOKEN")
                      or self.cfg.get("telegram", {}).get("fallback_token", ""))
        self.chat_id = str(os.environ.get("TELEGRAM_CHAT_ID")
                           or self.cfg.get("telegram", {}).get("fallback_chat_id", ""))
        self.last_update_id = 0

        # Load strategy config
        self.strategy_cfg = self.cfg.get("strategy", {})
        self.indicators_cfg = self.cfg.get("indicators", {})
        self.markets_cfg = self.cfg.get("markets", {})

        # Filter thresholds
        self.rsi_min = self.indicators_cfg.get("RSI", {}).get("min", 50)
        self.rsi_max = self.indicators_cfg.get("RSI", {}).get("max", 72)
        self.rvol_min = self.indicators_cfg.get("RVOL", {}).get("min", 1.2)
        self.max_trend_age = self.strategy_cfg.get("max_trend_age_bars", 6)
        self.salma_pullback_pct = self.strategy_cfg.get("salma_pullback_proximity_pct", 1.5)

        # Stop loss config
        self.sl_cfg = self.strategy_cfg.get("stop_loss", {"type": "ATR", "atr_multiplier": 2.0, "max_pct": 0.05})
        self.ts_cfg = self.strategy_cfg.get("trailing_stop", {"enabled": True, "activation_pct": 0.04, "atr_multiplier": 1.5})

        # Fixed-$ risk rules (crypto USD-based, BIST percent-based)
        rr = self.strategy_cfg.get("risk_rules", {})
        self.tp_usd = float(rr.get("tp_usd", 4.0))
        self.be_usd = float(rr.get("be_usd", 2.5))
        self.max_loss_usd = float(rr.get("max_loss_usd", 8.8))
        self.bist_tp_pct = float(rr.get("bist_tp_pct", 0.02))
        self.bist_be_pct = float(rr.get("bist_be_pct", 0.01))
        self.bist_stop_pct = float(rr.get("bist_stop_pct", 0.05))
        self.crypto_tp_pct = float(rr.get("crypto_tp_pct", 0.022))
        self.crypto_be_pct = float(rr.get("crypto_be_pct", 0.012))
        self.crypto_stop_pct = float(rr.get("crypto_stop_pct", 0.028))
        self.futures_stop_pct = float(rr.get("futures_stop_pct", 0.015))
        # Rule 3: loosened Futures profit lock / fixed TP fallbacks.
        self.futures_tp_pct = float(rr.get("futures_tp_pct", 0.018))
        self.futures_be_pct = float(rr.get("futures_be_pct", 0.010))
        self.futures_be_move = float(rr.get("futures_be_move", 0.003))
        # Rule 1: root-symbol cooldown + single position per root.
        self.cooldown_enabled = bool(rr.get("cooldown_enabled", True))
        self.cooldown_stop_loss_hours = float(rr.get("cooldown_stop_loss_hours", 6))
        self.cooldown_breakeven_hours = float(rr.get("cooldown_breakeven_hours", 3))
        self.cooldown_strip_prefixes = [
            str(p).upper() for p in (rr.get("cooldown_strip_prefixes") or ["1000"]) if str(p)
        ]
        self.block_same_root_open = bool(rr.get("block_same_root_open", True))
        # Rule 2: Futures circuit breaker (rolling window, auto-reset).
        self.circuit_breaker_enabled = bool(rr.get("circuit_breaker_enabled", True))
        self.circuit_breaker_max_stops = int(rr.get("circuit_breaker_max_stops", 3))
        self.circuit_breaker_window_hours = float(rr.get("circuit_breaker_window_hours", 24))
        # Rule 4: 4H HTF bias for strategy 1 (SALMA-TRF-1H).
        self.htf_confirm_enabled = bool(rr.get("htf_confirm_enabled", True))
        self.htf_timeframe = str(rr.get("htf_timeframe", "4h"))
        self.htf_cache_minutes = float(rr.get("htf_cache_minutes", 15))
        # Rule 5: BTC 4H macro shield for altcoin Futures LONG.
        self.btc_macro_shield_enabled = bool(rr.get("btc_macro_shield_enabled", True))
        self.btc_macro_symbol = str(rr.get("btc_macro_symbol", "BTC/USDT"))
        self.btc_macro_cache_minutes = float(rr.get("btc_macro_cache_minutes", 20))
        self._htf_cache = {}
        self._cb_tripped = False
        # Normalized risk rules with new Futures fallbacks for the shared exit engine.
        self.risk_rules = dict(rr)
        self.risk_rules.setdefault("futures_tp_pct", self.futures_tp_pct)
        self.risk_rules.setdefault("futures_be_pct", self.futures_be_pct)
        self.risk_rules.setdefault("futures_be_move", self.futures_be_move)
        self.strategy_cfg["risk_rules"] = self.risk_rules
        self.breakeven_mult = float(rr.get("crypto_breakeven_mult", 1.003))
        self.entry_max_above_salma = float(rr.get("entry_max_above_salma", 0.018))
        self.entry_min_rsi = float(rr.get("entry_min_rsi", 45))
        self.entry_max_rsi = float(rr.get("entry_max_rsi", 62))
        # Minimum signal score required to actually open a position.
        self.min_signal_score = int(rr.get("min_signal_score", 65))
        self._tp_lock = threading.Lock()

        # One startup line so the live stop levels can be verified in the log
        # (the -1.35% LTC exit was a config override, not a code path).
        log.info(
            "Risk kurallari: SPOT SL -%.2f%% | FUTURES SL -%.2f%% (3x marjda -%.2f%%) | "
            "BIST SL -%.2f%% | min sinyal skoru %d/100",
            self.crypto_stop_pct * 100.0,
            self.futures_stop_pct * 100.0,
            self.futures_stop_pct * 300.0,
            self.bist_stop_pct * 100.0,
            self.min_signal_score,
        )

    def send_tg(self, text):
        if not self.token or not self.chat_id:
            return
        try:
            url = f"https://api.telegram.org/bot{self.token}/sendMessage"
            data = urllib.parse.urlencode({"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}).encode()
            urllib.request.urlopen(url, data=data, timeout=10)
        except Exception as e:
            log.warning(f"Telegram gonderim hatasi: {e}")

    def build_status_text(self):
        pm = self.bot.portfolio
        bist_bal = pm.get_balance("BIST")
        cry_bal = pm.get_balance("CRYPTO")
        bist_pos = pm.get_open_positions("BIST")
        cry_pos = pm.get_open_positions("CRYPTO")
        lines = [
            "<b>SALMA v3.0 + TRF Canlı Bot Durumu</b>",
            f"BIST Kasa: <b>{bist_bal:,.2f} TRY</b> ({len(bist_pos)}/3 açık)",
            f"Kripto Kasa: <b>{cry_bal:,.2f} USDT</b> ({len(cry_pos)}/10 açık)",
            f"Panel: http://127.0.0.1:5000"
        ]
        return "\n".join(lines)

    def build_positions_text(self):
        pm = self.bot.portfolio
        all_pos = pm.get_open_positions("BIST") + pm.get_open_positions("CRYPTO")
        if not all_pos:
            return "Şu an açık pozisyon bulunmuyor."
        lines = ["<b>Açık Pozisyonlar:</b>"]
        for p in all_pos:
            lines.append(f"- [{p.market}] <b>{p.symbol}</b> | Adet: {p.quantity:.4f} | Giriş: {fmt_price(p.entry_price)}")
        return "\n".join(lines)

    def _bist_holidays(self) -> set:
        return {str(h).strip() for h in (self.cfg.get("bist_holidays") or []) if h}

    def is_bist_holiday(self, day=None) -> bool:
        """True when the Istanbul date is in config.bist_holidays."""
        d = day or datetime.now(timezone(timedelta(hours=3))).date()
        ds = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)
        return ds in self._bist_holidays()

    @staticmethod
    def _candle_is_today(ts, today=None) -> bool:
        """Check that a candle timestamp belongs to today (Istanbul time)."""
        if ts is None:
            return False
        today = today or datetime.now(timezone(timedelta(hours=3))).date()
        try:
            d = ts.date() if hasattr(ts, "date") else pd.Timestamp(ts).date()
            return d == today
        except Exception:
            return False

    def is_market_open(self, market: str) -> bool:
        """Check if market is open for trading (weekend/holiday protection for BIST)"""
        now = datetime.now(timezone(timedelta(hours=3)))  # Istanbul time
        weekday = now.weekday()  # 0=Monday, 6=Sunday

        market_cfg = self.markets_cfg.get(market, {})
        trading_days = market_cfg.get("trading_hours", {}).get("days", [0,1,2,3,4])

        if market == "BIST" and self.is_bist_holiday(now.date()):
            log.debug(f"BIST resmi tatil ({now.strftime('%Y-%m-%d')}) - tarama/islem atlandi")
            return False

        if weekday not in trading_days:
            return False

        # BIST Pay Piyasasi seans kilidi (TSI 10:00 - 18:05)
        if market == "BIST":
            t = (now.hour, now.minute)
            return (10, 0) <= t <= (18, 5)

        return True

    def calculate_signal_score(self, latest, prev, df) -> int:
        """
        Calculate signal score (0-100) based on:
        - Trend freshness (trend_age): newer = higher score
        - RVOL: higher = higher score
        - RSI balance: closer to 60 (middle of 50-72) = higher score
        - SALMA proximity: closer to SALMA = higher score (for pullback entries)
        - Re-acceleration bonus
        """
        score = 0

        # 1. Trend freshness (0-30 points)
        trend_age = latest.get("trend_age", 0)
        if trend_age > 0:
            if trend_age <= 1:
                score += 30  # Fresh crossover
            elif trend_age <= 3:
                score += 25  # Very fresh trend
            elif trend_age <= 6:
                score += 15  # Fresh trend
            else:
                score += 5   # Older trend

        # 2. RVOL (0-25 points)
        rvol = latest.get("rvol", 1.0)
        if rvol >= 3.0:
            score += 25
        elif rvol >= 2.0:
            score += 20
        elif rvol >= 1.5:
            score += 15
        elif rvol >= 1.2:
            score += 10

        # 3. RSI balance (0-20 points) - optimal around 60
        rsi = latest.get("rsi", 50)
        if 50 <= rsi <= 72:
            # Distance from center (61) - closer is better
            dist_from_optimal = abs(rsi - 61)
            if dist_from_optimal <= 3:
                score += 20
            elif dist_from_optimal <= 6:
                score += 15
            elif dist_from_optimal <= 11:
                score += 10
            else:
                score += 5

        # 4. SALMA proximity (0-15 points) - closer to SALMA is better for pullback
        proximity = latest.get("salma_proximity_pct", 100)
        if proximity <= 0.5:
            score += 15
        elif proximity <= 1.0:
            score += 12
        elif proximity <= 1.5:
            score += 10
        elif proximity <= 2.5:
            score += 5

        # 5. Re-acceleration bonus (0-10 points)
        if latest.get("reaccelerated", False):
            score += 10

        return min(score, 100)

    def passes_score(self, score, strategy_id: int = 1) -> bool:
        """Single gate for the minimum entry score of one strategy."""
        try:
            conf = strategies.strategy_config(self.cfg, strategy_id)
            min_score = conf.get("min_score", self.min_signal_score)
            return float(score or 0) >= float(min_score)
        except (TypeError, ValueError):
            return False

    def strategy_slots_left(self, strategy_id: int, market: str) -> int:
        return self.bot.portfolio.strategy_capacity(strategy_id, market)

    def _confirm_entry_tf(self, market: str, symbol: str, direction: str,
                          strategy_id: int = 1) -> bool:
        """Lower-timeframe HA Salma + TRF confirmation for strategy 1."""
        conf = strategies.strategy_config(self.cfg, strategy_id)
        tf = conf.get("confirm_timeframe")
        if not tf:
            return True
        try:
            df = self.bot.data_feed.fetch_for_timeframe(market, symbol, tf, limit=300)
            if df is None or len(df) < 3:
                log.debug(f"{symbol}: {tf} onay verisi yok, giris yok")
                return False
            df = calculate_all_indicators(df.iloc[:-1], self.bot.salma_params,
                                          self.bot.trf_params, use_ha=False)
            return strategies.confirm_alignment(df, direction)
        except Exception as exc:
            log.debug(f"{symbol}: {tf} onay hatasi: {exc}")
            return False

    # ------------------------------------------------------------------
    # Risk / entry filters (cooldown, circuit breaker, 4H HTF, BTC shield)
    # ------------------------------------------------------------------
    def _root_symbol(self, symbol: str) -> str:
        """Root coin for cross-market matching (1000PEPE/USDT -> PEPE)."""
        s = str(symbol or "").upper().strip()
        if s.endswith(".IS"):
            return s
        if "/" in s:
            s = s.split("/", 1)[0]
        for quote in ("USDT", "USDC", "BUSD", "FDUSD"):
            if s.endswith(quote) and len(s) > len(quote):
                s = s[:-len(quote)]
                break
        for prefix in self.cooldown_strip_prefixes:
            if s.startswith(prefix) and len(s) > len(prefix):
                s = s[len(prefix):]
                break
        return s

    @staticmethod
    def _parse_trade_ts(ts):
        try:
            dt = datetime.fromisoformat(str(ts))
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=3)))
        return dt

    def _trades_db_path(self) -> str:
        return getattr(self.bot.portfolio, "db_path", "trading_bot.db")

    def _latest_closed_trade_for_root(self, root: str):
        """Most recent CRYPTO/FUTURES SELL row whose root symbol matches."""
        try:
            with sqlite3.connect(self._trades_db_path()) as con:
                rows = con.execute(
                    "SELECT timestamp, market, symbol, exit_reason FROM trades "
                    "WHERE side = 'SELL' AND market IN ('CRYPTO', 'FUTURES')"
                ).fetchall()
        except Exception as exc:
            log.debug(f"Cooldown trade sorgusu hatasi: {exc}")
            return None
        best = None
        for ts, market, symbol, exit_reason in rows:
            if self._root_symbol(symbol) != root:
                continue
            dt = self._parse_trade_ts(ts)
            if dt is None:
                continue
            if best is None or dt > best["timestamp"]:
                best = {"timestamp": dt, "market": market,
                        "symbol": symbol, "exit_reason": str(exit_reason or "")}
        return best

    def _cooldown_block(self, market: str, symbol: str) -> tuple:
        """Rule 1: block on same-root open position and STOP/BE cooldown."""
        root = self._root_symbol(symbol)
        if not root:
            return False, ""
        if self.block_same_root_open:
            pm = self.bot.portfolio
            for mkt in ("CRYPTO", "FUTURES"):
                for open_pos in pm.get_open_positions(mkt):
                    if self._root_symbol(open_pos.symbol) == root:
                        return True, (f"{root} zaten acik ({mkt} "
                                      f"{open_pos.symbol}); ikinci pozisyon engellendi")
        if not self.cooldown_enabled:
            return False, ""
        last = self._latest_closed_trade_for_root(root)
        if not last:
            return False, ""
        reason = last["exit_reason"].upper()
        elapsed_h = (datetime.now(timezone.utc) - last["timestamp"]).total_seconds() / 3600.0
        if "STOP_LOSS" in reason and elapsed_h < self.cooldown_stop_loss_hours:
            return True, (f"{root} STOP_LOSS cooldown: {elapsed_h:.1f}h / "
                          f"{self.cooldown_stop_loss_hours:g}h")
        if "BREAKEVEN_STOP" in reason and elapsed_h < self.cooldown_breakeven_hours:
            return True, (f"{root} BREAKEVEN_STOP cooldown: {elapsed_h:.1f}h / "
                          f"{self.cooldown_breakeven_hours:g}h")
        return False, ""

    def _futures_stop_loss_count(self) -> int:
        """Rule 2: FUTURES STOP_LOSS closes inside the rolling window."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.circuit_breaker_window_hours)
        try:
            with sqlite3.connect(self._trades_db_path()) as con:
                rows = con.execute(
                    "SELECT timestamp, exit_reason FROM trades "
                    "WHERE market = 'FUTURES' AND side = 'SELL'"
                ).fetchall()
        except Exception as exc:
            log.debug(f"Circuit breaker trade sorgusu hatasi: {exc}")
            return 0
        count = 0
        for ts, exit_reason in rows:
            if "STOP_LOSS" not in str(exit_reason or "").upper():
                continue
            dt = self._parse_trade_ts(ts)
            if dt is not None and dt >= cutoff:
                count += 1
        return count

    def _update_circuit_breaker_state(self) -> bool:
        """Return True while tripped; send one Telegram line on each transition."""
        if not self.circuit_breaker_enabled:
            return False
        count = self._futures_stop_loss_count()
        tripped = count >= self.circuit_breaker_max_stops
        if tripped and not self._cb_tripped:
            self._cb_tripped = True
            msg = (f"⛔ <b>CIRCUIT BREAKER AKTİF</b>: Son "
                   f"{self.circuit_breaker_window_hours:g} saatte {count} FUTURES "
                   f"STOP_LOSS (eşik {self.circuit_breaker_max_stops}) — yeni FUTURES girişleri durduruldu.")
            log.warning(msg)
            self.send_tg(msg)
        elif not tripped and self._cb_tripped:
            self._cb_tripped = False
            msg = (f"✅ <b>CIRCUIT BREAKER KAPANDI</b>: Son "
                   f"{self.circuit_breaker_window_hours:g} saatte {count} FUTURES "
                   f"STOP_LOSS (eşik {self.circuit_breaker_max_stops}) — FUTURES girişleri tekrar aktif.")
            log.info(msg)
            self.send_tg(msg)
        return tripped

    def _htf_bias(self, market: str, symbol: str, timeframe: str = None,
                  ttl_minutes: float = None):
        """Closed 4H HTF bias: 'LONG', 'SHORT', 'NEUTRAL' or None on data error."""
        tf = str(timeframe or self.htf_timeframe)
        ttl = self.htf_cache_minutes if ttl_minutes is None else float(ttl_minutes)
        key = (str(market or "").upper(), str(symbol or "").upper(), tf.lower())
        now = time.time()
        hit = self._htf_cache.get(key)
        if hit and (now - hit[0]) < ttl * 60.0:
            return hit[1]
        try:
            df = self.bot.data_feed.fetch_for_timeframe(market, symbol, tf, limit=300)
            if df is None or len(df) < 60:
                bars = 0 if df is None else len(df)
                log.debug(f"{symbol}: {tf} HTF verisi yetersiz ({bars} bar), giris yok")
                self._htf_cache[key] = (now, None)
                return None
            if len(df) > 1:
                df = df.iloc[:-1]  # exclude the still-forming candle
            ind = calculate_all_indicators(df, self.bot.salma_params, self.bot.trf_params)
            row = ind.iloc[-1]
            color = int(row.get("salma_color", 0) or 0)
            trf = int(row.get("trf_signal", 0) or 0)
            if color == 1 and trf == 1:
                bias = "LONG"
            elif color == -1 and trf == -1:
                bias = "SHORT"
            else:
                bias = "NEUTRAL"
            self._htf_cache[key] = (now, bias)
            return bias
        except Exception as exc:
            log.debug(f"{symbol}: {tf} HTF veri hatasi: {exc}")
            self._htf_cache[key] = (now, None)
            return None

    def _btc_macro_bearish(self) -> tuple:
        """Rule 5: (is_bearish, data_available) from cached BTC/USDT 4H bias."""
        bias = self._htf_bias("CRYPTO", self.btc_macro_symbol, self.htf_timeframe,
                              ttl_minutes=self.btc_macro_cache_minutes)
        if bias is None:
            log.debug(f"BTC 4H makro kalkan: {self.btc_macro_symbol} verisi alinamadi")
            return False, False
        return bias == "SHORT", True

    def _risk_entry_gate(self, market: str, symbol: str, side: str = "LONG",
                         strategy_id: int = 1) -> tuple:
        """Apply rules 1, 2, 4, 5 before opening CRYPTO/FUTURES. BIST passes."""
        mkt = str(market or "").upper()
        if mkt not in ("CRYPTO", "FUTURES"):
            return True, "OK"
        side_u = str(side or "LONG").upper()
        sid = int(strategy_id or 1)

        # Rule 1: root-symbol cooldown + single open position per root.
        blocked, why = self._cooldown_block(mkt, symbol)
        if blocked:
            log.debug(f"{symbol}: risk filtresi [cooldown/acik kok] - {why}")
            return False, why

        # Rule 2: Futures circuit breaker (rolling 24h STOP_LOSS window).
        if mkt == "FUTURES" and self._update_circuit_breaker_state():
            log.debug(f"{symbol}: risk filtresi [circuit breaker] - son "
                      f"{self.circuit_breaker_window_hours:g}s FUTURES STOP_LOSS "
                      f">= {self.circuit_breaker_max_stops}")
            return False, "circuit_breaker"

        # Rule 4: 4H HTF bias for SALMA-TRF-1H (strategy 1) entries.
        if sid == 1 and self.htf_confirm_enabled:
            bias = self._htf_bias(mkt, symbol, self.htf_timeframe,
                                  ttl_minutes=self.htf_cache_minutes)
            if bias is None:
                log.debug(f"{symbol}: risk filtresi [4H HTF] - veri alinamadi, giris yok")
                return False, "htf_data_unavailable"
            if side_u == "LONG" and bias != "LONG":
                log.debug(f"{symbol}: risk filtresi [4H HTF] - LONG icin 4H yon {bias}, giris yok")
                return False, f"htf_bias_{bias}"
            if side_u == "SHORT" and bias != "SHORT":
                log.debug(f"{symbol}: risk filtresi [4H HTF] - SHORT icin 4H yon {bias}, giris yok")
                return False, f"htf_bias_{bias}"

        # Rule 5: BTC 4H macro shield for altcoin Futures LONG entries.
        if (mkt == "FUTURES" and side_u == "LONG" and self.btc_macro_shield_enabled
                and self._root_symbol(symbol) != self._root_symbol(self.btc_macro_symbol)):
            bearish, _available = self._btc_macro_bearish()
            if bearish:
                log.debug(f"{symbol}: risk filtresi [BTC 4H makro kalkan] - "
                          f"{self.btc_macro_symbol} 4H dususte, altcoin FUTURES LONG engellendi")
                return False, "btc_macro_bearish"

        return True, "OK"

    def check_entry_signal(self, latest, prev, df) -> tuple:
        """Entry logic — 3 clear rules (works for all Binance Spot pairs).

        Rules
        1. TRF direction: TRF must be in an active Long state, i.e. the most
           recent TRF signal is Long (no Short since). We accept 1..10 bars
           since the Long state began (the "signal printed exactly this bar"
           and overly narrow trend_age gates are removed).
        2. SALMA reversal confirmation: SALMA is green and we are within the
           first 3 green bars (salma_green_age 1..3).
        3. Price confirmation: last closed candle close > SALMA line.

        Returns: (bool, str) - (signal_triggered, signal_type)
        """
        # 1) TRF active Long, 1..10 bars since it turned long
        trf_long_age = int(latest.get("trf_long_age", 0) or 0)
        if not (1 <= trf_long_age <= 10):
            return (False, "")

        # 2) SALMA green, within first 3 green bars
        salma_green_age = int(latest.get("salma_green_age", 0) or 0)
        if not (1 <= salma_green_age <= 6):
            return (False, "")

        # 3) Price confirmation: close above SALMA
        close = float(latest.get("close", 0) or 0)
        salma = float(latest.get("salma", 0) or 0)
        if not (salma > 0 and close > salma):
            return (False, "")

        # Entry quality guards:
        #   - price must not be extended far above SALMA (close <= salma*1.018)
        #   - RSI must sit in the healthy 45..62 band (no top buying)
        if close > salma * (1.0 + self.entry_max_above_salma):
            return (False, "")
        rsi = float(latest.get("rsi", 50) or 50)
        if rsi < self.entry_min_rsi or rsi > self.entry_max_rsi:
            return (False, "")

        return (True, "trf_long_salma_green")

    def check_futures_signal(self, latest, prev, df):
        """USDⓈ-M LONG/SHORT signal (direction, score) or None.

        LONG : SALMA green + TRF CondIni==1 + 45<=RSI<=62 + close<=SALMA*1.018
        SHORT: SALMA red   + TRF CondIni==-1 + 38<=RSI<=55 + close>=SALMA*0.982
        """
        close = float(latest.get("close", 0) or 0)
        salma = float(latest.get("salma", 0) or 0)
        rsi = float(latest.get("rsi", 50) or 50)
        trf = int(latest.get("trf_signal", 0) or 0)
        color = int(latest.get("salma_color", 0) or 0)
        if salma <= 0 or close <= 0:
            return None
        score = self.calculate_signal_score(latest, prev, df)

        if (color == 1 and trf == 1 and 45 <= rsi <= 62
                and close > salma and close <= salma * 1.018):
            return ("LONG", score)
        if (color == 0 and trf == -1 and 38 <= rsi <= 55
                and close < salma and close >= salma * 0.982):
            return ("SHORT", score)
        return None

    def check_filters(self, latest) -> tuple:
        """Check RSI and RVOL filters"""
        rsi = latest.get("rsi", 50)
        rvol = latest.get("rvol", 1.0)

        if rsi < self.rsi_min or rsi > self.rsi_max:
            return (False, f"RSI {rsi:.1f} outside [{self.rsi_min}-{self.rsi_max}]")

        if rvol < self.rvol_min:
            return (False, f"RVOL {rvol:.2f} < {self.rvol_min}")

        return (True, "OK")

    def calculate_position_size(self, market: str, price: float, strategy_id: int = 1) -> float:
        """Dynamic slice = current total portfolio value / max_positions.

        Delegates to PortfolioManager so sizing and can_open_position() stay in
        sync (no cross-check rejection). BIST -> whole shares, CRYPTO -> 6 dp.
        """
        return self.bot.portfolio.calculate_position_size(market, price, strategy_id=strategy_id)

    def calculate_stop_loss(self, market: str, entry_price: float, atr: float, highest_price: float = None) -> float:
        """
        Calculate stop loss price.
        - ATR-based: entry - (atr * multiplier)
        - Cap at max_pct (default 5%)
        - If trailing stop activated: highest_price - (atr * ts_multiplier)
        """
        sl_type = self.sl_cfg.get("type", "ATR")
        atr_mult = self.sl_cfg.get("atr_multiplier", 2.0)
        max_pct = self.sl_cfg.get("max_pct", 0.05)

        if sl_type == "ATR":
            sl_price = entry_price - (atr * atr_mult)
        else:
            sl_price = entry_price * (1 - max_pct)

        # Cap at max percentage loss
        max_sl_price = entry_price * (1 - max_pct)
        sl_price = max(sl_price, max_sl_price)  # Use the higher (less loss) stop

        return sl_price

    def calculate_trailing_stop(self, market: str, highest_price: float, atr: float) -> float:
        """Calculate trailing stop price after activation"""
        if not self.ts_cfg.get("enabled", True):
            return 0
        ts_mult = self.ts_cfg.get("atr_multiplier", 1.5)
        return highest_price - (atr * ts_mult)

    def evaluate_exit(self, market: str, pos, current_price: float, latest,
                      signal_exit_reason: str = "") -> tuple:
        """Profit-protection exits shared with the dashboard 15s loop.

        Order: Kâr Yakala switch -> strategy levels/target -> breakeven lock ->
        breakeven stop -> stop loss -> strategy signal exit.
        Returns (exit_triggered: bool, reason: str).
        """
        pm = self.bot.portfolio
        qty = float(pos.quantity)
        entry = float(pos.entry_price)
        strategy_id = int(getattr(pos, "strategy_id", 1) or 1)
        exit_fee = pm.calculate_commission(market, current_price * qty)

        # Persist the highest price seen for trailing/statistics.
        highest = max(float(getattr(pos, "highest_price", 0) or 0), current_price, entry)
        if highest > float(getattr(pos, "highest_price", 0) or 0):
            pm.update_position_highest_price(market, pos.symbol, highest)
            pos.highest_price = highest

        res = evaluate_position_exit(
            market, entry, qty, current_price, exit_fee,
            tp_switch_enabled=getattr(pos, "tp_switch_enabled", 0),
            tp_target_usd=getattr(pos, "tp_target_usd", 2.0),
            breakeven_locked=getattr(pos, "breakeven_locked", 0),
            stop_loss=getattr(pos, "stop_loss", 0) or 0,
            risk_rules=self.risk_rules,
            direction=getattr(pos, "side", "LONG") or "LONG",
            leverage=getattr(pos, "leverage", 1) or 1,
            margin_usd=getattr(pos, "margin_usd", 0.0) or 0.0,
            highest_price=highest,
            take_profit=getattr(pos, "take_profit", 0.0) or 0.0,
            strategy_id=strategy_id,
            signal_exit_reason=signal_exit_reason,
        )

        # Persist a fresh breakeven / trailing lock before anything else.
        if res["lock_breakeven"]:
            be_stop = res["breakeven_stop"]
            pm.update_position_breakeven(market, pos.symbol, 1, be_stop)
            pos.breakeven_locked = 1
            pos.stop_loss = be_stop
            log.info(f"[{market}] {pos.symbol} breakeven kilitlendi: stop={be_stop:.8g}")
        if res.get("profit_alert"):
            self.send_tg(
                f"🎯 <b>+%20 Kâr Kilidi [{market}] {pos.symbol}</b>\n"
                f"Strateji: {getattr(pos, 'strategy_name', 'SALMA-TRF-1D')}\n"
                f"Fiyat: {fmt_price(current_price)} | Net K/Z: "
                f"{res['net_pnl_usd']:+.2f}$ ({res['pnl_pct']:+.2f}%)\n"
                f"İzleyen kâr kilidi devrede, stop: {fmt_price(res['breakeven_stop'] or 0)}"
            )

        net = res["net_pnl_usd"]
        pct = res["pnl_pct"]
        if res["sell"]:
            reason = res["reason"]
            if reason == "TAKE_PROFIT":
                return True, f"TAKE_PROFIT (net {net:+.2f}$ / {pct:+.2f}%)"
            if reason == "BREAKEVEN_STOP":
                be_stop = float(getattr(pos, "stop_loss", 0) or res.get("breakeven_stop") or 0)
                return True, f"BREAKEVEN_STOP ({fmt_price(be_stop)})"
            if reason == "STOP_LOSS":
                return True, f"STOP_LOSS (net {net:+.2f}$ / {pct:+.2f}%)"
            if reason == "MANUAL_TP_SWITCH":
                target_usd = float(getattr(pos, "tp_target_usd", 2.0) or 2.0)
                return True, f"KÂR YAKALA (net {net:+.2f}$ >= {target_usd:.2f}$)"
            return True, reason

        return False, ""

    def _exit_with_gap_check(self, market: str, pos, price: float, exit_reason: str):
        """Close a position, flagging stop-loss slippage/gaps in the trade note.

        Returns (trade, telegram_extra_line).
        """
        reason = exit_reason
        extra = ""
        if str(exit_reason).upper().startswith("STOP_LOSS"):
            is_gap, actual, target = detect_stop_slippage(
                market, pos.entry_price, price,
                getattr(pos, "side", "LONG") or "LONG",
                self.risk_rules,
            )
            if is_gap:
                reason = f"STOP_LOSS | GAP: -%{actual:.2f}"
                extra = (f"\n⚠️ Uyarı: Hedef stop (-%{target:.2f}) "
                         f"ani hareketle aşıldı (-%{actual:.2f})")
        trade = self.bot.portfolio.execute_sell(market, pos.symbol, price,
                                                exit_reason=reason, notify=False)
        return trade, extra

    def _daily_indicators(self, market: str, symbol: str):
        """Closed daily HA candles with indicators (or None).

        Cached for 10 minutes: the 15s dashboard/Android exit loop would
        otherwise re-download a daily candle series for every open position
        every few seconds. Daily signals only change at the daily close.
        """
        import time as _time
        cache = getattr(self, "_daily_cache", None)
        if cache is None:
            cache = self._daily_cache = {}
        key = (market, symbol)
        hit = cache.get(key)
        now = _time.time()
        if hit and (now - hit[0]) < 600:
            return hit[1]
        try:
            df = self.bot.data_feed.fetch_for_timeframe(market, symbol, "1d", limit=500)
            if df is None or len(df) < 60:
                cache[key] = (now, None)
                return None
            out = calculate_all_indicators(df, self.bot.salma_params, self.bot.trf_params)
            cache[key] = (now, out)
            return out
        except Exception as exc:
            log.debug(f"{symbol}: gunluk veri hatasi: {exc}")
            cache[key] = (now, None)
            return None

    def _strategy_signal_exit(self, market: str, symbol: str, pos) -> str:
        """Daily signal exit for strategies 2 and 3 (empty = keep position)."""
        sid = int(getattr(pos, "strategy_id", 1) or 1)
        if sid not in (2, 3):
            return ""
        df = self._daily_indicators(market, symbol)
        if df is None or len(df) < 3:
            return ""
        conf = strategies.strategy_config(self.cfg, sid)
        if sid == 2:
            if market == "BIST" and not int(getattr(pos, "strategy_alerted", 0) or 0):
                last_row = df.iloc[-1]
                trf_sig = int(last_row.get("trf_signal", 0) or 0)
                trf_sh = int(last_row.get("trf_short", 0) or 0)
                salma_col = int(last_row.get("salma_color", 0) or 0)
                if (trf_sig == -1 or trf_sh == 1) and salma_col == 1:
                    cur_px = float(last_row.get("close", 0) or 0)
                    ent_px = float(getattr(pos, "entry_price", 0) or 0)
                    qty_v = float(getattr(pos, "quantity", 0) or 0)
                    pnl_tl = (cur_px - ent_px) * qty_v if ent_px > 0 else 0.0
                    pnl_pct = ((cur_px / ent_px) - 1.0) * 100.0 if ent_px > 0 else 0.0
                    self.send_tg(
                        f"\U0001f6a8 <b>D\u0130KKAT \u2014 UZUN VADE BIST TRF SHORT UYARISI</b> \U0001f6a8\n"
                        f"\U0001f4cc <b>Hisse:</b> <code>{symbol}</code> ({getattr(pos, 'strategy_name', 'SALMA-TRF-1D')})\n"
                        f"\u26a0\ufe0f <b>Durum:</b> G\u00fcnl\u00fck grafikte <b>TRF ilk SHORT</b> sinyalini yakt\u0131! (SALMA hen\u00fcz k\u0131rm\u0131z\u0131ya d\u00f6nmedi)\n"
                        f"\U0001f4b0 <b>Giri\u015f / Anl\u0131k / K-Z:</b> {ent_px:.2f} \u20ba \u2192 {cur_px:.2f} \u20ba ({pnl_tl:+.2f} \u20ba / {pnl_pct:+.2f}%)\n"
                        f"\U0001f449 <i>K\u00e2r\u0131 korumak i\u00e7in grafi\u011fi kontrol edip manuel kapatmay\u0131 de\u011ferlendirebilirsin.</i>"
                    )
                    self.bot.portfolio.update_position_alerted(market, symbol, 1)
                    pos.strategy_alerted = 1
            action, reason = strategies.swing_exit(df)
            if action in ("ALERT", "HOLD") and not int(getattr(pos, "strategy_alerted", 0) or 0):
                self.send_tg(
                    f"⚠️ <b>Günlük Salma Kırmızı [{market}] {symbol}</b>\n"
                    f"Strateji: <b>{getattr(pos, 'strategy_name', 'SALMA-TRF-1D')}</b>\n"
                    f"Trend güçlü ({reason}) → pozisyon korunuyor."
                )
                self.bot.portfolio.update_position_alerted(market, symbol, 1)
                pos.strategy_alerted = 1
            if action == "SELL":
                return "SWING_TREND_EXIT"
            return ""
        if strategies.ibs_exit(df, conf.get("ibs_exit", 0.75)):
            return "IBS_EXIT"
        return ""

    def scan_daily_strategies(self, cry_syms, bist_syms=None):
        """Strategies 2 (SALMA-TRF-1D) and 3 (IBS-1D): BIST + spot crypto."""
        pm = self.bot.portfolio
        bist_list = list(bist_syms or [])
        if not bist_list:
            bist_list = list(self.markets_cfg.get("BIST", {}).get("symbols", []) or [])
        bist_list = bist_list[:100]
        universes = [("CRYPTO", list(cry_syms or [])[:15])]
        if self.is_market_open("BIST") and bist_list:
            universes.append(("BIST", bist_list))

        for market, syms in universes:
            for symbol in syms:
                df = self._daily_indicators(market, symbol)
                if df is None or len(df) < 60:
                    continue
                # Gunluk stratejide kapanmamis canli mum yerine son kapanmis gunluk mumu kullan
                if len(df) < 62:
                    continue
                # Stale-candle protection: daily BIST data must include today's candle.
                if market == "BIST" and not self._candle_is_today(df.index[-1]):
                    log.debug(f"BIST {symbol}: gunluk son mum bugüne ait değil - giris atlandi")
                    continue
                latest = df.iloc[-2]
                prev = df.iloc[-3]
                price = float(df.iloc[-1].get("close", 0) or latest.get("close", 0) or 0)  # canli giris fiyati
                if price <= 0 or pm.has_position(market, symbol):
                    continue
                score = self.calculate_signal_score(latest, prev, df)
                for sid in (2,):  # IBS-1D (sid=3) devre disi birakildi
                    conf = strategies.strategy_config(self.cfg, sid)
                    if not conf.get("enabled", True) or market not in (conf.get("slots") or {}):
                        continue
                    if self.strategy_slots_left(sid, market) <= 0:
                        continue
                    if sid == 2:
                        sig = strategies.signal_swing_1d(df, int(conf.get("green_days", 3)))
                    else:
                        sig = strategies.signal_ibs_1d(df, float(conf.get("ibs_entry", 0.10)))
                    if not sig or (market == "CRYPTO" and sig["direction"] != "LONG"):
                        continue
                    if not self.passes_score(score, sid):
                        continue
                    qty = pm.calculate_position_size(market, price, strategy_id=sid)
                    if qty <= 0:
                        continue
                    ok, reason = pm.can_open_position(market, symbol, price, qty,
                                                      strategy_id=sid)
                    if not ok:
                        log.debug(f"{symbol} [S{sid}] acilamaz: {reason}")
                        continue
                    allowed, why = self._risk_entry_gate(
                        market, symbol, sig.get("direction", "LONG"), sid)
                    if not allowed:
                        continue
                    self.candidates.append({
                        "market": market, "symbol": symbol, "price": price,
                        "qty": qty, "score": score, "signal_type": sig["signal_type"],
                        "rsi": latest.get("rsi", 0), "rvol": latest.get("rvol", 0),
                        "trend_age": latest.get("trend_age", 0),
                        "atr": float(latest.get("atr", 0) or 0),
                        "direction": "LONG", "strategy_id": sid,
                        "strategy_name": conf.get("name"),
                    })
                    log.info(f"[S{sid} {conf.get('name')}] {market} {symbol} sinyal: "
                             f"{sig['signal_type']} skor={score}")
                    break  # one strategy per symbol per scan

    def scan_po3(self, cry_syms):
        """Strategy 4 (SALMA-PO3-4H): 4H direction + 15m liquidity sweep."""
        pm = self.bot.portfolio
        conf = strategies.strategy_config(self.cfg, 4)
        if not conf.get("enabled", True):
            return
        universes = []
        try:
            fut_syms = self.bot.data_feed.fetch_futures_symbols(top_n=12)
            if fut_syms:
                universes.append(("FUTURES", fut_syms))
        except Exception as exc:
            log.debug(f"PO3 futures evreni alinamadi: {exc}")
        universes.append(("CRYPTO", list(cry_syms or [])[:8]))

        tf_dir = conf.get("timeframe", "4h")
        tf_entry = conf.get("entry_timeframe", "15m")
        for market, syms in universes:
            if market not in (conf.get("slots") or {}):
                continue
            if self.strategy_slots_left(4, market) <= 0:
                continue
            for symbol in syms:
                try:
                    if pm.has_position(market, symbol):
                        continue
                    df4 = self.bot.data_feed.fetch_for_timeframe(market, symbol, tf_dir, limit=300)
                    df15 = self.bot.data_feed.fetch_for_timeframe(market, symbol, tf_entry, limit=200)
                    if df4 is None or len(df4) < 10 or df15 is None or len(df15) < 20:
                        continue
                    ind4 = calculate_all_indicators(df4.iloc[:-1], self.bot.salma_params,
                                                    self.bot.trf_params)
                    ind15 = calculate_all_indicators(df15.iloc[:-1], self.bot.salma_params,
                                                     self.bot.trf_params)
                    sig = strategies.signal_po3_4h(
                        ind4, ind15, float(conf.get("rr", 2.5)),
                        int(conf.get("sweep_lookback", 12)),
                        float(conf.get("sweep_buffer_pct", 0.001)))
                    if not sig:
                        continue
                    if market == "CRYPTO" and sig["direction"] != "LONG":
                        continue
                    allowed, why = self._risk_entry_gate(
                        market, symbol, sig.get("direction", "LONG"), 4)
                    if not allowed:
                        continue
                    price = float(sig["entry"])
                    score = self.calculate_signal_score(ind4.iloc[-1], ind4.iloc[-2], ind4)
                    if not self.passes_score(score, 4):
                        continue
                    row = {
                        "market": market, "symbol": symbol, "price": price,
                        "score": score, "signal_type": sig["signal_type"],
                        "rsi": ind15.iloc[-1].get("rsi", 0),
                        "rvol": ind15.iloc[-1].get("rvol", 0),
                        "trend_age": ind4.iloc[-1].get("trend_age", 0),
                        "atr": float(ind4.iloc[-1].get("atr", 0) or 0),
                        "direction": sig["direction"], "strategy_id": 4,
                        "strategy_name": conf.get("name"),
                        "stop_loss": sig["stop"], "take_profit": sig["take_profit"],
                    }
                    if market == "FUTURES":
                        setup = pm.select_futures_setup(price, score, row["atr"])
                        if not setup:
                            continue
                        row.update({"qty": setup["quantity"],
                                    "leverage": setup["leverage"],
                                    "margin_usd": setup["margin_usd"]})
                    else:
                        qty = pm.calculate_position_size(market, price, strategy_id=4)
                        if qty <= 0:
                            continue
                        ok, reason = pm.can_open_position(market, symbol, price, qty,
                                                          strategy_id=4)
                        if not ok:
                            log.debug(f"{symbol} [S4] acilamaz: {reason}")
                            continue
                        row.update({"qty": qty, "leverage": 1, "margin_usd": 0.0})
                    self.candidates.append(row)
                    log.info(f"[S4 {conf.get('name')}] {market} {symbol} "
                             f"{sig['signal_type']} skor={score} SL={sig['stop']:.8g} "
                             f"TP={sig['take_profit']:.8g}")
                except Exception as exc:
                    log.debug(f"{symbol}: PO3 tarama hatasi: {exc}")
                    continue

    def check_stop_loss_and_signals(self, market: str, symbol: str, df: pd.DataFrame):
        pm = self.bot.portfolio
        raw_last_ts = df.index[-1] if (df is not None and len(df) > 0) else None
        # Exclude the still-forming (unclosed) last candle; use only closed bars.
        if len(df) > 1:
            df = df.iloc[:-1]
        df = calculate_all_indicators(df, self.bot.salma_params, self.bot.trf_params)

        # Last CLOSED candle is now the final row
        latest = df.iloc[-1]
        prev = df.iloc[-2] if len(df) > 1 else latest
        current_price = float(latest["close"])
        atr = float(latest.get("atr", 0))

        # Record every scanned symbol for the radar (top-scored ones are persisted later).
        score = self.calculate_signal_score(latest, prev, df)
        trend_active = (int(latest.get("trf_long", 0)) == 1
                        and int(latest.get("salma_color", 0)) == 1)
        watch = {
            "market": market,
            "symbol": symbol,
            "price": current_price,
            "trend_active": trend_active,
            "score": score,
        }
        if market.upper() == "FUTURES":
            sig_dir = int(latest.get("trf_signal", 0) or 0)
            color = int(latest.get("salma_color", 0) or 0)
            if sig_dir == 1 and color == 1:
                watch["side"] = "LONG"
            elif sig_dir == -1 and color == 0:
                watch["side"] = "SHORT"
        self.watch_rows.append(watch)

        # --- MANAGE EXISTING POSITION ---
        if pm.has_position(market, symbol):
            pos = pm.get_position(market, symbol)
            signal_exit = self._strategy_signal_exit(market, symbol, pos)
            exit_triggered, exit_reason = self.evaluate_exit(
                market, pos, current_price, latest, signal_exit_reason=signal_exit)
            if exit_triggered:
                trade, gap_note = self._exit_with_gap_check(
                    market, pos, current_price, exit_reason)
                if trade:
                    self.send_tg(
                        f"🏷️ <b>{getattr(pos, 'strategy_name', 'SALMA-TRF-1H')}</b>\n"
                        f"🔴 <b>SATIŞ [{market}] {symbol}</b>\n"
                        f"Fiyat: {fmt_price(current_price)}\n"
                        f"Sebep: {trade.exit_reason or exit_reason}\n"
                        f"K/Z: {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)"
                        f"{gap_note}"
                    )
            return

        # --- CHECK NEW ENTRY (strategy 1: 1H + 5m confirmation) ---
        if market.upper() == "FUTURES":
            sig = self.check_futures_signal(latest, prev, df)
            if not sig:
                return
            side, fscore = sig
            self.entry_signal_syms.add(symbol)
            self.watch_rows[-1]["side"] = side
            if not self.passes_score(fscore, 1):
                log.debug(f"{symbol}: skor {fscore}/100 < esik, futures giris yok")
                return
            if self.strategy_slots_left(1, "FUTURES") <= 0:
                log.debug(f"{symbol}: strateji 1 FUTURES slotu dolu, giris yok")
                return
            if not self._confirm_entry_tf("FUTURES", symbol, side, 1):
                log.debug(f"{symbol}: 5m HA Salma+TRF hizalanmadi, futures giris yok")
                return
            allowed, why = self._risk_entry_gate("FUTURES", symbol, side, 1)
            if not allowed:
                return
            open_cnt = len(pm.get_open_positions("FUTURES"))
            max_pos = self.markets_cfg.get("FUTURES", {}).get("max_positions", 2)
            if open_cnt >= max_pos:
                return
            setup = pm.select_futures_setup(current_price, fscore, atr)
            if not setup:
                return
            self.candidates.append({
                "market": "FUTURES",
                "symbol": symbol,
                "price": current_price,
                "qty": setup["quantity"],
                "score": fscore,
                "signal_type": f"FUTURES_{side}",
                "rsi": latest.get("rsi", 0),
                "rvol": latest.get("rvol", 0),
                "trend_age": latest.get("trend_age", 0),
                "atr": atr,
                "direction": side,
                "leverage": setup["leverage"],
                "margin_usd": setup["margin_usd"],
                "strategy_id": 1,
                "strategy_name": strategies.strategy_name(self.cfg, 1),
            })
            return

        # Weekend / official-holiday protection for BIST
        if market == "BIST" and not self.is_market_open("BIST"):
            return
        # Stale-candle protection: BIST must not open on data whose last candle
        # is not from today (Istanbul), e.g. exchange closed or feed stale.
        if market == "BIST" and not self._candle_is_today(raw_last_ts):
            log.debug(f"BIST {symbol}: son mum bugüne ait değil - giriş atlandı")
            return

        # Evaluate the 3-rule entry signal. The raw signal is recorded for the
        # radar, but a live order additionally needs score >= min_signal_score
        # and 5m HA Salma+TRF alignment (strategy 1).
        signal_triggered, signal_type = self.check_entry_signal(latest, prev, df)
        if not signal_triggered:
            return
        self.entry_signal_syms.add(symbol)

        if not self.passes_score(score, 1):
            log.debug(f"{symbol}: skor {score}/100 < esik, {market} giris yok")
            return
        if self.strategy_slots_left(1, market) <= 0:
            log.debug(f"{symbol}: strateji 1 {market} slotu dolu, giris yok")
            return
        if not self._confirm_entry_tf(market, symbol, "LONG", 1):
            log.debug(f"{symbol}: 5m HA Salma+TRF hizalanmadi, {market} giris yok")
            return
        allowed, why = self._risk_entry_gate(market, symbol, "LONG", 1)
        if not allowed:
            return

        # Position slots / affordability only affect execution, not radar detection
        open_cnt = len(pm.get_open_positions(market))
        max_pos = self.markets_cfg.get(market, {}).get("max_positions", 3)
        if open_cnt >= max_pos:
            return

        qty = self.calculate_position_size(market, current_price, strategy_id=1)
        if qty <= 0:
            return

        can_trade, reason = pm.can_open_position(market, symbol, current_price, qty,
                                                 strategy_id=1)
        if not can_trade:
            log.debug(f"Cannot buy {symbol}: {reason}")
            return

        self.candidates.append({
            "market": market,
            "symbol": symbol,
            "price": current_price,
            "qty": qty,
            "score": score,
            "signal_type": signal_type,
            "rsi": latest.get("rsi", 0),
            "rvol": latest.get("rvol", 0),
            "trend_age": latest.get("trend_age", 0),
            "atr": atr,
            "strategy_id": 1,
            "strategy_name": strategies.strategy_name(self.cfg, 1),
        })

    def save_radar(self, rows):
        import sqlite3
        con = sqlite3.connect("trading_bot.db")
        con.execute("DELETE FROM radar")
        con.executemany("INSERT INTO radar VALUES (?,?,?,?,?,?)", rows)
        con.commit()
        con.close()

    def scan_once(self):
        self.radar_rows = []
        self.watch_rows = []
        self.candidates = []
        self.entry_signal_syms = set()
        self._update_circuit_breaker_state()
        log.info("=== TAM PYASA TARAMASI BAŞLADI ===")

        # 1. CRYPTO (7/24) — Binance Spot evreni (hacme göre en likit 100 parite)
        pm = self.bot.portfolio
        scanned = set()
        cry_syms = []
        bist_syms = []
        try:
            cry_syms = self.bot.data_feed.fetch_binance_usdt_symbols(min_vol_usdt=0, top_n=45)
            log.info(f"Binance Spot taranacak parite sayisi (top 45 by volume): {len(cry_syms)}")
            batch = self.bot.data_feed.fetch_crypto_batch(cry_syms, limit=250)
            for sym in cry_syms:
                scanned.add(sym)
                try:
                    df = batch.get(sym)
                    if df is not None and len(df) >= 60:
                        self.check_stop_loss_and_signals("CRYPTO", sym, df)
                except Exception as e:
                    log.debug(f"{sym} taranamadi: {e}")
                    continue
        except Exception as e:
            log.error(f"Kripto tarama hatasi: {e}")

        # 1b. Binance listesinde olmayan AÇIK pozisyonlar için KuCoin fallback ile çıkış kontrolü.
        # (Yeni alım yapılmaz: bu semboller zaten açık pozisyon olduğu için sadece stop/satış yönetilir.)
        try:
            for pos in pm.get_open_positions("CRYPTO"):
                if pos.symbol in scanned:
                    continue
                try:
                    df = self.bot.data_feed.fetch_crypto_data(pos.symbol, limit=250)
                    if df is not None and len(df) >= 60:
                        log.info(f"{pos.symbol}: Binance listesinde yok, KuCoin fallback ile pozisyon kontrol ediliyor.")
                        self.check_stop_loss_and_signals("CRYPTO", pos.symbol, df)
                except Exception as e:
                    log.debug(f"{pos.symbol} fallback taranamadi: {e}")
                    continue
        except Exception as e:
            log.error(f"Acik pozisyon fallback kontrol hatasi: {e}")

        # 1c. FUTURES (USDⓈ-M perpetual) — Long/Short, max 3x isolated
        fut_syms = []
        try:
            fut_syms = self.bot.data_feed.fetch_futures_symbols(top_n=20)
            for p in pm.get_open_positions("FUTURES"):
                if p.symbol not in fut_syms:
                    fut_syms.append(p.symbol)
            log.info(f"Futures taranacak parite sayısı: {len(fut_syms)}")
            fut_batch = self.bot.data_feed.fetch_futures_batch(fut_syms, limit=250)
            for sym in fut_syms:
                try:
                    df = fut_batch.get(sym)
                    if df is not None and len(df) >= 60:
                        self.check_stop_loss_and_signals("FUTURES", sym, df)
                except Exception as e:
                    log.debug(f"{sym} futures taranamadi: {e}")
                    continue
        except Exception as e:
            log.error(f"Futures tarama hatasi: {e}")
        fut_candidates = [c for c in self.candidates if c.get("market") == "FUTURES"]
        log.info(f"FUTURES tarandı: {len(fut_syms)} parite, {len(fut_candidates)} aday bulundu")

        # 2. BIST (Tum BIST hisseleri) - Only on trading days
        if self.is_market_open("BIST"):
            try:
                bist_syms = get_all_bist_symbols()
                log.info(f"BIST hisse sayısı: {len(bist_syms)}")
                for sym in bist_syms:
                    try:
                        df = self.bot.data_feed.fetch_bist_data(sym)
                        if df is not None and len(df) >= 60:
                            self.check_stop_loss_and_signals("BIST", sym, df)
                    except Exception as e:
                        log.debug(f"{sym} taranamadi: {e}")
                        continue
            except Exception as e:
                log.error(f"BIST tarama hatasi: {e}")
        else:
            log.info("BIST: Hafta sonu/resmi tatil - tarama atlandı (sadece Kripto/Futures 7/24)")

        # 3. Multi-strategy passes: daily swing / IBS (2,3) and PO3 (4).
        try:
            self.scan_daily_strategies(cry_syms, bist_syms)
        except Exception as e:
            log.error(f"Gunluk strateji tarama hatasi: {e}")
        try:
            self.scan_po3(cry_syms)
        except Exception as e:
            log.error(f"PO3 strateji tarama hatasi: {e}")

        # Rank candidates by score and execute top ones
        self.candidates.sort(key=lambda x: x["score"], reverse=True)

        log.info(f"Toplam {len(self.candidates)} aday bulundu, skorlara göre sıralanıyor "
                 f"(alim esigi: {self.min_signal_score}/100)...")
        for c in self.candidates[:10]:
            log.info(f"  {c['symbol']}: Skor={c['score']} | Tip={c['signal_type']} | RSI={c['rsi']:.1f} | RVOL={c['rvol']:.2f} | TrendYaş={c['trend_age']} | ATR={c['atr']:.4f}")

        # Execute buys up to per-market / per-strategy slots. The strategy score
        # threshold and slot quota are re-checked here as a final guard.
        for market in ["CRYPTO", "FUTURES", "BIST"]:
            open_cnt = len(self.bot.portfolio.get_open_positions(market))
            max_pos = self.markets_cfg.get(market, {}).get("max_positions", 3)
            available_slots = max(0, max_pos - open_cnt)
            if available_slots <= 0:
                continue
            filled = 0
            for c in self.candidates:
                if c["market"] != market:
                    continue
                sid = int(c.get("strategy_id", 1) or 1)
                sname = c.get("strategy_name") or strategies.strategy_name(self.cfg, sid)
                allowed, why = self._risk_entry_gate(
                    market, c["symbol"], c.get("direction", "LONG"), sid)
                if not allowed:
                    continue
                if not self.passes_score(c.get("score"), sid):
                    continue
                if self.strategy_slots_left(sid, market) <= 0:
                    continue
                if market == "FUTURES":
                    trade = self.bot.portfolio.execute_futures_open(
                        c["symbol"], c["price"], c["qty"],
                        c["direction"], c["leverage"], c["margin_usd"],
                        notify=False,   # this runner sends the single message below
                        strategy_id=sid, strategy_name=sname,
                        stop_loss=c.get("stop_loss"),
                        take_profit=c.get("take_profit"),
                    )
                else:
                    trade = self.bot.portfolio.execute_buy(
                        market, c["symbol"], c["price"], c["qty"],
                        stop_loss=c.get("stop_loss"),
                        take_profit=c.get("take_profit"),
                        notify=False,   # this runner sends the single message below
                        strategy_id=sid, strategy_name=sname,
                    )
                if not trade:
                    continue
                filled += 1
                if market == "FUTURES":
                    self.send_tg(
                        f"🏷️ <b>{sname}</b>\n"
                        f"🟢 <b>FUTURES {c['direction']} [{c['symbol']}]</b>\n"
                        f"Fiyat: {fmt_price(c['price'])} | Adet: {c['qty']}\n"
                        f"Teminat: {c['margin_usd']:.2f} $ | Kaldıraç: {c['leverage']}x\n"
                        f"Sinyal: {c['signal_type']} | Skor: {c['score']}/100\n"
                        f"Kalan Kasa: {self.bot.portfolio.get_balance(market):,.2f}"
                    )
                else:
                    self.send_tg(
                        f"🏷️ <b>{sname}</b>\n"
                        f"🟢 <b>ALIM [{market}] {c['symbol']}</b>\n"
                        f"Fiyat: {fmt_price(c['price'])} | Adet: {c['qty']}\n"
                        f"Sinyal: {c['signal_type']} | Skor: {c['score']}/100\n"
                        f"RSI: {c['rsi']:.1f} | RVOL: {c['rvol']:.2f} | TrendYaş: {c['trend_age']}\n"
                        f"Kalan Kasa: {self.bot.portfolio.get_balance(market):,.2f}"
                    )
                if filled >= available_slots:
                    break

        # --- Build the radar: save BIST and CRYPTO candidates separately ---
        # Guarantee: the top 10 highest-scoring CRYPTO pairs are always written.
        # "ALIM ADAYI" reflects the 3-rule entry signal (independent of funds/slots).
        entry_syms = getattr(self, "entry_signal_syms", set())
        now_str = datetime.now(timezone(timedelta(hours=3))).strftime("%H:%M:%S")

        crypto_watch = sorted(
            [w for w in self.watch_rows if w["market"] == "CRYPTO"],
            key=lambda x: x["score"], reverse=True
        )[:10]
        # BIST candidates saved separately (top by score; independent of crypto)
        bist_watch = sorted(
            [w for w in self.watch_rows if w["market"] == "BIST"],
            key=lambda x: x["score"], reverse=True
        )[:5]

        # Futures Long/Short candidates (top by score)
        futures_watch = sorted(
            [w for w in self.watch_rows if w["market"] == "FUTURES"],
            key=lambda x: x["score"], reverse=True
        )[:5]

        def _status(w):
            # "ALIM ADAYI" only when the signal is present AND the score clears
            # the configured threshold, so the dashboard and the live log agree.
            strong = (w["symbol"] in entry_syms
                      and self.passes_score(w.get("score")))
            base = "ALIM ADAYI" if strong else "İZLEMEDE"
            side = w.get("side")
            return f"{base} · {side}" if side else base

        radar_built = []
        for w in crypto_watch:
            radar_built.append((w["market"], w["symbol"], w["price"], _status(w),
                                int(w["score"]), now_str))
        for w in futures_watch:
            radar_built.append((w["market"], w["symbol"], w["price"], _status(w),
                                int(w["score"]), now_str))
        for w in bist_watch:
            radar_built.append((w["market"], w["symbol"], w["price"], _status(w),
                                int(w["score"]), now_str))

        self.radar_rows = radar_built
        self.save_radar(self.radar_rows[:18])
        log.info(
            f"=== TARAMA TAMAMLANDI (Radar: {len(crypto_watch)} kripto + "
            f"{len(futures_watch)} futures + {len(bist_watch)} BIST kayit, "
            f"{len(self.candidates)} alim adayi) ==="
        )

    def check_positions_only(self):
        """Lightweight 15-minute pass: only manage already-open positions.

        Exits in a couple of seconds when there is nothing open; otherwise fetches
        only the open symbols' candles and applies the profit-protection rules.
        """
        pm = self.bot.portfolio
        open_positions = []
        for mkt in ("CRYPTO", "FUTURES", "BIST"):
            for p in pm.get_open_positions(mkt):
                open_positions.append((mkt, p))
        if not open_positions:
            log.info("Açık pozisyon yok - hızlı kontrol çıkış (işlem yok).")
            return
        log.info(f"Açık pozisyon kontrolü başladı: {len(open_positions)} pozisyon")
        for market, pos in open_positions:
            try:
                if market == "BIST":
                    if not self.is_market_open("BIST"):
                        continue
                    df = self.bot.data_feed.fetch_bist_data(pos.symbol)
                elif market == "FUTURES":
                    df = self.bot.data_feed._fetch_futures_ohlcv(pos.symbol, limit=250)
                else:
                    batch = self.bot.data_feed.fetch_crypto_batch([pos.symbol], limit=250)
                    df = batch.get(pos.symbol) if batch else None
                    if df is None or df.empty:
                        df = self.bot.data_feed.fetch_crypto_data(pos.symbol, limit=250)
                if df is None or len(df) < 3:
                    continue
                df = df.iloc[:-1]
                df = calculate_all_indicators(df, self.bot.salma_params, self.bot.trf_params)
                latest = df.iloc[-1]
                current_price = float(latest["close"])
                signal_exit = self._strategy_signal_exit(market, pos.symbol, pos)
                exit_triggered, exit_reason = self.evaluate_exit(
                    market, pos, current_price, latest,
                    signal_exit_reason=signal_exit)
                if exit_triggered:
                    trade, gap_note = self._exit_with_gap_check(
                        market, pos, current_price, exit_reason)
                    if trade:
                        self.send_tg(
                            f"🏷️ <b>{getattr(pos, 'strategy_name', 'SALMA-TRF-1H')}</b>\n"
                            f"🔴 <b>SATIŞ [{market}] {pos.symbol}</b>\n"
                            f"Fiyat: {fmt_price(current_price)}\n"
                            f"Sebep: {trade.exit_reason or exit_reason}\n"
                            f"K/Z: {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)"
                            f"{gap_note}"
                        )
            except Exception as e:
                log.debug(f"{pos.symbol} pozisyon kontrol hatası: {e}")
                continue
        self._update_circuit_breaker_state()

    def run_forever(self):
        threading.Thread(target=self.telegram_listener, daemon=True).start()
        self.send_tg("🚀 <b>SALMA + TRF Canlı Bot Başlatıldı!</b>\nTüm BIST (maks 3) ve tüm Binance USDT (maks 10) taranıyor.\nYeni: Sinyal skorlaması, ATR stop, trailing stop, hafta sonu koruması.")
        while True:
            self.scan_once()
            now = datetime.now()
            wait_sec = (60 - now.minute) * 60 - now.second + 15
            log.info(f"Sonraki saat başı taramasına {wait_sec} saniye bekleniyor...")
            time.sleep(max(60, wait_sec))

    def telegram_listener(self):
        if not self.token:
            log.warning("Telegram token tanimli degil, komut dinleyici pasif.")
            return
        log.info("Telegram komut dinleyici aktif (/durum, /pozisyonlar, /tara)")
        while True:
            try:
                url = f"https://api.telegram.org/bot{self.token}/getUpdates?offset={self.last_update_id + 1}&timeout=20"
                res = json.loads(urllib.request.urlopen(url, timeout=25).read().decode("utf-8"))
                for upd in res.get("result", []):
                    self.last_update_id = upd["update_id"]
                    msg = upd.get("message", {})
                    txt = (msg.get("text") or "").strip().lower()
                    cid = str(msg.get("chat", {}).get("id", ""))
                    if not self.chat_id and cid:
                        self.chat_id = cid
                        self.cfg["telegram"]["fallback_chat_id"] = cid
                        json.dump(self.cfg, open("config.json", "w", encoding="utf-8"), indent=4)
                    if txt == "/durum":
                        self.send_tg(self.build_status_text())
                    elif txt == "/pozisyonlar":
                        self.send_tg(self.build_positions_text())
                    elif txt == "/tara":
                        self.send_tg("Manuel piyasa taraması başlatılıyor...")
                        threading.Thread(target=self.scan_once, daemon=True).start()
            except Exception:
                time.sleep(5)


if __name__ == "__main__":
    LiveEngine().run_forever()