"""SendLetter: send real, physical letters by post.

Written by hand rather than generated, for the same reason as the Node client:
the API is seven operations, and a generated client for seven operations is a
directory of ``DefaultApi`` classes nobody enjoys reading. This is one module,
it needs nothing but ``requests``, and it carries the piece an integrator
actually needs and a generator never emits: a webhook verifier.

Python is where the accounting and ERP scripting lives, which is where letters
get sent from: a dunning run over an open-invoice report is a for-loop.
"""

from __future__ import annotations

import calendar
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Iterator, Literal, Optional
from urllib.parse import quote

import requests

__version__ = "1.2.0"
__all__ = [
    "SendLetter",
    "SendLetterError",
    "verify_webhook",
    "DEFAULT_BASE_URL",
    "__version__",
]

DEFAULT_BASE_URL = "https://onlinebriefversturen.nl"

Product = Literal["standard", "priority", "registered"]


class SendLetterError(Exception):
    """Anything the API refused.

    ``code`` is the machine readable half and the thing to branch on. Two are
    worth handling by name: ``insufficient_balance`` carries a ``top_up_url``
    you can put in front of the customer, and ``rate_limited`` carries the
    seconds to wait.
    """

    def __init__(
        self,
        code: str,
        message: str,
        status: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}

    @property
    def is_retryable(self) -> bool:
        return self.status == 429 or self.status >= 500

    @property
    def retry_after(self) -> Optional[int]:
        value = self.details.get("windowSeconds")
        return value if isinstance(value, int) else None

    @property
    def top_up_url(self) -> Optional[str]:
        value = self.details.get("topUpUrl")
        return value if isinstance(value, str) else None

    def __repr__(self) -> str:  # pragma: no cover - debugging convenience
        return f"SendLetterError({self.code!r}, status={self.status})"


@dataclass
class Address:
    """A postal address.

    ``number`` is separate from ``street`` on purpose: France prints it first,
    the Netherlands last, and joining them here would make that undecidable.
    """

    name: str
    street: str
    number: str
    postal_code: str
    city: str
    country: str
    company: str = ""
    addition: str = ""
    province: str = ""

    def to_json(self) -> dict[str, str]:
        out = {
            "name": self.name,
            "street": self.street,
            "number": self.number,
            "postalCode": self.postal_code,
            "city": self.city,
            "country": self.country,
        }
        if self.company:
            out["company"] = self.company
        if self.addition:
            out["addition"] = self.addition
        if self.province:
            out["province"] = self.province
        return out


class SendLetter:
    """Client for the SendLetter business API."""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        if not api_key:
            raise ValueError("An API key is required")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session or requests.Session()

    @property
    def is_test_mode(self) -> bool:
        """True when this key posts nothing and charges nothing."""
        return self.api_key.startswith(("sk_test_", "obv_test_"))

    # -- letters ---------------------------------------------------------

    def send(
        self,
        *,
        sender: Address | dict[str, Any],
        recipient: Address | dict[str, Any],
        text: Optional[str] = None,
        file_base64: Optional[str] = None,
        file_url: Optional[str] = None,
        subject: Optional[str] = None,
        product: Product = "standard",
        colour: bool = False,
        duplex: bool = True,
        locale: str = "nl",
        organization_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        expected_total_cents: Optional[int] = None,
    ) -> dict[str, Any]:
        """Post a letter.

        Give the content exactly one way. Sending two is refused by the API
        rather than guessed at, because posting the wrong document cannot be
        undone.

        Pass ``idempotency_key`` on anything that might be retried. A repeat
        with the same key returns the original letter instead of a second
        envelope, which is what makes a retry after a timeout safe.

        ``organization_id`` bills the letter to an organisation instead of this
        key's own wallet. Leave it out for a personal letter, which is what
        every call without it has always meant. Naming an organisation this
        account may not spend is refused with 403 rather than charged to you:
        the letter would already be delivered by the time a wrong charge showed
        up on a statement.
        """
        body = self._letter_body(sender=sender, recipient=recipient, text=text,
            file_base64=file_base64, file_url=file_url, subject=subject,
            product=product, colour=colour, duplex=duplex, locale=locale,
            organization_id=organization_id, idempotency_key=idempotency_key)
        if expected_total_cents is not None:
            if type(expected_total_cents) is not int or expected_total_cents < 0:
                raise ValueError("expected_total_cents must be a nonnegative integer")
            body["expectedTotalCents"] = expected_total_cents
        return self._request("POST", "/api/v1/letters", body)

    def prepare(self, *, idempotency_key: str, **kwargs: Any) -> dict[str, Any]:
        """Render and price without charging or posting.

        Accepts the same letter fields as send(), except expected_total_cents.
        Review the PDF and totalCents, then send the same input and key with
        expected_total_cents set to the approved price.
        """
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("Preparation requires a stable idempotency_key")
        body = self._letter_body(idempotency_key=idempotency_key, **kwargs)
        return self._request("POST", "/api/v1/letters/prepare", body)

    @staticmethod
    def _letter_body(*, sender: Address | dict[str, Any],
        recipient: Address | dict[str, Any], text: Optional[str] = None,
        file_base64: Optional[str] = None, file_url: Optional[str] = None,
        subject: Optional[str] = None, product: Product = "standard",
        colour: bool = False, duplex: bool = True, locale: str = "nl",
        organization_id: Optional[str] = None,
        idempotency_key: Optional[str] = None) -> dict[str, Any]:
        given = [v for v in (text, file_base64, file_url) if v]
        if len(given) != 1:
            raise ValueError("Provide exactly one of text, file_base64 or file_url")

        body: dict[str, Any] = {
            "sender": _address(sender),
            "recipient": _address(recipient),
            "product": product,
            "colour": colour,
            "duplex": duplex,
            "locale": locale,
        }
        if text:
            body["text"] = text
        if file_base64:
            body["file"] = {"contentBase64": file_base64}
        if file_url:
            body["fileUrl"] = file_url
        if subject:
            body["subject"] = subject
        if organization_id:
            body["organizationId"] = organization_id
        if idempotency_key:
            body["idempotencyKey"] = idempotency_key

        return body

    def get(self, letter_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/letters/{letter_id}")

    def list(
        self,
        *,
        limit: int = 25,
        status: Optional[str] = None,
        before: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if before:
            params["before"] = before
        if mode:
            params["mode"] = mode
        return self._request("GET", "/api/v1/letters", params=params)

    def all(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        """Every letter, page by page, so the caller never holds a cursor."""
        before = None
        while True:
            page = self.list(before=before, **kwargs)
            for letter in page.get("data", []):
                yield letter
            before = page.get("nextCursor")
            if not before:
                return

    def cancel(self, letter_id: str, reason: Optional[str] = None) -> dict[str, Any]:
        body = {"reason": reason} if reason else {}
        return self._request("POST", f"/api/v1/letters/{letter_id}/cancel", body)

    def download(self, letter_id: str, proof: bool = False) -> bytes:
        """The letter as printed, or its proof of posting."""
        response = self._raw(
            "GET",
            f"/api/v1/letters/{letter_id}/pdf",
            params={"proof": "1"} if proof else None,
        )
        if not response.ok:
            raise _to_error(response)
        return response.content

    # -- financial documents -------------------------------------------

    def list_invoices(
        self,
        *,
        limit: int = 25,
        before: Optional[str] = None,
    ) -> dict[str, Any]:
        """List real invoices. Test letters never consume a number."""
        params: dict[str, Any] = {"limit": limit}
        if before:
            params["before"] = before
        return self._request("GET", "/api/v1/invoices", params=params)

    def all_invoices(self, *, limit: int = 25) -> Iterator[dict[str, Any]]:
        """Every invoice, page by page, without exposing cursor handling."""
        before = None
        while True:
            page = self.list_invoices(limit=limit, before=before)
            yield from page.get("data", [])
            before = page.get("nextCursor")
            if not before:
                return

    def download_invoice(self, invoice_id: str) -> bytes:
        return self._download_financial(f"/api/v1/invoices/{quote(invoice_id, safe='')}/pdf")

    def download_credit_note(self, credit_note_id: str) -> bytes:
        return self._download_financial(
            f"/api/v1/credit-notes/{quote(credit_note_id, safe='')}/pdf"
        )

    # -- checks ----------------------------------------------------------

    def validate_address(self, address: Address | dict[str, Any]) -> dict[str, Any]:
        """Check an address without sending to it.

        Answers rather than raises when the address is wrong: read ``valid``.
        A bad address is the successful outcome of asking, and raising would
        make a workflow retry a permanent condition forever.
        """
        return self._request("POST", "/api/v1/addresses/validate", {"address": _address(address)})

    def quote(
        self,
        *,
        destination: str,
        pages: int = 1,
        product: Product = "standard",
        colour: bool = False,
        duplex: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/quote",
            {
                "destination": destination,
                "pages": pages,
                "product": product,
                "colour": colour,
                "duplex": duplex,
            },
        )

    # -- plumbing --------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        response = self._raw(method, path, body=body, params=params)
        if not response.ok:
            raise _to_error(response)
        return response.json()

    def _download_financial(self, path: str) -> bytes:
        response = self._raw("GET", path)
        if not response.ok:
            raise _to_error(response)
        return response.content

    def _raw(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> requests.Response:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": f"sendletter-python/{__version__}",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        return self._session.request(
            method,
            f"{self.base_url}{path}",
            headers=headers,
            data=json.dumps(body) if body is not None else None,
            params=params,
            timeout=self.timeout,
        )


def _address(value: Address | dict[str, Any]) -> dict[str, Any]:
    return value.to_json() if isinstance(value, Address) else value


def _to_error(response: requests.Response) -> SendLetterError:
    code = "http_error"
    message = f"Request failed with {response.status_code}"
    details: dict[str, Any] = {}
    try:
        payload = response.json().get("error") or {}
        code = payload.get("code", code)
        message = payload.get("message", message)
        details = payload.get("details") or {}
    except ValueError:
        # A proxy's HTML error page is not JSON, and the status is the story.
        pass
    return SendLetterError(code, message, response.status_code, details)


def verify_webhook(
    raw_body: str | bytes,
    signature: Optional[str],
    secret: str,
    tolerance_seconds: int = 300,
) -> dict[str, Any]:
    """Verify a callback really came from us, and return the event.

    The most valuable function in this package, because it is the step every
    integrator has to implement and the one most often got wrong: comparing
    with ``==`` leaks timing, parsing the body before verifying means verifying
    something other than what arrived, and skipping it means anyone who learns
    the URL can tell your system a letter was delivered.

    Pass the raw request body exactly as received, not a re-serialised dict:
    the signature covers those bytes and ``json.dumps`` does not promise to
    reproduce them.

    Deduplicate on the returned ``id``. Delivery is at-least-once, so the same
    event can arrive twice after a timeout on your side.
    """
    if not signature:
        raise SendLetterError("invalid_signature", "No signature header", 400)

    body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise SendLetterError("invalid_signature", "Signature does not match", 400)

    try:
        event = json.loads(body)
    except ValueError as exc:
        raise SendLetterError("invalid_request", "Body is not JSON", 400) from exc

    if tolerance_seconds > 0:
        sent_at = event.get("sentAt", "")
        try:
            # timegm, not mktime: sentAt is UTC, and mktime would read it as
            # local time. Correcting that with time.timezone is wrong half the
            # year, because mktime switches to altzone under DST -- an hour of
            # skew that would reject every callback all summer and none of it
            # in winter.
            stamp = calendar.timegm(time.strptime(sent_at[:19], "%Y-%m-%dT%H:%M:%S"))
            age = abs(time.time() - stamp)
        except (ValueError, TypeError) as exc:
            raise SendLetterError("invalid_signature", "Event has no usable timestamp", 400) from exc
        if age > tolerance_seconds:
            raise SendLetterError(
                "invalid_signature", "Event is outside the accepted window", 400
            )

    return event
