"""Bounded process-local login reservations for the single-process PoC."""

import threading
import time
from collections import OrderedDict, deque

from bond_agent.errors import AppError


class LoginBudget:
    MAINTENANCE_SECONDS = 30
    ACCOUNT_LIMIT = 10
    ACCOUNT_SECONDS = 600
    CLIENT_LIMIT = 30
    SHARED_SECONDS = 60
    GLOBAL_LIMIT = 90
    MAX_ACCOUNTS = 1024
    MAX_CLIENTS = 128

    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.accounts = OrderedDict()
        self.clients = OrderedDict()
        self.global_attempts = deque()
        self.lock = threading.Lock()

    def _prune(self, entries, seconds, now):
        for key in list(entries):
            bucket = entries[key]
            while bucket and bucket[0] <= now - seconds:
                bucket.popleft()
            if not bucket:
                del entries[key]

    def reserve(self, client, account):
        with self.lock:
            now = self.clock()
            self._prune(self.accounts, self.ACCOUNT_SECONDS, now)
            self._prune(self.clients, self.SHARED_SECONDS, now)
            while (
                self.global_attempts
                and self.global_attempts[0] <= now - self.SHARED_SECONDS
            ):
                self.global_attempts.popleft()
            limits = [
                (self.global_attempts, self.GLOBAL_LIMIT, self.SHARED_SECONDS),
                (
                    self.clients.get(client, deque()),
                    self.CLIENT_LIMIT,
                    self.SHARED_SECONDS,
                ),
            ]
            for bucket, limit, seconds in limits:
                if len(bucket) >= limit:
                    raise AppError(
                        "RATE_LIMITED",
                        "登入嘗試過多，請稍後再試。",
                        429,
                        {
                            "retry_after_seconds": max(
                                1, int(bucket[0] + seconds - now) + 1
                            )
                        },
                    )
            self.global_attempts.append(now)
            if client not in self.clients:
                if len(self.clients) >= self.MAX_CLIENTS:
                    self.clients.popitem(last=False)
                self.clients[client] = deque()
            self.clients[client].append(now)
            self.clients.move_to_end(client)
            bucket = self.accounts.get(account)
            if bucket is not None and len(bucket) >= self.ACCOUNT_LIMIT:
                raise AppError(
                    "RATE_LIMITED",
                    "登入嘗試過多，請稍後再試。",
                    429,
                    {
                        "retry_after_seconds": max(
                            1, int(bucket[0] + self.ACCOUNT_SECONDS - now) + 1
                        )
                    },
                )
            if bucket is None:
                if len(self.accounts) >= self.MAX_ACCOUNTS:
                    self.accounts.popitem(last=False)
                bucket = self.accounts[account] = deque()
            bucket.append(now)
            self.accounts.move_to_end(account)

    def expire(self):
        with self.lock:
            now = self.clock()
            self._prune(self.accounts, self.ACCOUNT_SECONDS, now)
            self._prune(self.clients, self.SHARED_SECONDS, now)
            while (
                self.global_attempts
                and self.global_attempts[0] <= now - self.SHARED_SECONDS
            ):
                self.global_attempts.popleft()

    def success(self, account):
        with self.lock:
            self.accounts.pop(account, None)
