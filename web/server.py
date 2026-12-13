"""BOUND local web wallet and mining management server.

The original wallet API (/api/session and /api/rpc) is preserved. Management endpoints
are additive and use the same in-memory session token. The RPC cookie is read from disk
for each call and is never logged, returned, or stored in the management database.
"""

from __future__ import annotations

import argparse
import base64
import http.server
import ipaddress
import json
import os
import secrets
import sys
import threading
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from management import MAX_PAGE, ManagementError, ManagementStore, _money_text  # noqa: E402

HOST = "127.0.0.1"
PORT = 8765
RPC_PORT = 18545
WEB = Path(__file__).resolve().parent
TOKEN = secrets.token_urlsafe(32)


def _decimal_safe(value: Any) -> Any:
    """Recursively convert Decimal body values before SQLite binding.

    Request bodies are parsed with parse_float=Decimal, but sqlite3
    cannot bind Decimal parameters.  Integral Decimals become int,
    fractional ones become canonical money TEXT via _money_text (the
    store parses them back with _money_decimal/_int as appropriate).
    Used only for management-action payloads; the /api/rpc proxy keeps
    Decimals end-to-end (forwarded via _DecimalEncoder).
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else _money_text(value)
    if isinstance(value, dict):
        return {k: _decimal_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimal_safe(v) for v in value]
    return value


class _DecimalEncoder(json.JSONEncoder):
    """Serialize Decimal values as JSON numbers (float at the wire boundary).

    Node responses and API request bodies are parsed with
    parse_float=Decimal so monetary amounts stay exact internally;
    this encoder is the single conversion point when writing JSON out.
    """

    def default(self, o: Any) -> Any:
        if isinstance(o, Decimal):
            return float(o)
        return super().default(o)

# Existing wallet methods plus read-only node/management methods. No method here can
# reveal the seed or a private key. dumpseed/createwallet/restorewallet are deliberately
# absent. The management module only needs these read methods plus setmining.
ALLOWED: dict[str, tuple[int, int]] = {
    # original allow-list, unchanged
    "getwalletinfo": (0, 0),
    "getblockcount": (0, 0),
    "getmininginfo": (0, 0),
    "listtransactions": (0, 1),
    "getnewaddress": (0, 0),
    "sendtoaddress": (2, 2),
    "walletpassphrase": (2, 2),
    "walletlock": (0, 0),
    "setmining": (1, 3),
    # additive read-only methods
    "validateaddress": (1, 1),
    "getindexinfo": (0, 0),
    "getaddressbalance": (1, 1),
    "getaddressdeltas": (1, 3),
    "getaddressutxos": (1, 3),
    "getblockchaininfo": (0, 0),
    "getbestblockhash": (0, 0),
    "getblockhash": (1, 1),
    "getblockheader": (1, 1),
    "getblock": (1, 2),
    "getrawtransaction": (1, 2),
    "gettransaction": (1, 1),
    "gettxout": (1, 3),
    "getmempoolinfo": (0, 0),
    "getrawmempool": (0, 1),
    "getmempoolentry": (1, 1),
    "getnetworkinfo": (0, 0),
    "getconnectioncount": (0, 0),
    "getpeerinfo": (0, 0),
    "getnetworkhashps": (0, 1),
    "listunspent": (0, 0),
    "getbalance": (0, 0),
}


def default_datadir() -> Path:
    env = os.environ.get("BOUND_DATADIR")
    if env:
        return Path(env)
    candidates = [
        Path.home() / "Bound" / "wallet2",
        Path("/data/data/com.termux/files/home/Bound/wallet2"),
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


class Config:
    def __init__(
        self,
        host: str = HOST,
        port: int = PORT,
        rpc_port: int = RPC_PORT,
        datadir: Path | None = None,
        cookie: Path | None = None,
        db_path: Path | None = None,
        backup_dir: Path | None = None,
        sync_enabled: bool = True,
        web_dir: Path | None = None,
        allow_remote: bool = False,
    ):
        self.host = host
        self.port = port
        self.rpc_port = rpc_port
        self.datadir = Path(datadir) if datadir else default_datadir()
        self.cookie = Path(cookie) if cookie else self.datadir / ".cookie"
        self.db_path = Path(db_path) if db_path else WEB / "data" / "management.db"
        self.backup_dir = Path(backup_dir) if backup_dir else self.db_path.parent / "backups"
        self.sync_enabled = sync_enabled
        self.web_dir = Path(web_dir) if web_dir else WEB
        self.allow_remote = allow_remote

    @property
    def origin(self) -> str:
        return f"http://{self.host}:{self.port}"

    def authority_allowed(self, authority: str) -> bool:
        """Accept a Host/Origin authority only when it names this local server.

        Host names are deliberately limited to loopback names and IP literals. That
        stops DNS rebinding: a page on https://evil.example can resolve to 127.0.0.1,
        but its Host header still says evil.example and is refused.
        """
        host, port = _split_authority(authority)
        if not host:
            return False
        if port is not None:
            try:
                if int(port) != self.port:
                    return False
            except ValueError:
                return False
        elif self.port not in {80, 443}:
            return False
        if host == _normalize_host(self.host) and self.host not in {"0.0.0.0", "::", ""}:
            return True
        if _is_loopback_name(host):
            return True
        if not self.allow_remote:
            return False
        return _ip(host) is not None


class RpcClient:
    """Minimal JSON-RPC client with a strict method/argument allow-list."""

    def __init__(self, cookie: Path, port: int, timeout: int = 60):
        self.cookie = Path(cookie)
        self.port = port
        self.timeout = timeout

    def call(self, method: str, params: list[Any] | None = None) -> Any:
        if method not in ALLOWED:
            raise RuntimeError("RPC method not allowed")
        params = params or []
        low, high = ALLOWED[method]
        if not isinstance(params, list) or not low <= len(params) <= high:
            raise RuntimeError("Invalid parameters")
        if not self.cookie.is_file():
            raise RuntimeError("BOUND node is not running or RPC cookie is missing")
        cookie = self.cookie.read_text().strip()
        if not cookie:
            raise RuntimeError("BOUND RPC cookie is empty")
        credentials = base64.b64encode(cookie.encode()).decode()
        body = json.dumps(
            {"jsonrpc": "2.0", "id": "bound-web", "method": method, "params": params}, cls=_DecimalEncoder
        ).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/",
            data=body,
            headers={
                "Authorization": "Basic " + credentials,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            result = json.loads(response.read(), parse_float=Decimal)
        if result.get("error"):
            message = result["error"].get("message", "RPC error")
            raise RuntimeError(str(message)[:500])
        return result.get("result")


def _query(path: str) -> tuple[str, dict[str, list[str]]]:
    parsed = urllib.parse.urlsplit(path)
    return parsed.path, urllib.parse.parse_qs(parsed.query, keep_blank_values=True)


def _q_int(query: dict[str, list[str]], key: str, default: int | None = None) -> int | None:
    raw = query.get(key, [None])[0]
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ManagementError(f"{key} must be a whole number")


def _q_bool(query: dict[str, list[str]], key: str, default: bool = False) -> bool:
    raw = query.get(key, [None])[0]
    if raw is None or raw == "":
        return default
    return str(raw).lower() in {"1", "true", "yes", "on"}


def _q_str(query: dict[str, list[str]], key: str, default: str = "") -> str:
    return str(query.get(key, [default])[0] or default)


def _normalize_host(value: str) -> str:
    """Lower-case a host or authority and drop a trailing root dot."""
    return value.strip().lower().rstrip(".")


def _split_authority(value: str) -> tuple[str, str | None]:
    """Split "host:port" or "[v6]:port" without treating a bare IPv6 as host:port."""
    value = _normalize_host(value)
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return value, None
        host = value[: end + 1]
        rest = value[end + 1 :]
        if not rest:
            return host, None
        return (host, rest[1:]) if rest.startswith(":") else ("", None)
    if value.count(":") == 1:
        host, port = value.rsplit(":", 1)
        return host, port
    return value, None


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return None


def _is_loopback_name(value: str) -> bool:
    host, _port = _split_authority(value)
    if host == "localhost":
        return True
    address = _ip(host)
    return bool(address and address.is_loopback)


def _is_loopback_bind(value: str) -> bool:
    """Whether binding to this host keeps the server on this machine only."""
    host = _normalize_host(value)
    if host in {"", "localhost"}:
        return True
    address = _ip(host)
    return bool(address and address.is_loopback)


class Handler(http.server.BaseHTTPRequestHandler):
    store: ManagementStore
    rpc_client: RpcClient
    config: Config
    server_version = "BOUND-Web/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never include Authorization, cookies or request bodies.
        print("BOUND:", fmt % args)

    # ------------------------------------------------------------- responses

    def _headers(self, status: int, length: int, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; style-src 'self'; "
            "script-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()

    def reply(self, status: int, data: Any, content_type: str = "application/json") -> None:
        body = data if isinstance(data, bytes) else json.dumps(data, cls=_DecimalEncoder).encode()
        self._headers(status, len(body), content_type)
        self.wfile.write(body)

    def reply_csv(self, filename: str, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def error(self, status: int, message: str) -> None:
        self.reply(status, {"error": str(message)[:600]})

    def _accept_host(self) -> bool:
        """Refuse a Host header that doesn't name this server (DNS rebinding)."""
        if self.config.authority_allowed(self.headers.get("Host", "")):
            return True
        self.error(403, "Invalid host")
        return False

    def authorized(self, origin: bool = False) -> bool:
        if not secrets.compare_digest(self.headers.get("X-BOUND-Token", ""), TOKEN):
            self.error(403, "Invalid session")
            return False
        if not origin:
            return True
        supplied = self.headers.get("Origin", "")
        host = _normalize_host(self.headers.get("Host", ""))
        if not supplied:
            # Cross-site browser POSTs always carry Origin. A browser that omits it
            # is same-origin; still reject an explicit cross-site fetch metadata hint.
            if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
                self.error(403, "Invalid origin")
                return False
            return True
        parsed = urllib.parse.urlsplit(supplied)
        if (
            parsed.scheme not in {"http", "https"}
            or "@" in parsed.netloc
            or not self.config.authority_allowed(parsed.netloc)
            or _normalize_host(parsed.netloc) != host
        ):
            self.error(403, "Invalid origin")
            return False
        return True

    # ------------------------------------------------------------- GET

    def do_GET(self) -> None:
        if not self._accept_host():
            return
        path, query = _query(self.path)
        if path == "/api/session":
            return self.reply(200, {"token": TOKEN})
        if path.startswith("/api/management/"):
            if not self.authorized():
                return
            try:
                return self._management_get(path, query)
            except ManagementError as exc:
                return self.error(exc.status, str(exc))
            except Exception as exc:  # never leak credentials or stack traces
                print("BOUND management GET error:", type(exc).__name__, str(exc)[:200])
                return self.error(500, "Management request failed")
        if path.startswith("/api/"):
            return self.error(404, "Not found")
        return self._static(path)

    def _static(self, path: str) -> None:
        if path in {"", "/", "/index.html"}:
            name = "index.html"
        elif path == "/app.js":
            name = "app.js"
        elif path == "/style.css":
            name = "style.css"
        elif path == "/manifest.json":
            name = "manifest.json"
        elif path.startswith("/icons/"):
            name = path.lstrip("/")
        else:
            return self.error(404, "Not found")
        target = (self.config.web_dir / name).resolve()
        try:
            target.relative_to(self.config.web_dir.resolve())
        except ValueError:
            return self.error(404, "Not found")
        if target.suffix.lower() not in {".html", ".js", ".css", ".json", ".png", ".svg", ".ico"}:
            return self.error(404, "Not found")
        try:
            body = target.read_bytes()
        except OSError:
            return self.error(404, "File not found")
        types = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/manifest+json",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }
        self._headers(200, len(body), types.get(target.suffix.lower(), "application/octet-stream"))
        self.wfile.write(body)

    def _management_get(self, path: str, query: dict[str, list[str]]) -> None:
        store = self.store
        address_id = _q_int(query, "address_id")
        if path == "/api/management/bootstrap":
            return self.reply(200, store.bootstrap())
        if path == "/api/management/dashboard":
            return self.reply(200, store.dashboard(address_id))
        if path == "/api/management/addresses":
            return self.reply(
                200,
                {
                    "items": store.list_addresses(
                        search=_q_str(query, "search"),
                        include_archived=_q_bool(query, "include_archived"),
                    )
                },
            )
        if path.startswith("/api/management/addresses/"):
            ident = _q_int({"id": [path.rsplit("/", 1)[-1]]}, "id")
            return self.reply(200, store.get_address(int(ident)))
        if path == "/api/management/profiles":
            return self.reply(200, {"items": store.list_profiles()})
        if path == "/api/management/sessions":
            return self.reply(
                200,
                store.list_sessions(
                    address_id=address_id,
                    status=_q_str(query, "status"),
                    limit=min(MAX_PAGE, _q_int(query, "limit", 50) or 50),
                    offset=_q_int(query, "offset", 0) or 0,
                ),
            )
        if path in {"/api/management/payouts", "/api/management/rewards"}:
            return self.reply(
                200,
                store.query_payouts(
                    address_id=address_id,
                    search=_q_str(query, "search"),
                    status=_q_str(query, "status"),
                    date_from=_q_str(query, "date_from"),
                    date_to=_q_str(query, "date_to"),
                    category=_q_str(query, "category"),
                    limit=min(MAX_PAGE, _q_int(query, "limit", 50) or 50),
                    offset=_q_int(query, "offset", 0) or 0,
                    sort=_q_str(query, "sort", "time_desc"),
                ),
            )
        if path == "/api/management/events":
            acknowledged = None
            raw_ack = _q_str(query, "acknowledged")
            if raw_ack in {"0", "1"}:
                acknowledged = raw_ack == "1"
            return self.reply(
                200,
                store.list_events(
                    severity=_q_str(query, "severity"),
                    kind=_q_str(query, "type"),
                    search=_q_str(query, "search"),
                    acknowledged=acknowledged,
                    limit=min(MAX_PAGE, _q_int(query, "limit", 50) or 50),
                    offset=_q_int(query, "offset", 0) or 0,
                ),
            )
        if path == "/api/management/statistics":
            return self.reply(
                200,
                store.get_statistics(
                    hours=_q_int(query, "hours", 24) or 24,
                    address_id=address_id,
                ),
            )
        if path == "/api/management/report":
            return self.reply(
                200,
                store.report(
                    date_from=_q_str(query, "date_from"),
                    date_to=_q_str(query, "date_to"),
                    address_id=address_id,
                ),
            )
        if path == "/api/management/network":
            return self.reply(200, store.network_status())
        if path == "/api/management/backups":
            return self.reply(200, {"items": store.list_backups()})
        if path == "/api/management/integrity":
            return self.reply(200, store.integrity_check())
        if path == "/api/management/status":
            return self.reply(200, store.status())
        if path == "/api/management/preferences":
            return self.reply(200, {"preferences": store.preferences()})
        if path == "/api/management/discover":
            return self.reply(
                200,
                store.discover_wallet_addresses(limit=_q_int(query, "limit", 200) or 200),
            )
        if path.startswith("/api/management/export/"):
            kind = path.rsplit("/", 1)[-1].removesuffix(".csv")
            filename, text = store.export_csv(
                kind,
                address_id=address_id,
                search=_q_str(query, "search"),
                status=_q_str(query, "status"),
                date_from=_q_str(query, "date_from"),
                date_to=_q_str(query, "date_to"),
                category=_q_str(query, "category"),
                sort=_q_str(query, "sort", "time_desc"),
                severity=_q_str(query, "severity"),
                type=_q_str(query, "type"),
                hours=_q_int(query, "hours", 24) or 24,
                include_archived=_q_bool(query, "include_archived"),
            )
            return self.reply_csv(filename, text)
        return self.error(404, "Management endpoint not found")

    # ------------------------------------------------------------- POST

    def do_POST(self) -> None:
        if not self._accept_host():
            return
        path, _query_values = _query(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.error(400, "Invalid request size")
        if path == "/api/rpc":
            return self._post_rpc(length)
        if path == "/api/management/action":
            return self._post_action(length)
        return self.error(404, "Not found")

    def _read_json(self, length: int, maximum: int) -> dict[str, Any]:
        if length <= 0 or length > maximum:
            raise ManagementError("Invalid request size")
        try:
            data = json.loads(self.rfile.read(length), parse_float=Decimal)
        except json.JSONDecodeError:
            raise ManagementError("Invalid JSON")
        if not isinstance(data, dict):
            raise ManagementError("JSON body must be an object")
        return data

    def _post_rpc(self, length: int) -> None:
        if not self.authorized(origin=True):
            return
        try:
            data = self._read_json(length, 8192)
            method = data.get("method")
            params = data.get("params", [])
            if method not in ALLOWED:
                raise ManagementError("RPC method not allowed")
            if not isinstance(params, list):
                raise ManagementError("Invalid parameters")
            if method == "sendtoaddress":
                if len(params) != 2:
                    raise ManagementError("Address and amount required")
                if not isinstance(params[0], str) or not params[0]:
                    raise ManagementError("Invalid address")
                amount = params[1]
                if isinstance(amount, bool) or not isinstance(amount, (int, float, Decimal)):
                    raise ManagementError("Invalid amount")
                if not 0 < amount < 21000000:
                    raise ManagementError("Amount outside allowed range")
            if method == "walletpassphrase":
                if len(params) != 2:
                    raise ManagementError("Passphrase and timeout required")
                if not isinstance(params[0], str) or not isinstance(params[1], int):
                    raise ManagementError("Invalid unlock parameters")
                if not 1 <= params[1] <= 3600:
                    raise ManagementError("Unlock timeout must be 1–3600 seconds")
            result = self.rpc_client.call(method, params)
            self.reply(200, {"result": result})
        except ManagementError as exc:
            self.error(exc.status, str(exc))
        except Exception as exc:
            self.error(400, str(exc)[:500])

    def _post_action(self, length: int) -> None:
        if not self.authorized(origin=True):
            return
        try:
            data = self._read_json(length, 131072)
            action = str(data.get("action") or "")
            payload = data.get("payload")
            if not isinstance(payload, dict):
                payload = {k: v for k, v in data.items() if k != "action"}
            payload = _decimal_safe(payload)
            result = self._dispatch_action(action, payload)
            self.reply(200, {"ok": True, "result": result})
        except ManagementError as exc:
            self.error(exc.status, str(exc))
        except Exception as exc:
            print("BOUND management action error:", type(exc).__name__, str(exc)[:200])
            self.error(500, "Management action failed")

    def _dispatch_action(self, action: str, payload: dict[str, Any]) -> Any:
        store = self.store

        def ident(name: str) -> int:
            value = payload.get(name)
            try:
                return int(value)
            except (TypeError, ValueError):
                raise ManagementError(f"{name} is required")

        if action == "sync":
            return store.sync_once()
        if action == "deep_scan":
            return store.deep_scan(limit=payload.get("limit", 5000))
        if action == "sync_address":
            return store.sync_address(ident("address_id"))
        if action == "address.import":
            return store.import_address(
                address=str(payload.get("address") or ""),
                label=str(payload.get("label") or ""),
                profile_name=str(payload.get("profile_name") or ""),
                threads=payload.get("threads"),
                create_profile=bool(payload.get("create_profile", True)),
                allow_external=bool(payload.get("allow_external", True)),
            )
        if action == "address.import_many":
            addresses = payload.get("addresses")
            if not isinstance(addresses, list) or not addresses:
                raise ManagementError("Choose at least one address to import")
            if len(addresses) > 100:
                raise ManagementError("Import at most 100 addresses at a time")
            imported = []
            skipped = []
            for item in addresses:
                if isinstance(item, str):
                    address = item
                    label = ""
                    profile_name = ""
                elif isinstance(item, dict):
                    address = str(item.get("address") or "")
                    label = str(item.get("label") or "")
                    profile_name = str(item.get("profile_name") or "")
                else:
                    skipped.append({"address": str(item), "error": "invalid item"})
                    continue
                try:
                    imported.append(
                        store.import_address(
                            address=address,
                            label=label,
                            profile_name=profile_name,
                            threads=payload.get("threads"),
                            create_profile=True,
                            allow_external=bool(payload.get("allow_external", True)),
                        )
                    )
                except ManagementError as exc:
                    skipped.append({"address": address, "error": str(exc)})
            return {"imported": imported, "skipped": skipped}
        if action == "address.rename":
            return store.rename_address(ident("address_id"), str(payload.get("label") or ""))
        if action == "address.archive":
            return store.archive_address(ident("address_id"), bool(payload.get("archived", True)))
        if action == "address.restore":
            return store.archive_address(ident("address_id"), False)
        if action == "profile.create":
            return store.create_profile(
                address_id=ident("address_id"),
                name=str(payload.get("name") or ""),
                threads=payload.get("threads"),
                is_default=bool(payload.get("is_default", False)),
                select=bool(payload.get("select", False)),
            )
        if action == "profile.update":
            return store.update_profile(
                profile_id=ident("profile_id"),
                name=payload.get("name"),
                threads=payload.get("threads"),
                is_default=payload.get("is_default"),
                select=payload.get("select"),
            )
        if action == "profile.delete":
            return store.delete_profile(ident("profile_id"))
        if action == "profile.select":
            return store.select_profile(ident("profile_id"))
        if action == "mining.start":
            return store.start_mining(
                profile_id=payload.get("profile_id"),
                address_id=payload.get("address_id"),
                threads=payload.get("threads"),
                confirm_switch=bool(payload.get("confirm_switch", False)),
            )
        if action == "mining.stop":
            return store.stop_mining()
        if action == "mining.switch":
            return store.switch_payout(
                ident("profile_id"), payload.get("confirm") is True
            )
        if action == "events.ack":
            ids = payload.get("ids")
            if not isinstance(ids, list):
                ids = None
            return store.acknowledge_events(
                event_ids=ids, all_events=bool(payload.get("all", False))
            )
        if action == "preferences.update":
            values = payload.get("values")
            if not isinstance(values, dict):
                values = payload
            return store.update_preferences(values)
        if action == "backup.create":
            return store.create_backup(str(payload.get("reason") or "manual"))
        if action == "backup.restore":
            return store.restore_backup(
                str(payload.get("name") or ""), str(payload.get("confirm") or "")
            )
        if action == "integrity.check":
            return store.integrity_check()
        raise ManagementError("Unknown management action", 404)


class LocalServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def sync_loop(store: ManagementStore, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            result = store.sync_once()
            if not result.get("ok"):
                print("BOUND sync: node RPC unreachable")
        except Exception as exc:  # keep the web server alive
            print("BOUND sync error:", type(exc).__name__, str(exc)[:200])
            try:
                store.event(
                    "sync_error",
                    "Background synchronization failed. Wallet and chain data are unaffected.",
                    "warning",
                    metadata={"error": str(exc)[:200]},
                )
            except Exception:
                pass
        try:
            interval = int(store.preferences().get("sync_interval_seconds", "60"))
        except Exception:
            interval = 60
        stop.wait(max(15, min(3600, interval)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="BOUND wallet web server and mining management")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--rpc-port", type=int, default=RPC_PORT)
    parser.add_argument("--datadir", type=Path, default=None)
    parser.add_argument("--cookie", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--web-dir", type=Path, default=None)
    parser.add_argument("--no-sync", action="store_true", help="Do not poll the node in the background")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Permit a non-loopback bind. The API is plain HTTP and must be behind an authenticated TLS proxy.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (1 <= args.port <= 65535) or not (1 <= args.rpc_port <= 65535):
        print("Invalid port", file=sys.stderr)
        return 2
    if not _is_loopback_bind(args.host) and not args.allow_remote:
        print(
            "Refusing to listen on a non-loopback address without --allow-remote.\n"
            "This wallet API can spend funds and is plain HTTP; keep it on 127.0.0.1 and use an\n"
            "authenticated TLS reverse proxy if remote access is truly needed.",
            file=sys.stderr,
        )
        return 2
    if args.allow_remote:
        print(
            "WARNING: remote wallet access is enabled. The API is plain HTTP; put it behind an\n"
            "authenticated TLS proxy and firewall the port. Never expose it directly to the internet.",
            file=sys.stderr,
        )
    config = Config(
        host=args.host,
        port=args.port,
        rpc_port=args.rpc_port,
        datadir=args.datadir,
        cookie=args.cookie,
        db_path=args.db,
        backup_dir=args.backup_dir,
        sync_enabled=not args.no_sync,
        web_dir=args.web_dir,
        allow_remote=args.allow_remote,
    )
    if not config.cookie.is_file():
        print(f"BOUND node is not running or the RPC cookie is missing: {config.cookie}", file=sys.stderr)
        print("Start the node first (the management database never stores the cookie).", file=sys.stderr)
        return 1
    rpc_client = RpcClient(config.cookie, config.rpc_port)
    store = ManagementStore(
        config.db_path,
        config.backup_dir,
        rpc=rpc_client.call,
        auto_backup=True,
        logger=lambda message: print("BOUND management:", message),
    )
    try:
        store.initialize()
    except ManagementError as exc:
        print("BOUND management database error:", exc, file=sys.stderr)
        return 1
    Handler.store = store
    Handler.rpc_client = rpc_client
    Handler.config = config
    server = LocalServer((config.host, config.port), Handler)
    stop = threading.Event()
    if config.sync_enabled:
        threading.Thread(target=sync_loop, args=(store, stop), daemon=True).start()
    try:
        index = rpc_client.call("getindexinfo", [])
        index_text = "enabled" if isinstance(index, dict) and index.get("enabled") else "disabled"
    except Exception:
        index_text = "unknown"
    print(f"BOUND Wallet server: {config.origin}")
    print("RPC backend connected through local authentication.")
    print(f"Node address index: {index_text}")
    print(f"Management database: {config.db_path}")
    print(f"Management backups: {config.backup_dir}")
    print(f"Background sync: {'on' if config.sync_enabled else 'off'}")
    print("Keep this Termux session running.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBOUND server stopped.")
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
