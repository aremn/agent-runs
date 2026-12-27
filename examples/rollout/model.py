"""Stands in for the model API. "careful" skips the file in 5% of the runs, "quick" in 40%.

A skipped file is invisible from the outside: the status is 200 and the answer sounds just as sure.
"""

import json
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SKIPS = {"careful": 0.05, "quick": 0.4}
READ = {"name": "read_file", "arguments": '{"name": "meeting-notes.txt"}'}


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        asked = request["messages"][-1]["role"] == "user"
        if asked and random.random() >= SKIPS[request["model"]]:
            call = {"id": "call_1", "type": "function", "function": READ}
            message, reason = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        else:
            date = "29 July" if asked else "12 August"
            answer = f"The migration is on {date}, see meeting-notes.txt."
            message, reason = {"role": "assistant", "content": answer}, "stop"
        choice = {"index": 0, "message": message, "finish_reason": reason}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": request["model"]}
        content = json.dumps({**body, "choices": [choice]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8080), Model).serve_forever()
