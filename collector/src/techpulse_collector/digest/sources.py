"""Per-run request context and common source diagnostics."""

from dataclasses import asdict
import logging
import socket
import time
from urllib.parse import urlsplit

from httpx import ConnectError, HTTPStatusError, RemoteProtocolError, TimeoutException

from .adapters.hn import hn_algolia, local_stories
from .adapters.models import enrich_hf
from .adapters.registry import adapters
from .adapters.rss import parse_feed
from .events import Candidate

logger = logging.getLogger(__name__)


class RequestTrace:
    """HTTPX emits headers.complete after the whole header, an upper bound on TTFB."""

    def __init__(self, host):
        self.started = self.phase_start = time.monotonic()
        self.stage = "connection"
        self.data = {"host": host, "target_ip": None}

    def __call__(self, event, info):
        now = time.monotonic()
        action, _, state = event.rpartition(".")
        action = action.rsplit(".", 1)[-1]
        phase = {"connect_tcp": "tcp", "start_tls": "tls", "receive_response_headers": "headers",
                 "receive_response_body": "download"}.get(action)
        if not phase:
            return
        if state == "started":
            self.stage = phase
            self.phase_start = now
            if phase == "tcp":
                self.data.update(host=info["host"], target_ip=None)
        elif state in ("complete", "failed"):
            self.data[phase + "_ms"] = round((now - self.phase_start) * 1000)
            if state == "complete":
                self.stage = "http"
                if phase == "tcp":
                    self.peer(info["return_value"])
                elif phase == "headers":
                    self.data["time_to_headers_ms"] = round((now - self.started) * 1000)

    def peer(self, stream):
        try:
            address = stream.get_extra_info("server_addr") if stream else None
            if address:
                self.data["target_ip"] = address[0]
        except OSError:
            pass


class Sources:
    def __init__(self, client, settings, clock, sleep, start: int, stop: int):
        self.client = client
        self.settings = settings
        self.clock = clock
        self.sleep = sleep
        self.start = start
        self.stop = stop
        self.checkpoints = None
        self.metrics = {}
        self.candidates: list[Candidate] = []
        self.ok = 0
        self.failed: dict[str, str] = {}
        self.http_errors: dict[str, int] = {}
        self.current_source = None
        self.requests = []
        self.failure_stages = {}
        self.deepmind_failures: list[dict] = []
        self.candidate_counts: dict[str, int] = {}
        self.skipped: dict[str, str] = {}
        self.github_requests = 0
        self.hf_requests = 0
        self.hf_throttled = False
        self.hf_details: dict[str, dict] = {}

    def get(self, url, *, attempt=1, **kwargs):
        trace = RequestTrace(urlsplit(url).hostname)
        data = trace.data
        data.update(source=self.current_source or data["host"], attempt=attempt)
        try:
            response = self.client.get(url, extensions={"trace": trace}, **kwargs)
            trace.peer(response.extensions.get("network_stream"))
            data["status"] = response.status_code
            trace.stage = "http"
            response.raise_for_status()
            return response
        except Exception as exc:
            data.update(stage=trace.stage, error=type(exc).__name__)
            self.failure_stages[data["source"]] = trace.stage
            if data["source"] == "deepmind" and isinstance(exc, (ConnectError, TimeoutException, RemoteProtocolError)):
                details = {key: data[key] for key in ("attempt", "stage", "host", "target_ip", "error")}
                if trace.stage == "tcp" and not data["target_ip"]:
                    try:
                        details["dns_addresses"] = sorted({
                            address[4][0] for address in socket.getaddrinfo(data["host"], 443, type=socket.SOCK_STREAM)
                        })
                    except OSError:
                        details["dns_addresses"] = []
                self.deepmind_failures.append(details)
            raise
        finally:
            data["total_ms"] = round((time.monotonic() - trace.started) * 1000)
            self.requests.append(data)
            logger.log(logging.WARNING if "error" in data else logging.INFO, "Digest HTTP %s", data)

    def record_failure(self, name: str, exc: Exception) -> None:
        self.failed[name] = type(exc).__name__
        if isinstance(exc, HTTPStatusError):
            self.http_errors[name] = exc.response.status_code

    def in_range(self, stamp):
        return stamp is not None and self.start <= stamp < self.stop + 86400

    hn_algolia = hn_algolia

    def fetch(self, name, load):
        started = time.monotonic()
        before = len(self.requests)
        cached = self.checkpoints.get(name) if self.checkpoints else None
        self.current_source = name
        try:
            try:
                batch = [Candidate(**item) for item in cached] if cached is not None else load()
            except Exception as exc:
                self.record_failure(name, exc)
                return
            seen = int(self.clock())
            for item in batch:
                item.first_seen_at = item.first_seen_at or seen
            if self.checkpoints and cached is None and name not in self.skipped:
                self.checkpoints.save(name, [asdict(item) for item in batch])
            self.candidates.extend(batch)
            self.candidate_counts[name] = len(batch)
            self.ok += 1
        finally:
            self.current_source = None
            self.metrics[name] = {
                "status": "failed" if name in self.failed else "cached" if cached is not None else "ok",
                "ms": round((time.monotonic() - started) * 1000),
                "requests": len(self.requests) - before,
                "count": self.candidate_counts.get(name, 0),
                "stage": self.failure_stages.get(name, "") if name in self.failed else "",
            }

    def collect(self, session):
        self.fetch("local:hn_story", lambda: local_stories(session, self.start, self.stop + 86400))
        session.rollback()
        for name, load in adapters(self):
            self.fetch(name, load)
        enrich_hf(self)
        for name in self.skipped:
            self.metrics.setdefault(name, {"status": "skipped"})
        details = [r for r in self.requests if r["source"].startswith("hf-detail:")]
        if details:
            # Collapse model identifiers before exposing public metrics.
            failed = any(name.startswith("hf-detail:") for name in self.failed)
            self.metrics["hf-details"] = {
                "status": "failed" if failed else "ok", "ms": sum(r["total_ms"] for r in details),
                "requests": len(details), "count": 0,
            }
