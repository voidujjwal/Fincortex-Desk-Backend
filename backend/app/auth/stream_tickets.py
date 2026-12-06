"""Short-lived, single-use tickets for streaming endpoints.

Browsers cannot attach an Authorization header to EventSource or WebSocket
requests, and putting the Supabase JWT in the URL would leak it into access
logs. Instead the client trades its bearer token for a random ticket bound to
one job and one user, then opens the stream with ?ticket=.

Tickets live in process memory, so they assume a single worker process.
"""

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

TICKET_TTL_SECONDS = 60


@dataclass(frozen=True)
class _Ticket:
    job_id: str
    user_id: str
    expires_at: float


_tickets: dict[str, _Ticket] = {}
_lock = threading.Lock()


def _purge(now: float) -> None:
    for key in [k for k, t in _tickets.items() if t.expires_at <= now]:
        del _tickets[key]


def issue_ticket(job_id: str, user_id: str) -> str:
    now = time.monotonic()
    ticket = secrets.token_urlsafe(32)
    with _lock:
        _purge(now)
        _tickets[ticket] = _Ticket(job_id, user_id, now + TICKET_TTL_SECONDS)
    return ticket


def redeem_ticket(ticket: Optional[str], job_id: str) -> Optional[str]:
    """Consume a ticket. Returns its user id if it is valid for this job."""
    if not ticket:
        return None
    now = time.monotonic()
    with _lock:
        _purge(now)
        found = _tickets.pop(ticket, None)
    if found is None or found.job_id != job_id:
        return None
    return found.user_id
