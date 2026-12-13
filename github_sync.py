"""Single-source-of-truth sync for trading_bot.db via the GitHub Contents API.

Both the Render dashboard and the GitHub Actions scanner use this module so the
SQLite file has exactly one authoritative copy on ``main``.

* ``pull_db`` / ``pull_if_stale`` download the latest DB (atomic replace).
* ``push_db`` uploads the local DB with retries and logs a warning (never raises)
  when ``GITHUB_TOKEN`` is missing.
* ``merge_remote_into_local`` reconciles a scanner run with changes the Render
  dashboard made while the scan was in flight (so a position Render closed is
  never resurrected by the scanner's older snapshot).
"""

import os
import re
import time
import base64
import logging
import sqlite3
import tempfile
import threading

import requests

logger = logging.getLogger("GITHUB_SYNC")

API = "https://api.github.com"
DEFAULT_BRANCH = "main"
DEFAULT_DB_PATH = "trading_bot.db"

_pull_lock = threading.Lock()
_last_pull_ts = 0.0
_warned_no_token = False


def _token():
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


def _repo():
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if repo:
        return repo
    try:
        import subprocess
        remote = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        m = re.search(r"github\.com[:/](.+?/.+?)(?:\.git)?$", remote)
        if m:
            slug = m.group(1)
            return slug[:-4] if slug.endswith(".git") else slug
    except Exception:
        pass
    return ""


def _branch():
    return os.environ.get("GITHUB_BRANCH", DEFAULT_BRANCH)


def _headers(raw=False):
    h = {
        "Authorization": f"Bearer {_token()}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    h["Accept"] = "application/vnd.github.raw+json" if raw else "application/vnd.github+json"
    return h


def _contents_url(db_path):
    repo = _repo()
    if not repo:
        return None
    name = os.path.basename(db_path or DEFAULT_DB_PATH)
    return f"{API}/repos/{repo}/contents/{name}"


def _warn_no_token(action):
    global _warned_no_token
    if not _warned_no_token:
        logger.warning(
            "GITHUB_TOKEN tanimli degil; %s yapilamadi. "
            "Render ortam degiskenlerine GITHUB_TOKEN ve GITHUB_REPOSITORY ekleyin.",
            action,
        )
        _warned_no_token = True


def _download_bytes(db_path, timeout=20):
    url = _contents_url(db_path)
    if not url or not _token():
        return None
    try:
        r = requests.get(url, headers=_headers(raw=True), params={"ref": _branch()}, timeout=timeout)
        if r.status_code == 200 and r.content:
            return r.content
        if r.status_code == 404:
            logger.info("GitHub'da %s henuz yok (404).", os.path.basename(db_path))
        else:
            logger.warning("DB indirme basarisiz: HTTP %s", r.status_code)
    except Exception as e:
        logger.warning(f"DB indirme hatasi: {e}")
    return None


def _atomic_write(path, data: bytes):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".db_pull_", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        _replace_db(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pull_db(db_path=DEFAULT_DB_PATH, timeout=20) -> bool:
    """Download the latest DB from GitHub main and replace the local file."""
    global _last_pull_ts
    if not _token():
        _warn_no_token("DB pull")
        return False
    data = _download_bytes(db_path, timeout=timeout)
    if not data:
        return False
    try:
        _atomic_write(db_path, data)
        _last_pull_ts = time.monotonic()
        logger.info("%s GitHub main'den guncellendi (%d bayt).", os.path.basename(db_path), len(data))
        return True
    except Exception as e:
        logger.warning(f"DB yerel yazma hatasi: {e}")
        return False


def pull_if_stale(db_path=DEFAULT_DB_PATH, max_age_seconds=15.0) -> bool:
    """Pull at most once per ``max_age_seconds`` (cheap check for DB readers)."""
    global _last_pull_ts
    if not _token():
        _warn_no_token("DB pull")
        return False
    if time.monotonic() - _last_pull_ts < max_age_seconds:
        return False
    if not _pull_lock.acquire(blocking=False):
        return False
    try:
        if time.monotonic() - _last_pull_ts < max_age_seconds:
            return False
        return pull_db(db_path=db_path)
    finally:
        _pull_lock.release()


def push_db(db_path=DEFAULT_DB_PATH, message="trading_bot.db guncellendi", max_retries=3) -> bool:
    """Upload the local DB to GitHub main via the Contents API, with retries."""
    global _last_pull_ts
    if not _token() or not _repo():
        _warn_no_token("DB push")
        return False
    url = _contents_url(db_path)
    try:
        with open(db_path, "rb") as f:
            content = base64.b64encode(f.read()).decode("ascii")
    except OSError as e:
        logger.warning(f"DB okunamadi, push atlandi: {e}")
        return False

    for attempt in range(1, max_retries + 1):
        try:
            sha = None
            meta = requests.get(url, headers=_headers(), params={"ref": _branch()}, timeout=20)
            if meta.status_code == 200:
                sha = (meta.json() or {}).get("sha")
            elif meta.status_code != 404:
                logger.warning("DB meta alinamadi: HTTP %s", meta.status_code)
                time.sleep(min(2 * attempt, 5))
                continue

            payload = {
                "message": message,
                "content": content,
                "branch": _branch(),
            }
            if sha:
                payload["sha"] = sha
            res = requests.put(url, headers=_headers(), json=payload, timeout=30)
            if res.status_code in (200, 201):
                _last_pull_ts = time.monotonic()  # local file now equals remote
                logger.info("trading_bot.db GitHub main'e gonderildi (deneme %d).", attempt)
                return True
            if res.status_code in (409, 422):
                logger.warning("DB push catismasi (HTTP %s), sha yenilenip tekrar denenecek.", res.status_code)
            else:
                logger.warning("DB push basarisiz: HTTP %s %s", res.status_code, res.text[:200])
        except Exception as e:
            logger.warning(f"DB push hatasi (deneme {attempt}): {e}")
        time.sleep(min(2 * attempt, 5))
    logger.error("DB push %d denemede basarisiz oldu.", max_retries)
    return False


# ---------------------------------------------------------------------------
# Scanner <-> dashboard reconciliation
# ---------------------------------------------------------------------------

def _table_cols(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1] != "id"]


def _trade_key(t):
    return (t["market"], t["symbol"], t["side"], t["timestamp"])


def _replace_db(src, dst, retries=6):
    """os.replace with small retries (Windows can briefly lock the DB file)."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.2)


def merge_remote_into_local(db_path=DEFAULT_DB_PATH, scan_start_iso="",
                            message="Otomatik tarama guncellemesi") -> bool:
    """Merge this scan's changes onto the latest remote DB, never resurrecting
    positions the dashboard closed while the scan was running.

    Rules:
      * Remote is authoritative for positions it still holds (unless we sold the
        same symbol during this scan).
      * Positions opened during this scan (entry_time >= scan_start) are added.
      * Positions present only in our stale snapshot are dropped (closed remotely).
      * Trades missing remotely are inserted and their cash effect applied.
    """
    remote_bytes = _download_bytes(db_path)
    if not remote_bytes:
        logger.info("Uzak DB alinamadi; yerel DB korunuyor.")
        return False

    directory = os.path.dirname(os.path.abspath(db_path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".db_merge_", suffix=".db", dir=directory)
    lc = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(remote_bytes)

        # Merge in-place with SQLite ATTACH (no OS-level file replace).
        lc = sqlite3.connect(db_path)
        lc.row_factory = sqlite3.Row
        lc.execute("ATTACH DATABASE ? AS rem", (tmp_path,))

        local_trades = [dict(r) for r in lc.execute("SELECT * FROM trades ORDER BY id")]
        remote_trades = [dict(r) for r in lc.execute("SELECT * FROM rem.trades")]
        remote_keys = {_trade_key(t) for t in remote_trades}
        local_keys = {_trade_key(t) for t in local_trades}
        missing = [t for t in local_trades if _trade_key(t) not in remote_keys]
        remote_missing = [t for t in remote_trades if _trade_key(t) not in local_keys]

        local_sell_since = {
            (t["market"], t["symbol"]) for t in local_trades
            if t["side"] == "SELL" and t["timestamp"] >= scan_start_iso
        }
        new_buy_keys = {
            (t["market"], t["symbol"]) for t in missing if t["side"] == "BUY"
        }

        local_pos = {(r["market"], r["symbol"]): dict(r) for r in lc.execute("SELECT * FROM positions")}
        remote_pos = {(r["market"], r["symbol"]): dict(r) for r in lc.execute("SELECT * FROM rem.positions")}

        final_pos = {}
        for key, p in remote_pos.items():
            if key in local_sell_since:
                logger.info("Render'da kapatilan %s/%s taranmis eski kayittan geri yazilmiyor.", key[0], key[1])
                continue
            final_pos[key] = p
        for key in new_buy_keys:
            if key in local_pos:
                final_pos[key] = local_pos[key]

        tcols = _table_cols(lc, "trades")
        tmarks = ",".join("?" for _ in tcols)
        # Only remote-only trades need inserting; local-only ones are already here.
        for t in remote_missing:
            lc.execute(
                f"INSERT INTO trades ({','.join(tcols)}) VALUES ({tmarks})",
                tuple(t.get(c) for c in tcols),
            )

        # Rebuild cash from the merged trade ledger (leverage-safe). Futures
        # BUYs store their margin as negative net_amount, so a naive
        # "base + delta" merge could credit the leveraged notional.
        for market, initial in lc.execute(
                "SELECT market, initial_balance FROM balances").fetchall():
            buys = lc.execute(
                "SELECT COALESCE(SUM(ABS(net_amount)), 0) FROM trades "
                "WHERE market = ? AND side = 'BUY'", (market,)).fetchone()[0]
            sells = lc.execute(
                "SELECT COALESCE(SUM(net_amount), 0) FROM trades "
                "WHERE market = ? AND side = 'SELL'", (market,)).fetchone()[0]
            cash = float(initial or 0.0) + float(sells or 0.0) - float(buys or 0.0)
            lc.execute(
                "UPDATE balances SET current_balance = ? WHERE market = ?",
                (round(cash, 8), market),
            )

        pcols = _table_cols(lc, "positions")
        pmarks = ",".join("?" for _ in pcols)
        lc.execute("DELETE FROM positions")
        for p in final_pos.values():
            lc.execute(
                f"INSERT INTO positions ({','.join(pcols)}) VALUES ({pmarks})",
                tuple(p.get(c) for c in pcols),
            )

        # Radar stays as written by this scan (dashboard never writes it).
        lc.commit()
        lc.execute("DETACH DATABASE rem")
        logger.info(
            "DB birlestirildi: %d yerel + %d uzak yeni islem, %d pozisyon.",
            len(missing), len(remote_missing), len(final_pos),
        )
        return True
    except Exception as e:
        logger.warning(f"DB birlestirme hatasi: {e}")
        try:
            if lc is not None:
                lc.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            if lc is not None:
                lc.close()
        except Exception:
            pass
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass




def trigger_remote_scan(source="dashboard") -> tuple[bool, str]:
    """Write scan_trigger.json on GitHub main so the Android runner scans immediately."""
    import json as _json
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    if not _token() or not _repo():
        _warn_no_token("scan trigger")
        return False, "GITHUB_TOKEN veya GITHUB_REPOSITORY tanimli degil."

    url = _contents_url("scan_trigger.json")
    now_iso = _dt.now(_tz(_td(hours=3))).isoformat(timespec="seconds")
    body = _json.dumps({"requested_at": now_iso, "source": source}, indent=2).encode("utf-8")
    content = base64.b64encode(body).decode("ascii")

    for attempt in range(1, 4):
        try:
            sha = None
            meta = requests.get(url, headers=_headers(), params={"ref": _branch()}, timeout=15)
            if meta.status_code == 200:
                sha = (meta.json() or {}).get("sha")
            elif meta.status_code != 404:
                time.sleep(1)
                continue

            payload = {
                "message": f"Trigger remote scan ({source})",
                "content": content,
                "branch": _branch(),
            }
            if sha:
                payload["sha"] = sha
            res = requests.put(url, headers=_headers(), json=payload, timeout=20)
            if res.status_code in (200, 201):
                return True, now_iso
            if res.status_code in (409, 422):
                continue
            return False, f"GitHub HTTP {res.status_code}"
        except Exception as exc:
            if attempt == 3:
                return False, str(exc)
            time.sleep(1)
    return False, "GitHub istegi basarisiz oldu."


def read_scan_trigger(timeout=10):
    """Fetch scan_trigger.json from GitHub main (works with or without GITHUB_TOKEN)."""
    import json as _json
    raw = _download_bytes("scan_trigger.json", timeout=timeout)
    if not raw:
        repo = _repo()
        if repo:
            try:
                raw_url = f"https://raw.githubusercontent.com/{repo}/{_branch()}/scan_trigger.json"
                r = requests.get(raw_url, params={"t": int(time.time())}, timeout=timeout)
                if r.status_code == 200 and r.content:
                    raw = r.content
            except Exception:
                pass
    if not raw:
        return None
    try:
        return _json.loads(raw.decode("utf-8"))
    except Exception:
        return None


if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("--pull", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--db", default=DEFAULT_DB_PATH)
    ap.add_argument("--message", default="trading_bot.db guncellendi")
    args = ap.parse_args()
    if args.pull:
        print("pull:", pull_db(args.db))
    if args.push:
        print("push:", push_db(args.db, args.message))


def trigger_remote_update(source="pc") -> tuple[bool, str]:
    """Write update_trigger.json on GitHub main so Android runner pulls & restarts."""
    import json as _json
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    if not _token() or not _repo():
        _warn_no_token("update trigger")
        return False, "GITHUB_TOKEN veya GITHUB_REPOSITORY tanimli degil."
    url = _contents_url("update_trigger.json")
    now_iso = _dt.now(_tz(_td(hours=3))).isoformat(timespec="seconds")
    body = _json.dumps({"requested_at": now_iso, "source": source}, indent=2).encode("utf-8")
    content = base64.b64encode(body).decode("ascii")
    for attempt in range(1, 4):
        try:
            sha = None
            meta = requests.get(url, headers=_headers(), params={"ref": _branch()}, timeout=15)
            if meta.status_code == 200:
                sha = (meta.json() or {}).get("sha")
            elif meta.status_code != 404:
                time.sleep(1)
                continue
            payload = {"message": f"Trigger remote update ({source})", "content": content, "branch": _branch()}
            if sha:
                payload["sha"] = sha
            res = requests.put(url, headers=_headers(), json=payload, timeout=20)
            if res.status_code in (200, 201):
                return True, now_iso
            if res.status_code in (409, 422):
                continue
            return False, f"GitHub HTTP {res.status_code}"
        except Exception as exc:
            if attempt == 3:
                return False, str(exc)
            time.sleep(1)
    return False, "GitHub istegi basarisiz oldu."


def read_update_trigger(timeout=10):
    """Fetch update_trigger.json from GitHub main."""
    import json as _json
    raw = _download_bytes("update_trigger.json", timeout=timeout)
    if not raw:
        repo = _repo()
        if repo:
            try:
                raw_url = f"https://raw.githubusercontent.com/{repo}/{_branch()}/update_trigger.json"
                r = requests.get(raw_url, params={"t": int(time.time())}, timeout=timeout)
                if r.status_code == 200 and r.content:
                    raw = r.content
            except Exception:
                pass
    if not raw:
        return None
    try:
        return _json.loads(raw.decode("utf-8"))
    except Exception:
        return None
