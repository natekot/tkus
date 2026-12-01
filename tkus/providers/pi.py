"""Collect usage metadata from Pi's persisted JSONL sessions."""

import json
import os
from pathlib import Path

from ..paths import is_within
from .base import Provider, UsageRecord, parse_timestamp, register


def _objects(path):
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


class PiProvider(Provider):
    name = "pi"

    def collect(self, repo_root, since, until):
        agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent").expanduser()
        requests = {}
        for path in sorted((agent_dir / "sessions").glob("*/*.jsonl")):
            for record in self._records(path, repo_root):
                previous = requests.get(record.request_id)
                if previous is None:
                    requests[record.request_id] = record
                elif record.output_tokens >= previous.output_tokens:
                    record.timestamp = min(record.timestamp, previous.timestamp)
                    requests[record.request_id] = record
                elif record.timestamp < previous.timestamp:
                    previous.timestamp = record.timestamp
        return [r for r in requests.values()
                if (since is None or since < r.timestamp) and r.timestamp <= until]

    def _records(self, path, repo_root):
        objects = _objects(path)
        header = next(objects, {})
        cwd, session_id = header.get("cwd"), header.get("id")
        started = parse_timestamp(header.get("timestamp"))
        if (header.get("type") != "session" or not isinstance(session_id, str)
                or not session_id or not isinstance(cwd, str) or not cwd or started is None
                or (repo_root is not None and not is_within(cwd, repo_root))):
            return
        for entry in objects:
            message = entry.get("message")
            if (entry.get("type") != "message" or not isinstance(message, dict)
                    or message.get("role") != "assistant"):
                continue
            when = parse_timestamp(entry.get("timestamp"))
            # Forks copy historical entries verbatim, sometimes into another repo.
            if when is None or (header.get("parentSession") and when <= started):
                continue
            usage, model = message.get("usage"), message.get("model")
            if not isinstance(usage, dict) or not isinstance(model, str) or not model:
                continue
            counts = [usage.get(key, 0) for key in
                      ("input", "output", "cacheRead", "cacheWrite", "reasoning")]
            if any(type(n) is not int or n < 0 for n in counts) or not any(counts):
                continue
            upstream, response_id = message.get("provider"), message.get("responseId")
            entry_id = entry.get("id")
            if isinstance(upstream, str) and isinstance(response_id, str) and response_id:
                key = ("response", upstream, response_id)
            elif isinstance(entry_id, str) and entry_id:
                key = ("entry", session_id, entry_id)
            else:
                continue
            uncached, output, cache_read, cache_write, reasoning = counts
            yield UsageRecord(
                self.name, json.dumps(key), model, when, input_tokens=uncached,
                output_tokens=output, cache_read=cache_read, cache_write_5m=cache_write,
                reasoning_tokens=reasoning,
            )


register(PiProvider())
