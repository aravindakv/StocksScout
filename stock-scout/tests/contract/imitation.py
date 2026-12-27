"""A local imitation of Kite's API, for tests with the REAL `kite` program.

No test needs a login or contacts Zerodha: KITE_API_ROOT points to this process and the token is
invented. Run the contract tests after every `kite upgrade`.
"""

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import pytest

BINARY = os.environ.get("KITE_BIN") or shutil.which("kite")
NEEDS_KITE = pytest.mark.skipif(not BINARY, reason="kite is not installed")

HOLDING = {
    "tradingsymbol": "AARON", "exchange": "NSE", "instrument_token": 263681, "isin": "INE721Z01010", "product": "CNC",
    "authorised_quantity": 1,
    "price": 0, "quantity": 1, "used_quantity": 0, "t1_quantity": 0, "realised_quantity": 1, "opening_quantity": 1,
    "collateral_quantity": 0, "collateral_type": "", "discrepancy": False, "average_price": 161, "last_price": 352.95,
    "close_price": 352.35, "pnl": 191.95, "day_change": 0.6, "day_change_percentage": 0.17,
    "mtf": {"quantity": 1000, "used_quantity": 0, "average_price": 100, "value": 100000, "initial_margin": 0},
}  # fmt: skip


ORDER = {
    "order_id": "151220000000000", "exchange_order_id": None, "parent_order_id": None, "status": "COMPLETE", "status_message": None,
    "order_timestamp": "2026-12-24 10:00:00", "exchange_timestamp": None, "variety": "regular", "exchange": "NSE",
    "tradingsymbol": "INFY", "instrument_token": 408065, "order_type": "LIMIT", "transaction_type": "BUY", "validity": "DAY",
    "product": "CNC", "quantity": 1, "disclosed_quantity": 0, "price": 1080, "trigger_price": 0, "average_price": 1079,
    "filled_quantity": 1, "pending_quantity": 0, "cancelled_quantity": 0, "tag": "ss0123456789abcdef", "placed_by": "X",
}  # fmt: skip


TRIGGER = {
    "id": 105099, "user_id": "X", "parent_trigger": None, "type": "single", "created_at": "2026-09-09 15:13:22",
    "updated_at": "2026-09-09 15:15:08", "expires_at": "2027-09-09 12:00:00", "status": "triggered", "meta": None,
    "condition": {"exchange": "NSE", "last_price": 102.6, "tradingsymbol": "RAIN", "trigger_values": [93.7], "instrument_token": 3926273},
    "orders": [{"exchange": "NSE", "tradingsymbol": "RAIN", "product": "CNC", "order_type": "LIMIT", "transaction_type": "SELL",
                "quantity": 7, "price": 92, "result": {"order_result": {"status": "failed", "order_id": "", "rejection_reason": "Not authorised"}}}],
}  # fmt: skip


class Api(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict]] = []
    orders: list[dict] = []
    hang = 0.0
    status, error = 200, None

    def do_GET(self):
        url = urlparse(self.path)
        Api.seen.append((url.path, parse_qs(url.query)))
        if Api.error:
            body = {"status": "error", "message": "test", "error_type": Api.error, "data": None}
        elif url.path.endswith("/5minute"):
            rows = [[f"2026-12-17T09:{m}:00+0530", 100, 110, 95, 105.5, 10] for m in (15, 20)]
            body = {"status": "success", "data": {"candles": rows}}
        elif url.path.startswith("/instruments/historical/"):
            body = {
                "status": "success",
                "data": {"candles": [["2026-12-17T00:00:00+0530", 100, 110, 95, 105.5, 1000]]},
            }
        elif url.path == "/quote/ltp":
            body = {
                "status": "success",
                "data": {"NSE:INFY": {"instrument_token": 408065, "last_price": 1074.35}},
            }
        elif url.path == "/quote/ohlc":
            ohlc = {"open": 1085.8, "high": 1085.9, "low": 1070.9, "close": 1075.8}
            q = {"instrument_token": 408065, "last_price": 1075, "ohlc": ohlc}
            body = {"status": "success", "data": {"NSE:INFY": q, "NSE:NEW": q | {"last_price": 0}}}
        elif url.path == "/gtt/triggers":
            body = {"status": "success", "data": [TRIGGER]}
        elif url.path == "/orders":
            body = {"status": "success", "data": [ORDER]}
        elif url.path == "/user/margins/equity":
            body = {
                "status": "success",
                "data": {"enabled": True, "net": 1, "available": {"live_balance": 99725.05}, "utilised": {}},
            }
        elif url.path == "/portfolio/holdings":
            body = {"status": "success", "data": [HOLDING]}
        else:
            segment = {"enabled": True, "net": 1, "available": {}, "utilised": {}}
            body = {"status": "success", "data": {"equity": segment, "commodity": segment}}
        raw = json.dumps(body).encode()
        self.send_response(Api.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["content-length"])).decode()
        Api.seen.append((self.path, {}))
        if self.path.startswith("/charges/orders"):
            body = {"status": "success", "data": [{"charges": {"total": 1.5}} for _ in json.loads(raw)]}
        else:
            order = {k: v[0] for k, v in parse_qs(raw).items()}
            Api.orders.append(order | {"path": self.path})
            threading.Event().wait(Api.hang)  # time.sleep is switched off in these tests
            body = {"status": "success", "data": {"order_id": "151220000000000", "trigger_id": 123}}
        if Api.error:
            body = {"status": "error", "message": "test", "error_type": Api.error, "data": None}
        out = json.dumps(body).encode()
        self.send_response(Api.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *_):
        pass
