from typing import Optional

from pydantic import BaseModel


class UsageResponse(BaseModel):
    used_today: int
    # None on plans without a daily limit.
    remaining: Optional[int] = None
    daily_limit: Optional[int] = None
