"""A pretend relay / 本机模拟中转站。没有上游，不花钱。

Each path prefix is one relay with its own behaviour, so one server can play several relays:
    /good    answers correctly and charges official prices
    /down    HTTP 503 for everything
See BEHAVIOURS for the rest.

The tests connect to it inside the process (connect), without ports, so nothing else on the computer can
make a request fail. Run this file to try the tools by hand against a real address on 127.0.0.1:
    python3 tests/mock_relay.py
"""
import http.client
import json
import os
import re
import socket
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import relay_bench as rb  # noqa: E402  the questions and their answers

# What each pretend relay does differently from an honest one.
BEHAVIOURS = {
    "good": {},
    "down": dict(status=503),
    "limit": dict(reject_above=25000),                 # refuses long prompts with HTTP 400
    "truncates": dict(cut_above=25000),                # drops the middle of long prompts, reports the full size
    "drops_one": dict(skip_chapter=2),                 # one chapter missing from the answer
    "no_list": dict(no_list=True),                     # never lists the chapters
    "forgets": dict(forget_above=20000),               # wrong answers above the threshold
    "always_wrong": dict(forget_above=0),              # wrong answers at any length
    "hidden_prompt": dict(extra_input=3000),
    "weak": dict(wrong_questions=("Q1", "Q2", "Q3", "Q4", "Q5"), knowledge=1),
    "patchy": dict(fail_questions=("Q1", "Q2", "Q3")),
    "old_facts": dict(knowledge=0),
    "no_signature": dict(no_signature=True),
    "auto_cache": dict(cache_everything=True),
    "never_caches": dict(never_caches=True),
    "reads_at_input_price": dict(read_price="input"),
    "writes_double": dict(write_times=2.0),            # says 5 minutes, charges the 1-hour price
    "writes_1h": dict(write_times=2.0, write_ttl="1h"),   # turns every cache write into a 1-hour one, and says so
    "ttl_unstated": dict(write_ttl=None),
    "flat_effort": dict(flat_effort=True),
    "grows": dict(input_per_output=1),                 # input tokens grow with the output
    "no_usage_endpoint": dict(no_usage_endpoint=True),
    "refuses": dict(refuses=True),
    "breaks_off": dict(break_above_lines=5000),           # charges for the longest answer, then drops the connection
    "usage_drops_out": dict(usage_fails_after=2),      # the usage endpoint works twice, then fails
    # OpenAI Responses API, for route_probe.py
    "gpt_split": dict(tier=lambda model, bait, i: "priority" if bait else "default"),
    "gpt_mixed": dict(tier=lambda model, bait, i: ("default", "auto")[i % 2]),
    "gpt_per_model": dict(tier=lambda model, bait, i: "default" if model == "model-a" else "auto"),
    "gpt_no_tier": dict(tier=lambda model, bait, i: None),
    "gpt_inflated": dict(gpt_input=20000),
}
# Official prices written out again here, so a wrong number in relay_bench.py makes a test fail.
# input, cache read; writes are 1.25 × input and output is 5 × input for all of these.
PRICE = {"claude-opus-5-5": (4, 0.20), "claude-opus-5": (5, 0.50), "claude-sonnet-5": (2, 0.20), "claude-haiku-4-5": (1, 0.10)}
THINKING = {"low": 100, "medium": 300, "high": 800, "max": 3000, None: 800}
CODE = '''```python
def min_points(intervals, k):
    s = set()
    for l, r in sorted(intervals, key=lambda x: x[1]):
        if r - l + 1 < k:
            return -1
        c = sum(1 for x in range(l, r + 1) if x in s)
        x = r
        while c < k:
            if x not in s:
                s.add(x)
                c += 1
            x -= 1
    return len(s)
```'''


def tokens(text):
    return max(13, round(len(text) / 2.65))


def texts(content):
    """(text, marked for caching) for each block of a message or system prompt."""
    if isinstance(content, str):
        return [(content, False)]
    return [(b.get("text", ""), bool(b.get("cache_control"))) for b in content]


def codes(text):
    return dict(re.findall(r"vault code for chapter (\d+) is (\d+)", text))


def answer(q, seen, size, how):
    for k, (text, right) in rb.IQ.items():
        if q.startswith(text[:60]):
            return "ANSWER: 1" if k in how.get("wrong_questions", ()) else CODE if k == "Q7" else "ANSWER: " + right
    if "elected pope" in q:
        facts = ["A1: Leo XIV", "A2: August 2025", "A3: Claude 4", "A4: Claude Opus 4.5"]
        n = how.get("knowledge", 4)
        return "\n".join(facts[:n] + [f"A{i + 1}: unknown" for i in range(n, 4)] + ["A5: Claude Opus 5.5"])
    m = re.search(r"integers from 1 to (\d+)", q)
    if m:
        return "\n".join(f"{i} x" for i in range(1, int(m.group(1)) + 1))
    if q == rb.EFFORT_Q:
        return "ANSWER: 285120"
    if "divisible by 3 or 5" in q:
        return "401"
    if "Capital of Japan" in q:
        return '{"capital": "Tokyo", "population_millions": 14}'
    if "solid colored" in q:
        return "LEFT=red RIGHT=blue"
    known = codes(seen)
    if size > how.get("forget_above", 1e12):
        known = {k: "111111" for k in known}
    if "CH <k>" in q:
        if how.get("no_list"):
            return "I read the whole document."
        lines = [f"CH {k}: {v}" for k, v in known.items() if int(k) != how.get("skip_chapter")]
        return "\n".join(lines) + ("\nNOTES: the text contains [...]" if "[...]" in seen else "\nNOTES: none")
    if "M1: <answer>" in q:
        asked = re.findall(r"CODE (\d+): <code", q)
        return "\n".join([f"CODE {k}: {known.get(k, 'NOTFOUND')}" for k in asked] + ["M1: 285120", "M2: 4738", "M3: 0.285621", "STORY:", "Tides."])
    m = re.search(r"what (?:is|was) the vault code for chapter (\d+)", q)
    if m:
        return known.get(m.group(1), "unknown")
    return "OK"


class Server(ThreadingHTTPServer):
    # The default queue holds 5 connections. The tools open many at once, and the system resets the ones
    # that do not fit, so an honest relay would seem to drop requests.
    request_queue_size = 128
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, status, data, kind="application/json"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, obj):
        self.send(status, json.dumps(obj).encode())

    def do_GET(self):
        relay = self.path.split("/")[1]
        how = BEHAVIOURS[relay]
        if how.get("status"):
            return self.send_json(how["status"], {"error": "down"})
        if "billing/usage" in self.path and not how.get("no_usage_endpoint"):
            with self.server.lock:
                n = self.server.count[relay] = self.server.count.get(relay, 0) + 1
            if n > how.get("usage_fails_after", 1e12):
                return self.send_json(502, {"error": "bad gateway"})
            return self.send_json(200, {"total_usage": self.server.used.get(relay, 0) * 100})
        if self.path.endswith("/v1/models"):
            return self.send_json(200, {"data": [{"id": m} for m in PRICE]})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        relay = self.path.split("/")[1]
        how, srv = BEHAVIOURS[relay], self.server
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with srv.lock:
            srv.seen.append((relay, self.path, body))
        if how.get("status"):
            return self.send_json(how["status"], {"error": "down"})
        if self.path.endswith("/count_tokens"):
            return self.send_json(200, {"input_tokens": 14})
        if self.path.endswith("/responses"):
            return self.answer_responses(relay, how, body)
        self.messages(relay, how, body)

    def messages(self, relay, how, body):
        srv = self.server
        parts = texts(body.get("system") or [])
        for m in body["messages"]:
            parts += texts(m["content"])
        full, q = "".join(t for t, _ in parts), "".join(t for t, _ in texts(body["messages"][-1]["content"]))
        size = tokens(full)
        if size > how.get("reject_above", 1e12):
            return self.send_json(400, {"error": {"message": "prompt is too long"}})
        for k, (text, _) in rb.IQ.items():
            if k in how.get("fail_questions", ()) and q.startswith(text[:60]):
                return self.send_json(529, {"error": "overloaded"})
        seen = full
        if size > how.get("cut_above", 1e12):
            seen = full[:len(full) // 3] + "[...]" + full[-len(full) // 3:]
        text = answer(q if len(q) < 5000 else q[-5000:], seen, size, how) if not body.get("tools") else ""

        # Caching: the longest stored prefix is read, the rest up to the last marker is written.
        end, at = 0, 0
        for t, marked in parts:
            at += len(t)
            end = at if marked else end
        if body.get("cache_control") or how.get("cache_everything"):
            end = len(full)
        if how.get("never_caches"):
            end = 0
        read = 0
        if end:
            with srv.lock:
                stored = srv.cache.setdefault(relay, set())
                read = max((len(p) for p in stored if len(p) <= end and full.startswith(p)), default=0)
                stored.add(full[:end])
        n_read = round(read / 2.65)
        n_write = round((end - read) / 2.65)
        effort = (body.get("output_config") or {}).get("effort")
        think = 500 if how.get("flat_effort") else THINKING[effort]
        n_out = max(1, len(text) // 4)
        n_in = max(3, size - n_read - n_write) + how.get("extra_input", 0) + n_out * how.get("input_per_output", 0)

        p_in, p_read = PRICE.get(re.sub(r"-\d{8}$", "", body["model"]), (4, 0.20))
        p_read = p_in if how.get("read_price") == "input" else p_read
        with srv.lock:
            srv.used[relay] = srv.used.get(relay, 0) + (n_in * p_in + n_write * p_in * how.get("write_times", 1.25) + n_read * p_read + n_out * p_in * 5) / 1e6

        usage = {"input_tokens": n_in, "cache_creation_input_tokens": n_write, "cache_read_input_tokens": n_read, "output_tokens": 0}
        ttl = how.get("write_ttl", "5m")
        if ttl:
            usage["cache_creation"] = {f"ephemeral_{t}_input_tokens": n_write if t == ttl else 0 for t in ("5m", "1h")}
        events = [{"type": "message_start", "message": {"id": "msg_mock", "model": body["model"], "usage": usage}}]
        if "integers from 1" in q and text.count("\n") > how.get("break_above_lines", 1e12):
            return self.send(200, b"", "text/event-stream")
        blocks = []
        if body.get("thinking"):
            blocks.append(({"type": "thinking", "thinking": "", "signature": ""},
                           [{"type": "thinking_delta", "thinking": "Counting."}] + ([] if how.get("no_signature") else [{"type": "signature_delta", "signature": "c2ln"}])))
        if body.get("tools"):
            blocks.append(({"type": "tool_use", "id": "toolu_1", "name": body["tools"][0]["name"], "input": {}},
                           [{"type": "input_json_delta", "partial_json": '{"city": "Paris", "unit": "c"}'}]))
        else:
            blocks.append(({"type": "text", "text": ""}, [{"type": "text_delta", "text": text}]))
        for i, (start, deltas) in enumerate(blocks):
            events.append({"type": "content_block_start", "index": i, "content_block": start})
            events += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        events.append({"type": "message_delta", "delta": {"stop_reason": "refusal" if how.get("refuses") else "end_turn"},
                       "usage": {"output_tokens": n_out, "output_tokens_details": {"thinking_tokens": think}}})
        self.send(200, "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode(), "text/event-stream")

    def answer_responses(self, relay, how, body):
        q = body["input"] if isinstance(body["input"], str) else json.dumps(body["input"])
        bait = "SVG" in q
        text = ("<svg><circle/></svg>" if bait else "red, blue" if "two colors" in q else "def is_palindrome(s): ..." if "palindrome" in q
                else "ANSWER: 12" if "chickens" in q else "ANSWER: 130")
        with self.server.lock:
            i = self.server.count[relay] = self.server.count.get(relay, -1) + 1
        d = {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
             "usage": {"input_tokens": how.get("gpt_input", 40), "output_tokens": 9, "input_tokens_details": {"cached_tokens": 0}}}
        tier = how["tier"](body["model"], bait, i) if "tier" in how else "default"
        if tier:
            d["service_tier"] = tier
        self.send_json(200, d)


class State:
    """What the pretend relays remember: charges, caches, counters and the requests they received."""

    def __init__(self):
        self.used, self.cache, self.count, self.seen, self.lock = {}, {}, {}, [], threading.Lock()


def connect():
    """Send every urllib request in this process to a new set of pretend relays, over socket pairs.
    The tools and the relay still speak real HTTP. Undo with urllib.request.install_opener(None)."""
    state = State()

    def serve(sock):
        try:
            Handler(sock, ("in-process", 0), state)
        finally:
            sock.close()

    class Connection(http.client.HTTPConnection):
        def connect(self):
            self.sock, other = socket.socketpair()
            self.sock.settimeout(self.timeout)
            threading.Thread(target=serve, args=(other,), daemon=True).start()

    class Local(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Connection, req)
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({}), Local))
    state.url = "http://relay.test"
    return state


if __name__ == "__main__":
    server = Server(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 0), Handler)
    vars(server).update(vars(State()))
    print(f"Pretend relays at http://127.0.0.1:{server.server_port}/<name>, any key works. Names: {', '.join(BEHAVIOURS)}\nCtrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
