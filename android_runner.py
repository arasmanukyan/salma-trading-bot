import re
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Android 9 / Termux 7-24 calistirici (SALMA + Twin Range Filter).

Telefon uzerinde kesintisiz calisir:
  * Her 15 saniyede bir acik pozisyonlari canli fiyatla kontrol eder:
      SPOT     -> SL -%2.80 | +%1.20 sonrasi zirveden %0.45 izleyen stop
      FUTURES  -> TP +%1.20 | SL -%1.50 (-%4.50 marj, 3x) | BE +%0.70 -> stop +/-%0.25
      BIST     -> TP +%2.00 | SL -%5.00 | BE +%1.00 -> stop +%0.25
    (Esikler config.json -> strategy.risk_rules'tan okunur, kodda sabit degildir.)
  * Saat basinda (dakika 02) tam tarama yapar; yalnizca skoru esigi (varsayilan
    65/100) gecen adaylara yeni alim yapar.
  * Islem acildiginda / kapandiginda / bakiye degistiginde trading_bot.db'yi
    GitHub'a gonderir:
        git add trading_bot.db && git commit -m "Bot: Android 7/24 guncelleme" && git push

Kurulum (Termux):
    pkg update && pkg upgrade -y
    pkg install -y python git clang libxml2 libxslt rust binutils
    pkg install -y python-numpy python-pandas   # derleme derdi olmadan
    termux-wake-lock                            # isletim sistemi uyutmasin
    cd ~/salma-trading-bot
    pip install -r requirements.txt
    python android_runner.py                    # 7/24 baslat

Arka planda tutmak:
    nohup python android_runner.py > runner.log 2>&1 &
    # veya: tmux new -s bot 'python android_runner.py'

Kullanim:
    python android_runner.py             # 7/24 calis
    python android_runner.py --once      # tek tur pozisyon kontrolu (test)
    python android_runner.py --scan-now  # tek tam tarama (test)
    python android_runner.py --no-push   # hicbir seyi GitHub'a gonderme
    python android_runner.py --check-env # kurulum/kimlik kontrolu
"""

import argparse
import io
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

def _load_persistent_env():
    """Load TELEGRAM_TOKEN / TELEGRAM_CHAT_ID / GITHUB_TOKEN from .env, .bashrc or profile."""
    candidates = [
        os.path.join(BASE_DIR, ".env"),
        os.path.join(os.path.expanduser("~"), ".env"),
        os.path.join(os.path.expanduser("~"), ".bashrc"),
        os.path.join(os.path.expanduser("~"), ".profile"),
    ]
    pat = re.compile(r'^(?:export\s+)?([A-Z0-9_]+)\s*=\s*["\']?([^"\'\r\n#]+)["\']?')
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as ef:
                for line in ef:
                    m = pat.match(line.strip())
                    if m:
                        k, v = m.group(1), m.group(2).strip()
                        if k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORY") and v and not os.environ.get(k):
                            os.environ[k] = v
        except Exception:
            pass
    # Backfill local .env so future restarts always have it even without .bashrc
    if os.environ.get("TELEGRAM_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        dot_env = os.path.join(BASE_DIR, ".env")
        if not os.path.isfile(dot_env):
            try:
                with open(dot_env, "w", encoding="utf-8") as out:
                    for key in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "GITHUB_TOKEN", "GITHUB_REPOSITORY"):
                        if os.environ.get(key):
                            out.write(f"{key}={os.environ[key]}\n")
            except Exception:
                pass

_load_persistent_env()


CHECK_INTERVAL = 3          # saniye - TP/SL/BE kontrol dongusu
SCAN_MINUTE = 2              # her saatin 02. dakikasi (mum kapanisi sonrasi)
SCAN_WINDOW = 5              # :02 - :05 arasi tarama penceresi
PUSH_COOLDOWN = 60           # saniye - ust uste push olmasin
PUSH_RETRY_COOLDOWN = 120    # saniye - basarisiz push sonrasi bekleme
PUSH_MESSAGE = "Bot: Android 7/24 guncelleme"
LOCK_FILE = os.path.join(BASE_DIR, ".android_runner.lock")

TG = timezone(timedelta(hours=3))   # Europe/Istanbul

log = logging.getLogger("ANDROID")


# --------------------------------------------------------------------------
# Loglama
# --------------------------------------------------------------------------
def setup_logging(verbose=False):
    # Termux'ta UTF-8; Windows'ta yonlendirilmis ciktida cokmeyi engeller.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s",
                            datefmt="%d.%m.%Y %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    try:
        fh = RotatingFileHandler(os.path.join(BASE_DIR, "android_runner.log"),
                                 maxBytes=2 * 1024 * 1024, backupCount=3,
                                 encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception as exc:  # disk dolu / izin yok - konsol yeter
        print(f"UYARI: log dosyasi acilamadi ({exc})")


# --------------------------------------------------------------------------
# Tek ornek kilidi
# --------------------------------------------------------------------------
def acquire_lock():
    """Ayni anda iki runner calismasin (cift satis riski)."""
    try:
        if os.path.exists(LOCK_FILE):
            with io.open(LOCK_FILE, "r", encoding="utf-8") as fh:
                old = (fh.read() or "").strip()
            if old and old.isdigit() and int(old) != os.getpid():
                if _pid_alive(int(old)):
                    return False
        with io.open(LOCK_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    except Exception:
        return True  # kilit kurulamadiysa yine de calis


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def release_lock():
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


def keep_awake():
    """Termux'ta ekran kapaliyken islemci uyumasin."""
    for cmd in (["termux-wake-lock"],):
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=False)
            return True
        except Exception:
            continue
    return False


# --------------------------------------------------------------------------
# Hafif canli fiyat (ccxt / pandas yuklemez)
# --------------------------------------------------------------------------
def _http_json(url, timeout=8):
    import requests
    resp = requests.get(url, timeout=timeout,
                        headers={"User-Agent": "salma-android-runner/1.0"})
    if resp.status_code == 451:
        raise RuntimeError("HTTP 451 (bolge kisitlamasi)")
    resp.raise_for_status()
    return resp.json()


def _binance_price(symbol):
    """BTC/USDT -> data-api.binance.vision ticker."""
    pair = symbol.replace("/", "").upper()
    data = _http_json("https://data-api.binance.vision/api/v3/ticker/price"
                      f"?symbol={pair}")
    return float(data["price"])


def _kucoin_price(symbol):
    kc = symbol.replace("/", "-").upper()
    data = _http_json("https://api.kucoin.com/api/v1/market/orderbook/level1"
                      f"?symbol={kc}")
    price = (data.get("data") or {}).get("price")
    return float(price) if price else None


def _futures_price(symbol):
    pair = symbol.replace("/", "").upper()
    try:
        data = _http_json("https://fapi.binance.com/fapi/v1/ticker/price"
                          f"?symbol={pair}", timeout=6)
        return float(data["price"])
    except Exception:
        # Vadeli uc nokta engelliyse spot fiyati temel varlik icin yeterli.
        return _binance_price(symbol)


def _yahoo_price(symbol):
    import urllib.parse
    sym = urllib.parse.quote(symbol)
    data = _http_json(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        "?range=1d&interval=1d", timeout=8)
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return None
    meta = result[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        closes = ((result[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        closes = [c for c in closes if c is not None]
        price = closes[-1] if closes else None
    return float(price) if price else None


def get_live_price(market, symbol):
    """Piyasa bazli canli fiyat; basarisizsa None (pozisyon atlanir)."""
    market = str(market).upper()
    try:
        if market == "BIST":
            return _yahoo_price(symbol)
        if market == "FUTURES":
            return _futures_price(symbol)
        return _binance_price(symbol)
    except Exception as exc:
        log.debug(f"{symbol} fiyat hatasi (birincil): {exc}")
        try:
            return _kucoin_price(symbol)
        except Exception as exc2:
            log.debug(f"{symbol} fiyat hatasi (KuCoin): {exc2}")
            return None


# --------------------------------------------------------------------------
# GitHub senkronizasyonu
# --------------------------------------------------------------------------
def _git(*args, timeout=120):
    proc = subprocess.run(["git"] + list(args), cwd=BASE_DIR,
                          capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def initial_sync():
    """Baslangicta uzak depo ile hizala (git pull --rebase).

    Yerel DB'de commit edilmemis degisiklik varsa pull yapilmaz; aksi halde
    rebase cakismasi telefonun elindeki guncel portfoyu ezebilir.
    """
    code, out, _ = _git("diff", "--name-only", "HEAD")
    dirty = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if "trading_bot.db" in dirty:
        log.warning("Yerel trading_bot.db commit edilmemis; git pull atlandi.")
        return False
    code, out, err = _git("pull", "--rebase", "origin", "main", timeout=180)
    if code == 0:
        log.info("Uzak depo ile hizalandi (git pull --rebase).")
        return True
    _git("rebase", "--abort")
    log.warning(f"git pull basarisiz ({err.splitlines()[-1] if err else code}); "
                "yerel DB ile devam ediliyor.")
    return False


class DbSync:
    """trading_bot.db degistiginde GitHub'a gonderir."""

    def __init__(self, db_path, enabled=True):
        self.db_path = db_path
        self.enabled = enabled
        self.last_push = 0.0
        self.last_fail = 0.0
        self.last_hash = self._hash()

    def _hash(self):
        import hashlib
        try:
            with open(self.db_path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
        except Exception:
            return ""

    def changed(self):
        return self._hash() != self.last_hash

    def push(self, force=False, message=PUSH_MESSAGE):
        if not self.enabled:
            return False
        if not force and not self.changed():
            return False
        now = time.time()
        if not force and now - self.last_push < PUSH_COOLDOWN:
            log.debug("Push soguma suresi; sonraki turda gonderilecek.")
            return False
        if now - self.last_fail < PUSH_RETRY_COOLDOWN:
            return False

        code, out, err = _git("add", "trading_bot.db")
        if code != 0:
            log.warning(f"git add basarisiz: {err or out}")
            self.last_fail = now
            return False

        code, out, err = _git("commit", "-m", message)
        if code != 0:
            if "nothing to commit" in (out + err).lower():
                self.last_hash = self._hash()
                log.debug("DB degismedi, commit gerekmedi.")
                return False
            log.warning(f"git commit basarisiz: {err or out}")
            self.last_fail = now
            return False

        code, out, err = _git("push", "origin", "main")
        if code != 0:
            log.warning(f"git push basarisiz ({err.splitlines()[-1] if err else code}); "
                        "uzak ile yeniden hizalanip tekrar denenecek.")
            if not self._realign_and_push(message):
                self.last_fail = now
                return False

        self.last_push = time.time()
        self.last_hash = self._hash()
        log.info("trading_bot.db GitHub'a gonderildi.")
        return True

    def _realign_and_push(self, message):
        """Uzak dal ilerlemisse: yerel DB'yi koruyup uzak uzerine yeni commit at."""
        code, out, _ = _git("diff", "--name-only", "HEAD")
        dirty = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
        foreign = [f for f in dirty if f.replace("\\", "/") != "trading_bot.db"]
        if foreign:
            log.warning("Baska yerel degisiklikler var (%s); otomatik hizalama "
                        "yapilmadi, veri kaybini onlemek icin duruldu." % ", ".join(foreign))
            return False

        backup = self.db_path + ".pushbak"
        try:
            shutil.copy2(self.db_path, backup)
            code, out, err = _git("fetch", "origin", "main")
            if code != 0:
                log.warning(f"git fetch basarisiz: {err or out}")
                return False
            code, out, err = _git("reset", "--hard", "origin/main")
            if code != 0:
                log.warning(f"git reset basarisiz: {err or out}")
                return False
            shutil.copy2(backup, self.db_path)
            _git("add", "trading_bot.db")
            code, out, err = _git("commit", "-m", message)
            if code != 0:
                log.warning(f"yeniden commit basarisiz: {err or out}")
                return False
            code, out, err = _git("push", "origin", "main")
            if code != 0:
                log.warning(f"yeniden push basarisiz: {err or out}")
                return False
            return True
        except Exception as exc:
            log.warning(f"hizalama hatasi: {exc}")
            return False
        finally:
            try:
                if os.path.exists(backup):
                    os.remove(backup)
            except Exception:
                pass


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
class AndroidRunner:
    def __init__(self, push_enabled=True):
        from live_runner import LiveEngine
        from exit_rules import evaluate_position_exit

        self.evaluate_position_exit = evaluate_position_exit
        self.engine = LiveEngine()
        self.pm = self.engine.bot.portfolio
        self.risk_rules = self.engine.strategy_cfg.get("risk_rules", {})

        # Effective stop levels (post-config) so the runner log proves which
        # percentages are live, not just what the defaults claim.
        self.spot_sl_pct = float(self.risk_rules.get("crypto_stop_pct", 0.028)) * 100.0
        self.fut_sl_pct = float(self.risk_rules.get("futures_stop_pct", 0.015)) * 100.0
        self.bist_sl_pct = float(self.risk_rules.get("bist_stop_pct", 0.05)) * 100.0
        self.min_signal_score = int(self.risk_rules.get("min_signal_score", 65))
        log.info(
            "Risk kurallari: SPOT SL -%%%.2f | FUTURES SL -%%%.2f (3x marj -%%%.2f) | "
            "BIST SL -%%%.2f | min skor %d/100",
            self.spot_sl_pct, self.fut_sl_pct, self.fut_sl_pct * 3.0,
            self.bist_sl_pct, self.min_signal_score,
        )

        db_path = self.engine.cfg.get("database", {}).get("path", "trading_bot.db")
        if not os.path.isabs(db_path):
            db_path = os.path.join(BASE_DIR, db_path)
        self.sync = DbSync(db_path, enabled=push_enabled)

        self.last_scan_hour = None
        self.stats = {"checks": 0, "exits": 0, "scans": 0, "pushes": 0}
        self._stop = False

    # ---------------- fiyat dongusu ----------------
    def check_open_positions(self):
        """TP / SL / Breakeven kontrolu - canli fiyat, indikator gerekmez."""
        changed = False
        for market in ("CRYPTO", "FUTURES", "BIST"):
            if market == "BIST" and not self.engine.is_market_open("BIST"):
                continue
            for pos in self.pm.get_open_positions(market):
                try:
                    if self._handle_position(market, pos):
                        changed = True
                except Exception as exc:
                    log.warning(f"{pos.symbol} kontrol hatasi: {exc}")
        self.stats["checks"] += 1
        return changed

    def _handle_position(self, market, pos):
        price = get_live_price(market, pos.symbol)
        if not price or price <= 0:
            log.debug(f"{pos.symbol}: fiyat alinamadi, atlandi.")
            return False

        qty = float(pos.quantity)
        entry = float(pos.entry_price)
        fee = self.pm.calculate_commission(market, price * qty)

        # highest_price takibi (once guncelle ki trailing stop zirveyi gorsun)
        highest = max(float(getattr(pos, "highest_price", 0) or 0), price, entry)
        if highest > float(getattr(pos, "highest_price", 0) or 0):
            self.pm.update_position_highest_price(market, pos.symbol, highest)
            pos.highest_price = highest

        strategy_id = int(getattr(pos, "strategy_id", 1) or 1)
        strategy_name = getattr(pos, "strategy_name", None) or "SALMA-TRF-1H"

        # Gunluk strateji sinyalleri (S2 Salma kirmizi, S3 IBS >= 0.75)
        try:
            signal_exit = self.engine._strategy_signal_exit(market, pos.symbol, pos)
        except Exception as exc:
            log.debug(f"{pos.symbol}: strateji sinyal cikisi alinamadi: {exc}")
            signal_exit = ""

        res = self.evaluate_position_exit(
            market, entry, qty, price, fee,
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
            signal_exit_reason=signal_exit,
        )

        if res.get("profit_alert"):
            self.engine.send_tg(
                f"\U0001f3af <b>+%20 K\u00e2r Kilidi [{market}] {pos.symbol}</b>\n"
                f"Strateji: <b>{strategy_name}</b>\n"
                f"Fiyat: {price:.8g} | Net K/Z: {res['net_pnl_usd']:+.2f}$ "
                f"({res['pnl_pct']:+.2f}%)\n"
                f"\u0130zleyen k\u00e2r kilidi devrede, stop: "
                f"{float(res.get('breakeven_stop') or 0):.8g}"
            )

        # Ilk kar kilidi veya trailing stop yukari tasima
        if res.get("lock_breakeven"):
            be_stop = res["breakeven_stop"]
            self.pm.update_position_breakeven(market, pos.symbol, 1, be_stop)
            pos.breakeven_locked = 1
            pos.stop_loss = be_stop
            log.info(f"[{market}] {pos.symbol} KAR KILIDI aktif -> stop {be_stop:.8g}")
            trail_gap = (float(self.risk_rules.get("crypto_trail_gap", 0.0045)) * 100.0
                         if market == "CRYPTO" else 0.0)
            follow = (f"Zirveden %{trail_gap:.2f} izleyen stop devrede."
                      if trail_gap > 0 else "Breakeven / kilitli stop devrede.")
            self.engine.send_tg(
                f"\U0001f6e1\ufe0f <b>K\u00e2r Kilidi Aktif [{market}] {pos.symbol}</b>\n"
                f"Strateji: <b>{strategy_name}</b>\n"
                f"Fiyat: {price:.8g}\nKilitli Stop: {be_stop:.8g}\n"
                f"{follow}"
            )
        elif res.get("stop_updated") and res.get("breakeven_stop"):
            be_stop = res["breakeven_stop"]
            self.pm.update_position_breakeven(market, pos.symbol, 1, be_stop)
            pos.stop_loss = be_stop
            log.info(f"[{market}] {pos.symbol} TRAILING STOP yukseldi -> {be_stop:.8g}")

        if res["sell"]:
            self._close(market, pos, price, res)
            return True
        return bool(res.get("lock_breakeven") or res.get("stop_updated"))

    def _close(self, market, pos, price, res):
        trade, gap_note = self.engine._exit_with_gap_check(
            market, pos, price, res["reason"])
        if not trade:
            return
        self.stats["exits"] += 1
        log.info(f"SATIS [{market}] {pos.symbol} @ {price:.8g} | "
                 f"{trade.exit_reason} | K/Z {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)")
        # Tek bildirim: PortfolioManager'in genel mesaji notify=False ile
        # kapatildi, asagidaki detayli mesaj tek basina gonderilir.
        self.engine.send_tg(
            f"🏷️ <b>{getattr(pos, 'strategy_name', 'SALMA-TRF-1H')}</b>\n"
            f"🔴 <b>SATIŞ [{market}] {pos.symbol}</b>\n"
            f"Fiyat: {price:.8g}\n"
            f"Sebep: {trade.exit_reason or res['reason']}\n"
            f"Net K/Z: {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)"
            f"{gap_note}"
        )

    # ---------------- saatlik tarama ----------------
    def should_scan(self, now=None):
        """Yalnizca saat basinda (SCAN_MINUTE..SCAN_WINDOW) tarama yapar.

        Runner saat basindan sonra acilirsa o saati 'kullanilmis' sayar ve
        bir sonraki saati bekler; boylece rastgele dakikada alim denenmez.
        """
        now = now or datetime.now(TG)
        if self.last_scan_hour == now.hour:
            return False
        if now.minute < SCAN_MINUTE:
            return False
        if now.minute > SCAN_WINDOW:
            self.last_scan_hour = now.hour      # pencere kacti, sonraki saati bekle
            return False
        return True

    def next_scan_label(self, now=None):
        now = now or datetime.now(TG)
        nxt = now.replace(minute=SCAN_MINUTE, second=0, microsecond=0)
        if nxt <= now:
            nxt = nxt + timedelta(hours=1)
        return nxt.strftime("%H:%M")

    def _format_pos_lines(self, market, positions, unit):
        out = []
        for pos in positions:
            price = get_live_price(market, pos.symbol)
            if not price or price <= 0:
                out.append(f"  └ {pos.symbol}: fiyat alınamadı" + (f" 🔒{float(getattr(pos, 'stop_loss', 0)):.4f}" if getattr(pos, "breakeven_locked", 0) and float(getattr(pos, "stop_loss", 0) or 0) > 0 else ""))
                continue
            qty = float(pos.quantity)
            entry = float(pos.entry_price)
            fee = self.pm.calculate_commission(market, price * qty)
            res = self.evaluate_position_exit(
                market, entry, qty, price, fee,
                tp_switch_enabled=getattr(pos, "tp_switch_enabled", 0),
                tp_target_usd=getattr(pos, "tp_target_usd", 2.0),
                breakeven_locked=getattr(pos, "breakeven_locked", 0),
                stop_loss=getattr(pos, "stop_loss", 0) or 0,
                risk_rules=self.risk_rules,
                direction=getattr(pos, "side", "LONG") or "LONG",
                leverage=getattr(pos, "leverage", 1) or 1,
                margin_usd=getattr(pos, "margin_usd", 0.0) or 0.0,
                highest_price=float(getattr(pos, "highest_price", 0) or entry),
                take_profit=float(getattr(pos, "take_profit", 0) or 0),
                strategy_id=int(getattr(pos, "strategy_id", 1) or 1),
            )
            if market == "FUTURES":
                direction = str(getattr(pos, "side", "LONG") or "LONG").upper()
                gross = ((price - entry) if direction == "LONG" else (entry - price)) * qty
            else:
                gross = (price - entry) * qty
            pnl = gross - fee
            pnl_pct = float(res.get("pnl_pct", 0.0))
            side_tag = f" ({pos.side})" if market == "FUTURES" and getattr(pos, "side", None) else ""
            out.append(f"  └ <b>{pos.symbol}</b>{side_tag}: {pnl:+.2f} {unit} ({pnl_pct:+.2f}%)")
        return out

    def _send_hourly_report(self, elapsed_sec, force=False):
        try:
            hour_key = datetime.now(TG).strftime("%Y-%m-%d %H")
            if not force and getattr(self, "_last_hourly_key", None) == hour_key:
                log.info(f"Saatlik rapor bu saat ({hour_key}) icin zaten gonderildi, atlandi.")
                return
            self._last_hourly_key = hour_key
            pm = self.engine.bot.portfolio
            bist_bal = pm.get_balance("BIST")
            cry_bal = pm.get_balance("CRYPTO")
            fut_bal = pm.get_balance("FUTURES") if "FUTURES" in getattr(pm, "balances", {}) else 0.0
            bist_pos = pm.get_open_positions("BIST")
            cry_pos = pm.get_open_positions("CRYPTO")
            fut_pos = pm.get_open_positions("FUTURES")
            now_str = datetime.now(TG).strftime("%H:%M")

            lines = [
                f"📊 <b>Saatlik Durum Raporu ({now_str})</b>",
                f"BIST Kasa: <b>{bist_bal:,.2f} TL</b> ({len(bist_pos)}/3 açık)"
            ]
            lines.extend(self._format_pos_lines("BIST", bist_pos, "TL"))

            lines.append(f"Spot Kasa: <b>{cry_bal:,.2f} $</b> ({len(cry_pos)}/4 açık)")
            lines.extend(self._format_pos_lines("CRYPTO", cry_pos, "$"))

            lines.append(f"Futures Kasa: <b>{fut_bal:,.2f} $</b> ({len(fut_pos)}/2 açık)")
            lines.extend(self._format_pos_lines("FUTURES", fut_pos, "$"))

            lines.append(f"Tarama: {elapsed_sec:.1f} sn | Kontrol: her {CHECK_INTERVAL} sn")
            self.engine.send_tg("\n".join(lines))
        except Exception as exc:
            log.warning(f"Saatlik rapor gonderim hatasi: {exc}")

    def run_scan(self, manual=False, source=""):
        if not manual:
            self.last_scan_hour = datetime.now(TG).hour
        self.stats["scans"] += 1
        label = f"Uzaktan ({source})" if manual else "Saatlik"
        log.info(f"{label} tam tarama basliyor...")
        if manual:
            self.engine.send_tg(f"⚡ <b>Uzaktan tarama başlatıldı</b> ({source})...")
        started = time.time()
        try:
            self.engine.scan_once()
            elapsed = time.time() - started
            log.info(f"Tarama bitti ({elapsed:.1f}s).")
            self._send_hourly_report(elapsed)
        except Exception as exc:
            log.exception(f"Tarama hatasi: {exc}")

    def _self_update_and_restart(self, source="remote"):
        import subprocess
        log.info(f"Uzaktan guncelleme ve yeniden baslatma basliyor ({source})...")
        try:
            self.engine.send_tg(f"🔄 <b>Bot güncelleniyor ve yeniden başlatılıyor</b> ({source})...")
        except Exception:
            pass
        try:
            self._sync_push(force=True)
        except Exception:
            pass
        try:
            res = subprocess.run(["git", "pull", "--rebase", "origin", "main"], cwd=BASE_DIR, capture_output=True, text=True, timeout=30)
            import github_sync as _gs; _gs.pull_db("trading_bot.db")
            log.info(f"git pull cikti: {res.stdout.strip()} {res.stderr.strip()}")
        except Exception as exc:
            log.warning(f"git pull hatasi: {exc}")
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _check_remote_update(self):
        now_ts = time.time()
        if now_ts - getattr(self, "_last_upd_poll", 0.0) < 15.0:
            return
        self._last_upd_poll = now_ts
        try:
            import github_sync as _gs
            trig = _gs.read_update_trigger(timeout=6)
            if not isinstance(trig, dict):
                return
            req_at = str(trig.get("requested_at") or "").strip()
            if not req_at:
                return
            seen_file = os.path.join(BASE_DIR, ".last_update_trigger")
            prev = ""
            if os.path.isfile(seen_file):
                with open(seen_file, "r", encoding="utf-8") as sf:
                    prev = sf.read().strip()
            if not prev:
                # Ilk goruste mevcut eski tetigi kaydet, gereksiz restart atma
                with open(seen_file, "w", encoding="utf-8") as sf:
                    sf.write(req_at)
                return
            if req_at != prev:
                with open(seen_file, "w", encoding="utf-8") as sf:
                    sf.write(req_at)
                self._self_update_and_restart(trig.get("source") or "github")
        except Exception as exc:
            log.debug(f"Remote update kontrol hatasi: {exc}")

    def _poll_telegram_commands(self):
        try:
            import requests as _req
            token = (getattr(self.engine, "token", None)
                     or getattr(self.engine, "tg_token", None)
                     or os.getenv("TELEGRAM_TOKEN")
                     or os.getenv("TELEGRAM_BOT_TOKEN") or "")
            allowed_chat = str(getattr(self.engine, "chat_id", None)
                               or getattr(self.engine, "tg_chat_id", None)
                               or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
            if not token or not allowed_chat:
                return None

            offset = getattr(self, "_tg_offset", None)
            params = {"timeout": 0, "allowed_updates": '["message"]'}
            if offset is not None:
                params["offset"] = offset
            r = _req.get(f"https://api.telegram.org/bot{token}/getUpdates",
                         params=params, timeout=5)
            if r.status_code != 200:
                return None
            data = r.json()
            if not data.get("ok"):
                return None

            triggered = None
            for upd in data.get("result", []):
                uid = upd.get("update_id")
                if uid is not None:
                    self._tg_offset = uid + 1
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
                if chat_id != allowed_chat:
                    continue
                text = (msg.get("text") or "").strip().lower()
                if text.startswith("/scan") or text.startswith("/tara"):
                    triggered = "telegram"
                elif text.startswith("/durum") or text.startswith("/status"):
                    self._send_hourly_report(0.0, force=True)
                elif text.startswith("/guncelle") or text.startswith("/update") or text.startswith("/restart"):
                    if getattr(self, "_tg_offset", None) is not None:
                        try:
                            _req.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                     params={"offset": self._tg_offset, "timeout": 0}, timeout=4)
                        except Exception:
                            pass
                    self._self_update_and_restart("telegram")
            return triggered
        except Exception as exc:
            log.debug(f"Telegram komut kontrol hatasi: {exc}")
            return None

    def _poll_github_trigger(self):
        try:
            import github_sync as _gs
            trig = _gs.read_scan_trigger(timeout=6)
            if not isinstance(trig, dict):
                return None
            req_at = str(trig.get("requested_at") or "").strip()
            if not req_at:
                return None
            if not hasattr(self, "_last_trigger_at"):
                self._last_trigger_at = req_at
                return None
            if req_at != self._last_trigger_at:
                self._last_trigger_at = req_at
                return str(trig.get("source") or "dashboard")
            return None
        except Exception as exc:
            log.debug(f"GitHub trigger kontrol hatasi: {exc}")
            return None

    def _check_remote_scan(self):
        now_ts = time.time()
        if now_ts - getattr(self, "_last_remote_poll", 0.0) < 8.0:
            return None
        self._last_remote_poll = now_ts
        src = self._poll_telegram_commands()
        if src:
            return src
        return self._poll_github_trigger()

    # ---------------- ana dongu ----------------
    def _sync_push(self, force=False):
        pushed = self.sync.push(force=force)
        if pushed:
            self.stats["pushes"] += 1
        return pushed

    def run_forever(self):
        try:
            import subprocess
            subprocess.run(["termux-wake-lock"], timeout=3, check=False)
        except Exception:
            pass
        self.engine.send_tg(
            "🤖 <b>Android 7/24 Runner başlatıldı</b>\n"
            f"Pozisyon kontrolü: her {CHECK_INTERVAL} sn\n"
            f"Yeni alım taraması: her saat :{SCAN_MINUTE:02d}\n"
            f"SPOT SL -%{self.spot_sl_pct:.2f} | FUTURES SL -%{self.fut_sl_pct:.2f} "
            f"(3x -%{self.fut_sl_pct * 3:.2f}) | BIST SL -%{self.bist_sl_pct:.2f}\n"
            f"Min sinyal skoru: {self.min_signal_score}/100\n"
            "Stratejiler: SALMA-TRF-1H | SALMA-TRF-1D | IBS-1D | SALMA-PO3-4H"
        )
        log.info("7/24 dongu basladi.")
        next_scan_hint = None
        last_report = 0.0
        while not self._stop:
            loop_start = time.time()
            try:
                # 1) Acik pozisyonlar: TP / SL / breakeven (15 sn)
                self.check_open_positions()

                # 2) DB degistiyse (islem, bakiye, BE kilidi) GitHub'a gonder
                self._sync_push()

                self._check_remote_update()

                # 3) Saat basinda veya uzaktan (/scan / Scan Now) yeni alim taramasi
                now = datetime.now(TG)
                if self.should_scan(now):
                    self.run_scan(manual=False)
                    self._sync_push(force=True)
                else:
                    remote_src = self._check_remote_scan()
                    if remote_src:
                        self.run_scan(manual=True, source=remote_src)
                        self._sync_push(force=True)

                # 4) Dakikada bir ozet satiri
                if time.time() - last_report >= 60:
                    last_report = time.time()
                    open_cnt = sum(len(self.pm.get_open_positions(m))
                                   for m in ("CRYPTO", "FUTURES", "BIST"))
                    log.info(f"ozet | kontrol={self.stats['checks']} "
                             f"satis={self.stats['exits']} tarama={self.stats['scans']} "
                             f"push={self.stats['pushes']} | acik pozisyon={open_cnt} | "
                             f"sonraki tarama={self.next_scan_label()}")

                hint = self.next_scan_label(now)
                if hint != next_scan_hint:
                    next_scan_hint = hint
                    log.info(f"Sonraki tam tarama: {hint} (TSI)")
            except Exception as exc:
                log.exception(f"Dongu hatasi: {exc}")

            elapsed = time.time() - loop_start
            time.sleep(max(1.0, CHECK_INTERVAL - elapsed))

        log.info("Durduruldu.")

    def stop(self, *_args):
        self._stop = True


# --------------------------------------------------------------------------
# Yardimci komutlar
# --------------------------------------------------------------------------
def check_env():
    print("Python:", sys.version.split()[0])
    ok = True
    for mod in ("requests", "numpy", "pandas", "ccxt", "yfinance"):
        try:
            __import__(mod)
            print(f"  [OK]   {mod}")
        except Exception as exc:
            ok = False
            print(f"  [EKSIK] {mod} -> {exc}")

    for env in ("TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN"):
        if os.getenv(env):
            print(f"  [OK]   {env} tanimli")
            break
    else:
        print("  [UYARI] TELEGRAM_TOKEN yok (bildirim gelmez)")

    code, out, _ = _git("remote", "-v")
    print("  git remote:", out.splitlines()[0] if out else "YOK")
    code, out, _ = _git("rev-parse", "--abbrev-ref", "HEAD")
    print("  aktif dal:", out or "?")

    db = "trading_bot.db"
    print("  DB:", "var" if os.path.exists(db) else "YOK")
    if os.path.exists(db):
        print("  DB boyutu:", os.path.getsize(db), "byte")

    print("\nSONUC:", "hazir" if ok else "eksik paketler var (pip install -r requirements.txt)")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description="Android/Termux 7-24 trading runner")
    ap.add_argument("--once", action="store_true", help="tek tur pozisyon kontrolu")
    ap.add_argument("--scan-now", action="store_true", help="tek tam tarama")
    ap.add_argument("--no-push", action="store_true", help="GitHub'a gonderme")
    ap.add_argument("--check-env", action="store_true", help="ortam kontrolu")
    ap.add_argument("--verbose", action="store_true", help="ayrintili log")
    args = ap.parse_args()

    if args.check_env:
        return check_env()

    setup_logging(args.verbose)

    if not acquire_lock():
        log.error("Baska bir android_runner zaten calisiyor (.android_runner.lock).")
        return 2

    try:
        keep_awake()
        if not (args.once or args.scan_now):
            initial_sync()
        runner = AndroidRunner(push_enabled=not args.no_push)

        if args.scan_now:
            runner.run_scan()
            if not args.no_push:
                runner.sync.push(force=True)
            return 0

        if args.once:
            changed = runner.check_open_positions()
            pushed = runner.sync.push(force=changed)
            open_cnt = sum(len(runner.pm.get_open_positions(m))
                           for m in ("CRYPTO", "FUTURES", "BIST"))
            print(f"tek tur: acik pozisyon={open_cnt} degisiklik={changed} push={pushed}")
            return 0

        signal.signal(signal.SIGINT, runner.stop)
        signal.signal(signal.SIGTERM, runner.stop)
        runner.run_forever()
        return 0
    except Exception as exc:
        log.exception(f"Runner coktu: {exc}")
        return 1
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main())
