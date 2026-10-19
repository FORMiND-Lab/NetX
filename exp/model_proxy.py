"""Budget/usage observer for the configured Codex Responses transport.

Codex supplies its real session headers. Credentials stay in this process and
are never placed in the model's filesystem or experiment logs.
"""

from __future__ import annotations

import codecs
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import tomllib

import httpx


class BudgetProxy:
    def __init__(self, output: Path, calls: int = 32, output_tokens: int | None = 65536, retries: int = 0,
                 trust_env: bool = True):
        config = tomllib.loads(
            (
                Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
                / "config.toml"
            ).read_text()
        )
        self.provider = config["model_providers"][config["model_provider"]]
        if self.provider.get("wire_api") != "responses":
            raise ValueError("configured provider is not a Responses endpoint")
        self.endpoint = self.provider["base_url"].rstrip("/") + "/responses"
        self.output = output
        self.call_limit, self.token_limit = calls, output_tokens
        self.retry_limit = retries
        self.trust_env = trust_env
        self.calls, self.output_tokens, self.input_tokens = 0, 0, 0
        self.completed = 0
        self.clients = set()
        self.complete_usage = True
        self.service_healthy = True
        self.service_errors = 0
        self.retry_after_seconds = 0
        self.cancel_reason = None
        self.stop = threading.Event()
        self.cancelled = threading.Event()
        self.deadline_reached = threading.Event()
        self.stop_reason: str | None = None
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        # server_close must join request handlers: they write terminal usage
        # and cancellation evidence before the episode reads service health.
        self.server.daemon_threads = False
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def _auth_headers(self) -> dict:
        headers = dict(self.provider.get("http_headers", {}))
        for name, variable in self.provider.get("env_http_headers", {}).items():
            headers[name] = os.environ[variable]
        if auth := self.provider.get("auth"):
            result = subprocess.run(
                [auth["command"], *auth.get("args", [])],
                capture_output=True,
                text=True,
                timeout=auth.get("timeout_ms", 10000) / 1000,
            )
            if result.returncode or not result.stdout.strip():
                raise RuntimeError("configured credential helper failed")
            token = result.stdout.strip()
            headers["Authorization"] = (
                token if token.startswith("Bearer ") else "Bearer " + token
            )
        elif variable := self.provider.get("env_key"):
            headers["Authorization"] = "Bearer " + os.environ[variable]
        return headers

    def _record(self, row: dict) -> None:
        with self.lock:
            self.completed += 1
            deadline_interruption = ((self.deadline_reached.is_set() or self.cancel_reason=='answer_ready') and self.cancelled.is_set()
                                     and row.get('http_status') in (None, 200) and not row.get('upstream_errors')
                                     and not row.get('stream_error'))
            if not row.get('usage') and deadline_interruption:
                row['host_cancel_reason'] = 'recovery_timeout' if self.deadline_reached.is_set() else 'answer_ready'
                row['interrupted_at_recovery_deadline'] = self.deadline_reached.is_set()
            if (row.get('upstream_errors') or row.get('stream_error') or (row.get('http_status') != 200 and not deadline_interruption)
                    or (not row.get('usage') and not deadline_interruption)
                    or (row.get('error') and not deadline_interruption)):
                self.service_healthy = False
                self.service_errors += 1
            if row.get("retried"):
                # A rejected attempt has no terminal token accounting. A later
                # successful response does not make that missing usage zero.
                self.complete_usage = False
            usage = row.get("usage")
            if (
                usage
                and isinstance(usage.get("input_tokens"), int)
                and isinstance(usage.get("output_tokens"), int)
            ):
                self.input_tokens += usage["input_tokens"]
                self.output_tokens += usage["output_tokens"]
            else:
                self.complete_usage = False
                if not self.cancelled.is_set() and not self.stop.is_set():
                    # Without terminal usage, the remaining token allowance is
                    # unknown. Preserve that gap and refuse further requests.
                    row["error"] = "MissingUsage"
                    self.stop_reason = "transport_error"
                    self.stop.set()
            with self.output.open("a") as stream:
                stream.write(json.dumps(row) + "\n")
            # Let the last permitted response's tool calls finish. The next
            # model request is refused below; wall time still bounds tool work.

    def _handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if self.path.rstrip("/") != "/v1/responses":
                    self.send_error(404)
                    return
                with owner.lock:
                    if owner.stop.is_set():
                        self.send_error(503, "experiment transport stopped")
                        return
                    if (
                        owner.calls >= owner.call_limit
                        or (owner.token_limit is not None and owner.output_tokens >= owner.token_limit)
                    ):
                        owner.stop_reason = (
                            "output_token_budget"
                            if owner.token_limit is not None and owner.output_tokens >= owner.token_limit
                            else "model_call_budget"
                        )
                        owner.stop.set()
                        self.send_error(429, "experiment budget exhausted")
                        return
                    owner.calls += 1
                    number = owner.calls
                    remaining = None if owner.token_limit is None else owner.token_limit - owner.output_tokens
                start = time.monotonic()
                row = {"call": number, "usage": None}
                sent_headers = False
                try:
                    payload = json.loads(
                        self.rfile.read(int(self.headers["Content-Length"]))
                    )
                    if remaining is not None:
                        payload["max_output_tokens"] = min(
                            payload.get("max_output_tokens", remaining), remaining
                        )
                    headers = {
                        k: v
                        for k, v in self.headers.items()
                        if k.lower()
                        not in {"host", "content-length", "connection", "authorization"}
                    }
                    auth_headers = owner._auth_headers()
                    headers.update(auth_headers)
                    with httpx.Client(timeout=httpx.Timeout(180, connect=20), trust_env=owner.trust_env) as client:
                        owner.clients.add(client)
                        for attempt in range(owner.retry_limit + 1):
                            with client.stream("POST", owner.endpoint, headers=headers, json=payload) as response:
                                row["http_status"] = response.status_code
                                row["upstream_attempts"] = attempt + 1
                                retry_after = response.headers.get("retry-after")
                                if retry_after:
                                    row["retry_after"] = retry_after
                                error_body = None
                                if response.status_code != 200:
                                    error_body = response.read().decode("utf-8", errors="replace")
                                    for value in auth_headers.values():
                                        for secret in (value, value.removeprefix("Bearer ")):
                                            if secret:
                                                error_body = error_body.replace(secret, "[redacted]")
                                    error_body = error_body[:4096]
                                    failure = {"http_status": response.status_code, "body": error_body,
                                               "elapsed_seconds": time.monotonic() - start,
                                               "headers": {k: v for k, v in response.headers.items()
                                                           if k in {"server", "content-type", "via", "x-request-id"}}}
                                    if retry_after:
                                        failure["retry_after"] = retry_after
                                    row.setdefault("upstream_errors", []).append(failure)
                                    delay = 2 ** attempt
                                    if retry_after:
                                        try:
                                            delay = max(delay, float(retry_after))
                                        except ValueError:
                                            try:
                                                delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - time.time())
                                            except (TypeError, ValueError, OverflowError):
                                                delay = float("inf")
                                    owner.retry_after_seconds = (1800 if delay==float('inf') else delay) if retry_after else 0
                                    # Retry only rejected HTTP requests, before
                                    # any model output reaches the CLI. Never
                                    # replay a partially delivered SSE stream.
                                    if response.status_code in {502, 503, 504} and attempt < owner.retry_limit and delay <= 30:
                                        failure["retry_delay_seconds"] = delay
                                        row["retried"] = True
                                        if owner.cancelled.wait(delay):
                                            raise RuntimeError("cancelled during retry backoff")
                                        continue
                                self.send_response(response.status_code)
                                self.send_header("Content-Type", response.headers.get("content-type", "application/json"))
                                self.send_header("Connection", "close")
                                self.end_headers()
                                sent_headers = True
                                if error_body is not None:
                                    self.wfile.write(error_body.encode())
                                    owner.stop_reason = f"provider_http_{response.status_code}"
                                    owner.stop.set()
                                    break
                                decoder = codecs.getincrementaldecoder("utf-8")()
                                pending = ""
                                prefix = ""
                                for data in response.iter_bytes():
                                    decoded = decoder.decode(data)
                                    prefix = (prefix + decoded)[:4096]
                                    pending += decoded
                                    while "\n" in pending:
                                        line, pending = pending.split("\n", 1)
                                        if line.startswith("data:"):
                                            try:
                                                event = json.loads(line[5:].strip())
                                            except ValueError:
                                                continue
                                            kind = event.get("type", "untyped")
                                            kinds = row.setdefault("stream_events", [])
                                            if kind not in kinds and len(kinds) < 32:
                                                kinds.append(kind)
                                            if kind in {"error", "response.failed"} or event.get("error"):
                                                failure = event.get("error") or event.get("response", {}).get("error") or event
                                                detail = json.dumps(failure)
                                                for value in auth_headers.values():
                                                    for secret in (value, value.removeprefix("Bearer ")):
                                                        if secret:
                                                            detail = detail.replace(secret, "[redacted]")
                                                row["stream_error"] = detail[:4096]
                                                code = failure.get('code') if isinstance(failure,dict) else None
                                                owner.stop_reason = 'provider_rate_limit' if code=='rate_limit_exceeded' else 'provider_stream_error'
                                                owner.stop.set()
                                            if event.get("type") in ("response.completed", "response.incomplete"):
                                                result = event["response"]
                                                row.update(usage=result.get("usage"), model=result.get("model"), status=result.get("status"))
                                    self.wfile.write(data)
                                    self.wfile.flush()
                                if not row.get("stream_events"):
                                    # Preserve plain JSON protocol failures without logging model text.
                                    try:
                                        body = json.loads(prefix)
                                        detail = json.dumps(body.get("error")) if body.get("error") else None
                                        if detail:
                                            for value in auth_headers.values():
                                                for secret in (value, value.removeprefix("Bearer ")):
                                                    if secret:
                                                        detail = detail.replace(secret, "[redacted]")
                                            row["stream_error"] = detail[:4096]
                                    except ValueError:
                                        pass
                                break
                        owner.clients.discard(client)
                except Exception as exc:
                    row["error"] = type(exc).__name__
                    if not owner.cancelled.is_set():
                        owner.stop_reason = "transport_error"
                        owner.stop.set()
                        if not sent_headers:
                            try:
                                self.send_error(502, "experiment transport failed")
                            except OSError:
                                pass  # The caller may have disconnected already.
                finally:
                    row["seconds"] = time.monotonic() - start
                    owner._record(row)
                    self.close_connection = True

        return Handler

    def close(self) -> None:
        self.cancelled.set()
        for client in list(self.clients):
            client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def usage(self) -> dict:
        return {
            "model_calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "usage_complete": self.complete_usage and self.completed == self.calls,
            "service_healthy": self.service_healthy and self.completed == self.calls,
            "service_errors": self.service_errors,
            "stop_reason": self.stop_reason,
            "retry_after_seconds": self.retry_after_seconds,
        }
