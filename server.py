#!/usr/bin/env python3
"""
Lightweight local server + Open-Meteo API proxy for iPad Air 1 (iOS 12 / Safari 12).
Zero third-party dependencies — uses Python 3 standard library only.

Usage:
    python3 server.py [port]
    Default port: 8080
"""

import http.server
import json
import os
import socket
import socketserver
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_TTL_SEC = 300  # 5 minutes
_API_CACHE = {}


def get_lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def fetch_upstream(url):
    now = time.time()
    cached = _API_CACHE.get(url)
    if cached and (now - cached[0]) < CACHE_TTL_SEC:
        return cached[1]

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "iPad-Weather-Clock/1.0 (iOS12-Proxy)"},
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = resp.read()
    _API_CACHE[url] = (now, data)
    return data


def parse_coord(query_dict, key, lo, hi):
    vals = query_dict.get(key)
    if not vals:
        return None
    try:
        v = float(vals[0])
    except ValueError:
        return None
    if v < lo or v > hi:
        return None
    return "{:.4f}".format(v)


def format_nominatim_tw(addr):
    if not isinstance(addr, dict):
        return ""
    city = addr.get("city") or addr.get("county") or ""
    dist = addr.get("city_district") or addr.get("town") or addr.get("suburb") or ""
    village = addr.get("village") or addr.get("neighbourhood") or ""
    if dist == city:
        dist = ""
    if village in (dist, city):
        village = ""
    parts = [p for p in (city, dist, village) if p]
    return " ".join(parts)


class WeatherHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def send_json_bytes(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/geo":
            for upstream in ("https://get.geojs.io/v1/ip/geo.json", "https://ipwho.is/"):
                try:
                    body = fetch_upstream(upstream)
                    self.send_json_bytes(200, body)
                    return
                except (urllib.error.URLError, TimeoutError, OSError):
                    continue
            self.send_json_bytes(502, json.dumps({"error": "geo lookup failed"}).encode("utf-8"))
            return

        if parsed.path == "/api/revgeo":
            qs = urllib.parse.parse_qs(parsed.query)
            lat = parse_coord(qs, "lat", -90.0, 90.0)
            lon = parse_coord(qs, "lon", -180.0, 180.0)
            if not lat or not lon:
                self.send_json_bytes(400, json.dumps({"error": "invalid lat/lon"}).encode("utf-8"))
                return
            nom_url = (
                "https://nominatim.openstreetmap.org/reverse"
                f"?format=jsonv2&lat={lat}&lon={lon}&accept-language=zh-TW"
            )
            try:
                raw = fetch_upstream(nom_url)
                data = json.loads(raw.decode("utf-8"))
                label = format_nominatim_tw(data.get("address"))
                if label:
                    self.send_json_bytes(200, json.dumps({"label": label}).encode("utf-8"))
                    return
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                pass
            bdc_url = (
                "https://api.bigdatacloud.net/data/reverse-geocode-client"
                f"?latitude={lat}&longitude={lon}&localityLanguage=zh-Hant"
            )
            try:
                body = fetch_upstream(bdc_url)
                self.send_json_bytes(200, body)
                return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.send_json_bytes(502, json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        if parsed.path == "/api/search":
            qs = urllib.parse.parse_qs(parsed.query)
            q_vals = qs.get("q")
            query = (q_vals[0].strip() if q_vals else "")[:60]
            if not query:
                self.send_json_bytes(200, json.dumps({"items": []}).encode("utf-8"))
                return
            enc = urllib.parse.quote(query)
            items = []
            nom_url = (
                "https://nominatim.openstreetmap.org/search"
                f"?format=jsonv2&addressdetails=1&countrycodes=tw&limit=8&accept-language=zh-TW&q={enc}"
            )
            try:
                raw = fetch_upstream(nom_url)
                rows = json.loads(raw.decode("utf-8"))
                seen = set()
                for row in rows:
                    label = format_nominatim_tw(row.get("address")) or row.get("name") or ""
                    if not label:
                        continue
                    lat_v = float(row["lat"])
                    lon_v = float(row["lon"])
                    key = (label, round(lat_v, 3), round(lon_v, 3))
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append({
                        "name": label,
                        "sub": row.get("display_name", "")[:45],
                        "lat": lat_v,
                        "lon": lon_v,
                    })
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError):
                pass
            if not items:
                om_url = (
                    "https://geocoding-api.open-meteo.com/v1/search"
                    f"?name={enc}&count=8&language=zh&countryCode=TW&format=json"
                )
                try:
                    raw = fetch_upstream(om_url)
                    data = json.loads(raw.decode("utf-8"))
                    for r in data.get("results", []):
                        admin1 = r.get("admin1") or ""
                        name = f"{admin1} {r['name']}".strip() if admin1 and admin1 != r["name"] else r["name"]
                        items.append({
                            "name": name,
                            "sub": r.get("admin2") or admin1 or "台灣",
                            "lat": float(r["latitude"]),
                            "lon": float(r["longitude"]),
                        })
                except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError):
                    pass
            self.send_json_bytes(200, json.dumps({"items": items}).encode("utf-8"))
            return

        if parsed.path in ("/api/weather", "/api/aqi"):
            qs = urllib.parse.parse_qs(parsed.query)
            lat = parse_coord(qs, "lat", -90.0, 90.0)
            lon = parse_coord(qs, "lon", -180.0, 180.0)
            if not lat or not lon:
                self.send_json_bytes(400, json.dumps({"error": "invalid lat/lon"}).encode("utf-8"))
                return

            if parsed.path == "/api/weather":
                upstream = (
                    "https://api.open-meteo.com/v1/forecast"
                    f"?latitude={lat}&longitude={lon}&timezone=Asia%2FTaipei&forecast_days=6"
                    "&current=temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,weather_code,wind_speed_10m"
                    "&hourly=temperature_2m,precipitation_probability,weather_code,is_day"
                    "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,precipitation_probability_max,uv_index_max"
                )
            else:
                upstream = (
                    "https://air-quality-api.open-meteo.com/v1/air-quality"
                    f"?latitude={lat}&longitude={lon}&timezone=Asia%2FTaipei"
                    "&current=us_aqi,pm2_5,pm10"
                )

            try:
                body = fetch_upstream(upstream)
                self.send_json_bytes(200, body)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                self.send_json_bytes(502, json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        super().do_GET()

    def log_message(self, format, *args):
        sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), format % args))
        sys.stdout.flush()


class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    port = 8080
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            print("Usage: python3 server.py [port]")
            sys.exit(1)

    with ReusableThreadingTCPServer(("0.0.0.0", port), WeatherHandler) as httpd:
        print("=" * 56)
        print(" 台灣天氣時鐘（iPad Air 1 / iOS 12 專用版）已啟動")
        print("=" * 56)
        print(f" 本機預覽： http://127.0.0.1:{port}/")
        lan_ips = get_lan_ips()
        if lan_ips:
            for ip in lan_ips:
                print(f" iPad 連線： http://{ip}:{port}/")
        else:
            print(f" iPad 連線： http://<這台電腦的區網IP>:{port}/")
        print(" 按 Ctrl+C 停止伺服器")
        print("=" * 56)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止伺服器。")


if __name__ == "__main__":
    main()
