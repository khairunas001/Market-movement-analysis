# Market Movement Analysis

Dashboard edukatif untuk memantau pergerakan **S&P 500 (SPX)**, **Bitcoin (BTC)**, dan **Ethereum (ETH)** dalam satu halaman.

> Simulasi edukatif, bukan saran investasi.

## Fitur

- Pilihan aset SPX, BTC, dan ETH.
- Grafik harga interaktif dengan rentang 1 hari sampai 5 tahun.
- Zona support/resistance dan skenario Base, Bullish, Bearish.
- Kutipan harga terbaru dari Yahoo Finance / CoinGecko, dengan fallback snapshot.
- Tampilan responsif untuk desktop dan mobile.

## Menjalankan Lokal

Butuh Python 3.10+ dan tidak memerlukan dependensi tambahan.

```bash
python3 server.py
```

Buka: <http://127.0.0.1:8000>

Mengubah host/port:

```bash
SPX_HOST=0.0.0.0 SPX_PORT=8000 python3 server.py
```

## Menjalankan dengan Docker

```bash
docker compose up -d --build
```

Cek kesehatan server:

```bash
curl http://127.0.0.1:8000/api/health
```

Hentikan container:

```bash
docker compose down
```

Port publikasi Docker diatur lewat `.env` (tidak di-commit):

```env
SPX_BIND_IP=127.0.0.1
SPX_HOST_PORT=8000
```

## API

| Endpoint | Fungsi |
| --- | --- |
| `GET /api/health` | Status server |
| `GET /api/quote?symbol=spx` | Harga terbaru (`spx`, `btc`, `eth`) |
| `GET /api/quotes` | Harga terbaru semua aset |
| `GET /api/history?symbol=btc` | Riwayat harga 5 tahun |

## Struktur Proyek

- `index.html` — tampilan dashboard
- `server.py` — server Python dan API
- `history_snapshot.json` — data acuan riwayat
- `Dockerfile` dan `docker-compose.yml` — deployment Docker
- `README.md` — dokumentasi ini

## Catatan

- Data skenario bersifat ilustratif dan bukan peramalan.
- `.env` tidak ikut di-commit; atur manual di server bila diperlukan.
