"""
Rate limits for the sign-in and password-reset endpoints (brute force, credential stuffing, inbox flooding).

The counters live in the shared cache (settings.CACHES: a database table every app server sees, so the limits hold
with several servers and survive worker restarts). The client IP comes from nginx's X-Forwarded-For entry
(REST_FRAMEWORK NUM_PROXIES = 1), not from whatever the client puts in that header.

If the cache table is missing (python manage.py createcachetable not run yet) a limit is skipped rather than
breaking sign-in; the error is logged.
"""

import logging

from django.db import DatabaseError
from rest_framework.throttling import SimpleRateThrottle

logger = logging.getLogger(__name__)


class _SafeThrottle(SimpleRateThrottle):
    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except DatabaseError:
            logger.exception("Rate limit %s skipped: the cache table is missing (run createcachetable).", self.scope)
            return True


class _PerIP(_SafeThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class _PerEmail(_SafeThrottle):
    def get_cache_key(self, request, view):
        email = str(request.data.get("email") or "").strip().lower() if hasattr(request, "data") else ""
        if not email:
            return None  # nothing to count against; the per-IP limit still applies
        return self.cache_format % {"scope": self.scope, "ident": email}


class LoginIPThrottle(_PerIP):
    scope = "login_ip"


class LoginEmailThrottle(_PerEmail):
    scope = "login_email"


class ForgotPasswordIPThrottle(_PerIP):
    scope = "forgot_password"


class ForgotPasswordEmailThrottle(_PerEmail):
    scope = "forgot_password_email"
