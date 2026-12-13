#!/data/data/com.termux/files/usr/bin/bash
pkill -f android_runner.py 2>/dev/null || true
sleep 1
[ -f /sdcard/Download/fix_tg_env.sh ] && source /sdcard/Download/fix_tg_env.sh
[ -f ~/.bashrc ] && source ~/.bashrc
cd ~/salma-trading-bot || exit 1
git fetch origin main && git reset --hard origin/main
printf 'TELEGRAM_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\nGITHUB_TOKEN=%s\n' "$TELEGRAM_TOKEN" "$TELEGRAM_CHAT_ID" "$GITHUB_TOKEN" > .env
python github_sync.py --pull
nohup python android_runner.py > android_runner.log 2>&1 &
sleep 3
tail -n 12 android_runner.log
