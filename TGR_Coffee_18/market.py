
"""Coffee Insight - Safe Market REST API Client.

Features:
- Bearer token authentication
- Safe GET retries
- No automatic POST retries
- HTTP 429 handling
- Readable API errors
- Compatible with existing main.py

Competition safety:
POST requests are attempted only once.
If a response is lost, the caller must check
server state before deciding what to do next.
"""

import math
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import httpx


class MarketError(Exception):
    """Market API error with useful details."""

    def __init__(self, status: int, body: dict):
        err = (
            body.get("error", {})
            if isinstance(body, dict)
            else {}
        )

        if not isinstance(err, dict):
            err = {}

        self.status = status
        self.code = err.get(
            "code",
            f"HTTP_{status}"
        )

        self.message = err.get(
            "message",
            str(body)
        )

        self.hint = err.get("hint")
        self.allowed = err.get("allowed")

        message = (
            f"{self.code}: {self.message}"
        )

        if self.hint:
            message += (
                f" (hint: {self.hint})"
            )

        super().__init__(message)


class Market:
    def __init__(
        self,
        base_url: str,
        key: str,
        timeout: float = 10.0,
    ):
        if not base_url:
            raise ValueError(
                "MARKET_URL is required"
            )

        if not key:
            raise ValueError(
                "TEAM_KEY is required"
            )

        if not key.isascii():
            raise ValueError(
                "TEAM_KEY must contain ASCII "
                "characters only"
            )

        self.http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {key}",
                "User-Agent": (
                    "coffee-insight-agent/1.0"
                ),
                "Accept": "application/json",
            },
        )

    # =====================================================
    # HELPERS
    # =====================================================

    @staticmethod
    def _retry_after(response, fallback):
        value = response.headers.get(
            "Retry-After"
        )

        if not value:
            return fallback

        try:
            seconds = float(value)

            if math.isfinite(seconds):
                return max(0.0, seconds)

        except (TypeError, ValueError):
            pass

        try:
            retry_date = parsedate_to_datetime(
                value
            )

            if retry_date.tzinfo is None:
                retry_date = retry_date.replace(
                    tzinfo=timezone.utc
                )

            seconds = (
                retry_date
                - datetime.now(timezone.utc)
            ).total_seconds()

            return max(0.0, seconds)

        except (TypeError, ValueError, OverflowError):
            return fallback

    @staticmethod
    def _response_body(response):
        if not response.content:
            return {}

        try:
            return response.json()

        except ValueError:
            return {
                "error": {
                    "code": (
                        f"HTTP_{response.status_code}"
                    ),
                    "message": (
                        "Server returned non-JSON "
                        "response"
                    ),
                }
            }

    # =====================================================
    # HTTP REQUEST
    # =====================================================

    def call(
        self,
        method: str,
        path: str,
        json=None,
        params=None,
        tries: int = 4,
    ):
        method = method.upper()

        # GET is read-only and can safely retry.
        # POST may create or replace market actions.
        if method == "GET":
            attempts = max(1, int(tries))
        else:
            attempts = 1

        response = None

        for attempt in range(attempts):
            try:
                response = self.http.request(
                    method,
                    path,
                    json=json,
                    params=params,
                )

            except httpx.TransportError:
                if attempt >= attempts - 1:
                    raise

                time.sleep(
                    min(3.0, 1.0 + attempt)
                )
                continue

            retryable = (
                response.status_code == 429
                or response.status_code >= 500
            )

            if (
                method == "GET"
                and retryable
                and attempt < attempts - 1
            ):
                wait = self._retry_after(
                    response,
                    1.0 + attempt,
                )

                time.sleep(
                    min(wait, 10.0)
                )
                continue

            break

        if response is None:
            raise RuntimeError(
                "Market request produced no response"
            )

        body = self._response_body(response)

        if response.status_code >= 400:
            if response.status_code == 429:
                wait = self._retry_after(
                    response,
                    2.0,
                )

                if isinstance(body, dict):
                    err = body.get("error")

                    if isinstance(err, dict):
                        err = dict(err)
                    else:
                        err = {}

                    err.setdefault(
                        "code",
                        "RATE_LIMITED",
                    )

                    err["hint"] = (
                        f"Retry after approximately "
                        f"{wait:.1f} seconds"
                    )

                    body["error"] = err

            raise MarketError(
                response.status_code,
                body,
            )

        return body

    # =====================================================
    # MARKET ENDPOINTS
    # =====================================================

    def state(self) -> dict:
        """Read current market state."""
        return self.call(
            "GET",
            "/v1/state",
        )

    def calendar(self) -> dict:
        """Read market rules and calendar."""
        return self.call(
            "GET",
            "/v1/calendar",
        )

    def appraise(
        self,
        items: list[dict],
    ) -> dict:
        """Submit appraisal once.

        Automatic retries are disabled.
        """
        return self.call(
            "POST",
            "/v1/appraisals",
            json={
                "items": items
            },
            tries=1,
        )

    def offer_batch(
        self,
        offers: list[dict],
        replace_existing: bool = True,
    ) -> dict:
        """Submit an offer batch once.

        replace_existing is preserved for
        compatibility with the starter API.

        The main agent should prevent
        multiple submissions per round.
        """
        return self.call(
            "POST",
            "/v1/offers:batch",
            json={
                "offers": offers,
                "replace_existing": replace_existing,
            },
            tries=1,
        )

    def offer(
        self,
        o: dict,
    ) -> dict:
        """Submit one offer.

        Included for compatibility.
        Not used by the safe main.py.
        """
        return self.call(
            "POST",
            "/v1/offers",
            json=o,
            tries=1,
        )

    def close(self):
        """Release the HTTP connection pool."""
        self.http.close()
