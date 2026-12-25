import os
import re
import json
import time
import sqlite3
import logging
import subprocess
import threading
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, render_template_string, request, redirect, url_for, jsonify

from formatting import fmt_price
from exit_rules import evaluate_position_exit, detect_stop_slippage
import github_sync

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("DASHBOARD")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SALMA_DB_PATH", os.path.join(BASE_DIR, "trading_bot.db"))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

TR_TZ = timezone(timedelta(hours=3))
# Cash start: the vaults were reset on 2026-12-15 16:40 (TIS) to
# CRYPTO 1500 USDT / FUTURES 500 USDT / BIST 200.000 TRY with no history.
# config.json general.started_at is authoritative when present.
DEFAULT_CASH_SPLIT_AT = "2026-12-15T16:40:00+03:00"


def _cash_split_at():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            value = ((json.load(f) or {}).get("general", {}) or {}).get("started_at")
        if value:
            return str(value)
    except Exception:
        pass
    return DEFAULT_CASH_SPLIT_AT


CASH_SPLIT_AT = _cash_split_at()
TRADES_PAGE_SIZE = 15


def _page_numbers(current, total):
    """Compact page list: 1 … current-1, current, current+1 … last."""
    if total <= 7:
        return list(range(1, total + 1))
    wanted = {1, total, current - 1, current, current + 1}
    nums = sorted(p for p in wanted if 1 <= p <= total)
    out = []
    prev = 0
    for p in nums:
        if prev and p - prev > 1:
            out.append(None)
        out.append(p)
        prev = p
    return out


def _ensure_started_at(con):
    """Store the cash start timestamp (never touches money values)."""
    try:
        rows = con.execute("SELECT market, started_at FROM balances").fetchall()
    except sqlite3.OperationalError:
        return
    for market, started in rows:
        if started:
            continue
        con.execute("UPDATE balances SET started_at = ? WHERE market = ?",
                    (CASH_SPLIT_AT, market))
    con.commit()


def fmt_dt(value):
    """ISO timestamp -> readable 'GG.AA.YYYY SS:DD' in Turkey time (UTC+3)."""
    if value is None or value == "":
        return "-"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(TR_TZ).strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError):
        return str(value)


def fmt_money(value):
    """2000 -> '2,000.00' (comma thousands / dot decimals)."""
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


app = Flask(__name__)
app.add_template_filter(fmt_price, "fmt_price")
app.add_template_filter(fmt_dt, "fmt_dt")
app.add_template_filter(fmt_money, "fmt_money")

# Serialises manual/tp-switch sells so a position cannot be closed twice.
_SELL_LOCK = threading.Lock()

HTML = """<!doctype html>
<html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SALMA + TRF Canli Bot Paneli</title>
<meta http-equiv="refresh" content="30">
<style>
*{box-sizing:border-box}
body{background:#0d1117;color:#e6edf3;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;padding:24px}
h1{color:#ff7b29;margin:0 0 4px;font-size:clamp(18px,2.4vw,26px)}
h2{font-size:clamp(15px,2vw,20px)}
.sub{color:#8b949e;margin-bottom:24px;font-size:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px;margin-bottom:24px}
.card{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:18px}
.card h3{margin:0 0 8px 0;color:#8b949e;font-size:13px;text-transform:uppercase;letter-spacing:.02em}
.val{font-size:26px;font-weight:700;color:#fff;word-break:break-word;border-radius:6px;padding:2px 4px;margin-left:-4px}
.eq-base{color:#8b949e;font-size:12px;margin-top:2px}
.substat{font-size:12px;margin-top:6px;line-height:1.35;color:#8b949e}
@keyframes flashUp{0%{background:rgba(63,185,80,.40)}100%{background:transparent}}
@keyframes flashDown{0%{background:rgba(248,81,73,.40)}100%{background:transparent}}
.flash-up{animation:flashUp 1.1s ease-out}
.flash-down{animation:flashDown 1.1s ease-out}
.pos{color:#3fb950} .neg{color:#f85149}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.02em;white-space:nowrap}
.badge-buy{background:rgba(63,185,80,.15);color:#3fb950;border:1px solid rgba(63,185,80,.4)}
.badge-sell{background:rgba(248,81,73,.15);color:#f85149;border:1px solid rgba(248,81,73,.4)}
.badge-spot{background:rgba(88,166,255,.15);color:#58a6ff;border:1px solid rgba(88,166,255,.45)}
.badge-bist{background:rgba(163,113,247,.15);color:#a371f7;border:1px solid rgba(163,113,247,.45)}
.badge-strategy{background:rgba(63,185,80,.12);color:#3fb950;border:1px solid rgba(63,185,80,.4);font-size:11px}
.badge-fut-long{background:rgba(63,185,80,.18);color:#3fb950;border:1px solid rgba(63,185,80,.55)}
.badge-fut-short{background:rgba(248,81,73,.18);color:#f85149;border:1px solid rgba(248,81,73,.55)}
.badge-gap{background:rgba(255,140,0,.18);color:#ff9f40;border:1px solid rgba(255,140,0,.65);margin-left:6px;cursor:help}
table{width:100%;border-collapse:collapse;background:#161b22;border:1px solid #30363d;border-radius:10px;overflow:hidden;margin-bottom:24px}
th,td{padding:12px 14px;text-align:left;border-bottom:1px solid #21262d;font-size:14px;vertical-align:middle}
th{background:#1f242c;color:#8b949e;white-space:nowrap}
.btn-close{background:#da3633;color:#fff;border:0;border-radius:6px;padding:8px 14px;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
.btn-close:hover{background:#f85149}
.tp-cell{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.tp-input{width:64px;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:6px 6px;font-size:13px}
.btn-tp{background:#1f6feb;color:#fff;border:0;border-radius:6px;padding:7px 10px;font-size:12px;font-weight:700;cursor:pointer;white-space:nowrap}
.btn-tp.on{background:#238636}
.btn-tp:hover{filter:brightness(1.15)}
.tp-hint{color:#8b949e;font-size:11px}
.tabs{display:flex;gap:8px;margin:0 0 12px;flex-wrap:wrap}
.tab{background:#161b22;color:#8b949e;border:1px solid #30363d;border-radius:8px;padding:8px 16px;font-size:13px;font-weight:600;cursor:pointer;transition:background .15s,color .15s}
.tab:hover{color:#e6edf3;border-color:#58a6ff}
.tab.active{background:#1f6feb;border-color:#1f6feb;color:#fff}
.tab-count{opacity:.75;font-weight:400;margin-left:4px}
.pager{display:flex;gap:6px;flex-wrap:wrap;align-items:center;justify-content:center;margin:-10px 0 26px}
.pg{display:inline-block;min-width:36px;text-align:center;padding:7px 10px;border-radius:8px;border:1px solid #30363d;background:#161b22;color:#e6edf3;font-size:13px;text-decoration:none}
.pg:hover{border-color:#58a6ff;color:#58a6ff}
.pg.active{background:#1f6feb;border-color:#1f6feb;color:#fff;font-weight:700}
.pg.disabled{opacity:.45;cursor:default;pointer-events:none}
.pg.dots{border:0;background:transparent;color:#8b949e;min-width:20px}
.layout{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:stretch;margin-bottom:24px}
.col{display:contents}
.layout .card{height:100%;min-height:225px;max-height:255px;padding:12px 16px;display:flex;flex-direction:column;overflow:hidden}
.card-top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.kasa-card h3{font-size:11px;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.base-inline{font-size:11px;color:#8b949e;white-space:nowrap}
.val-compact{font-size:22px;line-height:1.15;padding:2px 0;margin:2px 0 0;background:none}
.sum-line,.meta-line{margin-top:3px;font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pos-strip{margin-top:auto;padding-top:8px;border-top:1px dashed #30363d;display:flex;flex-wrap:wrap;gap:5px;align-items:center;font-size:11px}
.poschip{display:inline-flex;align-items:center;gap:5px;background:#0d1117;border:1px solid #30363d;border-radius:7px;padding:3px 6px;font-size:11px;white-space:nowrap}
.poschip .pcdir{color:#8b949e;font-size:10px}
.pcclose{background:#da3633;color:#fff;border:0;border-radius:5px;padding:2px 6px;font-size:10px;font-weight:700;cursor:pointer}
.pcclose:hover{background:#f85149}
.pcform{margin:0;display:inline}
.pc-empty{color:#8b949e}
.chart-card{justify-content:space-between}
.chart-head{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:2px}
.ch-left{display:flex;align-items:baseline;gap:7px;min-width:0}
.ch-title{font-weight:800;font-size:14px;color:#fff;white-space:nowrap}
.ch-sub{font-size:10px;color:#8b949e;white-space:nowrap}
.chart-quote{display:flex;align-items:center;gap:6px;white-space:nowrap}
.ch-price{font-size:15px;font-weight:800;color:#fff}
.ch-change{display:inline-block;font-size:11px;font-weight:700;border-radius:999px;padding:1px 8px}
.ch-change.up{background:rgba(63,185,80,.15);color:#3fb950;border:1px solid rgba(63,185,80,.45)}
.ch-change.down{background:rgba(248,81,73,.15);color:#f85149;border:1px solid rgba(248,81,73,.45)}
.ch-change.flat{background:rgba(139,148,158,.12);color:#8b949e;border:1px solid #30363d}
.chart-box{height:115px;position:relative}
.chart-box canvas{width:100%!important;height:100%!important}
.tf-btns{display:flex;gap:5px;margin-top:6px;flex-wrap:wrap}
.tf{background:#0d1117;border:1px solid #30363d;color:#8b949e;border-radius:6px;padding:3px 10px;font-size:11px;font-weight:600;cursor:pointer}
.tf:hover{color:#e6edf3;border-color:#58a6ff}
.tf.active{background:#1f6feb;border-color:#1f6feb;color:#fff}
.lbl-short{display:none}
form.inline{margin:0}
@media (max-width:980px){
  .layout{grid-template-columns:1fr}
  .layout .card{height:auto;min-height:0;max-height:none}
  .chart-box{height:160px}
}
@media (max-width:768px){
  body{padding:12px}
  h1{font-size:18px}
  .sub{font-size:12px;margin-bottom:16px}
  .grid{grid-template-columns:repeat(2,1fr);gap:10px}
  .card{padding:12px}
  .card h3{font-size:11px}
  .val{font-size:18px}
  table.responsive{background:transparent;border:0}
  table.responsive thead{display:none}
  table.responsive, table.responsive tbody, table.responsive tr, table.responsive td{display:block;width:100%}
  table.responsive tr{background:#161b22;border:1px solid #30363d;border-radius:10px;margin-bottom:12px;padding:6px 10px}
  table.responsive td{border:0;padding:8px 4px;display:flex;justify-content:space-between;align-items:center;gap:12px;text-align:right}
  table.responsive td::before{content:attr(data-label);color:#8b949e;font-weight:600;text-align:left;flex:0 0 auto}
  table.responsive td.td-action{display:block;padding:6px 4px 4px}
  table.responsive td.td-action::before{content:"";display:none}
  table.responsive td.td-empty{display:block;text-align:center}
  table.responsive td.td-empty::before{content:"";display:none}
  .btn-close{width:100%;min-height:42px;font-size:16px}
  .lbl-full{display:none}
  .lbl-short{display:inline}
}
</style></head><body>
<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
  <h1 style="margin:0">SALMA v3.0 + Twin Range Filter - Canlı Kontrol Paneli</h1>
  <div style="display:flex;align-items:center;gap:8px">
    <span id="scan-status" style="font-size:12px;color:#8b949e"></span>
    <button type="button" id="btn-scan-now" onclick="triggerScanNow()" style="background:#238636;color:#fff;border:0;border-radius:6px;padding:8px 14px;font-size:13px;font-weight:700;cursor:pointer;white-space:nowrap">⚡ Scan Now</button>
  </div>
</div>
<div class="sub">BIST Limit: Maks 3 işlem (200.000 TL) | Spot Limit: Maks 5 işlem (1.500 $) | Futures: Maks 2 işlem (500 $, max 3x) | Otomatik Yenileme: 30 sn | Canlı fiyat: 15 sn</div>
<div class="layout">
  <div class="col">
{% macro eqcard(title, key, order) %}
{% set s = stats[key] %}
{% set osign = '+' if s.unrealized_pnl >= 0 else '-' %}
{% set tsign = '+' if s.total_pnl >= 0 else '-' %}
{% set psign = '+' if s.total_pnl_pct >= 0 else '-' %}
{% set dsign = '+' if s.daily_avg >= 0 else '-' %}
{% set dpsign = '+' if s.daily_avg_pct >= 0 else '-' %}
  <div class="card kasa-card" style="order:{{ order }}">
    <div class="card-top">
      <h3>{{ title }} · Canlı Özkaynak</h3>
      <span class="base-inline">Başlangıç: {{ s.initial_balance|fmt_money }} {{ s.cur_symbol }}</span>
    </div>
    <div class="val val-compact" id="eq-{{ key }}" data-value="{{ s.live_equity }}">{{ s.live_equity|fmt_money }} {{ s.cur_symbol }}</div>
    <div class="substat sum-line {{ 'pos' if s.total_pnl >= 0 else 'neg' }}" id="sum-{{ key }}">Açık K/Z: {% if s.open_count > 0 %}{{ osign }}{{ s.unrealized_pnl|abs|fmt_money }} {{ s.cur_symbol }}{% else %}Yok{% endif %} · Başlangıca Göre: {{ tsign }}{{ s.total_pnl|abs|fmt_money }} {{ s.cur_symbol }} ({{ psign }}%{{ "%.2f"|format(s.total_pnl_pct|abs) }}) · Boş Nakit: {{ s.cash|fmt_money }} {{ s.cur_symbol }}</div>
    {% if key == 'CRYPTO' %}
    <div class="substat" style="color:#58a6ff;font-size:11px;margin-top:3px">Kurallar: TP: Trailing (Zirve -%0.45) &middot; Kilit: +%1.60 (min +%1.15) &middot; SL: -%2.80</div>
    {% elif key == 'FUTURES' %}
    <div class="substat" style="color:#d2a8ff;font-size:11px;margin-top:3px">Kurallar: TP: +%1.20 (+%3.60) &middot; Kilit: +%0.70 &rarr; +%0.45 &middot; SL: -%1.50 (-%4.50)</div>
    {% elif key == 'BIST' %}
    <div class="substat" style="color:#3fb950;font-size:11px;margin-top:3px">K\u0131sa Vade: TP +%2.00 &middot; Kilit +%1.40 &rarr; +%0.60 &middot; SL -%5.00<br>Uzun Vade (1D): Trend \u00c7\u0131k\u0131\u015f\u0131 + TRF Short TG Uyar\u0131s\u0131 &middot; Kilit +%20 &rarr; -%10 Trail &middot; SL -%5.00</div>
    {% endif %}
    <div class="substat meta-line" id="meta-{{ key }}">Başlangıç: {{ s.started_at_fmt }} · Süre &amp; Günlük Ort.: {{ "%.0f"|format(s.elapsed_hours) }} saat ({{ dsign }}{{ s.daily_avg|abs|fmt_money }} {{ s.cur_symbol }} / {{ dpsign }}%{{ "%.2f"|format(s.daily_avg_pct|abs) }})</div>
    <div class="pos-strip" id="posstrip-{{ key }}">
    {% set mine = positions | selectattr('market', 'equalto', key) | list %}
    {% if mine %}
      {% for p in mine %}
      <span class="poschip">
        <b>{{ p.symbol }}</b>
        <span class="pcdir">{% if p.is_futures %}{{ p.direction }} {{ p.leverage }}x{% else %}ALIM{% endif %}</span>
        <span class="{{ 'pos' if p.net_pnl_usd >= 0 else 'neg' }}">{{ '+' if p.net_pnl_usd >= 0 else '-' }}{{ p.net_pnl_usd|abs|fmt_money }} {{ p.cur_symbol }}</span>
        <form method="post" action="{{ url_for('close_position') }}" class="pcform">
          <input type="hidden" name="market" value="{{ p.market }}">
          <input type="hidden" name="symbol" value="{{ p.symbol }}">
          <button type="submit" class="pcclose">Kapat</button>
        </form>
      </span>
      {% endfor %}
    {% else %}
      <span class="pc-empty">Açık Pozisyon: Yok</span>
    {% endif %}
    </div>
  </div>
{% endmacro %}
    {{ eqcard('SPOT KASA ($)', 'CRYPTO', 1) }}
    {{ eqcard('FUTURES KASA ($)', 'FUTURES', 3) }}
    {{ eqcard('BIST KASA (₺)', 'BIST', 5) }}
  </div>

  <div class="col">
    <div class="card chart-card" style="order:2">
      <div class="chart-head">
        <div class="ch-left"><span class="ch-title">BTC / USDT</span><span class="ch-sub">Kripto Lideri</span></div>
        <div class="chart-quote"><span class="ch-price" id="px-BTCUSDT">—</span><span class="ch-change flat" id="chg-BTCUSDT">—</span></div>
      </div>
      <div class="chart-box"><canvas id="chart-BTCUSDT"></canvas></div>
      <div class="tf-btns">
        <button type="button" class="tf active" data-symbol="BTCUSDT" data-interval="1h" onclick="setTf('BTCUSDT','1h',this)">1 Saat (1S)</button>
        <button type="button" class="tf" data-symbol="BTCUSDT" data-interval="4h" onclick="setTf('BTCUSDT','4h',this)">4 Saat (4S)</button>
        <button type="button" class="tf" data-symbol="BTCUSDT" data-interval="1d" onclick="setTf('BTCUSDT','1d',this)">Günlük (1G)</button>
      </div>
    </div>
    <div class="card chart-card" style="order:4">
      <div class="chart-head">
        <div class="ch-left"><span class="ch-title">ETH / USDT</span><span class="ch-sub">Ethereum</span></div>
        <div class="chart-quote"><span class="ch-price" id="px-ETHUSDT">—</span><span class="ch-change flat" id="chg-ETHUSDT">—</span></div>
      </div>
      <div class="chart-box"><canvas id="chart-ETHUSDT"></canvas></div>
      <div class="tf-btns">
        <button type="button" class="tf active" data-symbol="ETHUSDT" data-interval="1h" onclick="setTf('ETHUSDT','1h',this)">1 Saat (1S)</button>
        <button type="button" class="tf" data-symbol="ETHUSDT" data-interval="4h" onclick="setTf('ETHUSDT','4h',this)">4 Saat (4S)</button>
        <button type="button" class="tf" data-symbol="ETHUSDT" data-interval="1d" onclick="setTf('ETHUSDT','1d',this)">Günlük (1G)</button>
      </div>
    </div>
    <div class="card chart-card" style="order:6">
      <div class="chart-head">
        <div class="ch-left"><span class="ch-title">BIST 100 (XU100)</span><span class="ch-sub">Borsa İstanbul Endeksi</span></div>
        <div class="chart-quote"><span class="ch-price" id="px-XU100">—</span><span class="ch-change flat" id="chg-XU100">—</span></div>
      </div>
      <div class="chart-box"><canvas id="chart-XU100"></canvas></div>
      <div class="tf-btns">
        <button type="button" class="tf active" data-symbol="XU100" data-interval="1h" onclick="setTf('XU100','1h',this)">1 Saat (1S)</button>
        <button type="button" class="tf" data-symbol="XU100" data-interval="4h" onclick="setTf('XU100','4h',this)">4 Saat (4S)</button>
        <button type="button" class="tf" data-symbol="XU100" data-interval="1d" onclick="setTf('XU100','1d',this)">Günlük (1G)</button>
      </div>
    </div>
  </div>
</div>
<h2>Açık Pozisyonlar</h2>
<table class="responsive">
<thead><tr><th>Piyasa</th><th>Sembol</th><th>Strateji</th><th>Miktar</th><th>Giriş Fiyatı</th><th>Güncel Fiyat</th><th>Pozisyon Değeri</th><th>Likidasyon Fiyatı</th><th>Kilit Stop</th><th>Anlık Kâr/Zarar</th><th>Giriş Zamanı</th><th>Hedef Kâr Yakala</th><th>İşlem</th></tr></thead>
<tbody>
{% for p in positions %}
{% set cls = 'pos' if p.net_pnl_usd >= 0 else 'neg' %}
{% set sign = '+' if p.net_pnl_usd >= 0 else '-' %}
<tr>
  <td data-label="Piyasa"><span class="badge {{ p.badge_cls }}">{{ p.badge_text }}</span></td>
  <td data-label="Sembol"><b>{{ p.symbol }}</b></td>
  <td data-label="Strateji"><span class="badge badge-strategy">{{ p.strategy_name }}</span></td>
  <td data-label="Miktar">{{ "%.4f"|format(p.quantity) }}</td>
  <td data-label="Giriş Fiyatı">{{ p.entry_price|fmt_price }}</td>
  <td data-label="Güncel Fiyat">{{ p.current_price|fmt_price }}</td>
  <td data-label="Pozisyon Değeri" data-value-key="{{ p.key }}">{{ p.open_value|fmt_money }} {{ p.cur_symbol }} → {{ p.live_value|fmt_money }} {{ p.cur_symbol }}{% if p.is_futures %}<div class="tp-hint">Pozisyon: {{ (p.quantity * p.entry_price)|fmt_money }} $ ({{ p.leverage }}x)</div>{% endif %}</td>
  <td data-label="Likidasyon Fiyatı">{{ p.liquidation_price|fmt_price if p.is_futures else '-' }}</td><td data-label="Kilit Stop">{% if p.breakeven_locked and p.stop_loss %}<span class="badge" style="background:#1f3d2b;color:#3fb950;">🔒 {{ "%.4f"|format(p.stop_loss) }}</span>{% else %}-{% endif %}</td>
  <td data-label="Anlık Kâr/Zarar" class="{{ cls }}" data-pnl-key="{{ p.key }}">{{ sign }}{{ p.net_pnl_usd|abs|fmt_money }} {{ p.cur_symbol }} ({{ sign }}%{{ "%.2f"|format(p.pnl_pct|abs) }})</td>
  <td data-label="Giriş Zamanı">{{ p.entry_time_fmt }}</td>
  <td data-label="Hedef Kâr Yakala" class="td-tp">
    <div class="tp-cell">
      <input class="tp-input" type="number" min="0.1" step="0.5" value="{{ '%.2f'|format(p.tp_target_usd) }}" id="tp-target-{{ loop.index }}" aria-label="Hedef kâr (USD)">
      <button type="button" class="btn-tp {{ 'on' if p.tp_enabled else '' }}" id="tp-btn-{{ loop.index }}"
              onclick="toggleTp({{ loop.index }}, '{{ p.market }}', '{{ p.symbol }}', {{ 'false' if p.tp_enabled else 'true' }})">
        {{ 'Kâr Yakala: AÇIK' if p.tp_enabled else 'Kâr Yakala' }}
      </button>
    </div>
    <div class="tp-hint">Net kâr hedefi ($) — 3 sn kontrol</div>
  </td>
  <td data-label="İşlem" class="td-action">
    <form class="inline" method="post" action="{{ url_for('close_position') }}" onsubmit="return confirm('{{ p.symbol }} pozisyonunu kapatmak istediginize emin misiniz?');">
      <input type="hidden" name="market" value="{{ p.market }}">
      <input type="hidden" name="symbol" value="{{ p.symbol }}">
      <button type="submit" class="btn-close"><span class="lbl-full">Pozisyonu Kapat</span><span class="lbl-short">Kapat</span></button>
    </form>
  </td>
</tr>
{% else %}<tr><td class="td-empty" colspan="12" style="color:#8b949e">Henüz açık pozisyon yok. Tarama devam ediyor...</td></tr>{% endfor %}
</tbody>
</table>
<h2>İşlem Geçmişi (Alım / Satım)</h2>
<div class="eq-base" style="margin:-4px 0 10px">Başlangıç: {{ trade_start_fmt }}'den itibaren · {{ total_count }} işlem · Sayfa {{ page }} / {{ total_pages }}</div>
<div class="tabs" id="marketTabs">
  <a class="tab {{ 'active' if mkt_filter == 'ALL' else '' }}" href="{{ url_for('index', side=side_filter, strat=strat_filter, mkt='ALL', page=1) }}">T?m Piyasalar<span class="tab-count"> ({{ mkt_counts['ALL'] }})</span></a>
  <a class="tab {{ 'active' if mkt_filter == 'BIST' else '' }}" href="{{ url_for('index', side=side_filter, strat=strat_filter, mkt='BIST', page=1) }}">BIST<span class="tab-count"> ({{ mkt_counts['BIST'] }})</span></a>
  <a class="tab {{ 'active' if mkt_filter == 'CRYPTO' else '' }}" href="{{ url_for('index', side=side_filter, strat=strat_filter, mkt='CRYPTO', page=1) }}">SPOT<span class="tab-count"> ({{ mkt_counts['CRYPTO'] }})</span></a>
  <a class="tab {{ 'active' if mkt_filter == 'FUTURES' else '' }}" href="{{ url_for('index', side=side_filter, strat=strat_filter, mkt='FUTURES', page=1) }}">FUTURES<span class="tab-count"> ({{ mkt_counts['FUTURES'] }})</span></a>
</div>
<div class="tabs" id="tradeTabs">
  <a class="tab {{ 'active' if side_filter == 'ALL' else '' }}" href="{{ url_for('index', side='ALL', strat=strat_filter, mkt=mkt_filter, page=1) }}">Tümü<span class="tab-count"> ({{ trade_counts['ALL'] }})</span></a>
  <a class="tab {{ 'active' if side_filter == 'BUY' else '' }}" href="{{ url_for('index', side='BUY', strat=strat_filter, mkt=mkt_filter, page=1) }}">Alım<span class="tab-count"> ({{ trade_counts['BUY'] }})</span></a>
  <a class="tab {{ 'active' if side_filter == 'SELL' else '' }}" href="{{ url_for('index', side='SELL', strat=strat_filter, mkt=mkt_filter, page=1) }}">Satım<span class="tab-count"> ({{ trade_counts['SELL'] }})</span></a>
</div>
<div class="tabs" id="strategyTabs">
  <a class="tab {{ 'active' if strat_filter == 'ALL' else '' }}" href="{{ url_for('index', side=side_filter, strat='ALL', mkt=mkt_filter, page=1) }}">Tüm Stratejiler</a>
  {% for s in strategy_list %}
  <a class="tab {{ 'active' if strat_filter == s.id|string else '' }}" href="{{ url_for('index', side=side_filter, strat=s.id, mkt=mkt_filter, page=1) }}">{{ s.name }}<span class="tab-count"> ({{ s.count }})</span></a>
  {% endfor %}
</div>
<div class="card" style="margin:0 0 14px">
  <h2 style="margin-top:0">Strateji Bazlı Kâr/Zarar</h2>
  <table class="responsive">
  <thead><tr><th>Strateji</th><th>Kapanan İşlem</th><th>Kazanan</th><th>Net K/Z</th><th>Açık Pozisyon</th></tr></thead>
  <tbody>
  {% for s in strategy_summary %}
  <tr>
    <td data-label="Strateji"><span class="badge badge-strategy">{{ s.name }}</span></td>
    <td data-label="Kapanan İşlem">{{ s.closed }}</td>
    <td data-label="Kazanan">{{ s.wins }}</td>
    <td data-label="Net K/Z" class="{{ 'pos' if s.pnl >= 0 else 'neg' }}">{{ "%+.2f"|format(s.pnl) }}</td>
    <td data-label="Açık Pozisyon">{{ s.open_count }}</td>
  </tr>
  {% endfor %}
  </tbody>
  </table>
</div>
<table class="responsive" id="tradeTable">
<thead><tr><th>Piyasa</th><th>Sembol</th><th>İşlem</th><th>Fiyat</th><th>Komisyon</th><th>Kâr/Zarar</th><th>Çıkış Sebebi</th><th>Zaman</th></tr></thead>
<tbody>
{% for t in trades %}
{% set tside = 'SELL' if t.side and t.side.upper().startswith('SELL') else 'BUY' %}
<tr data-side="{{ tside }}">
  <td data-label="Piyasa">
    {% if t.market == 'FUTURES' %}
      <span class="badge {{ 'badge-fut-long' if (t.direction or 'LONG') == 'LONG' else 'badge-fut-short' }}">FUTURES · {{ t.direction or 'LONG' }} {{ t.leverage or 1 }}x</span>
    {% elif t.market == 'BIST' %}
      <span class="badge badge-bist">BIST</span>
    {% else %}
      <span class="badge badge-spot">SPOT</span>
    {% endif %}
  </td>
  <td data-label="Sembol"><b>{{ t.symbol }}</b><div class="tp-hint">{{ t.strategy_name or 'SALMA-TRF-1H' }}</div></td>
  <td data-label="İşlem">
    {% if t.side and t.side.upper().startswith('SELL') %}
      <span class="badge badge-sell">SATIŞ (SELL)</span>
    {% else %}
      <span class="badge badge-buy">ALIM (BUY)</span>
    {% endif %}
  </td>
  <td data-label="Fiyat">{{ t.price|fmt_price }}</td>
  <td data-label="Komisyon" class="neg">-{{ "%.2f"|format(t.fee_display or 0) }} {{ t.fee_cur }}</td>
  <td data-label="Kâr/Zarar" class="{{ 'pos' if (t.pnl or 0) >= 0 else 'neg' }}" title="Kâr/Zarar net tutardır; komisyonlar nakit sonucuna yansıtılmıştır">{{ "%.2f"|format(t.pnl or 0) }}</td>
  <td data-label="Çıkış Sebebi">
    {% if t.exit_reason %}
      {{ t.exit_reason.split(' | ')[0] }}
      {% if t.gap_pct %}<span class="badge badge-gap" title="Hedef stop seviyesi ani fiyat hareketi nedeniyle aşıldı">⚠️ KAYMA (-%{{ "%.2f"|format(t.gap_pct|abs) }})</span>{% endif %}
    {% else %}-{% endif %}
  </td>
  <td data-label="Zaman">{{ t.timestamp|fmt_dt }}</td>
</tr>
{% else %}<tr><td class="td-empty" colspan="8" style="color:#8b949e">Henüz tamamlanan işlem kaydı yok.</td></tr>{% endfor %}
</tbody>
</table>
{% if total_pages > 1 %}
<div class="pager">
  {% if page > 1 %}<a class="pg" href="{{ url_for('index', side=side_filter, strat=strat_filter, page=page-1) }}">‹ Önceki</a>{% else %}<span class="pg disabled">‹ Önceki</span>{% endif %}
  {% for p in page_numbers %}
    {% if p is none %}<span class="pg dots">…</span>
    {% elif p == page %}<span class="pg active">{{ p }}</span>
    {% else %}<a class="pg" href="{{ url_for('index', side=side_filter, strat=strat_filter, page=p) }}">{{ p }}</a>{% endif %}
  {% endfor %}
  {% if page < total_pages %}<a class="pg" href="{{ url_for('index', side=side_filter, strat=strat_filter, page=page+1) }}">Sonraki ›</a>{% else %}<span class="pg disabled">Sonraki ›</span>{% endif %}
</div>
{% endif %}
<h2>Canlı Trend Radarı (ALIM ADAYI: Skor ≥ {{ min_score }} / İZLEMEDE)</h2>
<table class="responsive">
<thead><tr><th>Piyasa</th><th>Sembol</th><th>Son Fiyat</th><th>Durum</th><th>Skor</th><th>Tarama Saati</th></tr></thead>
<tbody>
{% for r in radar %}
<tr>
  <td data-label="Piyasa">{{ r[0] }}</td>
  <td data-label="Sembol"><b>{{ r[1] }}</b></td>
  <td data-label="Son Fiyat">{{ r[2]|fmt_price }}</td>
  <td data-label="Durum" class="{{ 'pos' if r[3] and 'ALIM' in r[3] else '' }}">{{ r[3] }}</td>
  <td data-label="Skor">{{ r[4] }}</td>
  <td data-label="Tarama Saati">{{ r[5] }}</td>
</tr>
{% else %}<tr><td class="td-empty" colspan="6" style="color:#8b949e">Bir sonraki taramada en yüksek skorlu pariteler burada listelenecek.</td></tr>{% endfor %}
</tbody>
</table>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<script>
const TP_PENDING = {};
async function toggleTp(idx, market, symbol, enable) {
  const input = document.getElementById('tp-target-' + idx);
  const target = parseFloat(input && input.value) || 2.0;
  try {
    const res = await fetch('/api/position/tp-switch', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({market, symbol, target_usd: target, enabled: enable})
    });
    if (res.ok) { location.reload(); return; }
  } catch (e) {}
  alert('Kâr Yakala ayarı kaydedilemedi.');
}
function money(n) {
  return Number(n).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
function signed(n) { return n >= 0 ? '+' : '-'; }
function flashEl(el, up) {
  el.classList.remove('flash-up', 'flash-down');
  void el.offsetWidth;
  el.classList.add(up ? 'flash-up' : 'flash-down');
  setTimeout(function() { el.classList.remove('flash-up', 'flash-down'); }, 1100);
}
function updateMarkets(markets) {
  Object.keys(markets || {}).forEach(function(key) {
    const s = markets[key];
    const sym = s.cur_symbol || (key === 'BIST' ? '₺' : '$');
    const eq = document.getElementById('eq-' + key);
    if (eq) {
      const prev = (eq.dataset.value !== undefined && eq.dataset.value !== '')
        ? parseFloat(eq.dataset.value) : null;
      eq.textContent = money(s.live_equity) + ' ' + sym;
      if (prev !== null && Number(s.live_equity) !== prev) flashEl(eq, Number(s.live_equity) > prev);
      eq.dataset.value = s.live_equity;
    }
    const sum = document.getElementById('sum-' + key);
    if (sum) {
      const openTxt = s.open_count > 0
        ? 'Açık K/Z: ' + signed(s.unrealized_pnl) + money(Math.abs(s.unrealized_pnl)) + ' ' + sym
        : 'Açık K/Z: Yok';
      sum.textContent = openTxt +
        ' · Başlangıca Göre: ' + signed(s.total_pnl) + money(Math.abs(s.total_pnl)) + ' ' + sym +
        ' (' + signed(s.total_pnl_pct) + '%' + Math.abs(s.total_pnl_pct).toFixed(2) + ')' +
        ' · Boş Nakit: ' + money(s.cash) + ' ' + sym;
      sum.className = 'substat sum-line ' + (s.total_pnl >= 0 ? 'pos' : 'neg');
    }
    const meta = document.getElementById('meta-' + key);
    if (meta) {
      meta.textContent = 'Başlangıç: ' + (s.started_at_fmt || '-') +
        ' · Süre & Günlük Ort.: ' + Math.round(s.elapsed_hours || 0) + ' saat (' +
        signed(s.daily_avg) + money(Math.abs(s.daily_avg)) + ' ' + sym +
        ' / ' + signed(s.daily_avg_pct) + '%' + Math.abs(s.daily_avg_pct).toFixed(2) + ')';
    }
  });
}
function renderStrips(positions) {
  const groups = {CRYPTO: [], FUTURES: [], BIST: []};
  (positions || []).forEach(function(p) { if (groups[p.market]) groups[p.market].push(p); });
  Object.keys(groups).forEach(function(key) {
    const el = document.getElementById('posstrip-' + key);
    if (!el) return;
    if (!groups[key].length) {
      el.innerHTML = '<span class="pc-empty">Açık Pozisyon: Yok</span>';
      return;
    }
    el.innerHTML = groups[key].map(function(p) {
      const sym = p.cur_symbol || (p.market === 'BIST' ? '₺' : '$');
      const pnl = Number(p.gross_pnl || 0);
      const cls = pnl >= 0 ? 'pos' : 'neg';
      const sign = pnl >= 0 ? '+' : '-';
      const dir = p.market === 'FUTURES'
        ? ((p.direction || 'LONG') + ' ' + (p.leverage || 1) + 'x') : 'ALIM';
      return '<span class="poschip"><b>' + p.symbol + '</b>' +
        '<span class="pcdir">' + dir + '</span>' +
        '<span class="' + cls + '">' + sign + money(Math.abs(pnl)) + ' ' + sym + '</span>' +
        '<form method="post" action="/close_position" class="pcform">' +
        '<input type="hidden" name="market" value="' + p.market + '">' +
        '<input type="hidden" name="symbol" value="' + p.symbol + '">' +
        '<button type="submit" class="pcclose">Kapat</button></form></span>';
    }).join('');
  });
}
async function refreshMarkets() {
  try {
    const res = await fetch('/api/positions/pnl');
    if (!res.ok) return;
    const data = await res.json();
    updateMarkets(data.markets || {});
    renderStrips(data.positions || []);
  } catch (e) {}
}
const CHART_SYMBOLS = ['BTCUSDT', 'ETHUSDT', 'XU100'];
const CHART_INTERVALS = {BTCUSDT: '1h', ETHUSDT: '1h', XU100: '1h'};
const chartInstances = {};

function chartLabel(t, interval) {
  const d = new Date(t * 1000);
  const dd = String(d.getDate()).padStart(2, '0');
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  if (interval === '1d') return dd + '.' + mm;
  return dd + '.' + mm + ' ' + String(d.getHours()).padStart(2, '0') +
    ':' + String(d.getMinutes()).padStart(2, '0');
}
function chartMoney(v, symbol) {
  v = Number(v || 0);
  if (symbol === 'XU100') {
    return v.toLocaleString('tr-TR', {minimumFractionDigits: 2, maximumFractionDigits: 2}) + ' ₺';
  }
  return '$' + v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
async function loadChart(symbol, interval) {
  try {
    const res = await fetch('/api/market-chart?symbol=' + symbol + '&interval=' + interval);
    if (!res.ok) return;
    const d = await res.json();
    CHART_INTERVALS[symbol] = interval;
    const priceEl = document.getElementById('px-' + symbol);
    if (priceEl) priceEl.textContent = chartMoney(d.price, symbol);
    const chgEl = document.getElementById('chg-' + symbol);
    const change = Number(d.change_pct || 0);
    if (chgEl) {
      chgEl.textContent = (change >= 0 ? '+' : '') + change.toFixed(2) + '%';
      chgEl.className = 'ch-change ' + (change > 0 ? 'up' : change < 0 ? 'down' : 'flat');
    }
    const candles = d.candles || [];
    const labels = candles.map(function(x) { return chartLabel(x.t, interval); });
    const values = candles.map(function(x) { return x.c; });
    if (typeof Chart === 'undefined') return;
    const canvas = document.getElementById('chart-' + symbol);
    if (!canvas) return;
    const up = change >= 0;
    const color = up ? '#3fb950' : '#f85149';
    const fill = up ? 'rgba(63,185,80,.12)' : 'rgba(248,81,73,.12)';
    if (chartInstances[symbol]) {
      const ch = chartInstances[symbol];
      ch.data.labels = labels;
      ch.data.datasets[0].data = values;
      ch.data.datasets[0].borderColor = color;
      ch.data.datasets[0].backgroundColor = fill;
      ch.update('none');
      return;
    }
    chartInstances[symbol] = new Chart(canvas.getContext('2d'), {
      type: 'line',
      data: {labels: labels, datasets: [{
        data: values, borderColor: color, backgroundColor: fill,
        fill: true, tension: 0.3, pointRadius: 0, borderWidth: 2
      }]},
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        interaction: {mode: 'index', intersect: false},
        plugins: {
          legend: {display: false},
          tooltip: {
            callbacks: {
              title: function(items) { return items[0].label; },
              label: function(ctx) { return chartMoney(ctx.parsed.y, symbol); }
            }
          }
        },
        scales: {
          x: {ticks: {color: '#8b949e', maxTicksLimit: 6, font: {size: 10}}, grid: {display: false}},
          y: {position: 'right', ticks: {color: '#8b949e', maxTicksLimit: 5, font: {size: 10}},
              grid: {color: 'rgba(48,54,61,.6)'}}
        }
      }
    });
  } catch (e) {}
}
function setTf(symbol, interval, btn) {
  CHART_INTERVALS[symbol] = interval;
  if (btn && btn.parentElement) {
    btn.parentElement.querySelectorAll('.tf').forEach(function(b) {
      b.classList.toggle('active', b === btn);
    });
  }
  loadChart(symbol, interval);
}
async function refreshCharts() {
  for (const s of CHART_SYMBOLS) {
    await loadChart(s, CHART_INTERVALS[s] || '1h');
  }
}
async function autoSell(market, symbol, cell) {
  const key = market + '|' + symbol;
  if (TP_PENDING[key]) return;
  TP_PENDING[key] = true;
  try {
    const res = await fetch('/api/position/auto-sell', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({market, symbol})
    });
    if (res.ok) {
      const d = await res.json();
      const sym = d.cur_symbol || (d.currency === 'TRY' ? '₺' : '$');
      const valueCell = document.querySelector('[data-value-key="' + key + '"]');
      if (valueCell && typeof d.open_value === 'number') {
        valueCell.textContent = money(d.open_value) + ' ' + sym + ' → ' +
          money(d.live_value) + ' ' + sym;
      }
      const gross = (typeof d.gross_pnl === 'number') ? d.gross_pnl : d.net_pnl_usd;
      if (cell && typeof gross === 'number') {
        const net = (d.net_pnl_usd !== undefined) ? d.net_pnl_usd : gross;
        const sign = net >= 0 ? '+' : '-';
        cell.textContent = sign + money(Math.abs(net)) + ' ' + sym +
          ' (' + sign + '%' + Math.abs(d.pnl_pct).toFixed(2) + ')';
        cell.className = net >= 0 ? 'pos' : 'neg';
      }
      if (d.sold || d.locked) location.reload();
    }
  } catch (e) {}
  TP_PENDING[key] = false;
}
async function refreshPnl() {
  // Live equity cards (cash + open position value) for every market.
  await refreshMarkets();
  // Chart price/change refresh (candles are cached server-side 45s).
  await refreshCharts();
  // Every open position is checked against the full automatic exit rules
  // (tp switch, +2.2% TP, +1.2% breakeven lock, breakeven stop, -1.3% stop loss)
  // even when the manual "Kâr Yakala" switch is off.
  const cells = document.querySelectorAll('[data-pnl-key]');
  for (const cell of cells) {
    const key = cell.getAttribute('data-pnl-key') || '';
    const parts = key.split('|');
    if (parts.length < 2) continue;
    await autoSell(parts[0], parts.slice(1).join('|'), cell);
  }
}
refreshCharts();
setInterval(refreshPnl, 15000);

function triggerScanNow() {
  const btn = document.getElementById('btn-scan-now');
  const st = document.getElementById('scan-status');
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  btn.textContent = '⏳ Gönderiliyor...';
  if (st) st.textContent = '';
  fetch('/api/scan-now', { method: 'POST', headers: {'Content-Type': 'application/json'} })
    .then(r => r.json())
    .then(d => {
      if (d.ok) {
        btn.textContent = '✓ stek letildi';
        if (st) st.textContent = 'Bot ~10 sn içinde taramaya başlayacak';
      } else {
        btn.textContent = '⚠ Hata';
        if (st) st.textContent = d.error || 'Tetiklenemedi';
      }
      setTimeout(() => { btn.disabled = false; btn.textContent = '⚡ Scan Now'; }, 8000);
    })
    .catch(() => {
      btn.disabled = false;
      btn.textContent = '⚡ Scan Now';
      if (st) st.textContent = 'Bağlantı hatası';
    });
}
</script>
</body></html>"""


def _load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# --- Lightweight live-price fetchers (no ccxt / pandas / yfinance in the web app) ---

def _binance_price(symbol: str):
    """Binance public ticker (BTC/USDT -> BTCUSDT). Lightweight REST, short timeout."""
    try:
        r = requests.get(
            "https://data-api.binance.vision/api/v3/ticker/price",
            params={"symbol": symbol.replace("/", "")}, timeout=4,
        )
        if r.ok:
            return float(r.json()["price"])
    except Exception:
        pass
    return None


def _futures_price(symbol: str):
    """USDⓈ-M futures last price (Binance primary + geo-unrestricted fallbacks for Render US)."""
    clean = symbol.replace("/", "").replace(":USDT", "")
    base = clean[:-4] if clean.endswith("USDT") else clean

    # 1) Binance USD-M Futures (works from non-US regions)
    try:
        r = requests.get(
            "https://fapi.binance.com/fapi/v1/ticker/price",
            params={"symbol": clean}, timeout=3,
        )
        if r.ok:
            return float(r.json()["price"])
    except Exception:
        pass

    # 2) Gate.io USDT Perpetual (unrestricted from US/Render)
    try:
        r = requests.get(
            "https://api.gateio.ws/api/v4/futures/usdt/tickers",
            params={"contract": f"{base}_USDT"}, timeout=4,
        )
        if r.ok:
            arr = r.json()
            if isinstance(arr, list) and arr and arr[0].get("last"):
                return float(arr[0]["last"])
    except Exception:
        pass

    # 3) MEXC Futures (unrestricted from US/Render)
    try:
        r = requests.get(
            "https://contract.mexc.com/api/v1/contract/ticker",
            params={"symbol": f"{base}_USDT"}, timeout=4,
        )
        if r.ok:
            data = (r.json().get("data") or {})
            if isinstance(data, dict) and data.get("lastPrice"):
                return float(data["lastPrice"])
    except Exception:
        pass

    # 4) OKX Swap (unrestricted from US/Render)
    try:
        r = requests.get(
            "https://www.okx.com/api/v5/market/ticker",
            params={"instId": f"{base}-USDT-SWAP"}, timeout=4,
        )
        if r.ok:
            arr = (r.json().get("data") or [])
            if arr and arr[0].get("last"):
                return float(arr[0]["last"])
    except Exception:
        pass

    # 5) Bybit Linear & KuCoin Futures
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/tickers",
            params={"category": "linear", "symbol": clean}, timeout=4,
        )
        if r.ok:
            lst = ((r.json().get("result") or {}).get("list") or [])
            if lst and lst[0].get("lastPrice"):
                return float(lst[0]["lastPrice"])
    except Exception:
        pass

    try:
        r = requests.get(
            "https://api-futures.kucoin.com/api/v1/ticker",
            params={"symbol": f"{base}USDTM"}, timeout=4,
        )
        if r.ok:
            p = (r.json().get("data") or {}).get("price")
            if p is not None:
                return float(p)
    except Exception:
        pass

    # 6) 1000x kontrat fallback (?r. 1000PEPE/USDT -> PEPE/USDT spot fiyati * 1000)
    if base.startswith("1000") and len(base) > 4:
        spot_sym = f"{base[4:]}/USDT"
        p = _binance_price(spot_sym) or _kucoin_price(spot_sym) or _extra_spot_price(spot_sym)
        if p is not None and p > 0:
            return float(p) * 1000.0

    return _binance_price(symbol)


def _kucoin_price(symbol: str):
    """KuCoin level1 ticker (BTC/USDT -> BTC-USDT). Lightweight REST, short timeout."""
    try:
        r = requests.get(
            "https://api.kucoin.com/api/v1/market/orderbook/level1",
            params={"symbol": symbol.replace("/", "-")}, timeout=4,
        )
        if r.ok:
            p = (r.json().get("data") or {}).get("price")
            if p is not None:
                return float(p)
    except Exception:
        pass
    return None


def _yahoo_price(symbol: str):
    """Yahoo Finance chart API for BIST symbols (THYAO.IS). Lightweight REST."""
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"interval": "1m", "range": "5d"},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=5,
        )
        if r.ok:
            result = r.json()["chart"]["result"][0]
            closes = [c for c in (result["indicators"]["quote"][0].get("close") or [])
                      if c is not None]
            if closes:
                return float(closes[-1])
            meta = result.get("meta") or {}
            for k in ("regularMarketPrice", "chartPreviousClose", "previousClose"):
                if meta.get(k):
                    return float(meta[k])
    except Exception:
        pass
    return None


def _extra_spot_price(symbol: str):
    pair_usdt = symbol.replace("/", "").upper()
    pair_under = symbol.replace("/", "_").upper()
    for url in (
        f"https://api.mexc.com/api/v3/ticker/price?symbol={pair_usdt}",
        f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={pair_usdt}",
        f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={pair_under}",
    ):
        try:
            r = requests.get(url, timeout=4)
            if not r.ok:
                continue
            d = r.json()
            if isinstance(d, dict) and "price" in d:
                return float(d["price"])
            if isinstance(d, dict) and d.get("result", {}).get("list"):
                return float(d["result"]["list"][0]["lastPrice"])
            if isinstance(d, list) and d and "last" in d[0]:
                return float(d[0]["last"])
        except Exception:
            pass
    return None

def _get_live_price(market: str, symbol: str):
    """Latest price via light REST: Binance/KuCoin/MEXC/Bybit/Gate for crypto, fapi for futures."""
    m = (market or "").upper()
    if m == "CRYPTO":
        return _binance_price(symbol) or _kucoin_price(symbol) or _extra_spot_price(symbol)
    if m == "FUTURES":
        return _futures_price(symbol)
    if m == "BIST":
        return _yahoo_price(symbol)
    return None


# ---------------------------------------------------------------------------
# Live market charts (BTC / ETH / BIST 100)
# ---------------------------------------------------------------------------
_CHART_CACHE = {}
_CHART_PRICE_CACHE = {}
CHART_TTL = 45
CHART_PRICE_TTL = 15


def _cache_get(store, key, ttl):
    item = store.get(key)
    if item and (time.time() - item[0]) < ttl:
        return item[1]
    return None


def _cache_set(store, key, value):
    store[key] = (time.time(), value)
    return value


def _binance_chart(symbol, interval, limit=60):
    try:
        r = requests.get(
            "https://data-api.binance.vision/api/v3/klines",
            params={"symbol": symbol, "interval": interval, "limit": limit},
            timeout=8,
        )
        if r.ok:
            return [{"t": int(k[0] // 1000), "c": float(k[4])} for k in r.json()]
    except Exception:
        pass
    return []


def _bybit_chart(symbol, interval, limit=60):
    try:
        iv = {"1h": "60", "4h": "240", "1d": "D"}.get(interval, "60")
        r = requests.get(
            "https://api.bybit.com/v5/market/kline",
            params={"category": "spot", "symbol": symbol, "interval": iv, "limit": limit},
            timeout=8,
        )
        if r.ok:
            rows = (r.json().get("result") or {}).get("list") or []
            return [{"t": int(int(x[0]) // 1000), "c": float(x[4])}
                    for x in reversed(rows)]
    except Exception:
        pass
    return []


def _yahoo_chart(symbol, interval):
    """Last 60 closes for XU100. 4h is built by grouping 1h candles in fours."""
    try:
        import yfinance as yf
        if interval == "4h":
            h = yf.Ticker(symbol).history(period="60d", interval="1h", auto_adjust=False)
            if h is None or h.empty:
                return []
            h = h.reset_index()
            tcol = "Datetime" if "Datetime" in h.columns else "Date"
            out = []
            for i in range(0, len(h) - 3, 4):
                grp = h.iloc[i:i + 4]
                ts = grp.iloc[0][tcol]
                out.append({"t": int(ts.timestamp()), "c": float(grp.iloc[-1]["Close"])})
            return out[-60:]
        period = "60d" if interval == "1h" else "1y"
        yiv = "1h" if interval == "1h" else "1d"
        h = yf.Ticker(symbol).history(period=period, interval=yiv, auto_adjust=False)
        if h is None or h.empty:
            return []
        return [{"t": int(idx.timestamp()), "c": float(row["Close"])}
                for idx, row in h.iterrows()]
    except Exception as e:
        logger.warning(f"Yahoo chart hatasi ({symbol}, {interval}): {e}")
    return []


def _chart_series(symbol, interval):
    key = (symbol, interval)
    cached = _cache_get(_CHART_CACHE, key, CHART_TTL)
    if cached is not None:
        return cached
    if symbol in ("BTCUSDT", "ETHUSDT"):
        data = _binance_chart(symbol, interval)
        if not data:
            data = _bybit_chart(symbol, interval)
    else:
        data = _yahoo_chart("XU100.IS", interval)
    data = data[-60:]
    _cache_set(_CHART_CACHE, key, data)
    return data


def _chart_price(symbol, candles):
    cached = _cache_get(_CHART_PRICE_CACHE, symbol, CHART_PRICE_TTL)
    if cached is not None:
        return cached
    price = None
    if symbol in ("BTCUSDT", "ETHUSDT"):
        price = _binance_price(f"{symbol[:-4]}/USDT")
    if price is None and candles:
        price = float(candles[-1]["c"])
    return _cache_set(_CHART_PRICE_CACHE, symbol, price)


@app.route("/api/market-chart")
def api_market_chart():
    symbol = (request.args.get("symbol") or "BTCUSDT").upper()
    interval = (request.args.get("interval") or "1h").lower()
    if symbol not in ("BTCUSDT", "ETHUSDT", "XU100"):
        return jsonify(error="unsupported_symbol"), 400
    if interval not in ("1h", "4h", "1d"):
        interval = "1h"

    candles = _chart_series(symbol, interval)
    price = _chart_price(symbol, candles)
    change_pct = 0.0
    if candles and candles[0]["c"]:
        change_pct = (candles[-1]["c"] - candles[0]["c"]) / candles[0]["c"] * 100
    return jsonify(
        symbol=symbol,
        interval=interval,
        price=price,
        change_pct=round(change_pct, 2),
        currency="₺" if symbol == "XU100" else "$",
        candles=candles,
    )


def _get_portfolio():
    """Create a PortfolioManager bound to this dashboard's DB file."""
    from portfolio import PortfolioManager
    cfg = _load_config()
    cfg.setdefault("database", {})["path"] = DB_PATH
    return PortfolioManager(cfg), cfg


def _build_positions(rows, currencies, cfg=None):
    """Enrich open positions with live price, unrealized PnL and TP-switch state.

    Falls back to the entry price if a live quote cannot be fetched.
    """
    commissions = {
        m: float((cfg or {}).get("markets", {}).get(m, {}).get("commission_rate", 0.001))
        for m in ("BIST", "CRYPTO", "FUTURES")
    }
    result = []
    for p in rows:
        entry = float(p["entry_price"] or 0)
        qty = float(p["quantity"] or 0)

        current = None
        try:
            current = _get_live_price(p["market"], p["symbol"])
        except Exception:
            current = None
        if current is None or current <= 0:
            current = entry

        keys = p.keys() if hasattr(p, "keys") else []
        is_futures = str(p["market"]).upper() == "FUTURES"
        direction = (p["side"] if "side" in keys and p["side"] else "LONG")
        leverage = int(p["leverage"]) if "leverage" in keys and p["leverage"] else 1
        margin_usd = float(p["margin_usd"]) if "margin_usd" in keys and p["margin_usd"] else 0.0
        liquidation = float(p["liquidation_price"]) if "liquidation_price" in keys and p["liquidation_price"] else 0.0

        if is_futures:
            gross = ((current - entry) if str(direction).upper() == "LONG"
                     else (entry - current)) * qty
            pnl_amount = gross
            pnl_pct = (gross / margin_usd * 100) if margin_usd > 0 else 0.0
            open_value = margin_usd
            live_value = margin_usd + gross
        else:
            if entry > 0:
                pnl_amount = (current - entry) * qty
                pnl_pct = ((current - entry) / entry) * 100
            else:
                pnl_amount = 0.0
                pnl_pct = 0.0
            open_value = entry * qty
            live_value = current * qty

        exit_fee = round(current * qty * commissions.get(p["market"], 0.001), 2)
        net_pnl_usd = pnl_amount - exit_fee

        tp_enabled = bool(p["tp_switch_enabled"]) if "tp_switch_enabled" in keys else False
        tp_target = float(p["tp_target_usd"]) if "tp_target_usd" in keys and p["tp_target_usd"] is not None else 2.0
        strategy_id = int(p["strategy_id"]) if "strategy_id" in keys and p["strategy_id"] else 1
        strategy_name = (p["strategy_name"] if "strategy_name" in keys and p["strategy_name"]
                         else "SALMA-TRF-1H")

        if is_futures:
            badge_text = f"FUTURES · {str(direction).upper()} {leverage}x"
            badge_cls = "badge-fut-long" if str(direction).upper() == "LONG" else "badge-fut-short"
        elif str(p["market"]).upper() == "BIST":
            badge_text = "BIST"
            badge_cls = "badge-bist"
        else:
            badge_text = "SPOT"
            badge_cls = "badge-spot"

        result.append({
            "market": p["market"],
            "symbol": p["symbol"],
            "key": f'{p["market"]}|{p["symbol"]}',
            "quantity": qty,
            "entry_price": entry,
            "entry_time": p["entry_time"],
            "entry_time_fmt": fmt_dt(p["entry_time"]),
            "current_price": current,
            "open_value": open_value,
            "live_value": live_value,
            "pnl_amount": pnl_amount,
            "pnl_pct": pnl_pct,
            "net_pnl_usd": net_pnl_usd,
            "currency": currencies.get(p["market"], ""),
            "cur_symbol": "₺" if str(p["market"]).upper() == "BIST" else "$",
            "direction": str(direction).upper(),
            "leverage": leverage,
            "margin_usd": margin_usd,
            "liquidation_price": liquidation,
            "is_futures": is_futures,
            "badge_text": badge_text,
            "badge_cls": badge_cls,
            "tp_enabled": tp_enabled,
            "tp_target_usd": tp_target,
            "strategy_id": strategy_id,
            "strategy_name": strategy_name,
        })
    return result


def _send_manual_sell_tg(cfg, trade, price, reason="MANUEL SATIŞ", extra_note=""):
    """Send a dedicated sell notification to Telegram."""
    tg = cfg.get("telegram", {})
    token = (os.environ.get("TELEGRAM_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN")
             or tg.get("fallback_token"))
    chat = os.environ.get("TELEGRAM_CHAT_ID") or tg.get("fallback_chat_id")
    if not token or not chat:
        return
    currency = {"BIST": "TRY", "CRYPTO": "USDT"}.get(trade.market, "")
    text = (
        f"🔴 <b>{reason}</b>\n"
        f"🏷️ Strateji: <b>{getattr(trade, 'strategy_name', 'SALMA-TRF-1H')}</b>\n"
        f"📊 <b>Sembol:</b> {trade.symbol}\n"
        f"📦 <b>Miktar:</b> {trade.quantity:.6f}\n"
        f"💵 <b>Fiyat:</b> {fmt_price(price)} {currency}\n"
        f"💰 <b>Kâr/Zarar:</b> {trade.pnl:+.2f} ({trade.pnl_pct:+.2f}%)\n"
        f"💼 <b>Güncel Bakiye:</b> {trade.balance_after:.2f} {currency}"
        f"{extra_note}"
    )
    try:
        import requests
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        logger.warning(f"Telegram manuel satis bildirimi gonderilemedi: {e}")


def _persist_db(message="Otomatik pozisyon kapatma - trading_bot.db guncellendi"):
    """Push the updated trading_bot.db to GitHub main via the Contents API.

    Missing GITHUB_TOKEN logs a warning (never raises); local file stays valid.
    """
    try:
        ok = github_sync.push_db(DB_PATH, message=message)
        if not ok:
            logger.warning("trading_bot.db GitHub'a gonderilemedi; yerel dosya guncel.")
        return ok
    except Exception as e:
        logger.warning(f"DB persist hatasi: {e}")
        return False


def _pull_latest_db():
    """Pull the authoritative DB from GitHub if the last pull is older than 15s."""
    try:
        github_sync.pull_if_stale(DB_PATH, max_age_seconds=15)
    except Exception as e:
        logger.debug(f"DB pull atlandi: {e}")


def _ensure_schema(con):
    """Make sure TP-switch / exit-reason columns exist for older DB files."""
    for ddl in (
        "ALTER TABLE positions ADD COLUMN breakeven_locked INTEGER DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN tp_switch_enabled INTEGER DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN tp_target_usd REAL DEFAULT 2.0",
        "ALTER TABLE positions ADD COLUMN side TEXT DEFAULT 'LONG'",
        "ALTER TABLE positions ADD COLUMN leverage INTEGER DEFAULT 1",
        "ALTER TABLE positions ADD COLUMN margin_usd REAL DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN liquidation_price REAL DEFAULT 0",
        "ALTER TABLE trades ADD COLUMN exit_reason TEXT DEFAULT ''",
        "ALTER TABLE trades ADD COLUMN fee REAL DEFAULT 0",
        "ALTER TABLE trades ADD COLUMN direction TEXT DEFAULT 'LONG'",
        "ALTER TABLE trades ADD COLUMN leverage INTEGER DEFAULT 1",
        "ALTER TABLE trades ADD COLUMN margin_usd REAL DEFAULT 0",
        "ALTER TABLE trades ADD COLUMN liquidation_price REAL DEFAULT 0",
        "ALTER TABLE trades ADD COLUMN strategy_id INTEGER DEFAULT 1",
        "ALTER TABLE trades ADD COLUMN strategy_name TEXT DEFAULT 'SALMA-TRF-1H'",
        "ALTER TABLE positions ADD COLUMN strategy_id INTEGER DEFAULT 1",
        "ALTER TABLE positions ADD COLUMN strategy_name TEXT DEFAULT 'SALMA-TRF-1H'",
        "ALTER TABLE positions ADD COLUMN strategy_alerted INTEGER DEFAULT 0",
        "ALTER TABLE balances ADD COLUMN started_at TEXT",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError:
            pass
    try:
        con.execute("UPDATE trades SET strategy_id = 1 WHERE strategy_id IS NULL")
        con.execute("UPDATE trades SET strategy_name = 'SALMA-TRF-1H' "
                    "WHERE strategy_name IS NULL OR TRIM(strategy_name) = ''")
        con.execute("UPDATE positions SET strategy_id = 1 WHERE strategy_id IS NULL")
        con.execute("UPDATE positions SET strategy_name = 'SALMA-TRF-1H' "
                    "WHERE strategy_name IS NULL OR TRIM(strategy_name) = ''")
    except sqlite3.OperationalError:
        pass
    con.commit()


_GAP_RE = re.compile(r"GAP:\s*-%([0-9.]+)")


def _trade_gap_pct(t):
    """Return the realized slippage % of a STOP_LOSS trade, or None.

    New trades carry an explicit ``STOP_LOSS | GAP: -%X.XX`` note; older spot /
    BIST records are inferred from their price-based pnl_pct.
    """
    reason = str(t.get("exit_reason") or "")
    m = _GAP_RE.search(reason)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    if reason.upper().startswith("STOP_LOSS"):
        market = str(t.get("market") or "").upper()
        try:
            loss = abs(float(t.get("pnl_pct") or 0))
        except (TypeError, ValueError):
            return None
        if market == "BIST" and loss >= 5.5:
            return loss
        if market == "CRYPTO" and loss >= 2.4:
            return loss
    return None


def _trade_fee(t, cfg=None):
    """One-way commission for a trade row (fee -> commission -> recomputed)."""
    try:
        fee = float(t.get("fee") or 0)
    except (TypeError, ValueError):
        fee = 0.0
    if fee > 0:
        return fee
    try:
        fee = float(t.get("commission") or 0)
    except (TypeError, ValueError):
        fee = 0.0
    if fee > 0:
        return fee
    market = str(t.get("market") or "").upper()
    mcfg = (cfg or {}).get("markets", {}).get(market, {})
    rate = float(mcfg.get("commission_rate", 0.0))
    min_fee = float(mcfg.get("min_commission", 0.0))
    notional = float(t.get("quantity") or 0) * float(t.get("price") or 0)
    if notional <= 0:
        return 0.0
    return max(notional * rate, min_fee)


def _market_stats(positions, cash_by_market, initial_by_market, cfg=None, started_by_market=None):
    """Per-market live equity block: cash + open position value.

    Open-position entry commissions are added back to cash so the equity view
    matches "initial - position cost + current value" (the fee is realized only
    when the position closes).
    """
    markets_cfg = (cfg or {}).get("markets", {})
    started_by_market = started_by_market or {}
    now = datetime.now(TR_TZ)
    stats = {}
    for market in ("CRYPTO", "FUTURES", "BIST"):
        ps = [p for p in positions if p["market"] == market]
        cash = float(cash_by_market.get(market) or 0.0)
        initial = float(initial_by_market.get(market) or 0.0)
        mcfg = markets_cfg.get(market, {})
        rate = float(mcfg.get("commission_rate", 0.0))
        min_fee = float(mcfg.get("min_commission", 0.0))
        entry_fees = 0.0
        if market != "FUTURES":
            for p in ps:
                notional = float(p["entry_price"]) * float(p["quantity"])
                entry_fees += max(notional * rate, min_fee)
        cash_view = cash + entry_fees
        open_value = sum(float(p["live_value"]) for p in ps)
        unrealized = sum(float(p["net_pnl_usd"]) for p in ps)
        live_equity = cash_view + open_value
        total_pnl = live_equity - initial
        total_pnl_pct = (total_pnl / initial * 100) if initial else 0.0

        started_raw = started_by_market.get(market) or CASH_SPLIT_AT
        try:
            started_dt = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=TR_TZ)
        except (ValueError, TypeError):
            started_dt = now
        elapsed_hours = max(0.0, (now - started_dt.astimezone(TR_TZ)).total_seconds() / 3600.0)
        days = elapsed_hours / 24.0
        daily_avg = (total_pnl / days) if days > 0 else 0.0
        daily_avg_pct = (total_pnl_pct / days) if days > 0 else 0.0

        stats[market] = {
            "cash": round(cash_view, 2),
            "real_cash": round(cash, 2),
            "open_value": round(open_value, 2),
            "live_equity": round(live_equity, 2),
            "unrealized_pnl": round(unrealized, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pnl_pct, 2),
            "initial_balance": round(initial, 2),
            "open_count": len(ps),
            "cur_symbol": "₺" if market == "BIST" else "$",
            "started_at": started_dt.isoformat(),
            "started_at_fmt": fmt_dt(started_dt.isoformat()),
            "elapsed_hours": round(elapsed_hours, 1),
            "daily_avg": round(daily_avg, 2),
            "daily_avg_pct": round(daily_avg_pct, 2),
        }
    return stats


@app.route("/")
def index():
    _pull_latest_db()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row  # Enable column name access
    _ensure_schema(con)
    _ensure_started_at(con)
    cfg = _load_config()
    cur = con.cursor()
    bal_rows = cur.execute(
        "SELECT market, currency, initial_balance, current_balance, started_at "
        "FROM balances").fetchall()
    bals = {r["market"]: r["current_balance"] for r in bal_rows}
    initials = {r["market"]: r["initial_balance"] for r in bal_rows}
    started = {r["market"]: (r["started_at"] or CASH_SPLIT_AT) for r in bal_rows}
    currencies = {r["market"]: r["currency"] for r in bal_rows}
    raw_positions = cur.execute("SELECT * FROM positions ORDER BY rowid DESC").fetchall()

    # Trade history: from the cash-split start onwards, server-side paging/filter.
    start_candidates = [CASH_SPLIT_AT] + [v for v in started.values() if v]
    start_iso = min(start_candidates)
    side_filter = (request.args.get("side") or "ALL").upper()
    if side_filter not in ("ALL", "BUY", "SELL"):
        side_filter = "ALL"
    strat_filter = (request.args.get("strat") or "ALL").strip().upper()
    valid_strats = ("ALL", "1", "2", "3", "4")
    if strat_filter not in valid_strats:
        strat_filter = "ALL"
    mkt_filter = (request.args.get("mkt") or "ALL").strip().upper()
    if mkt_filter == "SPOT":
        mkt_filter = "CRYPTO"
    if mkt_filter not in ("ALL", "BIST", "CRYPTO", "FUTURES"):
        mkt_filter = "ALL"
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    page = max(1, page)

    base_where = "timestamp >= ?"
    base_args = [start_iso]
    where = base_where
    where_args = list(base_args)
    if side_filter != "ALL":
        where += " AND side LIKE ?"
        where_args.append(side_filter + "%")
    if strat_filter != "ALL":
        where += " AND COALESCE(strategy_id, 1) = ?"
        where_args.append(int(strat_filter))
    if mkt_filter != "ALL":
        where += " AND UPPER(market) = ?"
        where_args.append(mkt_filter)

    total_count = cur.execute(
        f"SELECT COUNT(*) FROM trades WHERE {where}", where_args).fetchone()[0]
    total_pages = max(1, (total_count + TRADES_PAGE_SIZE - 1) // TRADES_PAGE_SIZE)
    page = min(page, total_pages)
    offset = (page - 1) * TRADES_PAGE_SIZE

    trade_rows = cur.execute(
        f"SELECT * FROM trades WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        where_args + [TRADES_PAGE_SIZE, offset]).fetchall()
    trades = [dict(r) for r in trade_rows]
    for t in trades:
        t["gap_pct"] = _trade_gap_pct(t)
        t["fee_display"] = _trade_fee(t, cfg)
        t["fee_cur"] = "₺" if str(t.get("market") or "").upper() == "BIST" else "$"

    trade_counts = {
        "ALL": cur.execute(
            f"SELECT COUNT(*) FROM trades WHERE {base_where}", base_args).fetchone()[0],
        "BUY": cur.execute(
            f"SELECT COUNT(*) FROM trades WHERE {base_where} AND side LIKE 'BUY%'",
            base_args).fetchone()[0],
        "SELL": cur.execute(
            f"SELECT COUNT(*) FROM trades WHERE {base_where} AND side LIKE 'SELL%'",
            base_args).fetchone()[0],
    }
    mkt_counts = {
        "ALL": trade_counts["ALL"],
        "BIST": cur.execute(f"SELECT COUNT(*) FROM trades WHERE {base_where} AND UPPER(market) = 'BIST'", base_args).fetchone()[0],
        "CRYPTO": cur.execute(f"SELECT COUNT(*) FROM trades WHERE {base_where} AND UPPER(market) = 'CRYPTO'", base_args).fetchone()[0],
        "FUTURES": cur.execute(f"SELECT COUNT(*) FROM trades WHERE {base_where} AND UPPER(market) = 'FUTURES'", base_args).fetchone()[0],
    }
    page_numbers = _page_numbers(page, total_pages)

    # Strategy filter tabs + per-strategy realized PnL summary.
    from strategies import strategy_config as _strategy_cfg
    open_by_strat = {}
    for rp in raw_positions:
        try:
            sid = int(rp["strategy_id"] or 1)
        except (KeyError, IndexError, TypeError, ValueError):
            sid = 1
        open_by_strat[sid] = open_by_strat.get(sid, 0) + 1
    strat_rows = cur.execute(
        "SELECT COALESCE(strategy_id, 1) AS sid, "
        "       COALESCE(strategy_name, 'SALMA-TRF-1H') AS sname, "
        "       SUM(CASE WHEN side LIKE 'SELL%' THEN 1 ELSE 0 END) AS closed, "
        "       SUM(CASE WHEN side LIKE 'SELL%' AND pnl > 0 THEN 1 ELSE 0 END) AS wins, "
        "       SUM(CASE WHEN side LIKE 'SELL%' THEN pnl ELSE 0 END) AS pnl "
        "FROM trades WHERE timestamp >= ? "
        "GROUP BY COALESCE(strategy_id, 1), COALESCE(strategy_name, 'SALMA-TRF-1H')",
        [start_iso]).fetchall()
    by_strat = {}
    for row in strat_rows:
        by_strat[int(row["sid"] or 1)] = dict(row)
    strategy_list = []
    strategy_summary = []
    for sid in (1, 2, 3, 4):
        conf = _strategy_cfg(cfg, sid) if isinstance(cfg, dict) else {}
        name = conf.get("name") or f"Strateji {sid}"
        row = by_strat.get(sid, {})
        count = cur.execute(
            "SELECT COUNT(*) FROM trades WHERE timestamp >= ? "
            "AND COALESCE(strategy_id, 1) = ?", [start_iso, sid]).fetchone()[0]
        strategy_list.append({"id": sid, "name": name, "count": int(count or 0)})
        strategy_summary.append({
            "id": sid, "name": row.get("sname") or name,
            "closed": int(row.get("closed") or 0),
            "wins": int(row.get("wins") or 0),
            "pnl": float(row.get("pnl") or 0.0),
            "open_count": open_by_strat.get(sid, 0),
        })

    radar = cur.execute("SELECT * FROM radar").fetchall()
    con.close()

    positions = _build_positions(raw_positions, currencies, cfg)
    market_stats = _market_stats(positions, bals, initials, cfg, started)
    bist_pos = sum(1 for p in positions if p["market"] == "BIST")
    crypto_pos = sum(1 for p in positions if p["market"] == "CRYPTO")
    futures_pos = sum(1 for p in positions if p["market"] == "FUTURES")
    min_score = int(((cfg.get("strategy", {}) or {}).get("risk_rules", {}) or {})
                    .get("min_signal_score", 65))
    return render_template_string(
        HTML,
        bist_bal=bals.get("BIST", 200000.0),
        crypto_bal=bals.get("CRYPTO", 1500.0),
        futures_bal=bals.get("FUTURES", 500.0),
        stats=market_stats,
        bist_pos=bist_pos, crypto_pos=crypto_pos, futures_pos=futures_pos,
        positions=positions, trades=trades, radar=radar, mkt_filter=mkt_filter, mkt_counts=mkt_counts,
        min_score=min_score,
        side_filter=side_filter, trade_counts=trade_counts,
        strat_filter=strat_filter, strategy_list=strategy_list,
        strategy_summary=strategy_summary,
        page=page, total_pages=total_pages, total_count=total_count,
        page_numbers=page_numbers, trade_start_fmt=fmt_dt(start_iso),
    )


@app.route("/close_position", methods=["POST"])
def close_position():
    market = (request.form.get("market") or "").strip().upper()
    symbol = (request.form.get("symbol") or "").strip()
    if not market or not symbol:
        return redirect(url_for("index"), code=303)

    _pull_latest_db()
    pm, cfg = _get_portfolio()
    if not pm.has_position(market, symbol):
        return redirect(url_for("index"), code=303)

    # Live market price (fallback to entry price on failure)
    price = None
    try:
        price = _get_live_price(market, symbol)
    except Exception:
        price = None
    if price is None or price <= 0:
        pos = pm.get_position(market, symbol)
        price = float(pos.entry_price) if pos else None
    if price is None:
        return redirect(url_for("index"), code=303)

    # PortfolioManager's generic message is suppressed (notify=False); we send
    # one dedicated message below. Serialise with the TP-switch endpoint so a
    # position cannot be closed twice.
    with _SELL_LOCK:
        if not pm.has_position(market, symbol):
            return redirect(url_for("index"), code=303)
        trade = pm.execute_sell(market, symbol, price,
                                exit_reason="MANUAL_CLOSE", notify=False)

    if trade:
        _send_manual_sell_tg(cfg, trade, price)
        _persist_db()

    return redirect(url_for("index"), code=303)


@app.route("/api/position/tp-switch", methods=["POST"])
def api_tp_switch():
    data = request.get_json(silent=True) or request.form
    market = (data.get("market") or "").strip().upper()
    symbol = (data.get("symbol") or "").strip()
    try:
        target = max(0.1, float(data.get("target_usd") or 2.0))
    except (TypeError, ValueError):
        target = 2.0
    enabled = 1 if str(data.get("enabled")).strip().lower() in ("1", "true", "on", "yes") else 0
    if not market or not symbol:
        return jsonify(ok=False, error="missing_params"), 400

    _pull_latest_db()
    pm, _ = _get_portfolio()
    if not pm.has_position(market, symbol):
        return jsonify(ok=False, error="no_position"), 404
    pm.update_position_tp_switch(market, symbol, enabled, target)
    _persist_db()
    logger.info(f"TP switch {market} {symbol}: enabled={enabled} target={target:.2f}$")
    return jsonify(ok=True, enabled=enabled, target_usd=target)


def _net_pnl_usd(pm, market, pos, price):
    qty = float(pos.quantity)
    entry = float(pos.entry_price)
    fee = pm.calculate_commission(market, price * qty)
    if market == "FUTURES":
        direction = str(getattr(pos, "side", "LONG") or "LONG").upper()
        gross = ((price - entry) if direction == "LONG" else (entry - price)) * qty
        return gross - fee
    return (price - entry) * qty - fee


@app.route("/api/positions/pnl")
def api_positions_pnl():
    _pull_latest_db()
    pm, _ = _get_portfolio()
    started_map = {}
    try:
        con = sqlite3.connect(DB_PATH)
        for m, s in con.execute("SELECT market, started_at FROM balances").fetchall():
            started_map[m] = s or CASH_SPLIT_AT
        con.close()
    except sqlite3.Error:
        started_map = {}
    now = datetime.now(TR_TZ)
    out = []
    markets_out = {}
    for market in ("CRYPTO", "FUTURES", "BIST"):
        cash = float(pm.get_balance(market) or 0.0)
        initial = float(pm.get_initial_balance(market) or 0.0)
        open_sum = 0.0
        unreal_sum = 0.0
        entry_fees = 0.0
        position_count = 0
        for pos in pm.get_open_positions(market):
            try:
                price = _get_live_price(market, pos.symbol)
            except Exception:
                price = None
            if price is None or price <= 0:
                price = float(pos.entry_price)
            entry = float(pos.entry_price)
            qty = float(pos.quantity)
            is_fut = market == "FUTURES"
            direction = str(getattr(pos, "side", "LONG") or "LONG").upper()
            leverage = int(getattr(pos, "leverage", 1) or 1)
            margin = float(getattr(pos, "margin_usd", 0) or 0.0)
            if is_fut:
                gross = ((price - entry) if direction == "LONG" else (entry - price)) * qty
                open_value, live_value = margin, margin + gross
                pnl_pct = (gross / margin * 100) if margin > 0 else 0.0
            else:
                gross = (price - entry) * qty
                open_value, live_value = entry * qty, price * qty
                pnl_pct = (gross / open_value * 100) if open_value > 0 else 0.0
            fee = pm.calculate_commission(market, price * qty)
            net = gross - fee
            open_sum += live_value
            unreal_sum += net
            position_count += 1
            if market != "FUTURES":
                entry_fees += pm.calculate_commission(market, entry * qty)
            out.append({
                "market": market,
                "symbol": pos.symbol,
                "key": f"{market}|{pos.symbol}",
                "current_price": price,
                "open_value": round(open_value, 2),
                "live_value": round(live_value, 2),
                "gross_pnl": round(gross, 2),
                "net_pnl_usd": round(net, 2),
                "pnl_pct": round(pnl_pct, 2),
                "direction": direction,
                "leverage": leverage,
                "margin_usd": round(margin, 2),
                "liquidation_price": float(getattr(pos, "liquidation_price", 0) or 0),
                "currency": "TRY" if market == "BIST" else "USDT",
                "cur_symbol": "₺" if market == "BIST" else "$",
                "tp_enabled": bool(int(pos.tp_switch_enabled or 0)),
                "tp_target_usd": float(pos.tp_target_usd or 2.0),
            })
        cash_view = cash + entry_fees
        live_equity = cash_view + open_sum
        total_pnl = live_equity - initial
        total_pct = (total_pnl / initial * 100) if initial else 0.0
        started_raw = started_map.get(market) or CASH_SPLIT_AT
        try:
            started_dt = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=TR_TZ)
        except (ValueError, TypeError):
            started_dt = now
        elapsed_hours = max(0.0, (now - started_dt.astimezone(TR_TZ)).total_seconds() / 3600.0)
        days = elapsed_hours / 24.0
        daily_avg = (total_pnl / days) if days > 0 else 0.0
        daily_avg_pct = (total_pct / days) if days > 0 else 0.0
        markets_out[market] = {
            "cash": round(cash_view, 2),
            "real_cash": round(cash, 2),
            "open_value": round(open_sum, 2),
            "live_equity": round(live_equity, 2),
            "unrealized_pnl": round(unreal_sum, 2),
            "total_pnl": round(total_pnl, 2),
            "total_pnl_pct": round(total_pct, 2),
            "initial_balance": round(initial, 2),
            "open_count": position_count,
            "cur_symbol": "₺" if market == "BIST" else "$",
            "currency": "TRY" if market == "BIST" else "USDT",
            "started_at": started_dt.isoformat(),
            "started_at_fmt": fmt_dt(started_dt.isoformat()),
            "elapsed_hours": round(elapsed_hours, 1),
            "daily_avg": round(daily_avg, 2),
            "daily_avg_pct": round(daily_avg_pct, 2),
        }
    return jsonify(positions=out, markets=markets_out)


AUTO_EXIT_REASONS = {"MANUAL_TP_SWITCH", "TAKE_PROFIT", "BREAKEVEN_STOP", "STOP_LOSS"}


@app.route("/api/position/auto-sell", methods=["POST"])
def api_auto_sell():
    """15s fully-automatic exit check for one open position.

    Applies the same rules as LiveEngine.evaluate_exit but using live ticker
    prices only (no candles): tp switch -> take profit -> breakeven lock ->
    breakeven stop -> stop loss. Persists the breakeven lock and pushes the DB.
    The optional ``exit_reason`` sent by the client is accepted only when it
    matches the rule that actually triggered.
    """
    data = request.get_json(silent=True) or request.form
    market = (data.get("market") or "").strip().upper()
    symbol = (data.get("symbol") or "").strip()
    requested_reason = str(data.get("exit_reason") or "").strip().upper()
    if not market or not symbol:
        return jsonify(sold=False, error="missing_params"), 400

    _pull_latest_db()
    # Double-sell protection: one check/close per position at a time.
    if not _SELL_LOCK.acquire(blocking=False):
        return jsonify(sold=False, reason="busy")
    try:
        pm, cfg = _get_portfolio()
        pos = pm.get_position(market, symbol)
        if pos is None:
            return jsonify(sold=False, reason="no_position")
        try:
            price = _get_live_price(market, symbol)
        except Exception:
            price = None
        if price is None or price <= 0:
            return jsonify(sold=False, reason="no_price")

        entry = float(pos.entry_price)
        qty = float(pos.quantity)
        fee = pm.calculate_commission(market, price * qty)
        is_fut = market == "FUTURES"
        direction = str(getattr(pos, "side", "LONG") or "LONG").upper()
        leverage = int(getattr(pos, "leverage", 1) or 1)
        margin = float(getattr(pos, "margin_usd", 0) or 0.0)
        liquidation = float(getattr(pos, "liquidation_price", 0) or 0.0)
        currency = "TRY" if market == "BIST" else "USDT"
        cur_symbol = "₺" if market == "BIST" else "$"
        if is_fut:
            gross_pnl = ((price - entry) if direction == "LONG" else (entry - price)) * qty
            open_value, live_value = margin, margin + gross_pnl
        else:
            gross_pnl = (price - entry) * qty
            open_value, live_value = entry * qty, price * qty
        open_value = round(open_value, 2)
        live_value = round(live_value, 2)
        gross_pnl = round(gross_pnl, 2)

        # Same shared rules as LiveEngine.evaluate_exit.
        res = evaluate_position_exit(
            market, entry, qty, price, fee,
            tp_switch_enabled=getattr(pos, "tp_switch_enabled", 0),
            tp_target_usd=getattr(pos, "tp_target_usd", 2.0),
            breakeven_locked=getattr(pos, "breakeven_locked", 0),
            stop_loss=getattr(pos, "stop_loss", 0) or 0,
            risk_rules=cfg.get("strategy", {}).get("risk_rules", {}),
            direction=direction,
            leverage=leverage,
            margin_usd=margin,
            highest_price=float(getattr(pos, "highest_price", 0) or 0),
            take_profit=float(getattr(pos, "take_profit", 0) or 0),
            strategy_id=int(getattr(pos, "strategy_id", 1) or 1),
        )
        net = res["net_pnl_usd"]
        pnl_pct = res["pnl_pct"]

        # Persist a fresh breakeven lock even when there is no exit.
        locked_now = False
        if res["lock_breakeven"]:
            be_stop = res["breakeven_stop"]
            pm.update_position_breakeven(market, symbol, 1, be_stop)
            pos.breakeven_locked = 1
            pos.stop_loss = be_stop
            locked_now = True
            logger.info(f"Breakeven kilitlendi: {market} {symbol} stop={be_stop:.8g}")

        computed = res["reason"] if res["sell"] else ""
        if not computed:
            if locked_now:
                _persist_db()
            return jsonify(
                sold=False, locked=locked_now, exit_reason=None,
                net_pnl_usd=round(net, 2), pnl_pct=round(pnl_pct, 2),
                current_price=price, currency=currency, cur_symbol=cur_symbol,
                open_value=open_value, live_value=live_value, gross_pnl=gross_pnl,
                direction=direction, leverage=leverage, margin_usd=round(margin, 2),
                liquidation_price=liquidation,
            )

        # Accept the client-supplied label only if it matches the triggered rule.
        reason = computed
        if requested_reason in AUTO_EXIT_REASONS and requested_reason == computed:
            reason = requested_reason

        # Stop-loss slippage / gap detection (same thresholds as live_runner).
        gap_note = ""
        if computed == "STOP_LOSS":
            is_gap, actual_gap, target_gap = detect_stop_slippage(
                market, entry, price, direction,
                cfg.get("strategy", {}).get("risk_rules", {}),
            )
            if is_gap:
                reason = f"STOP_LOSS | GAP: -%{actual_gap:.2f}"
                gap_note = (f"\n⚠️ Uyarı: Hedef stop (-%{target_gap:.2f}) "
                            f"ani hareketle aşıldı (-%{actual_gap:.2f})")

        trade = pm.execute_sell(market, symbol, price, exit_reason=reason, notify=False)
        if not trade:
            return jsonify(sold=False, reason="sell_failed", net_pnl_usd=round(net, 2))
        _send_manual_sell_tg(cfg, trade, price, reason=reason, extra_note=gap_note)
        _persist_db()
        logger.info(f"AUTO SELL {market} {symbol} @ {price} reason={reason} net={net:+.2f}$")
        return jsonify(
            sold=True, exit_reason=reason, pnl=round(trade.pnl, 2),
            net_pnl_usd=round(net, 2), pnl_pct=round(pnl_pct, 2),
            current_price=price, currency=currency, cur_symbol=cur_symbol,
            open_value=open_value, live_value=live_value, gross_pnl=gross_pnl,
            direction=direction, leverage=leverage, margin_usd=round(margin, 2),
            liquidation_price=liquidation, locked=locked_now,
        )
    finally:
        _SELL_LOCK.release()


@app.route("/api/position/trigger-tp-sell", methods=["POST"])
def api_trigger_tp_sell():
    data = request.get_json(silent=True) or request.form
    market = (data.get("market") or "").strip().upper()
    symbol = (data.get("symbol") or "").strip()
    if not market or not symbol:
        return jsonify(sold=False, error="missing_params"), 400

    _pull_latest_db()
    # Double-sell protection: only one close per position, re-checked under lock.
    if not _SELL_LOCK.acquire(blocking=False):
        return jsonify(sold=False, reason="busy")
    try:
        pm, cfg = _get_portfolio()
        pos = pm.get_position(market, symbol)
        if pos is None:
            return jsonify(sold=False, reason="no_position")
        if not int(pos.tp_switch_enabled or 0):
            return jsonify(sold=False, reason="switch_off")
        try:
            price = _get_live_price(market, symbol)
        except Exception:
            price = None
        if price is None or price <= 0:
            return jsonify(sold=False, reason="no_price")
        net = _net_pnl_usd(pm, market, pos, price)
        target = float(pos.tp_target_usd or 2.0)
        if net < target:
            return jsonify(sold=False, reason="below_target", net_pnl_usd=round(net, 2))

        trade = pm.execute_sell(market, symbol, price,
                                exit_reason="MANUAL_TP_SWITCH", notify=False)
        if not trade:
            return jsonify(sold=False, reason="sell_failed")
        _send_manual_sell_tg(cfg, trade, price, reason="KÂR YAKALA")
        _persist_db()
        logger.info(f"TP switch sell {market} {symbol} @ {price} net={net:+.2f}$")
        return jsonify(sold=True, pnl=round(trade.pnl, 2), net_pnl_usd=round(net, 2))
    finally:
        _SELL_LOCK.release()




@app.route("/api/scan-now", methods=["POST"])
def api_scan_now():
    ok, info = github_sync.trigger_remote_scan(source="render_dashboard")
    if ok:
        return jsonify({"ok": True, "requested_at": info})
    return jsonify({"ok": False, "error": info}), 500


if __name__ == "__main__":
    github_sync.pull_db(DB_PATH)  # start from the authoritative GitHub copy
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
