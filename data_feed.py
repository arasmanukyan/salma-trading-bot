"""
Data Feed Module
Handles fetching market data from BIST (yfinance) and Crypto (ccxt/Binance Spot).

Crypto uses Binance Spot as the primary public data source. If the host IP is
region-restricted (HTTP 451), it automatically falls back to Binance's public
market-data mirror at https://data-api.binance.vision/api/v3. KuCoin is kept as
a last-resort fallback so that open positions whose pair is not listed on
Binance (e.g. STAY/USDT) keep being tracked for exits.
"""

import yfinance as yf
import ccxt
import pandas as pd
import numpy as np
import concurrent.futures
import threading
import re
import requests
from typing import List, Dict, Optional, Tuple
from datetime import datetime, timedelta
import pytz
import time
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Per-thread HTTP session with keep-alive (reuses TLS connections across symbols).
_http_local = threading.local()


def _get_session() -> "requests.Session":
    s = getattr(_http_local, "session", None)
    if s is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _http_local.session = s
    return s

# Public Binance market-data mirror (works from region-restricted IPs).
DATA_API_VISION = "https://data-api.binance.vision/api/v3"

# Stable-coin / fiat-peg base assets to exclude from the tradable universe.
# Gold-backed tokens (PAXG, XAUT) are deliberately kept.
STABLE_USDT_PAIRS = {
    "USDC/USDT", "FDUSD/USDT", "TUSD/USDT", "USDP/USDT", "DAI/USDT",
    "BUSD/USDT", "EUR/USDT", "AEUR/USDT", "USD1/USDT", "RWUSD/USDT",
    "RLUSD/USDT", "BFUSD/USDT", "U/USDT", "USDE/USDT", "PYUSD/USDT",
}
STABLE_BASES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "EUR", "AEUR",
    "USD1", "RWUSD", "RLUSD", "BFUSD", "USDT", "USDE", "PYUSD", "U",
}

# Leveraged tokens to exclude (e.g. BTCUP/USDT, BTCDOWN/USDT).
LEVERAGED_SUBSTRINGS = ("UP/USDT", "DOWN/USDT", "BULL/USDT", "BEAR/USDT")

# Tokenized stocks / ETFs on Binance. Suffix "B" (e.g. NVDAB, TQQQB, CRCLB) or
# xStock/"ON" names (AAPLX, GOOGLON). We only exclude when the base clearly maps
# to a US equity ticker so real coins (SHIB, ARB, BNB, JUP, ...) stay in.
TOKENIZED_STOCK_EXPLICIT = {
    "AAPLX", "GOOGLX", "TSLAX", "MSFTX", "AMZNX", "METAX", "NFLXX",
    "GOOGLON", "AMZNON", "NVDAON", "METAON", "TSLAON", "QQQON", "SPYON",
    "AAPLON", "MSFTON", "NFLXON", "COINON",
    "TQQQB", "QQQB", "SPYB", "SOXLB", "CRCLB", "NBISB", "NVDAB",
    "ANTB", "SNDKB", "KORUB", "SOXSB", "EWYB", "SNXXB",
}
US_EQUITY_TICKERS = {
    "NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "GOOGL", "META", "NFLX", "AMD",
    "INTC", "COIN", "HOOD", "MSTR", "CRCL", "NBIS", "TQQQ", "QQQ", "SPY",
    "SOXL", "PLTR", "BABA", "DIS", "JPM", "V", "MA", "WMT", "XOM", "AVGO",
    "ORCL", "CRM", "ADBE", "PYPL", "SHOP", "UBER", "LYFT", "SNAP",
    "ARKK", "IWM", "DIA", "VOO", "VTI", "TSM", "BIDU", "NIO", "RIVN", "LCID",
    "ANT", "SNDK", "KORU", "SOXS", "EWY", "SNXX",
}

# Only uppercase ASCII letters/digits are valid bases (excludes e.g. 牛来).
_ASCII_BASE_RE = re.compile(r"^[A-Z0-9]+$")


def is_ascii_symbol(base: str) -> bool:
    return bool(_ASCII_BASE_RE.match((base or "").upper()))


def is_tokenized_stock(base: str) -> bool:
    """True for tokenized equity/ETF tickers, False for normal crypto bases."""
    b = (base or "").upper()
    if b in TOKENIZED_STOCK_EXPLICIT:
        return True
    # Equity-ticker + 'B' suffix (NVDA->NVDAB). SHIB->SHI / ARB->AR are not tickers.
    if len(b) > 1 and b.endswith("B") and b[:-1] in US_EQUITY_TICKERS:
        return True
    return False


def create_binance_exchange(data_vision: bool = False) -> "ccxt.binance":
    """Create a Binance spot exchange (optionally on the public data mirror)."""
    ex = ccxt.binance({
        "enableRateLimit": True,
        "options": {"defaultType": "spot"},
    })
    if data_vision:
        ex.urls["api"]["public"] = DATA_API_VISION
    return ex


def is_binance_region_block(exc: Exception) -> bool:
    """Detect Binance HTTP 451 / regional-restriction errors."""
    msg = str(exc).lower()
    return (
        "451" in msg
        or "restricted location" in msg
        or "service unavailable from a restricted" in msg
    )


def filter_binance_usdt_spot(markets: dict, tickers: dict,
                             min_vol_usdt: float = 0,
                             top_n: int = None) -> List[str]:
    """Filter Binance markets to active spot /USDT pairs.

    When ``top_n`` is given, returns the ``top_n`` pairs with the highest 24h
    quote volume (liquidity), otherwise the pairs sorted alphabetically.
    """
    rows = []
    for sym, m in markets.items():
        if not m.get("active") or not m.get("spot"):
            continue
        if not sym.endswith("/USDT"):
            continue
        if sym in STABLE_USDT_PAIRS:
            continue
        if any(w in sym for w in LEVERAGED_SUBSTRINGS):
            continue
        base = sym.split("/")[0]
        if base.upper() in STABLE_BASES:
            continue
        if len(base) > 3 and base.upper().endswith("USD"):
            continue
        if not is_ascii_symbol(base) or is_tokenized_stock(base):
            continue
        qv = (tickers.get(sym, {}) or {}).get("quoteVolume") or 0
        if qv < min_vol_usdt:
            continue
        rows.append((sym, qv))

    if top_n:
        rows.sort(key=lambda x: x[1], reverse=True)
        return [s for s, _ in rows[:top_n]]
    return sorted(s for s, _ in rows)


class DataFeed:
    """Unified data feed for BIST and Crypto markets."""

    def __init__(self, config: dict):
        self.config = config
        self.timezone = pytz.timezone(config.get('general', {}).get('timezone', 'Europe/Istanbul'))
        self.lookback_days = config.get('general', {}).get('data_lookback_days', 60)
        self.timeframe = config.get('general', {}).get('timeframe', '1h')

        # Binance Spot = primary public data source for crypto
        self.binance = create_binance_exchange(data_vision=False)
        # KuCoin = last-resort fallback for open positions not listed on Binance
        self.kucoin = ccxt.kucoin({
            'enableRateLimit': True,
            'options': {'defaultType': 'spot'},
        })
        self._binance_vision = False

    # ------------------------------------------------------------------ #
    # Binance helpers (with automatic region-block fallback)
    # ------------------------------------------------------------------ #
    def _switch_to_vision(self):
        if not self._binance_vision:
            logger.warning(
                "Binance bolgesel kisitlama (HTTP 451) tespit edildi; "
                "data-api.binance.vision public endpoint'ine geciliyor."
            )
            self.binance.urls["api"]["public"] = DATA_API_VISION
            self._binance_vision = True

    def _binance_retry(self, fn):
        """Run fn(self.binance) and retry once on the data mirror if 451."""
        try:
            return fn(self.binance)
        except Exception as e:
            if is_binance_region_block(e):
                self._switch_to_vision()
                return fn(self.binance)
            raise

    # ------------------------------------------------------------------ #
    # Pure-REST USDT universe (no ccxt / api.binance.com → avoids HTTP 451)
    # ------------------------------------------------------------------ #
    def _binance_exchange_info_rest(self) -> dict:
        r = _get_session().get(f"{DATA_API_VISION}/exchangeInfo", timeout=12)
        r.raise_for_status()
        return r.json()

    def _binance_24hr_rest(self) -> list:
        r = _get_session().get(f"{DATA_API_VISION}/ticker/24hr", timeout=12)
        r.raise_for_status()
        return r.json()

    def _kucoin_all_tickers_rest(self) -> list:
        r = _get_session().get("https://api.kucoin.com/api/v1/market/allTickers", timeout=12)
        r.raise_for_status()
        return (r.json().get("data") or {}).get("ticker") or []

    @staticmethod
    def _is_excluded_usdt(base: str) -> bool:
        """Exclude non-ASCII, stablecoins, leveraged tokens (UP/DOWN/BULL/BEAR) and
        tokenized stocks/ETFs (NVDAB, TQQQB, ANTB, SNDKB, KORUB, ...)."""
        if not is_ascii_symbol(base):
            return True
        b = base.upper()
        # Stablecoins / fiat pegs (USD1, RWUSD, RLUSD, BFUSD, ...). PAXG/XAUT kept.
        if b in STABLE_BASES:
            return True
        if len(b) > 3 and b.endswith("USD"):
            return True
        if len(b) > 3 and (b.endswith("UP") or b.endswith("DOWN")
                           or b.endswith("BULL") or b.endswith("BEAR")):
            return True
        if is_tokenized_stock(base):
            return True
        return False

    def _binance_usdt_symbols_rest(self, top_n: int, min_vol_usdt: float) -> List[str]:
        info = self._binance_exchange_info_rest()
        vol = {}
        for t in self._binance_24hr_rest():
            try:
                vol[t["symbol"]] = float(t.get("quoteVolume") or 0)
            except Exception:
                continue
        rows = []
        for s in info.get("symbols", []):
            if s.get("quoteAsset") != "USDT":
                continue
            if s.get("status") != "TRADING":
                continue
            if s.get("isSpotTradingAllowed") is False:
                continue
            base = s.get("baseAsset", "")
            if not base or self._is_excluded_usdt(base):
                continue
            qv = vol.get(s.get("symbol"), 0)
            if qv < min_vol_usdt:
                continue
            rows.append((f"{base}/USDT", qv))
        rows.sort(key=lambda x: x[1], reverse=True)
        return [sym for sym, _ in rows[:top_n]] if top_n else sorted(s for s, _ in rows)

    def _kucoin_usdt_symbols_rest(self, top_n: int, min_vol_usdt: float) -> List[str]:
        rows = []
        for t in self._kucoin_all_tickers_rest():
            sym = t.get("symbol", "")
            if not sym.endswith("-USDT"):
                continue
            base = sym[:-5]
            if self._is_excluded_usdt(base):
                continue
            try:
                qv = float(t.get("volValue") or 0)
            except Exception:
                qv = 0
            if qv < min_vol_usdt:
                continue
            rows.append((f"{base}/USDT", qv))
        rows.sort(key=lambda x: x[1], reverse=True)
        return [sym for sym, _ in rows[:top_n]] if top_n else sorted(s for s, _ in rows)

    def fetch_binance_usdt_symbols(self, min_vol_usdt: float = 0,
                                   top_n: int = None) -> List[str]:
        """Most liquid active /USDT Spot pairs via Binance's public data mirror.

        Pure REST (exchangeInfo + ticker/24hr) — deliberately does NOT use ccxt or
        api.binance.com, so it works from HTTP-451-restricted IPs (GitHub Actions
        US runners). Falls back to KuCoin's allTickers if Binance fails.
        """
        n = top_n or 60
        try:
            syms = self._binance_usdt_symbols_rest(n, min_vol_usdt)
            if syms:
                logger.info(f"Binance vision: {len(syms)} USDT paritesi bulundu.")
                return syms
        except Exception as e:
            logger.warning(f"Binance vision sembol listesi alinamadi: {e}")
        try:
            syms = self._kucoin_usdt_symbols_rest(n, min_vol_usdt)
            if syms:
                logger.info(f"KuCoin fallback: {len(syms)} USDT paritesi bulundu.")
                return syms
        except Exception as e:
            logger.error(f"KuCoin sembol fallback de basarisiz: {e}")
        return []

    # ------------------------------------------------------------------ #
    # Lookback
    # ------------------------------------------------------------------ #
    def _get_lookback_start(self) -> datetime:
        """Calculate start date for data fetching."""
        end = datetime.now(self.timezone)
        start = end - timedelta(days=self.lookback_days)
        return start

    # ------------------------------------------------------------------ #
    # BIST
    # ------------------------------------------------------------------ #
    def fetch_bist_data(self, symbol: str) -> pd.DataFrame:
        """
        Fetch BIST data from Yahoo Finance.

        Parameters:
        - symbol: BIST symbol with .IS suffix (e.g., "THYAO.IS")

        Returns:
        - DataFrame with OHLCV data
        """
        try:
            start = self._get_lookback_start()
            end = datetime.now(self.timezone)

            # Yahoo Finance expects UTC
            start_utc = start.astimezone(pytz.UTC)
            end_utc = end.astimezone(pytz.UTC)

            logger.info(f"Fetching BIST data for {symbol} from {start_utc} to {end_utc}")

            ticker = yf.Ticker(symbol)
            data = ticker.history(
                start=start_utc,
                end=end_utc,
                interval=self.timeframe,
                auto_adjust=True,
                actions=False
            )

            if data.empty:
                logger.warning(f"No data returned for {symbol}")
                return pd.DataFrame()

            # Standardize column names
            data.columns = [c.lower() for c in data.columns]
            data = data[['open', 'high', 'low', 'close', 'volume']]
            data = data.dropna()

            # Ensure timezone awareness
            if data.index.tz is None:
                data.index = data.index.tz_localize('UTC').tz_convert(self.timezone)
            else:
                data.index = data.index.tz_convert(self.timezone)

            logger.info(f"Fetched {len(data)} candles for {symbol}")
            return data

        except Exception as e:
            logger.error(f"Error fetching BIST data for {symbol}: {e}")
            return pd.DataFrame()

    # ------------------------------------------------------------------ #
    # Crypto
    # ------------------------------------------------------------------ #
    def _ohlcv_to_df(self, all_ohlcv, timezone) -> pd.DataFrame:
        if not all_ohlcv:
            return pd.DataFrame()
        df = pd.DataFrame(all_ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms', utc=True)
        df = df.set_index('timestamp')
        df = df.tz_convert(timezone)
        # Remove duplicates and sort
        df = df[~df.index.duplicated(keep='last')].sort_index()
        return df

    def _fetch_ohlcv(self, exchange, symbol: str, limit: int = None) -> pd.DataFrame:
        """Fetch OHLCV from a ccxt exchange.

        - If ``limit`` is given: a single light request returns the most recent
          ``limit`` candles (used by the hourly scan for fast indicator calc).
        - Otherwise: the full lookback window is paged in (backtest/analyze).
        """
        tf_map = {'1h': '1h', '4h': '4h', '1d': '1d', '15m': '15m', '5m': '5m'}
        ccxt_tf = tf_map.get(self.timeframe, '1h')

        # Light path — most recent N candles only
        if limit:
            ohlcv = exchange.fetch_ohlcv(symbol, ccxt_tf, limit=int(limit))
            return self._ohlcv_to_df(ohlcv, self.timezone)

        # Full history path
        since = int((datetime.now(self.timezone) - timedelta(days=self.lookback_days)).timestamp() * 1000)

        all_ohlcv = []
        page = 1000  # Binance max limit per request

        while True:
            ohlcv = exchange.fetch_ohlcv(symbol, ccxt_tf, since=since, limit=page)
            if not ohlcv:
                break

            all_ohlcv.extend(ohlcv)
            since = ohlcv[-1][0] + 1

            # Rate limiting
            time.sleep(exchange.rateLimit / 1000)

            # Break if we got less than limit (end of data)
            if len(ohlcv) < page:
                break

        return self._ohlcv_to_df(all_ohlcv, self.timezone)

    def _fetch_binance_ohlcv(self, symbol: str, limit: int = None) -> pd.DataFrame:
        return self._binance_retry(lambda ex: self._fetch_ohlcv(ex, symbol, limit))

    def fetch_crypto_data(self, symbol: str, limit: int = None) -> pd.DataFrame:
        """
        Fetch Crypto OHLCV — Binance Spot primary, KuCoin fallback.

        ``limit`` (optional): fetch only the most recent N candles in a single
        light request (fast scan). Without it, the full lookback window is used.

        The KuCoin fallback keeps tracking open positions whose pair is not
        listed on Binance (e.g. STAY/USDT). New-buy screening still uses only
        the Binance universe via fetch_binance_usdt_symbols().

        Parameters:
        - symbol: Trading pair (e.g., "BTC/USDT")

        Returns:
        - DataFrame with OHLCV data
        """
        logger.info(f"Fetching Crypto data for {symbol} (Binance primary)")

        try:
            df = self._fetch_binance_ohlcv(symbol, limit)
            if df is not None and not df.empty:
                logger.info(f"Fetched {len(df)} candles for {symbol} (Binance)")
                return df
        except Exception as e:
            logger.warning(f"Binance verisi alinamadi ({symbol}): {e}; KuCoin fallback denenecek.")

        # Fallback: KuCoin (symbols not listed on Binance, e.g. STAY/USDT)
        try:
            df = self._fetch_ohlcv(self.kucoin, symbol, limit)
            if df is not None and not df.empty:
                logger.info(f"Fetched {len(df)} candles for {symbol} (KuCoin fallback)")
                return df
        except Exception as e:
            logger.error(f"KuCoin fallback de basarisiz ({symbol}): {e}")

        logger.warning(f"No crypto data returned for {symbol}")
        return pd.DataFrame()

    # ------------------------------------------------------------------ #
    # Fast concurrent batch fetch (light REST) for the hourly scan
    # ------------------------------------------------------------------ #
    def _binance_klines_rest(self, symbol: str, limit: int) -> pd.DataFrame:
        """Fetch the most recent `limit` klines from the Binance public mirror."""
        try:
            r = _get_session().get(
                f"{DATA_API_VISION}/klines",
                params={"symbol": symbol.replace("/", ""),
                        "interval": self.timeframe, "limit": int(limit)},
                timeout=8,
            )
            if r.ok:
                data = r.json()
                if isinstance(data, list) and data:
                    ohlcv = [[int(k[0]), float(k[1]), float(k[2]), float(k[3]),
                              float(k[4]), float(k[5])] for k in data]
                    return self._ohlcv_to_df(ohlcv, self.timezone)
        except Exception:
            pass
        return pd.DataFrame()

    def _kucoin_klines_rest(self, symbol: str, limit: int) -> pd.DataFrame:
        """KuCoin public candles fallback (newest-first response, normalised)."""
        try:
            tf_map = {'1h': '1hour', '4h': '4hour', '1d': '1day',
                      '15m': '15min', '5m': '5min'}
            r = _get_session().get(
                "https://api.kucoin.com/api/v1/market/candles",
                params={"type": tf_map.get(self.timeframe, '1hour'),
                        "symbol": symbol.replace("/", "-")},
                timeout=8,
            )
            if r.ok:
                data = (r.json().get("data") or [])
                if data:
                    rows = []
                    for k in data[:int(limit)]:
                        # KuCoin: [time, open, close, high, low, volume, turnover]
                        rows.append([int(float(k[0])) * 1000,
                                     float(k[1]), float(k[3]), float(k[4]),
                                     float(k[2]), float(k[5])])
                    rows.sort(key=lambda x: x[0])
                    return self._ohlcv_to_df(rows, self.timezone)
        except Exception:
            pass
        return pd.DataFrame()

    def fetch_for_timeframe(self, market: str, symbol: str, timeframe: str,
                            limit: int = None) -> pd.DataFrame:
        """Fetch candles on an arbitrary timeframe for the strategy engine.

        ``DataFeed`` keeps a single active timeframe for the hourly scan, so
        this swaps it for the duration of one request (under a lock) and then
        restores it. Signals always use Heikin Ashi downstream; the real OHLC
        returned here is what execution and stop levels use.
        """
        lock = getattr(self, "_tf_lock", None)
        if lock is None:
            self._tf_lock = threading.Lock()
            lock = self._tf_lock

        mkt = str(market or "").upper()
        tf = str(timeframe or self.timeframe)
        with lock:
            prev_tf = self.timeframe
            prev_lookback = self.lookback_days
            self.timeframe = tf
            if mkt == "BIST" and tf == "1d":
                self.lookback_days = max(prev_lookback, 500)
            elif mkt == "BIST" and tf in ("5m", "15m"):
                self.lookback_days = min(prev_lookback, 30)
            try:
                if mkt == "BIST":
                    return self.fetch_bist_data(symbol)
                if mkt == "FUTURES":
                    return self._fetch_futures_ohlcv(symbol, limit or 300)
                return self.fetch_crypto_data(symbol, limit=limit or 300)
            finally:
                self.timeframe = prev_tf
                self.lookback_days = prev_lookback

    def fetch_crypto_batch(self, symbols: List[str], limit: int = 250,
                           max_workers: int = 20) -> Dict[str, pd.DataFrame]:
        """Concurrently fetch the most recent `limit` candles for many symbols.

        Uses light REST (Binance mirror primary, KuCoin fallback). This keeps the
        hourly scan fast (no ccxt paging, no 60-day history).
        """
        def work(sym: str):
            df = self._binance_klines_rest(sym, limit)
            if df is None or df.empty:
                df = self._kucoin_klines_rest(sym, limit)
            return sym, df

        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for sym, df in pool.map(work, symbols):
                if df is not None and not df.empty:
                    results[sym] = df
        return results

    # ------------------------------------------------------------------ #
    # Binance USDⓈ-M Futures (perpetual) universe / candles
    # ------------------------------------------------------------------ #
    def _binanceusdm_exchange(self):
        if not hasattr(self, "_usdm_exchange"):
            self._usdm_exchange = ccxt.binanceusdm({
                "enableRateLimit": True,
                "options": {"defaultType": "future"},
            })
        return self._usdm_exchange

    def fetch_futures_symbols(self, top_n: int = 20, min_vol_usdt: float = 0) -> List[str]:
        """Most liquid USDT-M perpetual pairs (stablecoins excluded)."""
        rows = []
        try:
            r = _get_session().get("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=10)
            info = r.json() if r.ok else {}
            vol = {}
            r2 = _get_session().get("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=10)
            if r2.ok:
                for t in r2.json():
                    try:
                        vol[t["symbol"]] = float(t.get("quoteVolume") or 0)
                    except Exception:
                        continue
            for s in info.get("symbols", []):
                if s.get("quoteAsset") != "USDT":
                    continue
                if s.get("contractType") != "PERPETUAL":
                    continue
                if s.get("status") != "TRADING":
                    continue
                base = s.get("baseAsset", "")
                if not base or self._is_excluded_usdt(base):
                    continue
                qv = vol.get(s.get("symbol"), 0)
                if qv < min_vol_usdt:
                    continue
                rows.append((f"{base}/USDT", qv))
        except Exception as e:
            logger.warning(f"Futures universe REST hatasi: {e}")

        if not rows:
            # Fallback: ccxt.binanceusdm market list sorted alphabetically.
            try:
                ex = self._binanceusdm_exchange()
                markets = ex.load_markets()
                for sym, m in markets.items():
                    if (m.get("quote") == "USDT" and m.get("swap") and m.get("linear")
                            and m.get("active")):
                        base = m.get("base", "")
                        if base and not self._is_excluded_usdt(base):
                            rows.append((sym, 0))
            except Exception as e:
                logger.warning(f"Futures ccxt universe hatasi: {e}")

        if not rows:
            # Second fallback: Bybit linear perpetual instruments.
            try:
                bybit_syms = self._bybit_futures_symbols(top_n)
                rows = [(sym, top_n - i) for i, sym in enumerate(bybit_syms)]
                if rows:
                    logger.warning("Futures evreni Bybit listesinden alindi.")
            except Exception as e:
                logger.warning(f"Futures Bybit universe hatasi: {e}")

        if not rows:
            # Last resort: Binance Spot universe (data fallback also uses spot candles).
            try:
                spot_syms = self.fetch_binance_usdt_symbols(min_vol_usdt, top_n)
                rows = [(sym, top_n - i) for i, sym in enumerate(spot_syms)]
                if rows:
                    logger.warning("Futures evreni Binance Spot listesinden alindi (fallback).")
            except Exception as e:
                logger.warning(f"Futures spot universe fallback hatasi: {e}")

        rows.sort(key=lambda x: x[1], reverse=True)
        return [sym for sym, _ in rows[:top_n]]

    def _bybit_futures_klines(self, symbol: str, limit: int = 250) -> pd.DataFrame:
        """Bybit linear-perpetual public klines (fallback for blocked Binance)."""
        try:
            interval = {"5m": "5", "15m": "15", "1h": "60",
                        "4h": "240", "1d": "D"}.get(self.timeframe, "60")
            r = _get_session().get(
                "https://api.bybit.com/v5/market/kline",
                params={"category": "linear", "symbol": symbol.replace("/", ""),
                        "interval": interval, "limit": int(limit)},
                timeout=10,
            )
            if r.ok:
                rows = (r.json().get("result") or {}).get("list") or []
                ohlcv = [[int(x[0]), float(x[1]), float(x[2]), float(x[3]),
                          float(x[4]), float(x[5])] for x in reversed(rows)]
                if ohlcv:
                    return self._ohlcv_to_df(ohlcv, self.timezone)
        except Exception as e:
            logger.debug(f"Bybit futures kline hatasi ({symbol}): {e}")
        return pd.DataFrame()

    def _okx_futures_klines(self, symbol: str, limit: int = 250) -> pd.DataFrame:
        """OKX USDT swap public candles (second fallback)."""
        try:
            base, quote = symbol.split("/")
            inst = f"{base}-{quote}-SWAP"
            bar = {"5m": "5m", "15m": "15m", "1h": "1H",
                   "4h": "4H", "1d": "1D"}.get(self.timeframe, "1H")
            r = _get_session().get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": inst, "bar": bar, "limit": int(limit)},
                timeout=10,
            )
            if r.ok:
                rows = (r.json() or {}).get("data") or []
                ohlcv = [[int(x[0]), float(x[1]), float(x[2]), float(x[3]),
                          float(x[4]), float(x[5])] for x in reversed(rows)]
                if ohlcv:
                    return self._ohlcv_to_df(ohlcv, self.timezone)
        except Exception as e:
            logger.debug(f"OKX futures kline hatasi ({symbol}): {e}")
        return pd.DataFrame()

    def _bybit_futures_symbols(self, top_n: int) -> List[str]:
        """Bybit linear USDT perpetual universe sorted by 24h turnover."""
        rows = []
        try:
            r = _get_session().get(
                "https://api.bybit.com/v5/market/instruments-info",
                params={"category": "linear"}, timeout=10)
            info = (r.json().get("result") or {}).get("list") or [] if r.ok else []
            vol = {}
            r2 = _get_session().get("https://api.bybit.com/v5/market/tickers",
                                    params={"category": "linear"}, timeout=10)
            if r2.ok:
                for t in (r2.json().get("result") or {}).get("list") or []:
                    try:
                        vol[t["symbol"]] = float(t.get("turnover24h") or 0)
                    except Exception:
                        continue
            for s in info:
                if s.get("quoteCoin") != "USDT":
                    continue
                if s.get("status") != "Trading":
                    continue
                base = s.get("baseCoin", "")
                if not base or self._is_excluded_usdt(base):
                    continue
                rows.append((f"{base}/USDT", vol.get(s.get("symbol"), 0)))
        except Exception as e:
            logger.debug(f"Bybit futures universe hatasi: {e}")
        rows.sort(key=lambda x: x[1], reverse=True)
        return [sym for sym, _ in rows[:top_n]]

    def _fetch_futures_ohlcv(self, symbol: str, limit: int = 250) -> pd.DataFrame:
        """OHLCV via ccxt.binanceusdm with spot -> Bybit -> OKX fallbacks."""
        # 1) Binance USDⓈ-M via ccxt
        try:
            ex = self._binanceusdm_exchange()
            ohlcv = ex.fetch_ohlcv(symbol, timeframe=self.timeframe, limit=int(limit))
            if ohlcv:
                return self._ohlcv_to_df(ohlcv, self.timezone)
        except Exception as e:
            logger.debug(f"binanceusdm OHLCV hatasi ({symbol}): {e}")

        # 2) Binance Spot mirror (works on region-restricted IPs)
        try:
            df = self._binance_klines_rest(symbol, limit)
            if df is not None and not df.empty:
                logger.info(f"Futures verisi {symbol} icin Binance Spot yedeginden alindi.")
                return df
        except Exception:
            pass

        # 3) Bybit linear perpetual
        try:
            df = self._bybit_futures_klines(symbol, limit)
            if df is not None and not df.empty:
                logger.info(f"Futures verisi {symbol} icin Bybit yedeginden alindi.")
                return df
        except Exception:
            pass

        # 4) OKX USDT swap
        try:
            df = self._okx_futures_klines(symbol, limit)
            if df is not None and not df.empty:
                logger.info(f"Futures verisi {symbol} icin OKX yedeginden alindi.")
                return df
        except Exception:
            pass

        return pd.DataFrame()

    def fetch_futures_batch(self, symbols: List[str], limit: int = 250,
                            max_workers: int = 6) -> Dict[str, pd.DataFrame]:
        """Concurrent futures candle fetch (ccxt.binanceusdm)."""
        def work(sym: str):
            return sym, self._fetch_futures_ohlcv(sym, limit)

        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for sym, df in pool.map(work, symbols):
                if df is not None and not df.empty:
                    results[sym] = df
        return results

    # ------------------------------------------------------------------ #
    # Generic dispatch / latest price
    # ------------------------------------------------------------------ #
    def fetch_market_data(self, market: str, symbol: str) -> pd.DataFrame:
        """
        Fetch data for a given market and symbol.

        Parameters:
        - market: 'BIST' or 'CRYPTO'
        - symbol: Trading symbol

        Returns:
        - DataFrame with OHLCV data
        """
        if market.upper() == 'BIST':
            return self.fetch_bist_data(symbol)
        elif market.upper() == 'CRYPTO':
            return self.fetch_crypto_data(symbol)
        else:
            logger.error(f"Unknown market: {market}")
            return pd.DataFrame()

    def fetch_all_symbols(self, market: str) -> Dict[str, pd.DataFrame]:
        """
        Fetch data for all configured symbols in a market.

        Parameters:
        - market: 'BIST' or 'CRYPTO'

        Returns:
        - Dictionary of symbol -> DataFrame
        """
        symbols = self.config.get('markets', {}).get(market.upper(), {}).get('symbols', [])
        results = {}

        for symbol in symbols:
            logger.info(f"Fetching {market} data for {symbol}...")
            df = self.fetch_market_data(market, symbol)
            if not df.empty:
                results[symbol] = df
            time.sleep(0.5)  # Be nice to APIs

        return results

    def get_crypto_latest_price(self, symbol: str) -> Optional[float]:
        """Latest crypto price — Binance primary, KuCoin fallback."""
        try:
            ticker = self._binance_retry(lambda ex: ex.fetch_ticker(symbol))
            if ticker and ticker.get('last'):
                return float(ticker['last'])
        except Exception as e:
            logger.warning(f"Binance ticker alinamadi ({symbol}): {e}; KuCoin fallback.")
        try:
            ticker = self.kucoin.fetch_ticker(symbol)
            return float(ticker['last'])
        except Exception as e:
            logger.error(f"Error getting latest crypto price for {symbol}: {e}")
        return None

    def get_latest_price(self, market: str, symbol: str) -> Optional[float]:
        """Get the latest price for a symbol."""
        try:
            if market.upper() == 'BIST':
                ticker = yf.Ticker(symbol)
                data = ticker.history(period='1d', interval='1m')
                if not data.empty:
                    return float(data['Close'].iloc[-1])
            elif market.upper() == 'CRYPTO':
                return self.get_crypto_latest_price(symbol)
        except Exception as e:
            logger.error(f"Error getting latest price for {symbol}: {e}")
        return None


if __name__ == "__main__":
    # Test data feed
    import json

    with open('config.json', 'r') as f:
        config = json.load(f)

    feed = DataFeed(config)

    # Test BIST
    print("Testing BIST data fetch...")
    bist_data = feed.fetch_bist_data("THYAO.IS")
    print(f"THYAO.IS: {len(bist_data)} candles")
    if not bist_data.empty:
        print(bist_data.tail(3))

    # Test Crypto
    print("\nTesting Crypto data fetch (Binance)...")
    crypto_data = feed.fetch_crypto_data("BTC/USDT")
    print(f"BTC/USDT: {len(crypto_data)} candles")
    if not crypto_data.empty:
        print(crypto_data.tail(3))
