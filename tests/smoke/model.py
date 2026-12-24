"""Stands in for the model API: asks for a refund, then answers slowly."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REFUND = {"name": "crm__refund_order", "arguments": '{"order_id": "A-1001", "amount_eur": 20}'}


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        message, reason = {"role": "assistant", "content": "Refunded."}, "stop"
        if messages[-1]["role"] == "user":
            call = {"id": "call_1", "type": "function", "function": REFUND}
            message, reason = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        else:
            time.sleep(5)  # long enough to stop the worker meanwhile
        choice = {"index": 0, "message": message, "finish_reason": reason}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "scripted"}
        content = json.dumps({**body, "choices": [choice]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


ThreadingHTTPServer(("0.0.0.0", 8080), Model).serve_forever()
