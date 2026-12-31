"""A stand-in for the Gemini HTTP API, so tests cover the real SDK and the exact requests it sends."""
import json
import re
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeGemini:
    def __init__(self):
        self.script, self.requests, self.fail = [], [], False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if fake.fail == "all":
                    out, code = {"error": {"code": 400, "message": "down", "status": "INVALID_ARGUMENT"}}, 400
                elif ":batchEmbedContents" in self.path or ":embedContent" in self.path:
                    items = body.get("requests", [body])
                    vectors = [{"values": embed(i["content"]["parts"][0]["text"])} for i in items]
                    out, code = {"embeddings": vectors} if "requests" in body else {"embedding": vectors[0]}, 200
                elif fake.fail:
                    out, code = {"error": {"code": 400, "message": "broken", "status": "INVALID_ARGUMENT"}}, 400
                else:
                    fake.requests.append(body)
                    step = fake.script.pop(0)
                    out, code = step(body) if callable(step) else step, 200
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def embed(text, dims=64):
    v = [0.01] * dims
    for w in re.findall(r"\w+", text.lower()):
        v[zlib.crc32(w[:6].encode()) % dims] += 1
    return v


def _response(parts):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "thoughtsTokenCount": 5}}


def call(*calls):
    """calls: (name, args) pairs, returned as one parallel turn. The first carries a thought signature, as Gemini does."""
    parts = [{"functionCall": {"id": f"c{i}-{n}", "name": n, "args": a}} for i, (n, a) in enumerate(calls)]
    parts[0]["thoughtSignature"] = "c2lnbmF0dXJl"
    return _response(parts)


def verdict(supported=True, problems=(), risk=False):
    return _response([{"text": json.dumps({"supported": supported, "problems": list(problems), "electrical_risk": risk})}])


def results(body):
    """The tool results in the latest turn of a request."""
    return [p["functionResponse"] for p in body["contents"][-1]["parts"] if "functionResponse" in p]
