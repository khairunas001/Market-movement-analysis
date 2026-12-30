#!/usr/bin/env python3
"""Local server for the multi-asset scenario dashboard.

Serves index.html and exposes three small JSON endpoints:
  GET /api/health                   - local health check
  GET /api/quote?symbol=spx|btc|eth - latest quote proxied from Yahoo Finance
  GET /api/history?symbol=spx|btc|eth - 5-year daily history + per-year changes

Only the Python standard library is required. The server binds to 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, parse, request

# Defaults keep the server loopback-only. Set SPX_HOST (for example to a
# container IP) only when a reverse proxy on the same network needs to reach it.
HOST = os.environ.get("SPX_HOST", "127.0.0.1")
try:
    PORT = int(os.environ.get("SPX_PORT", "8000"))
except ValueError:
    PORT = 8000
BASE_DIR = Path(__file__).resolve().parent

YAHOO_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)
YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

# Crypto: CoinGecko public API (tanpa API key), bisa diakses dari CT.
COINGECKO_IDS = {
    "btc": "bitcoin",
    "eth": "ethereum",
}

# key -> Yahoo symbol / interval / range. Crypto uses 60m bars over 5 days so
# previousClose and the current UTC session open are both available.
ASSETS: dict[str, dict[str, object]] = {
    "spx": {
        "symbol": "^GSPC",
        "name": "S&P 500",
        "interval": "1m",
        "range": "1d",
        "crypto": False,
    },
    "btc": {
        "symbol": "BTC-USD",
        "name": "Bitcoin",
        "interval": "60m",
        "range": "5d",
        "crypto": True,
    },
    "eth": {
        "symbol": "ETH-USD",
        "name": "Ethereum",
        "interval": "60m",
        "range": "5d",
        "crypto": True,
    },
}

ALIASES = {
    "spx": "spx",
    "gspc": "spx",
    "^gspc": "spx",
    "s&p 500": "spx",
    "s&p500": "spx",
    "btc": "btc",
    "btc-usd": "btc",
    "bitcoin": "btc",
    "eth": "eth",
    "eth-usd": "eth",
    "ethereum": "eth",
}

# CORS is limited to localhost origins only.
LOCALHOST_ORIGIN = re.compile(r"^https?://(?:localhost|127\.0\.0\.1)(?::\d+)?$")
CACHE_TTL = 10.0
STALE_TTL = 300.0
UPSTREAM_TIMEOUT = 10.0
REFRESH_EVERY = 12.0  # detik, siklus refresh background untuk semua aset

# Riwayat harga 5 tahun disimpan sebagai snapshot JSON di sebelah server.py.
HISTORY_SNAPSHOT_PATH = BASE_DIR / "history_snapshot.json"

_quote_lock = threading.Lock()
_quote_cache: dict[str, dict[str, object]] = {}
_intraday_cache: dict[str, dict[str, object]] = {}
_history_file_lock = threading.Lock()
_history_file_cache: dict[str, object] = {"mtime": None, "data": None}


def resolve_asset(raw: str | None) -> str | None:
    """Map user input (key or Yahoo symbol) to an internal asset key."""
    if raw is None:
        return None
    value = parse.unquote(str(raw)).strip().lower()
    return ALIASES.get(value)


def _market_state(meta: dict, now: float, crypto: bool) -> str:
    """Classify the current time against Yahoo's pre/regular/post windows."""
    if crypto:
        return "open"
    periods = meta.get("currentTradingPeriod") or {}
    for key, label in (("pre", "pre"), ("regular", "open"), ("post", "post")):
        period = periods.get(key) or {}
        start, end = period.get("start"), period.get("end")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            if float(start) <= now < float(end):
                return label
    return "closed"


def _first_number(values: list) -> float | None:
    for value in values or []:
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _fetch_payload(asset: dict) -> dict:
    """Fetch a Yahoo chart payload, trying both public hosts on failure."""
    symbol = parse.quote(str(asset["symbol"]), safe="")
    query = f"interval={asset['interval']}&range={asset['range']}"
    errors: list[str] = []

    for host in YAHOO_HOSTS:
        url = f"{host}/v8/finance/chart/{symbol}?{query}"
        req = request.Request(url, headers=YAHOO_HEADERS)
        try:
            with request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as response:
                payload = json.load(response)
            chart = payload.get("chart") or {}
            if chart.get("error") or not (chart.get("result") or []):
                detail = (chart.get("error") or {}).get("description") or "hasil kosong"
                errors.append(f"Yahoo Finance: {detail}")
                continue
            return payload
        except error.HTTPError as exc:
            errors.append(f"Yahoo Finance HTTP {exc.code}")
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except error.URLError as exc:
            errors.append(f"tidak dapat menghubungi Yahoo Finance: {exc.reason}")
        except TimeoutError:
            errors.append("Yahoo Finance timeout")
        except (ValueError, OSError) as exc:
            errors.append(f"respons Yahoo tidak valid: {exc}")

    raise RuntimeError("; ".join(errors) or "Yahoo Finance tidak tersedia")


def _quote_series(result: dict) -> dict:
    indicators = result.get("indicators") or {}
    quotes = indicators.get("quote") or []
    return quotes[0] if quotes and isinstance(quotes[0], dict) else {}


def _session_open(meta: dict, result: dict) -> float | None:
    """Open of the current regular session (first bar at/after period start)."""
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start = regular.get("start")
    end = regular.get("end")
    series = _quote_series(result)
    timestamps = result.get("timestamp") or []
    opens = series.get("open") or []

    if isinstance(start, (int, float)):
        for timestamp, value in zip(timestamps, opens):
            if not isinstance(value, (int, float)):
                continue
            if timestamp < start:
                continue
            if isinstance(end, (int, float)) and timestamp >= end:
                break
            return float(value)

    # Fallback: first usable open in the most recent 24 bars.
    return _first_number(list(opens)[-24:])


def _previous_session_close(meta: dict, result: dict) -> float | None:
    """Last close before the current regular session start."""
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start = regular.get("start")
    if not isinstance(start, (int, float)):
        return None

    series = _quote_series(result)
    timestamps = result.get("timestamp") or []
    closes = series.get("close") or []
    for timestamp, value in reversed(list(zip(timestamps, closes))):
        if timestamp < start and isinstance(value, (int, float)):
            return float(value)
    return None


def _remember_intraday(key: str, result: dict) -> None:
    """Simpan seri intraday sesi terakhir dari payload quote untuk /api/history."""
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    series = _quote_series(result)
    closes = series.get("close") or []
    offset = meta.get("gmtoffset")
    if not isinstance(offset, (int, float)):
        offset = 0
    points = [
        (int(ts), float(close))
        for ts, close in zip(timestamps, closes)
        if isinstance(ts, (int, float)) and isinstance(close, (int, float)) and close > 0
    ]
    if len(points) < 2:
        return
    last_day = time.strftime("%Y-%m-%d", time.gmtime(points[-1][0] + offset))
    session = [
        (ts, close)
        for ts, close in points
        if time.strftime("%Y-%m-%d", time.gmtime(ts + offset)) == last_day
    ]
    if len(session) < 2:
        return
    with _quote_lock:
        _intraday_cache[key] = {
            "date": last_day,
            "times": [ts for ts, _ in session],
            "closes": [round(close, 4) for _, close in session],
            "intradayApprox": False,
        }


def _load_history_snapshot() -> dict:
    """Muat snapshot riwayat (cache berdasarkan mtime file)."""
    try:
        mtime = HISTORY_SNAPSHOT_PATH.stat().st_mtime
    except OSError:
        return {}
    with _history_file_lock:
        if _history_file_cache.get("mtime") == mtime and isinstance(_history_file_cache.get("data"), dict):
            return _history_file_cache["data"]
    try:
        with HISTORY_SNAPSHOT_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    with _history_file_lock:
        _history_file_cache["mtime"] = mtime
        _history_file_cache["data"] = data
    return data


def _yearly_summary(dates: list[str], closes: list[float]) -> list[dict]:
    """Perubahan per tahun: close akhir tahun berjalan vs close akhir tahun sebelumnya."""
    out: list[dict] = []
    years = sorted({int(d[:4]) for d in dates if len(d) >= 4 and d[:4].isdigit()})
    prior_last: float | None = None
    for year in years:
        indices = [i for i, d in enumerate(dates) if d.startswith(str(year))]
        if not indices:
            continue
        first_i, last_i = indices[0], indices[-1]
        first_date = dates[first_i]
        # Lewati tahun pertama yang datanya baru dimulai pertengahan tahun.
        if prior_last is None and (int(first_date[5:7]) > 1 or int(first_date[8:10]) > 10):
            prior_last = float(closes[last_i])
            continue
        start_price = prior_last if prior_last is not None else float(closes[first_i])
        end_price = float(closes[last_i])
        change = end_price - start_price
        out.append(
            {
                "year": year,
                "startDate": first_date,
                "endDate": dates[last_i],
                "start": round(start_price, 4),
                "end": round(end_price, 4),
                "change": round(change, 4),
                "changePercent": round((change / start_price * 100.0) if start_price else 0.0, 4),
                "partial": year == years[-1] and dates[last_i][5:] < "12-20",
            }
        )
        prior_last = end_price
    return out


def fetch_history(key: str) -> dict:
    """Riwayat 5 tahun (harian + intraday sesi terakhir + rekap per tahun)."""
    snapshot = _load_history_snapshot()
    entry = (snapshot.get("assets") or {}).get(key)
    if not isinstance(entry, dict):
        raise LookupError("snapshot riwayat belum tersedia")
    daily = entry.get("daily") or {}
    dates = list(daily.get("dates") or [])
    closes = list(daily.get("closes") or [])
    if not dates or len(dates) != len(closes):
        raise LookupError("data harian snapshot tidak lengkap")

    intraday = dict(entry.get("intraday") or {})
    sources = [str(snapshot.get("source") or "Snapshot riwayat")]
    with _quote_lock:
        live_intraday = dict(_intraday_cache.get(key) or {})
    if live_intraday.get("times"):
        live_date = str(live_intraday.get("date") or "")
        snap_date = str(intraday.get("date") or "")
        newer = live_date > snap_date
        richer = live_date == snap_date and (
            bool(intraday.get("intradayApprox"))
            or len(live_intraday.get("times") or []) > len(intraday.get("times") or [])
        )
        if newer or richer:
            intraday = live_intraday
            sources.append("intraday sesi terakhir dari Yahoo Finance")

    return {
        "asset": key,
        "symbol": entry.get("symbol") or ASSETS[key]["symbol"],
        "name": entry.get("name") or ASSETS[key]["name"],
        "source": " + ".join(sources),
        "snapshotAt": snapshot.get("generatedAt"),
        "daily": {"dates": dates, "closes": closes},
        "intraday": {
            "date": intraday.get("date"),
            "times": list(intraday.get("times") or []),
            "closes": list(intraday.get("closes") or []),
            "intradayApprox": bool(intraday.get("intradayApprox", False)),
        },
        "yearly": _yearly_summary(dates, closes),
        "fetchedAt": round(time.time(), 3),
    }


def _fetch_coingecko_quote(key: str) -> dict:
    """Quote crypto dari CoinGecko (public, tanpa key)."""
    asset = ASSETS[key]
    cg_id = COINGECKO_IDS[key]
    url = (
        "https://api.coingecko.com/api/v3/coins/markets"
        f"?vs_currency=usd&ids={parse.quote(cg_id)}&price_change_percentage=24h"
    )
    req = request.Request(url, headers={**YAHOO_HEADERS, "Accept": "application/json"})
    with request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as response:
        rows = json.load(response)
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("CoinGecko: data kosong")
    row = rows[0] if isinstance(rows[0], dict) else None
    if not row:
        raise RuntimeError("CoinGecko: format data tidak dikenal")

    price = row.get("current_price")
    change = row.get("price_change_24h")
    change_pct = row.get("price_change_percentage_24h")
    if not isinstance(price, (int, float)):
        raise RuntimeError("CoinGecko: harga tidak tersedia")
    price = float(price)

    if isinstance(change, (int, float)):
        change = float(change)
        previous = price - change
    else:
        previous = None
        change = 0.0

    if not isinstance(previous, (int, float)) or previous <= 0:
        # fallback: hitung dari persentase
        if isinstance(change_pct, (int, float)) and float(change_pct) != -100:
            previous = price / (1 + float(change_pct) / 100.0)
            change = price - previous
        else:
            raise RuntimeError("CoinGecko: previous close tidak tersedia")
    previous = float(previous)

    if not isinstance(change_pct, (int, float)):
        change_pct = (change / previous * 100.0) if previous else 0.0

    market_time = row.get("last_updated")
    ts = None
    if isinstance(market_time, str) and market_time:
        try:
            iso = market_time.replace("Z", "+00:00")
            if "." in iso:
                head, tail = iso.split(".", 1)
                frac = "".join(ch for ch in tail if ch.isdigit())[:6].ljust(6, "0")
                tz = "+00:00" if iso.endswith("+00:00") else ""
                # preserve timezone
                if tail.endswith("+00:00"):
                    tz = "+00:00"
                iso = f"{head}.{frac}{tz}"
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
        except Exception:
            ts = None
    if ts is None:
        ts = int(time.time())

    def _f(v):
        try:
            return round(float(v), 4)
        except Exception:
            return None

    return {
        "asset": key,
        "symbol": str(asset["symbol"]),
        "name": asset["name"],
        "price": round(price, 4),
        "previousClose": round(previous, 4),
        "change": round(float(change), 4),
        "changePercent": round(float(change_pct), 4),
        "open": _f(previous),
        "dayHigh": _f(row.get("high_24h")),
        "dayLow": _f(row.get("low_24h")),
        "volume": _f(row.get("total_volume")),
        "marketTime": ts,
        "marketState": "open",
        "currency": "USD",
        "exchange": "CoinGecko",
        "source": "CoinGecko",
        "fetchedAt": round(time.time(), 3),
        "cached": False,
        "stale": False,
    }


def fetch_quote(key: str, force: bool = False) -> dict:
    """Return a normalized quote for one asset, using a short memory cache."""
    asset = ASSETS[key]
    now = time.time()
    with _quote_lock:
        cached = _quote_cache.get(key) or {}
        cached_data = cached.get("data")
        age = now - float(cached.get("at") or 0.0)
        if not force and isinstance(cached_data, dict) and age < CACHE_TTL:
            return {**cached_data, "cached": True}

    # Crypto: CoinGecko public API (lebih stabil dari Yahoo yang sering 429).
    if asset.get("crypto"):
        try:
            data = _fetch_coingecko_quote(key)
            with _quote_lock:
                _quote_cache[key] = {"at": time.time(), "data": data}
            return data
        except Exception as exc:
            # fallback ke Yahoo jika CoinGecko gagal
            try:
                payload = _fetch_payload(asset)
            except Exception:
                raise exc
            chart = payload.get("chart") or {}
            results = chart.get("result") or []
            if not results:
                raise exc
            result = results[0]
            meta = result.get("meta") or {}
            _remember_intraday(key, result)
            # (lanjut ke parsing Yahoo di bawah dengan variabel yang sama)
            # kita set payload/result/meta lewat variabel lokal di bawah dengan struktur biasa
            # untuk sederhana, bangun data Yahoo di sini.
            price = meta.get("regularMarketPrice")
            previous = meta.get("previousClose") or meta.get("chartPreviousClose") or _previous_session_close(meta, result)
            if not isinstance(price, (int, float)) or not isinstance(previous, (int, float)):
                raise exc
            price = float(price); previous = float(previous)
            change = price - previous
            change_percent = (change / previous * 100.0) if previous else 0.0
            day_open = meta.get("regularMarketOpen")
            if not isinstance(day_open, (int, float)):
                day_open = _session_open(meta, result)
            data = {
                "asset": key,
                "symbol": meta.get("symbol") or asset["symbol"],
                "name": asset["name"],
                "price": round(price, 4),
                "previousClose": round(previous, 4),
                "change": round(change, 4),
                "changePercent": round(change_percent, 4),
                "open": round(float(day_open), 4) if isinstance(day_open, (int, float)) else None,
                "dayHigh": round(float(meta["regularMarketDayHigh"]), 4) if isinstance(meta.get("regularMarketDayHigh"), (int, float)) else None,
                "dayLow": round(float(meta["regularMarketDayLow"]), 4) if isinstance(meta.get("regularMarketDayLow"), (int, float)) else None,
                "volume": meta.get("regularMarketVolume"),
                "marketTime": meta.get("regularMarketTime"),
                "marketState": _market_state(meta, time.time(), bool(asset["crypto"])),
                "currency": meta.get("currency") or "USD",
                "exchange": meta.get("fullExchangeName") or meta.get("exchangeName") or "",
                "source": "Yahoo Finance",
                "fetchedAt": round(time.time(), 3),
                "cached": False,
                "stale": False,
            }
            with _quote_lock:
                _quote_cache[key] = {"at": time.time(), "data": data}
            return data

    payload = _fetch_payload(asset)
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        raise RuntimeError("Yahoo Finance: hasil kosong")
    result = results[0]
    meta = result.get("meta") or {}
    _remember_intraday(key, result)

    price = meta.get("regularMarketPrice")
    previous = meta.get("previousClose")
    if not isinstance(previous, (int, float)):
        previous = meta.get("chartPreviousClose")
    if not isinstance(previous, (int, float)):
        previous = _previous_session_close(meta, result)
    if not isinstance(price, (int, float)) or not isinstance(previous, (int, float)):
        raise RuntimeError("Harga terakhir atau previous close tidak tersedia")

    price = float(price)
    previous = float(previous)
    change = price - previous
    change_percent = (change / previous * 100.0) if previous else 0.0

    day_open = meta.get("regularMarketOpen")
    if not isinstance(day_open, (int, float)):
        day_open = _session_open(meta, result)

    market_time = meta.get("regularMarketTime")
    fetched_at = time.time()
    data = {
        "asset": key,
        "symbol": meta.get("symbol") or asset["symbol"],
        "name": asset["name"],
        "price": round(price, 4),
        "previousClose": round(previous, 4),
        "change": round(change, 4),
        "changePercent": round(change_percent, 4),
        "open": round(float(day_open), 4) if isinstance(day_open, (int, float)) else None,
        "dayHigh": round(float(meta["regularMarketDayHigh"]), 4)
        if isinstance(meta.get("regularMarketDayHigh"), (int, float))
        else None,
        "dayLow": round(float(meta["regularMarketDayLow"]), 4)
        if isinstance(meta.get("regularMarketDayLow"), (int, float))
        else None,
        "volume": meta.get("regularMarketVolume"),
        "marketTime": market_time,
        "marketState": _market_state(meta, time.time(), bool(asset["crypto"])),
        "currency": meta.get("currency") or "USD",
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName") or "",
        "source": "Yahoo Finance",
        "fetchedAt": round(fetched_at, 3),
        "cached": False,
        "stale": False,
    }

    with _quote_lock:
        _quote_cache[key] = {"at": time.time(), "data": data}
    return data


class Handler(SimpleHTTPRequestHandler):
    server_version = "SPXLocal/1.0"
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib signature
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        return bool(origin and LOCALHOST_ORIGIN.match(origin))

    def end_headers(self):
        origin = self.headers.get("Origin")
        if origin and LOCALHOST_ORIGIN.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802 - stdlib signature
        if not self._origin_allowed():
            self._send_json(403, {"error": "Origin tidak diizinkan"})
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802 - stdlib signature
        parsed = parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "spx-dashboard",
                    "time": int(time.time()),
                    "bind": f"{HOST}:{self.server.server_port}",
                    "assets": [
                        {"key": key, "symbol": meta["symbol"], "name": meta["name"]}
                        for key, meta in ASSETS.items()
                    ],
                },
            )
            return

        if path == "/api/history":
            query = parse.parse_qs(parsed.query)
            raw_symbol = (query.get("symbol") or query.get("asset") or ["spx"])[0]
            key = resolve_asset(raw_symbol)
            if key is None:
                self._send_json(
                    400,
                    {
                        "error": f"Simbol '{raw_symbol}' tidak didukung. Gunakan: spx, btc, atau eth.",
                        "supported": list(ASSETS.keys()),
                    },
                )
                return
            try:
                history = fetch_history(key)
            except Exception as exc:  # noqa: BLE001 - report snapshot failure as JSON
                self._send_json(
                    503,
                    {
                        "error": f"Riwayat harga tidak tersedia: {exc}",
                        "asset": key,
                        "symbol": ASSETS[key]["symbol"],
                        "fetchedAt": round(time.time(), 3),
                    },
                )
                return
            self._send_json(200, history)
            return

        if path == "/api/quotes":
            # Semua aset sekaligus (dipakai polling ringan di frontend).
            query = parse.parse_qs(parsed.query)
            force = (query.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
            result: dict[str, dict] = {}
            for key in ASSETS:
                try:
                    result[key] = fetch_quote(key, force=force)
                except Exception as exc:  # noqa: BLE001
                    with _quote_lock:
                        cached = _quote_cache.get(key) or {}
                        cached_data = cached.get("data")
                        age = time.time() - float(cached.get("at") or 0.0)
                    if isinstance(cached_data, dict) and age < STALE_TTL:
                        result[key] = {
                            **cached_data,
                            "cached": True,
                            "stale": True,
                            "warning": f"{exc} — menampilkan data tersimpan.",
                        }
                    else:
                        result[key] = {
                            "asset": key,
                            "symbol": ASSETS[key]["symbol"],
                            "error": f"Data live tidak tersedia: {exc}",
                            "stale": True,
                        }
            self._send_json(200, {"quotes": result, "fetchedAt": round(time.time(), 3)})
            return

        if path == "/api/quote":
            query = parse.parse_qs(parsed.query)
            raw_symbol = (query.get("symbol") or query.get("asset") or ["spx"])[0]
            key = resolve_asset(raw_symbol)
            if key is None:
                self._send_json(
                    400,
                    {
                        "error": f"Simbol '{raw_symbol}' tidak didukung. Gunakan: spx, btc, atau eth.",
                        "supported": list(ASSETS.keys()),
                    },
                )
                return

            force = (query.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
            try:
                quote = fetch_quote(key, force=force)
            except Exception as exc:  # noqa: BLE001 - report upstream failure as JSON
                with _quote_lock:
                    cached = _quote_cache.get(key) or {}
                    cached_data = cached.get("data")
                    age = time.time() - float(cached.get("at") or 0.0)
                if isinstance(cached_data, dict) and age < STALE_TTL:
                    self._send_json(
                        200,
                        {
                            **cached_data,
                            "cached": True,
                            "stale": True,
                            "warning": f"{exc} — menampilkan data tersimpan.",
                        },
                    )
                else:
                    self._send_json(
                        502,
                        {
                            "error": f"Data live tidak tersedia: {exc}",
                            "asset": key,
                            "symbol": ASSETS[key]["symbol"],
                            "source": "Yahoo Finance",
                            "fetchedAt": round(time.time(), 3),
                        },
                    )
                return

            self._send_json(200, quote)
            return

        super().do_GET()


def _refresh_loop() -> None:
    """Refresh semua aset di background (bertahap, agar ringan)."""
    keys = list(ASSETS.keys())
    if not keys:
        return
    # Pemanasan awal: beri server waktu bind dulu.
    time.sleep(1.0)
    while True:
        for key in keys:
            try:
                fetch_quote(key, force=True)
            except Exception:
                # Gagal fetch: biarkan cache/stale yang menangani.
                pass
            time.sleep(max(2.0, REFRESH_EVERY / max(1, len(keys))))


def main() -> None:
    port = PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            print("Usage: python3 server.py [port]", file=sys.stderr)
            raise SystemExit(2)

    server = ThreadingHTTPServer((HOST, port), Handler)

    refresher = threading.Thread(target=_refresh_loop, name="quote-refresh", daemon=True)
    refresher.start()

    print(f"SPX dashboard : http://{HOST}:{port}/")
    print(f"Health check  : http://{HOST}:{port}/api/health")
    print(f"Live quote    : http://{HOST}:{port}/api/quote?symbol=spx|btc|eth")
    print(f"Quotes (all)  : http://{HOST}:{port}/api/quotes")
    print(f"History       : http://{HOST}:{port}/api/history?symbol=spx|btc|eth")
    print("Tekan Ctrl+C untuk berhenti.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
