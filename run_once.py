import os, sys, json
from datetime import datetime, timezone, timedelta
from live_runner import LiveEngine
from formatting import fmt_price
import github_sync

cfg_path = "config.json" if os.path.exists("config.json") else "config.template.json"
cfg = json.load(open(cfg_path, encoding="utf-8"))
# Secrets are read from the environment by LiveEngine/PortfolioManager.
# Never persist the bot token into config.json (it is committed to the repo).
cfg.setdefault("telegram", {})["fallback_token"] = ""
if os.getenv("TELEGRAM_CHAT_ID"):
    cfg.setdefault("telegram", {})["fallback_chat_id"] = os.getenv("TELEGRAM_CHAT_ID")
json.dump(cfg, open("config.json", "w", encoding="utf-8"), indent=2)

db_path = cfg.get("database", {}).get("path", "trading_bot.db")

# Single source of truth: start from the latest DB pushed by Render (if any).
if not github_sync.pull_db(db_path):
    print("UYARI: GitHub DB senkronizasyonu yapilamadi (GITHUB_TOKEN yok veya ag hatasi); "
          "yerel DB ile devam ediliyor.")
scan_start = datetime.now(timezone(timedelta(hours=3))).isoformat()

runner = LiveEngine()

# Lightweight 15-minute mode: only check open positions (no full market scan,
# no radar write, no summary Telegram). Exits almost instantly when flat.
if "--check-positions-only" in sys.argv:
    runner.check_positions_only()
    github_sync.merge_remote_into_local(db_path, scan_start)
    github_sync.push_db(db_path, message="Pozisyon kontrol guncellemesi")
    print("Pozisyon-only kontrol tamamlandi.")
    sys.exit(0)

runner.scan_once()

saat = datetime.now(timezone(timedelta(hours=3))).strftime("%H:%M")
radar = getattr(runner, "radar_rows", [])

satirlar = [f"📊 <b>SALMA Saatlik Tarama Özeti ({saat})</b>\n"]

if radar:
    satirlar.append(f"🔎 <b>Alım Fırsatları / Trend Radarı ({len(radar)} Aday):</b>")
    for market, sym, price, salma, trf, t in radar[:15]:
        satirlar.append(f"• [{market}] <b>{sym}</b> — Fiyat: <code>{fmt_price(price)}</code>")
else:
    satirlar.append("🔎 <b>Alım Fırsatı:</b> Şu an kriterlere uyan aday yok.")

pm = runner.bot.portfolio
bist_pos = pm.get_open_positions("BIST")
cry_pos = pm.get_open_positions("CRYPTO")
fut_pos = pm.get_open_positions("FUTURES")
satirlar.append(f"\n💼 <b>Açık Pozisyonlar:</b> BIST {len(bist_pos)}/3 | "
                f"Kripto {len(cry_pos)}/5 | Futures {len(fut_pos)}/2")

for p in (bist_pos + cry_pos + fut_pos):
    if p.market == "FUTURES":
        satirlar.append(f"  └ [FUTURES {p.side} {p.leverage}x] <b>{p.symbol}</b> "
                        f"(Teminat: {p.margin_usd:.2f} $, Giriş: {fmt_price(p.entry_price)})")
    else:
        satirlar.append(f"  └ [{p.market}] <b>{p.symbol}</b> (Giriş: {fmt_price(p.entry_price)})")

runner.send_tg("\n".join(satirlar))

# Reconcile with anything Render changed during the scan, then publish.
github_sync.merge_remote_into_local(db_path, scan_start)
github_sync.push_db(db_path, message="Otomatik tarama guncellemesi")
print("GitHub Actions tekil tarama ve Telegram raporu tamamlandi.")
