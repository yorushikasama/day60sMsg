"""Offline smoke check for the independent news website release."""

import argparse
import hashlib
import json
from http.client import HTTPConnection
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
from contextlib import closing, contextmanager
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
RUNTIME_FILES = (
    "news_feed.py", "news_events.py", "sources.py", "trial_fetch.py",
    "trade_uk.py", "trade_notices.py", "trade_eu_documents.py",
    "news_sources.yaml", "requirements.txt", "web/index.html", "web/styles.css", "web/app.js",
)
LEGACY_SOURCE = "美国国际贸易管理局·联邦公报"
EU_SOURCE = "欧盟委员会·贸易救济公报"
DAY = "2024-10-30T00:00:00+08:00"
CASE_NUMBER = "AS689"
PRIVATE_PATHS = ("config.local.yaml", "data/news/catalog.sqlite3", "preview/snapshot.json", "logs/run.log",
                 "candidates.json")
ASSETS = ("styles.css", "app.js")
NOTICES = {
    "Notice of initiation": "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=OJ:C_202300160",
    "Final determination": "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=OJ:L_202402754",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def copy_runtime(root, app):
    for name in RUNTIME_FILES:
        source, target = root / name, app / name
        require(source.is_file(), f"Missing website runtime file: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def seed_legacy_db(db):
    # This schema intentionally predates case_number and per-run history.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""CREATE TABLE items (
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
            source_key TEXT NOT NULL, source TEXT NOT NULL, published TEXT,
            date_precision TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            sort_at TEXT NOT NULL, display_day TEXT NOT NULL, url TEXT, link_kind TEXT NOT NULL
        )""")
        conn.execute("INSERT INTO items VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("legacy", "Archived release fixture", LEGACY_SOURCE, LEGACY_SOURCE,
                      DAY, "day", DAY, DAY, DAY, DAY[:10],
                      "https://www.federalregister.gov/documents/example", "original"))


def seed_snapshot(directory):
    fixture = directory / "20261204-180000-000000" / "snapshot.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(json.dumps({
        "version": 1, "observed_at": "2026-12-04T18:00:00+08:00", "items": [
            {"id": str(i), "source_key": EU_SOURCE, "title": title, "url": url,
             "case_number": CASE_NUMBER, "published": DAY, "published_precision": "day"}
            for i, (title, url) in enumerate(NOTICES.items(), start=1) if title == "Notice of initiation"
        ],
    }), encoding="utf-8")


def collect_fixture(app, db, digest):
    # Run the real collect entry point; only the upstream transport is stubbed.
    program = """
import json
import sys
from unittest.mock import patch
import news_feed as news

load_registry = news.load_registry

def registry(path):
    return {key: row for key, row in load_registry(path).items() if row['type'] == 'eu_trade_documents'}

def download(source, cfg, *, official_host):
    url = source['url']
    if official_host != news.trade_notices.EU_HOST:
        raise AssertionError('Unexpected upstream host')
    if url == news.trade_notices.EU_URL:
        body = [{'id': 2685, 'hasDetailPage': True, 'initDate': 0}]
    elif url.endswith('/details/2685'):
        raise TimeoutError('Simulated detail timeout')
    elif url.endswith('/details/2684'):
        body = {'id': 2684, 'caseNumber': 'AS689', 'publications': [{
            'caseId': 2684, 'typeOfPublication': 'Definitive measures',
            'contents': 'Final determination', 'datePublication': 1730242800000,
            'url': final_url,
        }]}
    else:
        raise AssertionError('Unexpected upstream URL')
    return json.dumps(body).encode(), url

final_url = sys.argv.pop()
with patch.object(news, 'load_registry', registry), patch.object(news.trial_fetch, '_download_feed', download):
    news.main()
"""
    result = subprocess.run([sys.executable, "-E", "-s", "-B", "-X", "utf8", "-c", program,
                             "--db", str(db), "collect", "--export-digest", str(digest),
                             NOTICES["Final determination"]],
                            cwd=app, capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    require(result.returncode == 0, f"collect failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def command(db, *args):
    return [sys.executable, "-E", "-s", "-B", "-X", "utf8", "news_feed.py", "--db", str(db), *args]


def run_cli(app, db, *args):
    result = subprocess.run(command(db, *args), cwd=app, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=20)
    require(result.returncode == 0, f"{args[0]} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


@contextmanager
def serve(app, db):
    log = app.parent / "server.log"
    with log.open("wb") as output, subprocess.Popen(
        command(db, "serve", "--port", "0"), cwd=app, stdout=output, stderr=output,
    ) as process:
        try:
            deadline = monotonic() + 10
            while monotonic() < deadline:
                message = log.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"^http://127\.0\.0\.1:([1-9][0-9]*)/$", message, re.MULTILINE)
                if match:
                    yield match[0].rstrip("/")
                    return
                require(process.poll() is None, f"Website failed to start: {message.strip()}")
                sleep(0.05)
            raise ValueError("Website did not announce a loopback address")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_http(opener, base, path, expected=200, *, method="GET"):
    try:
        with opener.open(Request(base + path, method=method), timeout=5) as response:
            status, payload = response.status, response.read()
    except HTTPError as exc:
        with exc:
            status, payload = exc.code, exc.read()
    require(status == expected, f"{method} {path}: expected HTTP {expected}, got {status}")
    return payload


def check_http(base, *, opener=None, gateway=False):
    opener = opener or build_opener(ProxyHandler({}), NoRedirects())

    def request(path, expected=200):
        return request_http(opener, base, path, expected)

    for path in ("/", "/index.html", "/app.js", "/styles.css"):
        require(request(path), f"Empty static resource: {path}")
    # The entry ships with the gateway route that serves it.
    home = request("/")
    require(b'id="events"' in home and b"/api/events" in request("/app.js"),
            "Web bundle lacks the events entry")
    for name in ASSETS:
        version = re.search(rb'\./' + name.encode() + rb'\?v=([0-9a-f]{10})"', home)
        require(version and request(f"/{name}?v={version[1].decode()}"), f"Versioned asset is not served: {name}")
    for path in (*('/' + name for name in PRIVATE_PATHS), '/preview/', '/news_feed.py',
                 '/api/events?id=unknown'):
        request(path, 404)
    listing = json.loads(request("/api/items"))
    require(listing["total"] == 3 and any(row["id"] == "legacy" for row in listing["items"]),
            "Legacy catalog row was not preserved")
    query = urlencode({"q": CASE_NUMBER.lower(), "source": EU_SOURCE})
    results = json.loads(request("/api/items?" + query))
    require(results["total"] == 2 and {row["title"]: row["url"] for row in results["items"]} == NOTICES
            and all(row.get("case_number") == CASE_NUMBER for row in results["items"]),
            "Case search did not return both original documents with their formal case number")
    sources = json.loads(request("/api/sources"))["sources"]
    source = next((row for row in sources if row["key"] == EU_SOURCE), None)
    require(source and source["count"] == 2 and source["status"] == "partial"
            and source["last_success_at"] is None and source["last_new_at"] is not None
            and source["recent_runs"][0]["error_kind"] == "timeout"
            and source["recent_runs"][0]["new_count"] == 1,
            "Partial collection did not retain its document and health status")
    if gateway:
        for path in ("/api/items", "/api/sources", "/api/events"):
            require(not request_http(opener, base, path, method="HEAD"), f"Unexpected HEAD body: {path}")
            request_http(opener, base, path, 405, method="POST")
        served = json.loads(request("/api/events"))["events"]
        require(len(served) == 1 and served[0]["kind"] == "case", "Gateway did not serve the event list")
        request("/api/unknown", 404)
        return
    events = json.loads(request("/api/events"))["events"]
    require(len(events) == 1 and events[0]["title"].startswith(CASE_NUMBER), "Expected one case timeline")
    grouped = json.loads(request("/api/events?" + urlencode({"kind": "case"})))
    require(grouped["total"] == 1 and grouped["events"][0]["id"] == events[0]["id"], "Inconsistent case group")
    require(json.loads(request("/api/events?" + urlencode({"kind": "remedy"})))["total"] == 0,
            "Unexpected product group")
    request("/api/events?kind=same_day", 400)
    detail = json.loads(request("/api/events?" + urlencode({"id": events[0]["id"]})))
    require(detail["kind"] == "case" and detail["item_count"] == len(detail["items"]) == 2
            and {row["title"]: row["url"] for row in detail["items"]} == NOTICES,
            "Case timeline did not preserve the two official document links")


def nginx_config(root, app, work, upstream, http_port, https_port):
    site = (root / "deploy/news/day60s-news-catalog.nginx").read_text(encoding="utf-8")
    # Keep the shipped routes unchanged; replace only addresses and local resources.
    replacements = {
        "listen 80;": f"listen 127.0.0.1:{http_port};",
        "listen [::]:80;": "",
        "listen 443 ssl http2;": f"listen 127.0.0.1:{https_port} ssl http2;",
        "listen [::]:443 ssl http2;": "",
        "/var/www/day60s-news-acme": f'"{(work / "acme").as_posix()}"',
        "/opt/day60s-news/app/web": f'"{(app / "web").as_posix()}"',
        "/etc/letsencrypt/live/news.yorushika.cyou/fullchain.pem": "fixture-cert.pem",
        "/etc/letsencrypt/live/news.yorushika.cyou/privkey.pem": "fixture-key.pem",
        "proxy_pass http://127.0.0.1:18766;": f"proxy_pass {upstream};",
    }
    for original, replacement in replacements.items():
        require(original in site, f"Nginx fixture could not locate: {original}")
        site = site.replace(original, replacement)
    return """pid nginx.pid;
error_log stderr notice;
events { worker_connections 64; }
http {
    access_log off;
    client_body_temp_path client-body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
""" + site + "\n}\n"


def check_nginx(root, app, work, upstream):
    nginx, openssl = shutil.which("nginx"), shutil.which("openssl")
    require(nginx and openssl, "--nginx requires nginx and openssl on PATH")
    with socket.socket() as http_socket, socket.socket() as https_socket:
        http_socket.bind(("127.0.0.1", 0))
        https_socket.bind(("127.0.0.1", 0))
        http_port, https_port = http_socket.getsockname()[1], https_socket.getsockname()[1]
    config = work / "nginx.conf"
    config.write_text(nginx_config(root, app, work, upstream, http_port, https_port), encoding="utf-8")
    challenge = work / "acme/.well-known/acme-challenge/smoke"
    challenge.parent.mkdir(parents=True)
    challenge.write_bytes(b"acme fixture")
    # Put markers under the static root as well, so a broad static route fails the check.
    for name in PRIVATE_PATHS:
        marker = app / "web" / name
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"private fixture")
    cert = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                           "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                           "-out", "fixture-cert.pem", "-keyout", "fixture-key.pem"],
                          cwd=work, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
    require(cert.returncode == 0, f"Could not create fixture certificate: {cert.stderr.strip()}")
    command = [nginx, "-p", work.as_posix() + "/", "-c", "nginx.conf"]
    tested = subprocess.run([*command, "-t"], cwd=work, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=10)
    require(tested.returncode == 0, f"nginx -t failed: {tested.stderr.strip()}")
    context = ssl.create_default_context(cafile=str(work / "fixture-cert.pem"))
    opener = build_opener(ProxyHandler({}), NoRedirects(), HTTPSHandler(context=context))
    log = work / "nginx.log"
    with log.open("wb") as output, subprocess.Popen(
        [*command, "-g", "daemon off; master_process off;"], cwd=work, stdin=subprocess.DEVNULL,
        stdout=output, stderr=output,
    ) as process:
        try:
            deadline = monotonic() + 10
            while monotonic() < deadline:
                require(process.poll() is None, f"Nginx stopped: {log.read_text(errors='replace').strip()}")
                try:
                    with socket.create_connection(("127.0.0.1", https_port), timeout=0.1):
                        break
                except OSError:
                    sleep(0.05)
            else:
                raise ValueError("Nginx did not start on loopback")
            check_http(f"https://127.0.0.1:{https_port}", opener=opener, gateway=True)
            base = f"http://127.0.0.1:{http_port}"
            require(request_http(opener, base, "/.well-known/acme-challenge/smoke") == b"acme fixture",
                    "HTTP did not serve the ACME fixture")
            with closing(HTTPConnection("127.0.0.1", http_port, timeout=5)) as connection:
                connection.request("GET", "/api/items?q=AS689")
                with connection.getresponse() as response:
                    require(response.status == 301 and response.getheader("Location") ==
                            "https://news.yorushika.cyou/api/items?q=AS689", "Unexpected HTTP redirect")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def asset_versions(root):
    """Short content hashes; line endings are normalised so every platform agrees."""
    return {name: hashlib.sha256((root / "web" / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:10]
            for name in ASSETS}


def stamp_assets(root):
    # A CDN may let browsers keep scripts and stylesheets for hours while the page
    # itself is revalidated, so each change has to ship under a new address.
    page = root / "web/index.html"
    data = page.read_bytes()
    for name, version in asset_versions(root).items():
        data, count = re.subn(rb'(\./' + re.escape(name).encode() + rb')\?v=[0-9a-f]{10}"',
                              rb'\1?v=' + version.encode() + b'"', data)
        require(count == 1, f"web/index.html must reference ./{name}?v=<version> exactly once")
    page.write_bytes(data)


def check_markup(root):
    # Every element the script looks up by id must exist in the page.
    html = (root / "web/index.html").read_text(encoding="utf-8")
    script = (root / "web/app.js").read_text(encoding="utf-8")
    for name, version in asset_versions(root).items():
        require(f'./{name}?v={version}"' in html,
                f"web/index.html does not version ./{name} by its content; run with --stamp-assets")
    # A web font host can be unreachable; the page must render before it answers.
    for link in re.findall(r"<link\b[^>]*fonts\.googleapis\.com/css[^>]*>", html):
        if "<noscript>" in html[:html.find(link)] and html.find(link) < html.find("</noscript>"):
            continue
        require('media="print"' in link and "onload=" in link, "Web font stylesheet must not block rendering")
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    missing = sorted(set(re.findall(r"\$\('([a-z0-9-]+)'\)", script)) - ids)
    require(not missing, f"Script references unknown element ids: {missing}")
    kinds = re.findall(r"^    (\w+): \{ label: '", script, re.MULTILINE)
    parts = set(re.findall(r"eventNode\(kind, '([a-z0-9-]+)'\)", script))
    parts.update(re.findall(r"event-\$\{kind\}-([a-z0-9-]+)`", script))
    require(len(kinds) >= 2 and parts, "Event groups or element lookups were not recognised")
    for kind in kinds:
        for part in parts:
            require(f"event-{kind}-{part}" in ids, f"Page lacks element id event-{kind}-{part}")


def check_units(root):
    # Every shipped service keeps the mail instance out of reach and runs unprivileged.
    units = sorted((root / "deploy/news").glob("*.service"))
    require(units, "No website service units were found")
    for unit in units:
        text = unit.read_text(encoding="utf-8")
        lines = text.splitlines()
        for line in ("User=day60s-news", "ProtectSystem=strict", "InaccessiblePaths=-/opt/day60sMsg"):
            require(line in lines, f"{unit.name} does not contain `{line}`")
        # SQLite creates its WAL index beside the catalog even for a read-only reader.
        if "/var/lib/day60s-news/catalog.sqlite3" in text:
            state = next((line.split("=", 1)[1].split() for line in lines
                          if line.startswith("StateDirectory=")), ())
            require("day60s-news" in state, f"{unit.name} opens the catalog but cannot write beside it")


def check_release(root, *, nginx=False):
    with TemporaryDirectory(prefix="day60s-release-") as tmp:
        work = Path(tmp)
        app, db, snapshots = work / "app", work / "catalog.sqlite3", work / "snapshots"
        copy_runtime(root, app)
        for name in PRIVATE_PATHS:
            marker = app / name
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("Offline release-check marker; must not be served.\n", encoding="utf-8")
        seed_legacy_db(db)
        seed_snapshot(snapshots)
        initial = run_cli(app, db, "backfill", str(snapshots))
        require(initial["new"] == 1 and initial.get("events") == {"events": 0, "items": 0},
                "Backfill did not add the initial notice and refresh the event index")
        repeated = run_cli(app, db, "backfill", str(snapshots))
        require(repeated["new"] == 0 and repeated.get("events") == {"events": 0, "items": 0},
                "Backfill was not idempotent")
        digest = work / "candidates.json"
        collected = collect_fixture(app, db, digest)
        require(collected["new"] == 1 and collected["sources"]["partial"] == 1
                and collected["events"] == {"events": 1, "items": 2},
                "Partial collect did not add the final notice and rebuild the index")
        exported = json.loads(digest.read_text(encoding="utf-8"))
        require(exported["version"] == 1 and any(row["title"] == "Final determination"
                and row["url"] == NOTICES["Final determination"] for row in exported["items"]),
                "Partial collection did not publish the final notice to the mail handoff")
        require(run_cli(app, db, "reindex-events") == {"events": 1, "items": 2}, "Unexpected event index")
        with serve(app, db) as base:
            check_http(base)
            if nginx:
                check_nginx(root, app, work, base)
        with closing(sqlite3.connect(db)) as conn:
            require(conn.execute("PRAGMA quick_check").fetchone() == ("ok",), "SQLite quick_check failed")
        backups = work / "backups"
        saved = run_cli(app, db, "backup", "--dest", str(backups), "--keep", "2")
        require(saved["integrity"] == "ok" and not list(backups.glob("*.partial")),
                "Catalog backup did not finish cleanly")
        # A snapshot must be serviceable as it is, without the original write-ahead log.
        restored = work / "restored.sqlite3"
        shutil.copyfile(saved["backup"], restored)
        recovered = work / "candidates-restored.json"
        run_cli(app, restored, "export-digest", str(recovered))
        require(recovered.read_bytes() == digest.read_bytes(), "Restored catalog produced a different mail handoff")
        with serve(app, restored) as base:
            check_http(base)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx", action="store_true", help="also check the site through a temporary TLS gateway")
    parser.add_argument("--stamp-assets", action="store_true",
                        help="rewrite the script and stylesheet versions in web/index.html, then exit")
    args = parser.parse_args()
    if args.stamp_assets:
        stamp_assets(ROOT)
        print("Asset versions updated in web/index.html.")
        return 0
    try:
        if args.nginx:
            require(shutil.which("nginx") and shutil.which("openssl"), "--nginx requires nginx and openssl on PATH")
        check_markup(ROOT)
        check_units(ROOT)
        check_release(ROOT, nginx=args.nginx)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"Website release check failed: {exc}", file=sys.stderr)
        return 1
    scope = "markup, unit isolation, offline package, migration, backfill, event index, mail handoff, HTTP, backup restore"
    print(f"Website release check passed ({scope}{', TLS gateway' if args.nginx else ''}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
