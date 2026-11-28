import json
import hashlib
import logging
import re
import time
import base64
import secrets
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

import jwt
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import DisallowedHost
from django.utils import timezone

from config.url_utils import get_media_public_url
from .policies.transitions import ensure_stream_transition


logger = logging.getLogger(__name__)
LOCALHOST_HOSTNAMES = {"localhost", "127.0.0.1", "0.0.0.0", "testserver"}
INTERNAL_DOCKER_HOSTNAMES = {"livekit", "livekit-server", "backend", "redis", "postgres", "owncast", "media"}
NON_PUBLIC_HOSTNAMES = LOCALHOST_HOSTNAMES | INTERNAL_DOCKER_HOSTNAMES


class LiveKitConfigError(Exception):
    """Raised when LiveKit is requested without required credentials."""


class LiveKitEgressError(Exception):
    """Raised when starting/stopping egress fails."""


class LiveKitRoomServiceError(Exception):
    """Raised when LiveKit room service actions fail."""


class OwncastConfigError(Exception):
    """Raised when Owncast admin integration is requested without required settings."""


class OwncastAdminError(Exception):
    """Raised when Owncast admin API calls fail."""


class ParticipantCountSnapshot:
    def __init__(self, count=None, source="fallback"):
        self.count = count
        self.source = source


def is_livekit_configured():
    return bool(settings.LIVEKIT_URL and settings.LIVEKIT_API_KEY and settings.LIVEKIT_API_SECRET)


def _normalize_livekit_http_base_url(raw_url):
    parsed = urlparse(str(raw_url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme == "wss":
        scheme = "https"
    elif scheme == "ws":
        scheme = "http"
    elif scheme not in {"http", "https"}:
        scheme = "https"

    netloc = parsed.netloc or parsed.path
    return f"{scheme}://{netloc}".rstrip("/")


def _get_livekit_server_base_urls():
    raw_server_url = (getattr(settings, "LIVEKIT_SERVER_URL", "") or "").strip()
    raw_client_url = (getattr(settings, "LIVEKIT_URL", "") or "").strip()

    raw_candidates = [raw_server_url, raw_client_url]
    normalized_candidates = []
    for raw_url in raw_candidates:
        if not raw_url:
            continue
        normalized_url = _normalize_livekit_http_base_url(raw_url)
        if normalized_url and normalized_url not in normalized_candidates:
            normalized_candidates.append(normalized_url)

        host, port = _parse_url_host_and_port(raw_url)
        if host in NON_PUBLIC_HOSTNAMES:
            fallback_port = port.strip() if port else "7880"
            docker_internal_url = f"http://livekit:{fallback_port}"
            if docker_internal_url not in normalized_candidates:
                normalized_candidates.append(docker_internal_url)

    return normalized_candidates


def _resolve_request_host(request):
    if not request:
        return ""

    candidate_hosts = []
    forwarded_host = (request.META.get("HTTP_X_FORWARDED_HOST") or "").strip()
    if forwarded_host:
        candidate_hosts.append(forwarded_host.split(",")[0].strip())

    origin = (request.META.get("HTTP_ORIGIN") or "").strip()
    if origin:
        candidate_hosts.append(urlparse(origin).hostname or "")

    referer = (request.META.get("HTTP_REFERER") or "").strip()
    if referer:
        candidate_hosts.append(urlparse(referer).hostname or "")

    host_header = ""
    try:
        host_header = (request.get_host() or "").strip()
    except DisallowedHost:
        host_header = (request.META.get("HTTP_HOST") or "").strip()
    except Exception:
        host_header = ""
    if host_header:
        candidate_hosts.append(host_header)

    cleaned_hosts = [item.split(":", 1)[0].strip() for item in candidate_hosts if item]
    non_local_hosts = [item for item in cleaned_hosts if item not in LOCALHOST_HOSTNAMES]
    return non_local_hosts[0] if non_local_hosts else (cleaned_hosts[0] if cleaned_hosts else "")


def _trusted_request_frontend_origin(request):
    """Return the configured frontend origin that owns this trusted request."""
    if not request:
        return ""

    raw_origin = str(request.META.get("HTTP_ORIGIN") or "").strip()
    raw_referer = str(request.META.get("HTTP_REFERER") or "").strip()
    requested_origin = raw_origin
    if not requested_origin and raw_referer:
        parsed_referer = urlparse(raw_referer)
        if parsed_referer.scheme and parsed_referer.netloc:
            requested_origin = f"{parsed_referer.scheme}://{parsed_referer.netloc}"
    requested_origin = requested_origin.rstrip("/")
    if not requested_origin:
        return ""

    configured_origins = [
        *getattr(settings, "CORS_ALLOWED_ORIGINS", []),
        *getattr(settings, "CSRF_TRUSTED_ORIGINS", []),
    ]
    for value in configured_origins:
        candidate = str(value or "").strip().rstrip("/")
        if candidate and candidate.lower() == requested_origin.lower():
            return candidate
    return ""


def _parse_url_host_and_port(raw_url):
    raw_value = str(raw_url or "").strip()
    if not raw_value:
        return "", ""
    parsed = urlparse(raw_value)
    netloc = parsed.netloc or parsed.path
    if not netloc:
        return "", ""
    cleaned = netloc.rsplit("@", 1)[-1].strip()
    if cleaned.startswith("["):
        # IPv6 host format [::1]:7880
        if "]:" in cleaned:
            host, port = cleaned.split("]:", 1)
            return f"{host}]", port.strip()
        return cleaned, ""
    if ":" in cleaned:
        host, port = cleaned.split(":", 1)
        return host.strip(), port.strip()
    return cleaned, ""


def resolve_livekit_client_url(request=None):
    configured_public_url = (getattr(settings, "LIVEKIT_PUBLIC_URL", "") or "").strip()
    if configured_public_url:
        return configured_public_url

    configured_url = (settings.LIVEKIT_URL or "").strip()
    if not configured_url:
        return configured_url

    parsed = urlparse(configured_url)
    scheme = parsed.scheme.lower()
    if scheme in {"ws", "wss"}:
        ws_scheme = scheme
    elif scheme == "https":
        ws_scheme = "wss"
    else:
        ws_scheme = "ws"

    request_host = _resolve_request_host(request)

    netloc = parsed.netloc or parsed.path
    configured_host = netloc.split(":", 1)[0] if netloc else ""
    configured_port = netloc.split(":", 1)[1] if ":" in netloc else ""

    # If configured URL points to localhost, replace host with current request host.
    if request_host and configured_host in NON_PUBLIC_HOSTNAMES:
        host = request_host
    else:
        host = configured_host or request_host

    port = configured_port or "7880"
    if not host:
        return configured_url
    return f"{ws_scheme}://{host}:{port}"


def resolve_frontend_public_origin(request=None):
    request_origin = _trusted_request_frontend_origin(request)
    if request_origin:
        return request_origin

    configured_frontend_public_origin = (getattr(settings, "FRONTEND_PUBLIC_ORIGIN", "") or "").strip()
    if configured_frontend_public_origin:
        return configured_frontend_public_origin.rstrip("/")

    configured_frontend_url = (getattr(settings, "FRONTEND_URL", "") or "").strip()
    request_host = _resolve_request_host(request)

    parsed = urlparse(configured_frontend_url)
    scheme = parsed.scheme or ("https" if request and request.is_secure() else "http")
    netloc = parsed.netloc or parsed.path
    configured_host = netloc.split(":", 1)[0] if netloc else ""
    configured_port = netloc.split(":", 1)[1] if ":" in netloc else ""

    if request_host and configured_host in LOCALHOST_HOSTNAMES:
        host = request_host
    else:
        host = configured_host or request_host

    if host in LOCALHOST_HOSTNAMES:
        livekit_public_host, _ = _parse_url_host_and_port(getattr(settings, "LIVEKIT_PUBLIC_URL", ""))
        if livekit_public_host and livekit_public_host not in LOCALHOST_HOSTNAMES:
            host = livekit_public_host

    port = configured_port or ("5173" if settings.DEBUG else "")
    if not host:
        return configured_frontend_url
    if port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _resolve_public_service_base_url(configured_base_url, request=None, default_port=""):
    configured_value = str(configured_base_url or "").strip().rstrip("/")
    if not configured_value:
        return ""

    parsed = urlparse(configured_value)
    scheme = parsed.scheme or ("https" if request and request.is_secure() else "http")
    netloc = parsed.netloc or parsed.path
    configured_host = netloc.split(":", 1)[0] if netloc else ""
    configured_port = netloc.split(":", 1)[1] if ":" in netloc else ""

    request_host = _resolve_request_host(request)
    replaced_localhost = bool(request_host and configured_host in LOCALHOST_HOSTNAMES)
    if request_host and configured_host in LOCALHOST_HOSTNAMES:
        host = request_host
    else:
        host = configured_host or request_host

    # Do not force internal service ports (e.g. 8080) on public domains.
    # Default port is only useful when the configured host is localhost/internal
    # and we are translating it to an externally reachable request host.
    port = configured_port
    if not port and default_port:
        if replaced_localhost or configured_host in NON_PUBLIC_HOSTNAMES:
            port = default_port
    if not host:
        return configured_value
    if port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _extract_stream_key_from_rtmp_target(raw_target):
    value = str(raw_target or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    path_rows = [row for row in str(parsed.path or "").split("/") if row]
    return path_rows[-1] if path_rows else ""


def _extract_server_url_from_rtmp_target(raw_target):
    value = str(raw_target or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return ""
    path_rows = [row for row in str(parsed.path or "").split("/") if row]
    base_path = ""
    if len(path_rows) > 1:
        base_path = "/" + "/".join(path_rows[:-1])
    elif len(path_rows) == 1:
        base_path = f"/{path_rows[0]}"
    return f"{parsed.scheme}://{parsed.netloc}{base_path}".rstrip("/")


def resolve_obs_stream_server_url(*, request=None, session=None):
    configured_obs_server_url = str(getattr(settings, "OWNCAST_OBS_STREAM_SERVER_URL", "") or "").strip()
    if configured_obs_server_url:
        return configured_obs_server_url.rstrip("/")

    derived_server_url = _extract_server_url_from_rtmp_target(getattr(settings, "OWNCAST_RTMP_TARGET", ""))
    if not derived_server_url and session is not None:
        derived_server_url = _extract_server_url_from_rtmp_target(getattr(session, "rtmp_target_url", ""))

    if derived_server_url:
        parsed = urlparse(derived_server_url)
        host = str(parsed.hostname or "").strip()
        scheme = str(parsed.scheme or "rtmp").strip().lower() or "rtmp"
        path = str(parsed.path or "/live").strip() or "/live"
        if not path.startswith("/"):
            path = f"/{path}"
        if host in NON_PUBLIC_HOSTNAMES:
            request_host = _resolve_request_host(request)
            if request_host and request_host not in NON_PUBLIC_HOSTNAMES:
                host = request_host
        if host:
            port = parsed.port or 1935
            return f"{scheme}://{host}:{port}{path}".rstrip("/")

    public_stream_base = _resolve_public_service_base_url(
        getattr(settings, "OWNCAST_STREAM_PUBLIC_BASE_URL", "") or getattr(settings, "OWNCAST_BASE_URL", ""),
        request=request,
        default_port="8080",
    )
    if public_stream_base:
        parsed = urlparse(public_stream_base)
        host = str(parsed.hostname or "").strip()
        if host:
            return f"rtmp://{host}:1935/live"
    return "rtmp://owncast:1935/live"


def build_obs_rtmp_target_url(*, stream_server_url, stream_key):
    server = str(stream_server_url or "").strip().rstrip("/")
    key = str(stream_key or "").strip()
    if not server or not key:
        return ""
    return f"{server}/{key}".rstrip("/")


def _resolve_owncast_admin_request_context():
    admin_password = str(getattr(settings, "OWNCAST_ADMIN_PASSWORD", "") or "").strip()
    admin_username = str(getattr(settings, "OWNCAST_ADMIN_USERNAME", "admin") or "admin").strip() or "admin"
    if not admin_password:
        raise OwncastConfigError("OWNCAST_ADMIN_PASSWORD is required to manage Owncast admin settings.")

    base_url = str(
        getattr(settings, "OWNCAST_ADMIN_API_BASE_URL", "") or getattr(settings, "OWNCAST_BASE_URL", "")
    ).strip().rstrip("/")
    if not base_url:
        raise OwncastConfigError("OWNCAST_ADMIN_API_BASE_URL or OWNCAST_BASE_URL is required.")

    auth_token = base64.b64encode(f"{admin_username}:{admin_password}".encode("utf-8")).decode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Basic {auth_token}",
    }
    return base_url, headers


def _get_owncast_status_base_candidates():
    candidates = []
    for raw_base in (
        str(getattr(settings, "OWNCAST_ADMIN_API_BASE_URL", "") or "").strip(),
        str(getattr(settings, "OWNCAST_BASE_URL", "") or "").strip(),
    ):
        normalized_base = raw_base.rstrip("/")
        if normalized_base and normalized_base not in candidates:
            candidates.append(normalized_base)
    return candidates


OWNCAST_STATUS_CACHE_KEY = "realtime:owncast:public-status"
OWNCAST_STATUS_STALE_CACHE_KEY = "realtime:owncast:public-status:last-known"
OWNCAST_STATUS_FAILURE_CACHE_KEY = "realtime:owncast:public-status:unreachable"
OWNCAST_STATUS_LOCK_KEY = "realtime:owncast:public-status:lock"


def _owncast_status_timeout_seconds():
    try:
        value = float(getattr(settings, "REALTIME_OWNCAST_STATUS_TIMEOUT_SECONDS", 3) or 3)
    except (TypeError, ValueError):
        value = 3.0
    return min(10.0, max(0.5, value))


def _fetch_owncast_public_status():
    """One round of Owncast /api/status calls. Returns (payload or None, last_error)."""
    last_error = ""
    timeout = _owncast_status_timeout_seconds()
    for base_url in _get_owncast_status_base_candidates():
        endpoint = f"{base_url}/api/status"
        request = Request(
            endpoint,
            method="GET",
            headers={"Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                raw_payload = response.read().decode("utf-8") or "{}"
            parsed_payload = json.loads(raw_payload)
            if not isinstance(parsed_payload, dict):
                raise OwncastAdminError("Owncast status API returned an invalid payload.")

            return {
                "online": bool(parsed_payload.get("online")),
                "viewerCount": parsed_payload.get("viewerCount"),
                "streamTitle": str(parsed_payload.get("streamTitle") or "").strip(),
                "lastConnectTime": str(parsed_payload.get("lastConnectTime") or "").strip(),
                "lastDisconnectTime": str(parsed_payload.get("lastDisconnectTime") or "").strip(),
                "serverTime": str(parsed_payload.get("serverTime") or "").strip(),
            }, ""
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8")
            except Exception:
                body = str(exc)
            last_error = f"HTTP {exc.code}: {body}"
            continue
        except URLError as exc:
            last_error = f"network error: {exc}"
            continue
        except Exception as exc:
            last_error = str(exc)
            continue
    return None, last_error


def get_owncast_public_status(*, force_refresh=False):
    """Owncast's public /api/status, cached and single-flight.

    A whole class joins within seconds, so at most one worker talks to Owncast
    at a time: the others reuse the fresh cached payload, or the last known
    payload while a refresh is in flight, instead of each blocking a gunicorn
    worker on its own HTTP call. ``force_refresh`` skips the fresh cache (host
    actions) but still joins an in-flight refresh rather than starting another.
    """
    cache_ttl = max(0, int(getattr(settings, "REALTIME_OWNCAST_STATUS_CACHE_TTL_SECONDS", 3) or 3))
    if not force_refresh and cache_ttl > 0:
        cached_payload = cache.get(OWNCAST_STATUS_CACHE_KEY)
        if isinstance(cached_payload, dict):
            return cached_payload
        if cache.get(OWNCAST_STATUS_FAILURE_CACHE_KEY):
            # Owncast just failed to answer; don't make every request wait on it again.
            return {}

    candidates = _get_owncast_status_base_candidates()
    if not candidates:
        return {}

    fetch_budget_seconds = _owncast_status_timeout_seconds() * len(candidates)
    lock_token = secrets.token_hex(8)
    lock_acquired = cache.add(OWNCAST_STATUS_LOCK_KEY, lock_token, timeout=int(fetch_budget_seconds) + 2)
    if not lock_acquired:
        if not force_refresh:
            last_known = cache.get(OWNCAST_STATUS_STALE_CACHE_KEY)
            if isinstance(last_known, dict):
                return last_known
        # No usable payload yet (or a host action needs the fresh one): wait for
        # the in-flight refresh instead of starting a parallel one.
        deadline = time.monotonic() + fetch_budget_seconds + 0.5
        while time.monotonic() < deadline:
            time.sleep(0.05)
            if cache.get(OWNCAST_STATUS_LOCK_KEY) is None:
                break
        refreshed_payload = cache.get(OWNCAST_STATUS_CACHE_KEY)
        if isinstance(refreshed_payload, dict):
            return refreshed_payload
        last_known = cache.get(OWNCAST_STATUS_STALE_CACHE_KEY)
        return last_known if isinstance(last_known, dict) else {}

    try:
        payload, last_error = _fetch_owncast_public_status()
        if payload is not None:
            if cache_ttl > 0:
                cache.set(OWNCAST_STATUS_CACHE_KEY, payload, timeout=cache_ttl)
            # Served only while another worker's refresh is in flight.
            cache.set(OWNCAST_STATUS_STALE_CACHE_KEY, payload, timeout=max(30, cache_ttl * 10))
            cache.delete(OWNCAST_STATUS_FAILURE_CACHE_KEY)
            return payload
        if cache_ttl > 0:
            cache.set(OWNCAST_STATUS_FAILURE_CACHE_KEY, True, timeout=cache_ttl)
        if last_error:
            logger.debug("Owncast public status check failed: %s", last_error)
        return {}
    finally:
        if cache.get(OWNCAST_STATUS_LOCK_KEY) == lock_token:
            cache.delete(OWNCAST_STATUS_LOCK_KEY)


def refresh_obs_session_stream_health(session, *, force_refresh=False, persist=True):
    if not session:
        return {"stream_status": "", "online": None, "changed": False}

    if (
        session.session_type != session.TYPE_BROADCASTING
        or session.stream_service != session.STREAM_SERVICE_OBS
        or session.status != getattr(session, "STATUS_LIVE", "live")
    ):
        return {
            "stream_status": str(getattr(session, "stream_status", "") or "").strip(),
            "online": None,
            "changed": False,
        }

    status_payload = get_owncast_public_status(force_refresh=force_refresh)
    if "online" not in status_payload:
        return {
            "stream_status": str(getattr(session, "stream_status", "") or "").strip(),
            "online": None,
            "changed": False,
        }

    current_status = str(getattr(session, "stream_status", "") or "").strip().lower() or session.STREAM_IDLE
    offline_grace_seconds = max(
        0,
        int(getattr(settings, "REALTIME_OWNCAST_OFFLINE_GRACE_SECONDS", 45) or 45),
    )
    last_online_cache_key = f"realtime:owncast:last-online:{session.pk}"
    grace_active = False
    if bool(status_payload.get("online")):
        next_status = session.STREAM_LIVE
        if offline_grace_seconds > 0:
            cache.set(last_online_cache_key, True, timeout=offline_grace_seconds)
    elif current_status == session.STREAM_STARTING:
        next_status = session.STREAM_STARTING
    elif current_status == session.STREAM_FAILED:
        next_status = session.STREAM_FAILED
    elif current_status == getattr(session, "STREAM_INTERRUPTED", "interrupted"):
        # The live reconciler owns interrupted -> stopped (after its grace period).
        next_status = current_status
        grace_active = True
    elif current_status == session.STREAM_LIVE and offline_grace_seconds > 0 and cache.get(last_online_cache_key):
        next_status = session.STREAM_LIVE
        grace_active = True
    elif current_status in {session.STREAM_LIVE, session.STREAM_STOPPED}:
        next_status = session.STREAM_STOPPED
    else:
        next_status = session.STREAM_IDLE

    sync_stream_status = getattr(session, "sync_stream_status", None)
    if callable(sync_stream_status):
        changed = sync_stream_status(next_status, persist=persist)
    else:
        ensure_stream_transition(session.stream_status, next_status)
        changed = next_status != session.stream_status
        session.stream_status = next_status
        if persist and changed:
            session.save(update_fields=["stream_status", "updated_at"])

    return {
        "stream_status": next_status,
        "online": bool(status_payload.get("online")),
        "changed": changed,
        "grace_active": grace_active,
    }


def _owncast_admin_post_json(*, base_url, endpoint_path, payload, headers, timeout=10):
    endpoint = f"{str(base_url).rstrip('/')}/{str(endpoint_path).lstrip('/')}"
    request = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            raw_payload = response.read().decode("utf-8") or "{}"
        try:
            parsed_payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            parsed_payload = {}
        if isinstance(parsed_payload, dict) and not bool(parsed_payload.get("success", True)):
            raise OwncastAdminError(
                str(
                    parsed_payload.get("errorMessage")
                    or parsed_payload.get("message")
                    or "Owncast admin API returned an unsuccessful response."
                )
            )
        return parsed_payload if isinstance(parsed_payload, dict) else {}
    except HTTPError as exc:
        response_body = ""
        try:
            response_body = exc.read().decode("utf-8")
        except Exception:
            response_body = str(exc)
        raise OwncastAdminError(f"Owncast admin API HTTP {exc.code}: {response_body}") from exc
    except URLError as exc:
        raise OwncastAdminError(f"Owncast admin API network error: {exc}") from exc
    except OwncastAdminError:
        raise
    except Exception as exc:
        raise OwncastAdminError(f"Owncast admin API unknown error: {exc}") from exc


def _owncast_admin_get_json(*, base_url, endpoint_path, headers, timeout=5):
    endpoint = f"{str(base_url).rstrip('/')}/{str(endpoint_path).lstrip('/')}"
    request_headers = dict(headers)
    request_headers["Accept"] = "application/json"
    request = Request(endpoint, method="GET", headers=request_headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw_payload = response.read().decode("utf-8") or "{}"
        try:
            return json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise OwncastAdminError("Owncast admin API returned invalid JSON.") from exc
    except HTTPError as exc:
        response_body = ""
        try:
            response_body = exc.read().decode("utf-8")
        except Exception:
            response_body = str(exc)
        raise OwncastAdminError(f"Owncast admin API HTTP {exc.code}: {response_body}") from exc
    except URLError as exc:
        raise OwncastAdminError(f"Owncast admin API network error: {exc}") from exc
    except OwncastAdminError:
        raise
    except Exception as exc:
        raise OwncastAdminError(f"Owncast admin API unknown error: {exc}") from exc


def _is_owncast_404_error(error_message):
    return "HTTP 404" in str(error_message or "")


def set_owncast_chat_enabled(*, enabled):
    """Set Owncast's global chat-disabled flag across supported payload shapes."""
    base_url, headers = _resolve_owncast_admin_request_context()
    disabled = not bool(enabled)
    payload_candidates = (
        {"value": disabled},
        {"disable": disabled},
        {"disabled": disabled},
    )
    last_error = ""
    for payload in payload_candidates:
        try:
            return _owncast_admin_post_json(
                base_url=base_url,
                endpoint_path="/api/admin/config/chat/disable",
                payload=payload,
                headers=headers,
            )
        except OwncastAdminError as exc:
            last_error = str(exc)
    raise OwncastAdminError(f"Unable to update Owncast chat state: {last_error}")


def sync_owncast_chat_settings():
    """
    Ensure broadcast chat is writable for viewers by default.

    Owncast chat can be left disabled (or auth-only) from previous admin state.
    We re-apply chat toggles from backend so broadcast UX remains consistent.
    """
    result = {
        "chat_disable_synced": False,
        "chat_require_auth_synced": False,
        "warnings": [],
    }

    disable_error = ""
    try:
        set_owncast_chat_enabled(enabled=True)
        result["chat_disable_synced"] = True
    except OwncastAdminError as exc:
        disable_error = str(exc)

    if not result["chat_disable_synced"] and disable_error:
        if _is_owncast_404_error(disable_error):
            result["warnings"].append(
                "Owncast chat disable endpoint unavailable (HTTP 404). Chat state was not auto-synced."
            )
        else:
            raise OwncastAdminError(f"Unable to sync Owncast chat disabled setting: {disable_error}")

    require_authentication = bool(getattr(settings, "OWNCAST_CHAT_REQUIRE_AUTHENTICATION", False))
    base_url, headers = _resolve_owncast_admin_request_context()
    require_auth_payload_candidates = (
        {"value": require_authentication},
        {"requireauthentication": require_authentication},
        {"required": require_authentication},
    )
    require_auth_error = ""
    for payload in require_auth_payload_candidates:
        try:
            _owncast_admin_post_json(
                base_url=base_url,
                endpoint_path="/api/admin/config/chat/requireauthentication",
                payload=payload,
                headers=headers,
            )
            result["chat_require_auth_synced"] = True
            require_auth_error = ""
            break
        except OwncastAdminError as exc:
            require_auth_error = str(exc)
            continue

    if not result["chat_require_auth_synced"] and require_auth_error:
        if _is_owncast_404_error(require_auth_error):
            result["warnings"].append(
                "Owncast chat auth endpoint unavailable (HTTP 404)."
            )
        else:
            result["warnings"].append(
                f"Owncast chat auth setting was not synced: {require_auth_error}"
            )

    return result


def sync_owncast_stream_key(stream_key):
    base_url, headers = _resolve_owncast_admin_request_context()

    target_key = str(stream_key or "").strip()
    if not target_key:
        raise OwncastAdminError("Stream key cannot be empty.")
    # Newer Owncast releases (including v0.2.x) use /admin/config/streamkeys.
    # Keep legacy fallback for older nodes still exposing /admin/changekey.
    endpoint_candidates = (
        (
            "/api/admin/config/streamkeys",
            {"value": [{"key": target_key, "comment": "StreamX OBS session key"}]},
        ),
        (
            "/api/admin/changekey",
            {"key": target_key},
        ),
    )

    last_error = ""
    for endpoint, payload in endpoint_candidates:
        try:
            parsed_payload = _owncast_admin_post_json(
                base_url=base_url,
                endpoint_path=endpoint,
                payload=payload,
                headers=headers,
            )
            try:
                chat_sync_result = sync_owncast_chat_settings()
                warnings = chat_sync_result.get("warnings") or []
                if warnings:
                    logger.warning("Owncast chat sync warnings: %s", warnings)
            except (OwncastConfigError, OwncastAdminError) as chat_exc:
                logger.warning("Owncast chat sync skipped after key update: %s", chat_exc)
            return parsed_payload
        except OwncastAdminError as exc:
            # Try next endpoint on not found to support mixed Owncast versions.
            if _is_owncast_404_error(exc):
                last_error = f"{endpoint} -> {exc}"
                continue
            raise

    raise OwncastAdminError(
        f"Owncast admin API returned 404 for all known stream-key endpoints. Last error: {last_error}"
    )


def register_owncast_chat_user(*, display_name):
    """
    Register a chat identity in Owncast and return an access token.

    This uses Owncast's public chat register endpoint so the app can bind
    authenticated platform usernames to Owncast chat identities.
    """
    preferred_display_name = str(display_name or "").strip()
    if len(preferred_display_name) > 80:
        preferred_display_name = preferred_display_name[:80].strip()

    base_candidates = []
    for raw_base in (
        str(getattr(settings, "OWNCAST_ADMIN_API_BASE_URL", "") or "").strip(),
        str(getattr(settings, "OWNCAST_BASE_URL", "") or "").strip(),
    ):
        normalized_base = raw_base.rstrip("/")
        if normalized_base and normalized_base not in base_candidates:
            base_candidates.append(normalized_base)

    if not base_candidates:
        raise OwncastConfigError("OWNCAST_ADMIN_API_BASE_URL or OWNCAST_BASE_URL is required.")

    payload = {}
    if preferred_display_name:
        payload["displayName"] = preferred_display_name
    last_error = ""

    for base_url in base_candidates:
        endpoint = f"{base_url}/api/chat/register"
        headers = {
            "Content-Type": "application/json",
        }
        if preferred_display_name:
            headers["X-Forwarded-User"] = preferred_display_name

        request = Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        try:
            with urlopen(request, timeout=10) as response:
                raw_payload = response.read().decode("utf-8") or "{}"
            try:
                parsed_payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                parsed_payload = {}

            if not isinstance(parsed_payload, dict):
                raise OwncastAdminError("Owncast register API returned an invalid response payload.")

            user_payload = parsed_payload.get("user")
            if not isinstance(user_payload, dict):
                user_payload = {}

            access_token = str(parsed_payload.get("accessToken") or "").strip()
            if not access_token:
                error_message = str(
                    parsed_payload.get("errorMessage")
                    or parsed_payload.get("message")
                    or "Owncast register API did not return an access token."
                ).strip()
                raise OwncastAdminError(error_message)

            resolved_display_name = str(
                parsed_payload.get("displayName")
                or user_payload.get("displayName")
                or preferred_display_name
            ).strip()
            owncast_user_id = str(
                parsed_payload.get("userId")
                or parsed_payload.get("userID")
                or parsed_payload.get("id")
                or user_payload.get("id")
                or ""
            ).strip()
            display_color = str(
                parsed_payload.get("displayColor")
                or user_payload.get("displayColor")
                or ""
            ).strip()
            authenticated_value = parsed_payload.get("authenticated", user_payload.get("authenticated", False))
            return {
                "access_token": access_token,
                "owncast_user_id": owncast_user_id,
                "display_name": resolved_display_name or preferred_display_name,
                "display_color": display_color,
                "authenticated": bool(authenticated_value),
            }
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8")
            except Exception:
                body = str(exc)
            last_error = f"Owncast register API HTTP {exc.code}: {body}"
            continue
        except URLError as exc:
            last_error = f"Owncast register API network error: {exc}"
            continue
        except OwncastAdminError as exc:
            last_error = str(exc)
            continue
        except Exception as exc:
            last_error = f"Owncast register API unknown error: {exc}"
            continue

    raise OwncastAdminError(last_error or "Unable to register Owncast chat user.")


def _extract_owncast_chat_messages(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []

    for key in ("messages", "results", "data", "items"):
        nested_payload = payload.get(key)
        if isinstance(nested_payload, list):
            return nested_payload
        nested_messages = _extract_owncast_chat_messages(nested_payload)
        if nested_messages:
            return nested_messages
    return []


def _extract_owncast_collection(payload, *keys):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []

    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
        nested = _extract_owncast_collection(value, *keys)
        if nested:
            return nested
    return []


def _owncast_bool(value, *, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    return default


def _normalize_owncast_chat_user(user_payload):
    if not isinstance(user_payload, dict):
        user_payload = {}
    return {
        "id": str(user_payload.get("id") or "").strip(),
        "display_name": str(user_payload.get("displayName") or user_payload.get("name") or "").strip(),
        "previous_names": [
            str(name).strip()
            for name in (user_payload.get("previousNames") or [])
            if str(name).strip()
        ],
        "authenticated": _owncast_bool(user_payload.get("authenticated")),
        "is_bot": _owncast_bool(user_payload.get("isBot")),
        "is_disabled": _owncast_bool(
            user_payload.get("isDisabled", user_payload.get("disabled")),
            default=bool(user_payload.get("disabledAt")),
        ),
        "is_moderator": _owncast_bool(
            user_payload.get("isModerator", user_payload.get("moderator")),
        ),
        "display_color": user_payload.get("displayColor"),
        "scopes": user_payload.get("scopes") if isinstance(user_payload.get("scopes"), list) else [],
        "created_at": str(user_payload.get("createdAt") or "").strip(),
        "disabled_at": str(user_payload.get("disabledAt") or "").strip(),
        "name_changed_at": str(user_payload.get("nameChangedAt") or "").strip(),
    }


def _normalize_owncast_chat_message(message):
    if not isinstance(message, dict):
        return {}
    user_payload = message.get("user")
    normalized_user = _normalize_owncast_chat_user(user_payload)
    hidden_at = str(message.get("hiddenAt") or message.get("hidden_at") or "").strip()
    explicit_visible = message.get("visible")
    is_hidden = bool(hidden_at)
    if explicit_visible is not None:
        is_hidden = not _owncast_bool(explicit_visible, default=True)
    return {
        "id": str(message.get("id") or "").strip(),
        "timestamp": str(message.get("timestamp") or "").strip(),
        "type": str(message.get("type") or "").strip(),
        "body": str(message.get("body") or "").strip(),
        "hidden_at": hidden_at,
        "visible": not is_hidden,
        "is_hidden": is_hidden,
        "client_id": message.get("clientId"),
        "user": normalized_user,
    }


def fetch_owncast_chat_messages_admin(*, limit=200, timeout=5):
    base_url, headers = _resolve_owncast_admin_request_context()
    payload = _owncast_admin_get_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/messages",
        headers=headers,
        timeout=timeout,
    )
    messages = _extract_owncast_chat_messages(payload)
    try:
        bounded_limit = max(0, int(limit or 0))
    except (TypeError, ValueError):
        bounded_limit = 200
    if bounded_limit:
        messages = messages[:bounded_limit]
    return [
        normalized
        for normalized in (_normalize_owncast_chat_message(message) for message in messages)
        if normalized.get("id") or normalized.get("user", {}).get("id")
    ]


def fetch_recent_owncast_chat_user_snapshots(*, limit=500, timeout=4):
    """
    Fetch recent Owncast chat users keyed by Owncast user ID.

    Owncast can let users rename their chat handle after the platform registers
    their verified chat token. The stable field is the Owncast user ID, so this
    snapshot lets admin tooling update our display label without creating a new
    platform mapping row.
    """
    messages = fetch_owncast_chat_messages_admin(limit=limit, timeout=timeout)

    snapshots = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        user_payload = message.get("user") if isinstance(message.get("user"), dict) else {}

        owncast_user_id = str(
            user_payload.get("id")
            or message.get("userId")
            or message.get("userID")
            or ""
        ).strip()
        if not owncast_user_id:
            continue

        display_name = str(
            user_payload.get("display_name")
            or user_payload.get("displayName")
            or user_payload.get("name")
            or message.get("displayName")
            or ""
        ).strip()
        previous_names = user_payload.get("previous_names") or user_payload.get("previousNames")
        if not isinstance(previous_names, list):
            previous_names = []

        snapshots[owncast_user_id] = {
            "display_name": display_name[:120],
            "timestamp": str(message.get("timestamp") or "").strip(),
            "previous_names": [str(name).strip() for name in previous_names if str(name).strip()],
        }
    return snapshots


def sync_owncast_chat_identities_from_recent_messages(*, limit=500, timeout=4):
    from .models import OwncastChatIdentity

    snapshots = fetch_recent_owncast_chat_user_snapshots(limit=limit, timeout=timeout)
    matched_identities = 0
    updated_identities = 0
    now = timezone.now()

    for owncast_user_id, snapshot in snapshots.items():
        display_name = str(snapshot.get("display_name") or "").strip()
        if not display_name:
            continue

        queryset = OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id)
        matched_identities += queryset.count()
        updated_identities += queryset.exclude(owncast_display_name=display_name).update(
            owncast_display_name=display_name,
            updated_at=now,
        )

    return {
        "scanned_users": len(snapshots),
        "matched_identities": matched_identities,
        "updated_identities": updated_identities,
    }


def _owncast_admin_post_value(endpoint_path, value, *, timeout=10):
    base_url, headers = _resolve_owncast_admin_request_context()
    return _owncast_admin_post_json(
        base_url=base_url,
        endpoint_path=endpoint_path,
        payload={"value": value},
        headers=headers,
        timeout=timeout,
    )


def owncast_set_chat_user_enabled(*, owncast_user_id, enabled, timeout=10):
    user_id = str(owncast_user_id or "").strip()
    if not user_id:
        raise OwncastAdminError("Owncast user ID is required.")
    base_url, headers = _resolve_owncast_admin_request_context()
    return _owncast_admin_post_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/users/setenabled",
        payload={"userId": user_id, "enabled": bool(enabled)},
        headers=headers,
        timeout=timeout,
    )


def owncast_set_chat_user_moderator(*, owncast_user_id, is_moderator, timeout=10):
    user_id = str(owncast_user_id or "").strip()
    if not user_id:
        raise OwncastAdminError("Owncast user ID is required.")
    base_url, headers = _resolve_owncast_admin_request_context()
    return _owncast_admin_post_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/users/setmoderator",
        payload={"userId": user_id, "isModerator": bool(is_moderator)},
        headers=headers,
        timeout=timeout,
    )


def owncast_set_chat_message_visibility(*, message_ids, visible, timeout=10):
    ids = list(
        dict.fromkeys(
            str(message_id).strip()
            for message_id in (message_ids or [])
            if str(message_id).strip()
        )
    )
    if not ids:
        raise OwncastAdminError("At least one Owncast chat message ID is required.")

    base_url, headers = _resolve_owncast_admin_request_context()
    expected_visible = bool(visible)
    result = {}

    # Owncast's visibility endpoint reports success even when no message row
    # matched the supplied IDs. Verify the persisted state so the moderation UI
    # never reports a successful hide/show operation that Owncast did not apply.
    for attempt in range(2):
        result = _owncast_admin_post_json(
            base_url=base_url,
            endpoint_path="/api/admin/chat/messagevisibility",
            payload={"idArray": ids, "visible": expected_visible},
            headers=headers,
            timeout=timeout,
        )
        messages = fetch_owncast_chat_messages_admin(limit=0, timeout=timeout)
        visibility_by_id = {
            str(message.get("id") or "").strip(): bool(message.get("visible"))
            for message in messages
            if isinstance(message, dict) and str(message.get("id") or "").strip()
        }
        unresolved_ids = [
            message_id
            for message_id in ids
            if visibility_by_id.get(message_id) is not expected_visible
        ]
        if not unresolved_ids:
            result["verified"] = True
            result["verifiedMessageIds"] = ids
            return result

        if attempt == 0:
            logger.warning(
                "Owncast accepted a chat visibility request without applying it; retrying message IDs: %s",
                unresolved_ids,
            )

    desired_state = "visible" if expected_visible else "hidden"
    raise OwncastAdminError(
        "Owncast accepted the moderation request but did not make message(s) "
        f"{', '.join(unresolved_ids)} {desired_state}. Refresh chat moderation and try again."
    )


def hide_owncast_chat_messages_between(*, start, end, timeout=8, chunk_size=200):
    """Hide every visible Owncast chat message sent in [start, end].

    Used when the next class starts, so one batch's chat never shows in the
    following batch's class. Hidden messages stay in Owncast (moderation can
    still see or restore them). Returns how many were hidden.
    """
    from django.utils.dateparse import parse_datetime

    base_url, headers = _resolve_owncast_admin_request_context()
    ids = []
    for message in fetch_owncast_chat_messages_admin(limit=0, timeout=timeout):
        message_id = str(message.get("id") or "").strip()
        if not message_id or not message.get("visible"):
            continue
        try:
            sent_at = parse_datetime(str(message.get("timestamp") or ""))
        except ValueError:
            sent_at = None
        if sent_at is None or sent_at < start or sent_at > end:
            continue
        ids.append(message_id)
    for index in range(0, len(ids), chunk_size):
        _owncast_admin_post_json(
            base_url=base_url,
            endpoint_path="/api/admin/chat/messagevisibility",
            payload={"idArray": ids[index:index + chunk_size], "visible": False},
            headers=headers,
            timeout=timeout,
        )
    return len(ids)


def owncast_ban_ip_address(*, ip_address, timeout=10):
    ip_value = str(ip_address or "").strip()
    if not ip_value:
        raise OwncastAdminError("IP address is required.")
    return _owncast_admin_post_value("/api/admin/chat/users/ipbans/create", ip_value, timeout=timeout)


def owncast_remove_ip_ban(*, ip_address, timeout=10):
    ip_value = str(ip_address or "").strip()
    if not ip_value:
        raise OwncastAdminError("IP address is required.")
    return _owncast_admin_post_value("/api/admin/chat/users/ipbans/remove", ip_value, timeout=timeout)


def fetch_owncast_disabled_chat_users(*, timeout=5):
    base_url, headers = _resolve_owncast_admin_request_context()
    payload = _owncast_admin_get_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/users/disabled",
        headers=headers,
        timeout=timeout,
    )
    users = _extract_owncast_collection(payload, "users", "disabledUsers", "results", "data", "items")
    return [
        {**_normalize_owncast_chat_user(user), "is_disabled": True}
        for user in users
    ]


def fetch_owncast_moderator_chat_users(*, timeout=5):
    base_url, headers = _resolve_owncast_admin_request_context()
    payload = _owncast_admin_get_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/users/moderators",
        headers=headers,
        timeout=timeout,
    )
    users = _extract_owncast_collection(payload, "users", "moderators", "results", "data", "items")
    return [
        {**_normalize_owncast_chat_user(user), "is_moderator": True}
        for user in users
    ]


def fetch_owncast_ip_bans(*, timeout=5):
    base_url, headers = _resolve_owncast_admin_request_context()
    payload = _owncast_admin_get_json(
        base_url=base_url,
        endpoint_path="/api/admin/chat/users/ipbans",
        headers=headers,
        timeout=timeout,
    )
    return _extract_owncast_collection(payload, "ipBans", "bans", "results", "data", "items")


def expired_owncast_chat_timeouts_queryset(now=None):
    from .models import OwncastChatIdentity

    return OwncastChatIdentity.objects.filter(
        owncast_timeout_until__isnull=False,
        owncast_timeout_until__lte=now or timezone.now(),
        owncast_disabled_at__isnull=False,
    ).exclude(owncast_user_id="")


def release_expired_owncast_chat_timeouts(*, timeout=10, limit=None):
    """Re-enable Owncast chat users whose StreamX timeout has expired.

    ``limit`` bounds one run (the periodic hook releases the rest on its next
    tick). Each row is cleared with a conditional UPDATE, so a moderator who
    re-timed-out the user meanwhile, or another worker that already released
    them, is never overwritten.

    Rows are taken least recently attempted first, and a failed attempt touches
    ``updated_at``: a batch of permanently failing identities (for example a
    user deleted in Owncast) rotates to the back instead of starving newer
    expired timeouts forever.
    """
    from .models import OwncastChatIdentity

    now = timezone.now()
    candidates = expired_owncast_chat_timeouts_queryset(now).order_by("updated_at", "pk")
    if limit is not None:
        candidates = candidates[: max(1, int(limit))]
    candidates = list(candidates)
    checked = len(candidates)
    released = 0
    errors = []

    for identity in candidates:
        try:
            owncast_set_chat_user_enabled(
                owncast_user_id=identity.owncast_user_id,
                enabled=True,
                timeout=timeout,
            )
        except (OwncastConfigError, OwncastAdminError) as exc:
            errors.append(
                {
                    "identity_id": identity.id,
                    "owncast_user_id": identity.owncast_user_id,
                    "error": str(exc),
                }
            )
            OwncastChatIdentity.objects.filter(pk=identity.pk).update(updated_at=timezone.now())
            continue

        cleared = OwncastChatIdentity.objects.filter(
            pk=identity.pk,
            owncast_timeout_until=identity.owncast_timeout_until,
            owncast_disabled_at__isnull=False,
        ).update(owncast_disabled_at=None, owncast_timeout_until=None, updated_at=timezone.now())
        if cleared:
            released += 1

    return {
        "released": released,
        "errors": errors,
        "checked": checked,
    }


def build_session_join_url(session_id, request=None):
    if not session_id:
        return ""
    try:
        origin = resolve_frontend_public_origin(request=request).rstrip("/")
        if origin:
            return f"{origin}/join-live?session={session_id}"
    except Exception:
        # Never break session APIs due to public-origin resolution issues.
        pass
    return f"/join-live?session={session_id}"


def _build_server_token(*, identity, grants, ttl_seconds=3600, participant_name="", participant_metadata=None):
    if not is_livekit_configured():
        raise LiveKitConfigError("LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET.")

    now = int(time.time())
    payload = {
        "iss": settings.LIVEKIT_API_KEY,
        "sub": identity,
        "nbf": now - 5,
        "exp": now + max(60, int(ttl_seconds)),
        "video": grants,
    }
    if participant_name:
        payload["name"] = participant_name
    if participant_metadata:
        payload["metadata"] = json.dumps(participant_metadata)
    token = jwt.encode(payload, settings.LIVEKIT_API_SECRET, algorithm="HS256")
    if isinstance(token, bytes):
        return token.decode("utf-8")
    return token


def _build_room_admin_token(room_name):
    if not is_livekit_configured():
        raise LiveKitConfigError("LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET.")
    return _build_server_token(
        identity="server-room-admin",
        grants={"roomAdmin": True, "room": room_name},
        ttl_seconds=120,
    )


def _twirp_room_service_post(*, room_name, method_name, payload, timeout=4):
    base_urls = _get_livekit_server_base_urls()
    if not base_urls:
        raise LiveKitRoomServiceError(
            "LiveKit server URL is not configured. Set LIVEKIT_SERVER_URL or LIVEKIT_URL."
        )

    auth_header = f"Bearer {_build_room_admin_token(room_name)}"
    request_body = json.dumps(payload).encode("utf-8")
    last_error_message = ""

    for base_url in base_urls:
        endpoint = f"{base_url}/twirp/livekit.RoomService/{method_name}"
        request = Request(
            endpoint,
            data=request_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": auth_header,
            },
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8")
            except Exception:
                body = str(exc)
            last_error_message = f"RoomService {method_name} HTTP {exc.code}: {body}"
            if exc.code in {404, 405, 502, 503, 504}:
                continue
            raise LiveKitRoomServiceError(last_error_message) from exc
        except URLError as exc:
            last_error_message = f"RoomService {method_name} network error: {exc}"
            continue
        except Exception as exc:
            last_error_message = f"RoomService {method_name} unknown error: {exc}"
            continue

    raise LiveKitRoomServiceError(last_error_message or f"RoomService {method_name} request failed.")


_LIVEKIT_USER_IDENTITY_RE = re.compile(r"^user-(\d+)-")


def _parse_user_id_from_participant_identity(identity):
    identity_str = str(identity or "").strip()
    match = _LIVEKIT_USER_IDENTITY_RE.match(identity_str)
    if not match:
        return None
    try:
        user_id = int(match.group(1))
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def _list_room_participants(room_name):
    payload = {"room": room_name}
    response = _twirp_room_service_post(
        room_name=room_name,
        method_name="ListParticipants",
        payload=payload,
        timeout=4,
    )
    participants = response.get("participants") or []
    return participants if isinstance(participants, list) else []


def delete_livekit_room(room_name, *, timeout=None):
    """RoomService.DeleteRoom: disconnects everyone and frees the room (End).

    Raises LiveKitRoomServiceError (a 404 means the room is already gone; the
    caller treats that as success) or LiveKitConfigError.
    """
    room_name = str(room_name or "").strip()
    if not room_name:
        return {}
    room_timeout = timeout or max(1, int(getattr(settings, "LIVEKIT_EGRESS_STATUS_TIMEOUT_SECONDS", 5) or 5))
    return _twirp_room_service_post(
        room_name=room_name,
        method_name="DeleteRoom",
        payload={"room": room_name},
        timeout=room_timeout,
    )


def list_room_participant_count(room_name):
    """Participants currently in the LiveKit room (raises when LiveKit cannot be asked)."""
    return len(_list_room_participants(room_name))


def resolve_host_publisher_identity(*, room_name, session_id, preferred_identity=""):
    """Identity of the Host Studio publisher currently in the room.

    Publishers join as ``host-<user id>-session-<session id>``. The requesting
    manager's own identity wins when it is publishing; otherwise any other
    manager publishing this session is used (an admin pressing Start Live for
    the instructor). Falls back to ``preferred_identity`` when the room cannot
    be listed or nobody is publishing yet.
    """
    preferred_identity = str(preferred_identity or "").strip()
    try:
        participants = _list_room_participants(room_name)
    except Exception as exc:  # LiveKit unreachable/misconfigured: trust the caller.
        logger.warning("LiveKit publisher lookup failed for room=%s: %s", room_name, exc)
        return preferred_identity

    suffix = f"-session-{session_id}"
    publishers = []
    for participant in participants:
        if not isinstance(participant, dict):
            continue
        identity = str(participant.get("identity") or "").strip()
        if identity.startswith("host-") and identity.endswith(suffix):
            publishers.append(identity)
    if preferred_identity and preferred_identity in publishers:
        return preferred_identity
    if publishers:
        return publishers[0]
    return preferred_identity


def _build_livekit_publish_sources(*, allow_presenter, allow_microphone):
    publish_sources = []
    if allow_presenter:
        publish_sources.extend(["CAMERA", "SCREEN_SHARE", "SCREEN_SHARE_AUDIO"])
    if allow_microphone:
        publish_sources.append("MICROPHONE")
    return publish_sources


def _track_source_needs_mute(*, source, allow_presenter, allow_microphone):
    normalized_source = str(source or "").strip().lower()
    if normalized_source in {"microphone", "mic"}:
        return not allow_microphone
    if normalized_source in {"camera", "screen_share", "screen_share_audio", "screen", "screenshare"}:
        return not allow_presenter
    return False


def _apply_live_publish_permission_update(*, session, target_user_id, allow_presenter, allow_microphone):
    """
    Apply presenter/speaker permission changes for already-connected participants without forcing rejoin.

    Returns a diagnostics payload used by API responses and telemetry.
    """
    room_name = str(getattr(session, "livekit_room_name", "") or getattr(session, "room_name", "") or "").strip()
    result = {
        "applied": False,
        "room_name": room_name,
        "target_user_id": int(target_user_id),
        "allow_presenter": bool(allow_presenter),
        "allow_microphone": bool(allow_microphone),
        "connected_matches": 0,
        "updated_identities": [],
        "muted_track_count": 0,
        "errors": [],
    }

    if not room_name or not is_livekit_configured():
        return result

    try:
        participants = _list_room_participants(room_name)
    except Exception as exc:
        result["errors"].append(str(exc))
        return result

    matched_rows = []
    for participant in participants:
        identity = str(participant.get("identity") or "").strip()
        if not identity:
            continue
        if _parse_user_id_from_participant_identity(identity) != int(target_user_id):
            continue
        matched_rows.append((identity, participant))

    result["connected_matches"] = len(matched_rows)
    if not matched_rows:
        # No active participant session to update right now.
        result["applied"] = True
        return result

    publish_sources = _build_livekit_publish_sources(
        allow_presenter=bool(allow_presenter),
        allow_microphone=bool(allow_microphone),
    )
    can_publish_any = bool(publish_sources)
    for identity, participant in matched_rows:
        try:
            _twirp_room_service_post(
                room_name=room_name,
                method_name="UpdateParticipant",
                payload={
                    "room": room_name,
                    "identity": identity,
                    "permission": {
                        "canPublish": can_publish_any,
                        "canSubscribe": True,
                        "canPublishData": True,
                        "canPublishSources": publish_sources,
                    },
                },
                timeout=4,
            )
            result["updated_identities"].append(identity)
        except Exception as exc:
            result["errors"].append(f"{identity}: {exc}")
            continue

        if allow_presenter and allow_microphone:
            continue

        # Revoke should take effect immediately; mute any now-disallowed published tracks.
        for track in participant.get("tracks") or []:
            source = str(track.get("source") or "").strip().lower()
            track_sid = str(track.get("sid") or track.get("trackSid") or "").strip()
            if not track_sid:
                continue
            if not _track_source_needs_mute(
                source=source,
                allow_presenter=bool(allow_presenter),
                allow_microphone=bool(allow_microphone),
            ):
                continue
            try:
                _twirp_room_service_post(
                    room_name=room_name,
                    method_name="MutePublishedTrack",
                    payload={
                        "room": room_name,
                        "identity": identity,
                        "trackSid": track_sid,
                        "muted": True,
                    },
                    timeout=4,
                )
                result["muted_track_count"] += 1
            except Exception as exc:
                result["errors"].append(f"{identity}:{track_sid}:{exc}")

    result["applied"] = len(result["updated_identities"]) == result["connected_matches"] and not result["errors"]
    return result


def apply_live_speaker_permission_update(*, session, target_user_id, allow_microphone, allow_presenter=False):
    return _apply_live_publish_permission_update(
        session=session,
        target_user_id=target_user_id,
        allow_presenter=bool(allow_presenter),
        allow_microphone=allow_microphone,
    )


def apply_live_presenter_permission_update(*, session, target_user_id, allow_presenter, allow_microphone):
    return _apply_live_publish_permission_update(
        session=session,
        target_user_id=target_user_id,
        allow_presenter=allow_presenter,
        allow_microphone=allow_microphone,
    )


def build_participant_token(
    *,
    identity,
    room_name,
    participant_name,
    can_publish,
    can_subscribe,
    room_admin,
    ttl_seconds,
    can_publish_sources=None,
    participant_metadata=None,
):
    grants = {
        "roomJoin": True,
        "room": room_name,
        "canPublish": can_publish,
        "canSubscribe": can_subscribe,
        "canPublishData": True,
        "roomAdmin": room_admin,
    }
    if can_publish_sources:
        grants["canPublishSources"] = list(can_publish_sources)
    return _build_server_token(
        identity=identity,
        grants=grants,
        ttl_seconds=ttl_seconds,
        participant_name=participant_name,
        participant_metadata=participant_metadata,
    )


def _participant_name(user) -> str:
    from apps.profiles.handles import public_display_name

    return public_display_name(user) or "Participant"


def build_participant_metadata(*, user, request=None):
    if not user:
        return {}
    profile_image_url = ""
    if getattr(user, "profile_image", None):
        try:
            profile_image_url = get_media_public_url(user.profile_image.url, request=request)
        except Exception:
            profile_image_url = ""
    return {
        "user_id": getattr(user, "id", None),
        # Shared with every participant of the room: a student's handle only.
        "full_name": _participant_name(user),
        "role": getattr(user, "role", ""),
        "is_admin": bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)),
        "profile_image_url": profile_image_url,
    }


def _room_participant_count_cache_key(room_name):
    return f"realtime-room-participants:{str(room_name or '').strip().lower()}"


def cache_room_participant_count(room_name, count):
    cache_ttl = max(0, int(getattr(settings, "REALTIME_PARTICIPANT_COUNT_CACHE_TTL_SECONDS", 5)))
    if cache_ttl <= 0 or not room_name or count is None:
        return
    cache.set(_room_participant_count_cache_key(room_name), max(0, int(count)), timeout=cache_ttl)


def get_room_participant_count(room_name, *, refresh=False):
    if not is_livekit_configured():
        return ParticipantCountSnapshot(count=None, source="fallback")

    cache_ttl = max(0, int(getattr(settings, "REALTIME_PARTICIPANT_COUNT_CACHE_TTL_SECONDS", 5)))
    cache_key = _room_participant_count_cache_key(room_name)
    if not refresh and cache_ttl > 0:
        cached_count = cache.get(cache_key)
        if cached_count is not None:
            return ParticipantCountSnapshot(count=max(0, int(cached_count)), source="cache")

    admin_token = _build_server_token(
        identity="server-room-admin",
        grants={"roomAdmin": True, "room": room_name},
        ttl_seconds=90,
    )
    payload = json.dumps({"room": room_name}).encode("utf-8")
    base_urls = _get_livekit_server_base_urls()
    if not base_urls:
        logger.warning("LiveKit participant count unavailable: no LiveKit server URL configured.")
        return ParticipantCountSnapshot(count=None, source="fallback")

    last_error = ""
    for base_url in base_urls:
        endpoint = f"{base_url}/twirp/livekit.RoomService/ListParticipants"
        request = Request(
            endpoint,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {admin_token}",
            },
        )
        try:
            with urlopen(request, timeout=4) as response:
                body = json.loads(response.read().decode("utf-8") or "{}")
                participants = body.get("participants") or []
                count = len(participants)
                cache_room_participant_count(room_name, count)
                return ParticipantCountSnapshot(count=count, source="livekit")
        except HTTPError as exc:
            if exc.code in {400, 404}:
                cache_room_participant_count(room_name, 0)
                return ParticipantCountSnapshot(count=0, source="livekit")
            last_error = f"HTTP {exc.code}"
            try:
                body = exc.read().decode("utf-8")
            except Exception:
                body = str(exc)
            logger.warning(
                "LiveKit participant count HTTP error on %s: %s",
                endpoint,
                body or exc,
            )
        except URLError as exc:
            last_error = f"network error: {exc}"
            logger.warning("LiveKit participant count network error on %s: %s", endpoint, exc)
        except Exception as exc:  # defensive fallback
            last_error = f"unknown error: {exc}"
            logger.warning("LiveKit participant count unknown error on %s: %s", endpoint, exc)

    if last_error:
        logger.warning("LiveKit participant count fallback after retries: %s", last_error)
    return ParticipantCountSnapshot(count=None, source="fallback")


def build_meet_embed_url(token, livekit_url=None):
    meet_base_url = settings.LIVEKIT_MEET_URL
    parsed = urlparse(meet_base_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(
        {
            "token": token,
            "liveKitUrl": livekit_url or settings.LIVEKIT_URL,
            "prejoin": "true",
        }
    )
    encoded_query = urlencode(query)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, encoded_query, parsed.fragment))


def resolve_broadcast_urls(session, request=None):
    cache_ttl = max(0, int(getattr(settings, "REALTIME_BROADCAST_URL_CACHE_TTL_SECONDS", 15) or 0))

    request_host = _resolve_request_host(request)
    cache_key = ""
    if cache_ttl > 0:
        cache_fingerprint = "|".join(
            [
                str(getattr(session, "id", "")),
                str(getattr(session, "stream_embed_url", "") or "").strip(),
                str(getattr(session, "chat_embed_url", "") or "").strip(),
                str(getattr(settings, "OWNCAST_STREAM_PUBLIC_BASE_URL", "") or "").strip(),
                str(getattr(settings, "OWNCAST_CHAT_PUBLIC_BASE_URL", "") or "").strip(),
                str(getattr(settings, "OWNCAST_BASE_URL", "") or "").strip(),
                str(getattr(settings, "OWNCAST_DEFAULT_STREAM_PATH", "/embed/video/") or "").strip(),
                str(getattr(settings, "OWNCAST_DEFAULT_CHAT_PATH", "/embed/chat/readwrite") or "").strip(),
                request_host,
            ]
        )
        fingerprint_digest = hashlib.sha256(cache_fingerprint.encode("utf-8")).hexdigest()[:20]
        cache_key = f"realtime:broadcast-urls:{fingerprint_digest}"
        cached_payload = cache.get(cache_key)
        if isinstance(cached_payload, dict):
            cached_stream = str(cached_payload.get("stream_embed_url", "")).strip()
            cached_chat = str(cached_payload.get("chat_embed_url", "")).strip()
            if cached_stream or cached_chat:
                return {
                    "stream_embed_url": cached_stream,
                    "chat_embed_url": cached_chat,
                }

    def _normalized_embed_path(raw_path, fallback):
        path = str(raw_path or "").strip()
        if not path:
            path = fallback
        if not path.startswith("/"):
            path = f"/{path}"
        if path == "/embed/video":
            path = "/embed/video/"
        return path

    def _derive_embed_url(base_embed_url, target_path):
        parsed = urlparse(str(base_embed_url or "").strip())
        if not parsed.scheme or not parsed.netloc:
            return ""
        return urlunparse((parsed.scheme, parsed.netloc, target_path, "", "", ""))

    stream_embed_url = (session.stream_embed_url or "").strip()
    chat_embed_url = (session.chat_embed_url or "").strip()
    configured_stream_base_url = (
        getattr(settings, "OWNCAST_STREAM_PUBLIC_BASE_URL", "") or settings.OWNCAST_BASE_URL
    )
    configured_chat_base_url = (
        getattr(settings, "OWNCAST_CHAT_PUBLIC_BASE_URL", "") or settings.OWNCAST_BASE_URL
    )
    stream_base_url = _resolve_public_service_base_url(
        configured_stream_base_url,
        request=request,
        default_port="8080",
    )
    chat_base_url = _resolve_public_service_base_url(
        configured_chat_base_url,
        request=request,
        default_port="8080",
    )

    if stream_base_url and not stream_embed_url:
        stream_embed_url = f"{stream_base_url}{_normalized_embed_path(settings.OWNCAST_DEFAULT_STREAM_PATH, '/embed/video/')}"
    if chat_base_url and not chat_embed_url:
        chat_embed_url = f"{chat_base_url}{_normalized_embed_path(settings.OWNCAST_DEFAULT_CHAT_PATH, '/embed/chat/readwrite')}"

    # Fallback derivation: if one embed URL is set and the other is missing, build
    # the missing counterpart from the same host so stream/chat iframes stay usable.
    if stream_embed_url and not chat_embed_url:
        chat_embed_url = _derive_embed_url(
            stream_embed_url,
            _normalized_embed_path(settings.OWNCAST_DEFAULT_CHAT_PATH, "/embed/chat/readwrite"),
        )
    if chat_embed_url and not stream_embed_url:
        stream_embed_url = _derive_embed_url(
            chat_embed_url,
            _normalized_embed_path(settings.OWNCAST_DEFAULT_STREAM_PATH, "/embed/video/"),
        )

    payload = {
        "stream_embed_url": stream_embed_url,
        "chat_embed_url": chat_embed_url,
    }
    if cache_ttl > 0 and cache_key:
        cache.set(cache_key, payload, timeout=cache_ttl)
    return payload


def build_host_publisher_identity(user_id, session_id):
    return f"host-{user_id}-session-{session_id}"


def build_host_publisher_token(*, session, user):
    identity = build_host_publisher_identity(user.id, session.id)
    token = build_participant_token(
        identity=identity,
        room_name=session.livekit_room_name or session.room_name,
        participant_name=_participant_name(user),
        can_publish=True,
        can_subscribe=True,
        room_admin=True,
        ttl_seconds=settings.REALTIME_JOIN_TOKEN_TTL_SECONDS,
        participant_metadata=build_participant_metadata(user=user),
    )
    return {
        "identity": identity,
        "token": token,
    }


def _build_egress_admin_token():
    if not is_livekit_configured():
        raise LiveKitConfigError("LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET.")
    return _build_server_token(
        identity="server-egress-admin",
        grants={"roomRecord": True},
        ttl_seconds=120,
    )


def _twirp_post(path, payload, *, timeout=None):
    base_urls = _get_livekit_server_base_urls()
    if not base_urls:
        raise LiveKitEgressError(
            "LiveKit server URL is not configured. Set LIVEKIT_SERVER_URL or LIVEKIT_URL."
        )

    auth_header = f"Bearer {_build_egress_admin_token()}"
    request_body = json.dumps(payload).encode("utf-8")
    last_error_message = ""

    for base_url in base_urls:
        endpoint = f"{base_url}/twirp/{path}"
        request = Request(
            endpoint,
            data=request_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": auth_header,
            },
        )
        try:
            with urlopen(request, timeout=timeout or settings.LIVEKIT_EGRESS_TWIRP_TIMEOUT_SECONDS) as response:
                return json.loads(response.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8")
            except Exception:
                body = str(exc)
            last_error_message = f"Egress HTTP {exc.code}: {body}"
            # Retry across configured base URLs on connectivity/proxy style failures.
            if exc.code in {404, 405, 502, 503, 504}:
                continue
            raise LiveKitEgressError(last_error_message) from exc
        except URLError as exc:
            last_error_message = f"Egress network error: {exc}"
            continue
        except Exception as exc:
            last_error_message = f"Egress unknown error: {exc}"
            continue

    raise LiveKitEgressError(last_error_message or "Egress request failed.")


def start_room_broadcast_egress(*, room_name, rtmp_target_url, participant_identity="", session_id=None):
    """Start the RTMP egress that feeds Owncast from the Host Studio.

    Participant egress follows the publisher rather than specific track SIDs,
    so it keeps streaming when the host switches between camera and screen
    (the Host Studio swaps the media on one published camera-source track) or
    republishes after a reconnect. Room composite is only the fallback for a
    session with no known publisher, because it needs a headless browser.
    """
    if session_id is not None:
        participant_identity = resolve_host_publisher_identity(
            room_name=room_name,
            session_id=session_id,
            preferred_identity=participant_identity,
        )
    if participant_identity:
        payload = {
            "room_name": room_name,
            "identity": participant_identity,
            "stream_outputs": [{"urls": [rtmp_target_url]}],
        }
        data = _twirp_post("livekit.Egress/StartParticipantEgress", payload)
    else:
        payload = {
            "room_name": room_name,
            "layout": settings.LIVEKIT_EGRESS_LAYOUT,
            "stream_outputs": [{"urls": [rtmp_target_url]}],
        }
        data = _twirp_post("livekit.Egress/StartRoomCompositeEgress", payload)
    egress_id = data.get("egress_id") or data.get("egressId") or ""
    if not egress_id:
        raise LiveKitEgressError("Egress started but no egress_id was returned by LiveKit.")
    return egress_id


def stop_room_broadcast_egress(*, egress_id):
    if not egress_id:
        return
    _twirp_post("livekit.Egress/StopEgress", {"egress_id": egress_id})


# livekit.EgressStatus. proto3 JSON omits the zero value, so a missing status
# means EGRESS_STARTING.
LIVEKIT_EGRESS_STATUS_NAMES = {
    0: "EGRESS_STARTING",
    1: "EGRESS_ACTIVE",
    2: "EGRESS_ENDING",
    3: "EGRESS_COMPLETE",
    4: "EGRESS_FAILED",
    5: "EGRESS_ABORTED",
    6: "EGRESS_LIMIT_REACHED",
}
LIVEKIT_EGRESS_RUNNING_STATUSES = frozenset({"EGRESS_STARTING", "EGRESS_ACTIVE"})
LIVEKIT_EGRESS_STOPPED_STATUSES = frozenset(
    {"EGRESS_ENDING", "EGRESS_COMPLETE", "EGRESS_FAILED", "EGRESS_ABORTED", "EGRESS_LIMIT_REACHED"}
)


def get_broadcast_egress_status(*, egress_id):
    """Ask LiveKit whether one egress is still streaming.

    Returns ``{"running": bool | None, "status": str, "error": str}``.
    ``running`` is None only for a status this code does not know. Raises
    LiveKitConfigError / LiveKitEgressError when LiveKit cannot be asked.
    """
    egress_id = str(egress_id or "").strip()
    if not egress_id:
        return {"running": False, "status": "EGRESS_MISSING", "error": ""}
    timeout = max(1, int(getattr(settings, "LIVEKIT_EGRESS_STATUS_TIMEOUT_SECONDS", 5) or 5))
    data = _twirp_post("livekit.Egress/ListEgress", {"egress_id": egress_id}, timeout=timeout)
    items = data.get("items") if isinstance(data, dict) else None
    match = None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        if str(item.get("egress_id") or item.get("egressId") or "").strip() == egress_id:
            match = item
            break
    if match is None:
        # LiveKit forgets finished egresses after a while; unknown means not streaming.
        return {"running": False, "status": "EGRESS_NOT_FOUND", "error": ""}

    raw_status = match.get("status", 0)
    if isinstance(raw_status, int) or str(raw_status).strip().isdigit():
        status_name = LIVEKIT_EGRESS_STATUS_NAMES.get(int(raw_status), f"EGRESS_STATUS_{raw_status}")
    else:
        status_name = str(raw_status).strip().upper()
    if status_name in LIVEKIT_EGRESS_RUNNING_STATUSES:
        running = True
    elif status_name in LIVEKIT_EGRESS_STOPPED_STATUSES:
        running = False
    else:
        running = None
    return {"running": running, "status": status_name, "error": str(match.get("error") or "").strip()}


def build_recording_filepath(*, room_name, session_type):
    prefix = str(getattr(settings, "LIVEKIT_RECORDING_FILEPATH_PREFIX", "/recordings") or "").strip()
    if not prefix:
        prefix = "/recordings"
    if prefix != "/":
        prefix = prefix.rstrip("/")
    normalized_room = "".join(
        char if (char.isalnum() or char in {"-", "_"}) else "-"
        for char in str(room_name or "").strip().lower()
    ).strip("-")
    if not normalized_room:
        normalized_room = "room"
    normalized_type = "meeting" if str(session_type or "").strip() == "meeting" else "broadcasting"
    timestamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    file_name = f"{normalized_room}-{timestamp}.mp4"
    return f"{prefix}/{normalized_type}/{file_name}"


def resolve_recording_local_path(output_file_path):
    raw_path = str(output_file_path or "").strip()
    if not raw_path:
        return None

    root = Path(
        str(getattr(settings, "LIVEKIT_RECORDING_LOCAL_OUTPUT_ROOT", "/recordings") or "/recordings")
    ).expanduser()
    if not root.is_absolute():
        root = (Path.cwd() / root).resolve()
    else:
        root = root.resolve()

    normalized = raw_path.replace("\\", "/")
    prefix = str(getattr(settings, "LIVEKIT_RECORDING_FILEPATH_PREFIX", "/recordings") or "/recordings").strip()
    if not prefix:
        prefix = "/recordings"
    prefix = prefix.replace("\\", "/")
    if not prefix.startswith("/"):
        prefix = f"/{prefix}"
    if prefix != "/":
        prefix = prefix.rstrip("/")

    candidate_values = []

    def add_candidate(value):
        normalized_value = str(value or "").strip()
        if normalized_value and normalized_value not in candidate_values:
            candidate_values.append(normalized_value)

    if prefix == normalized:
        add_candidate("")
    elif prefix != "/" and normalized.startswith(f"{prefix}/"):
        add_candidate(normalized[len(prefix) + 1 :])

    if prefix != "/" and f"{prefix}/" in normalized:
        add_candidate(normalized.split(f"{prefix}/", 1)[1])

    add_candidate(normalized)
    add_candidate(normalized.lstrip("./"))
    if normalized.startswith("recordings/"):
        add_candidate(normalized[len("recordings/") :])

    file_name = Path(normalized).name.strip()

    for candidate_value in candidate_values:
        candidate_path = Path(candidate_value)
        if candidate_path.is_absolute():
            candidate = candidate_path.resolve()
        else:
            relative = str(candidate_value).replace("\\", "/").lstrip("/")
            candidate = (root / relative).resolve()

        if candidate.exists() and candidate.is_file():
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            return candidate

    if file_name:
        for matched_file in root.rglob(file_name):
            resolved_match = matched_file.resolve()
            try:
                resolved_match.relative_to(root)
            except ValueError:
                continue
            if resolved_match.is_file():
                return resolved_match

    return None


def delete_recording_assets(recording):
    """Best-effort deletion for storage assets linked to a recording row."""
    if not recording:
        return {"video_file_deleted": False, "local_file_deleted": False}

    result = {"video_file_deleted": False, "local_file_deleted": False}

    video_field = getattr(recording, "video_file", None)
    video_name = str(getattr(video_field, "name", "") or "").strip()
    if video_name:
        try:
            video_field.delete(save=False)
            result["video_file_deleted"] = True
        except Exception as exc:
            logger.warning(
                "Realtime recording video_file cleanup failed. recording_id=%s file=%s error=%s",
                getattr(recording, "id", None),
                video_name,
                str(exc),
            )

    output_file_path = str(getattr(recording, "output_file_path", "") or "").strip()
    if output_file_path:
        local_file = resolve_recording_local_path(output_file_path)
        if local_file and local_file.exists() and local_file.is_file():
            try:
                local_file.unlink()
                result["local_file_deleted"] = True
            except Exception as exc:
                logger.warning(
                    "Realtime recording local file cleanup failed. recording_id=%s path=%s error=%s",
                    getattr(recording, "id", None),
                    str(local_file),
                    str(exc),
                )

    return result


def start_room_recording_egress(*, room_name, output_file_path, layout=""):
    payload = {
        "room_name": room_name,
        "layout": (layout or settings.LIVEKIT_EGRESS_LAYOUT or "speaker-dark"),
        "file_outputs": [{"filepath": output_file_path}],
    }
    data = _twirp_post("livekit.Egress/StartRoomCompositeEgress", payload)
    egress_id = data.get("egress_id") or data.get("egressId") or ""
    if not egress_id:
        raise LiveKitEgressError("Recording egress started but no egress_id was returned by LiveKit.")
    return {
        "egress_id": egress_id,
        "output_file_path": output_file_path,
        "response": data,
    }


def stop_room_recording_egress(*, egress_id):
    if not egress_id:
        raise LiveKitEgressError("Missing recording egress id.")
    return _twirp_post("livekit.Egress/StopEgress", {"egress_id": egress_id})


def extract_recording_output(*, stop_payload, fallback_file_path=""):
    file_path = str(fallback_file_path or "").strip()
    download_url = ""
    payload = stop_payload if isinstance(stop_payload, dict) else {}

    file_results = payload.get("file_results") or payload.get("fileResults") or []
    if isinstance(file_results, list) and file_results:
        first_result = file_results[0] if isinstance(file_results[0], dict) else {}
    else:
        first_result = {}

    if isinstance(first_result, dict):
        file_path = (
            str(
                first_result.get("filename")
                or first_result.get("filepath")
                or first_result.get("file_path")
                or file_path
            ).strip()
        )
        download_url = str(first_result.get("location") or first_result.get("url") or "").strip()

    if not download_url and file_path:
        base_public_url = str(getattr(settings, "LIVEKIT_RECORDING_OUTPUT_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        if base_public_url:
            download_url = f"{base_public_url}/{file_path.lstrip('/')}"

    return {
        "file_path": file_path,
        "download_url": download_url,
    }
