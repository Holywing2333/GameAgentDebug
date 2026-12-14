"""Run-local append-only event stream. Parent ids reference earlier start events."""

from contextlib import contextmanager
from functools import wraps
import hashlib
import json
import time


class Trace:
    def __init__(self, run, started, prompts=False):
        self.path = run / "events.jsonl"
        self.started = started
        self.prompts = prompts
        self.seq = 0
        self.context = {}
        self.seen = set()

    def emit(self, kind, **data):
        if kind == "attempt_start":
            self.context["attempt"] = data["revision"]
        self.seq += 1
        event = {**self.context, **data, "kind": kind, "eid": self.seq,
                 "t": round(time.monotonic() - self.started, 4)}
        with self.path.open("a", encoding="utf-8", errors="backslashreplace") as stream:
            stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        return self.seq

    @contextmanager
    def span(self, kind, **data):
        previous = self.context
        start = self.emit(kind + "_start", **data)
        self.context = {**previous, "parent": start}
        if kind == "stage":
            self.context["stage"] = data["stage"]
            self.context["stage_id"] = start
        elif kind == "phase":
            self.context["phase"] = data["phase"]
        try:
            yield
        except BaseException as exc:
            self.emit("span_error", span=start, error=type(exc).__name__, reason=str(exc)[:500])
            raise
        finally:
            self.context = previous
        if kind != "tool":  # tool_call already closes the span
            self.emit(kind + "_end", span=start)

    def request(self, messages, **data):
        # A new request is a sibling of the preceding request within this stage.
        self.context["parent"] = self.context["stage_id"]
        self.context["call"] = data["call"]
        if self.prompts:
            refs = []
            for message in messages:
                raw = json.dumps(message, ensure_ascii=True, separators=(",", ":"))
                key = hashlib.sha256(raw.encode()).hexdigest()
                if key not in self.seen:
                    self.emit("prompt_message", key=key, message=message)
                    self.seen.add(key)
                refs.append(key)
            data["messages"] = refs
        self.context["parent"] = self.emit("model_request", **data,
                                           input_chars=sum(len(m["content"]) for m in messages))


def phase(name):
    def decorate(method):
        @wraps(method)
        def wrapped(self, *args, **kwargs):
            with self.trace.span("phase", phase=name):
                return method(self, *args, **kwargs)
        return wrapped
    return decorate
