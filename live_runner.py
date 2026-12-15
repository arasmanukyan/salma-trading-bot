import os, time, threading, logging, json, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
import ccxt, yfinance as yf, pandas as pd
from bot import TradingBot
from indicators import calculate_all_indicators
from formatting import fmt_price
from exit_rules import evaluate_position_exit, detect_stop_slippage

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

    def is_market_open(self, market: str) -> bool:
        """Check if market is open for trading (weekend protection for BIST)"""
        now = datetime.now(timezone(timedelta(hours=3)))  # Istanbul time
        weekday = now.weekday()  # 0=Monday, 6=Sunday

        market_cfg = self.markets_cfg.get(market, {})
        trading_days = market_cfg.get("trading_hours", {}).get("days", [0,1,2,3,4])

        return weekday in trading_days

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

    def passes_score(self, score) -> bool:
        """Single gate for the minimum entry score (config min_signal_score)."""
        try:
            return float(score or 0) >= float(self.min_signal_score)
        except (TypeError, ValueError):
            return False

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
        if not (1 <= salma_green_age <= 3):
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

    def calculate_position_size(self, market: str, price: float) -> float:
        """Dynamic slice = current total portfolio value / max_positions.

        Delegates to PortfolioManager so sizing and can_open_position() stay in
        sync (no cross-check rejection). BIST -> whole shares, CRYPTO -> 6 dp.
        """
        return self.bot.portfolio.calculate_position_size(market, price)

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

    def evaluate_exit(self, market: str, pos, current_price: float, latest) -> tuple:
        """Profit-protection exits shared with the dashboard 15s loop.

        Order: Kâr Yakala switch -> take profit -> breakeven lock ->
        breakeven stop -> stop loss -> signal exit (only if not locked).
        Returns (exit_triggered: bool, reason: str).
        """
        pm = self.bot.portfolio
        qty = float(pos.quantity)
        entry = float(pos.entry_price)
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
            risk_rules=self.strategy_cfg.get("risk_rules", {}),
            direction=getattr(pos, "side", "LONG") or "LONG",
            leverage=getattr(pos, "leverage", 1) or 1,
            margin_usd=getattr(pos, "margin_usd", 0.0) or 0.0,
            highest_price=highest,
        )

        # Persist a fresh breakeven lock before anything else.
        if res["lock_breakeven"]:
            be_stop = res["breakeven_stop"]
            pm.update_position_breakeven(market, pos.symbol, 1, be_stop)
            pos.breakeven_locked = 1
            pos.stop_loss = be_stop
            log.info(f"[{market}] {pos.symbol} breakeven kilitlendi: stop={be_stop:.8g}")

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
                self.strategy_cfg.get("risk_rules", {}),
            )
            if is_gap:
                reason = f"STOP_LOSS | GAP: -%{actual:.2f}"
                extra = (f"\n⚠️ Uyarı: Hedef stop (-%{target:.2f}) "
                         f"ani hareketle aşıldı (-%{actual:.2f})")
        trade = self.bot.portfolio.execute_sell(market, pos.symbol, price,
                                                exit_reason=reason, notify=False)
        return trade, extra

    def check_stop_loss_and_signals(self, market: str, symbol: str, df: pd.DataFrame):
        pm = self.bot.portfolio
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
            exit_triggered, exit_reason = self.evaluate_exit(market, pos, current_price, latest)
            if exit_triggered:
                trade, gap_note = self._exit_with_gap_check(
                    market, pos, current_price, exit_reason)
                if trade:
                    self.send_tg(
                        f"🔴 <b>SATIŞ [{market}] {symbol}</b>\n"
                        f"Fiyat: {fmt_price(current_price)}\n"
                        f"Sebep: {trade.exit_reason or exit_reason}\n"
                        f"K/Z: {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)"
                        f"{gap_note}"
                    )
            return

        # --- CHECK NEW ENTRY ---
        if market.upper() == "FUTURES":
            sig = self.check_futures_signal(latest, prev, df)
            if not sig:
                return
            side, fscore = sig
            self.entry_signal_syms.add(symbol)
            self.watch_rows[-1]["side"] = side
            if not self.passes_score(fscore):
                log.debug(f"{symbol}: skor {fscore}/100 < esik {self.min_signal_score}, "
                          "futures giris yok")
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
            })
            return

        # Weekend protection for BIST
        if market == "BIST" and not self.is_market_open("BIST"):
            return

        # Evaluate the 3-rule entry signal. The raw signal is recorded for the
        # radar, but a live order additionally needs score >= min_signal_score.
        signal_triggered, signal_type = self.check_entry_signal(latest, prev, df)
        if not signal_triggered:
            return
        self.entry_signal_syms.add(symbol)

        # Weak/neutral scores never become a live order (threshold from config).
        if not self.passes_score(score):
            log.debug(f"{symbol}: skor {score}/100 < esik {self.min_signal_score}, "
                      f"{market} giris yok")
            return

        # Position slots / affordability only affect execution, not radar detection
        open_cnt = len(pm.get_open_positions(market))
        max_pos = self.markets_cfg.get(market, {}).get("max_positions", 3)
        if open_cnt >= max_pos:
            return

        qty = self.calculate_position_size(market, current_price)
        if qty <= 0:
            return

        can_trade, reason = pm.can_open_position(market, symbol, current_price, qty)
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
            "atr": atr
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
        log.info("=== TAM PYASA TARAMASI BAŞLADI ===")

        # 1. CRYPTO (7/24) — Binance Spot evreni (hacme göre en likit 100 parite)
        pm = self.bot.portfolio
        scanned = set()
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
            log.info("BIST: Hafta sonu - tarama atlandı (sadece Kripto 7/24)")

        # Rank candidates by score and execute top ones
        self.candidates.sort(key=lambda x: x["score"], reverse=True)

        log.info(f"Toplam {len(self.candidates)} aday bulundu, skorlara göre sıralanıyor "
                 f"(alim esigi: {self.min_signal_score}/100)...")
        for c in self.candidates[:10]:
            log.info(f"  {c['symbol']}: Skor={c['score']} | Tip={c['signal_type']} | RSI={c['rsi']:.1f} | RVOL={c['rvol']:.2f} | TrendYaş={c['trend_age']} | ATR={c['atr']:.4f}")

        # Execute buys for top candidates up to available slots per market.
        # The score threshold is re-checked here as a final guard, so a weak
        # candidate can never reach the broker even if added elsewhere.
        for market in ["CRYPTO", "FUTURES", "BIST"]:
            market_candidates = [
                c for c in self.candidates
                if c["market"] == market and self.passes_score(c.get("score"))
            ]
            open_cnt = len(self.bot.portfolio.get_open_positions(market))
            max_pos = self.markets_cfg.get(market, {}).get("max_positions", 3)
            available_slots = max_pos - open_cnt

            for c in market_candidates[:available_slots]:
                if market == "FUTURES":
                    trade = self.bot.portfolio.execute_futures_open(
                        c["symbol"], c["price"], c["qty"],
                        c["direction"], c["leverage"], c["margin_usd"],
                        notify=False,   # this runner sends the single message below
                    )
                else:
                    trade = self.bot.portfolio.execute_buy(
                        market, c["symbol"], c["price"], c["qty"],
                        notify=False,   # this runner sends the single message below
                    )
                if trade:
                    if market == "FUTURES":
                        self.send_tg(
                            f"🟢 <b>FUTURES {c['direction']} [{c['symbol']}]</b>\n"
                            f"Fiyat: {fmt_price(c['price'])} | Adet: {c['qty']}\n"
                            f"Teminat: {c['margin_usd']:.2f} $ | Kaldıraç: {c['leverage']}x\n"
                            f"Sinyal: {c['signal_type']} | Skor: {c['score']}/100\n"
                            f"Kalan Kasa: {self.bot.portfolio.get_balance(market):,.2f}"
                        )
                    else:
                        self.send_tg(
                            f"🟢 <b>ALIM [{market}] {c['symbol']}</b>\n"
                            f"Fiyat: {fmt_price(c['price'])} | Adet: {c['qty']}\n"
                            f"Sinyal: {c['signal_type']} | Skor: {c['score']}/100\n"
                            f"RSI: {c['rsi']:.1f} | RVOL: {c['rvol']:.2f} | TrendYaş: {c['trend_age']}\n"
                            f"Kalan Kasa: {self.bot.portfolio.get_balance(market):,.2f}"
                        )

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
                exit_triggered, exit_reason = self.evaluate_exit(market, pos, current_price, latest)
                if exit_triggered:
                    trade, gap_note = self._exit_with_gap_check(
                        market, pos, current_price, exit_reason)
                    if trade:
                        self.send_tg(
                            f"🔴 <b>SATIŞ [{market}] {pos.symbol}</b>\n"
                            f"Fiyat: {fmt_price(current_price)}\n"
                            f"Sebep: {trade.exit_reason or exit_reason}\n"
                            f"K/Z: {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)"
                            f"{gap_note}"
                        )
            except Exception as e:
                log.debug(f"{pos.symbol} pozisyon kontrol hatası: {e}")
                continue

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