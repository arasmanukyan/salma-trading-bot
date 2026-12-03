import os, sys, json
from datetime import datetime, timezone, timedelta
from live_runner import LiveEngine
from formatting import fmt_price

cfg_path = "config.json" if os.path.exists("config.json") else "config.template.json"
cfg = json.load(open(cfg_path, encoding="utf-8"))
# Secrets are read from the environment by LiveEngine/PortfolioManager.
# Never persist the bot token into config.json (it is committed to the repo).
cfg.setdefault("telegram", {})["fallback_token"] = ""
if os.getenv("TELEGRAM_CHAT_ID"):
    cfg.setdefault("telegram", {})["fallback_chat_id"] = os.getenv("TELEGRAM_CHAT_ID")
json.dump(cfg, open("config.json", "w", encoding="utf-8"), indent=2)

runner = LiveEngine()

# Lightweight 15-minute mode: only check open positions (no full market scan,
# no radar write, no summary Telegram). Exits almost instantly when flat.
if "--check-positions-only" in sys.argv:
    runner.check_positions_only()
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
satirlar.append(f"\n💼 <b>Açık Pozisyonlar:</b> BIST {len(bist_pos)}/3 | Kripto {len(cry_pos)}/5")

for p in (bist_pos + cry_pos):
    satirlar.append(f"  └ [{p.market}] <b>{p.symbol}</b> (Giriş: {fmt_price(p.entry_price)})")

runner.send_tg("\n".join(satirlar))
print("GitHub Actions tekil tarama ve Telegram raporu tamamlandi.")
