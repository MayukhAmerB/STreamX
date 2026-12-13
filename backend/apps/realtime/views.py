import logging
import mimetypes
import time
import uuid
import json
import hashlib
from datetime import timedelta
from urllib.parse import quote, urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.http.response import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils.html import strip_tags
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.views import APIView
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema

from config.audit import log_security_event
from config.authentication import CookieJWTAuthentication
from config.client_ip import resolve_client_ip
from config.metrics import (
    record_realtime_connection_event,
    record_realtime_join,
    record_realtime_recording_operation,
)
from config.pagination import apply_optional_pagination
from config.request_security import find_disallowed_query_params
from config.response import api_response
from config.throttling import (
    ClientIpScopedRateThrottle,
    RealtimeJoinIpCeilingThrottle,
    RealtimeJoinUserRateThrottle,
)

from apps.users import teaching
from apps.users.session_policy import note_live_class_attendance, token_session_slot

from . import lifecycle as live_lifecycle
from . import session_list
from .domain import (
    build_permission_set,
    get_access_decision,
    list_queryset,
    normalize_session_list_status,
    resolve_participant_state,
    session_payload_for_create,
)
from .models import OwncastChatIdentity, RealtimeConfiguration, RealtimeSession, RealtimeSessionRecording
from .policies.transitions import InvalidRealtimeTransition, ensure_stream_transition
from .serializers import (
    RealtimeOwncastChatModerationActionSerializer,
    RealtimeBroadcastPlaybackIssueSerializer,
    RealtimeConnectionEventSerializer,
    RealtimeSessionBrowserRecordingUploadSerializer,
    RealtimeSessionCreateSerializer,
    RealtimeSessionJoinSerializer,
    RealtimeSessionListSerializer,
    RealtimeSessionRecordingSerializer,
    RealtimePresenterPermissionSerializer,
    StreamHeartbeatResponseSerializer,
    StreamHeartbeatSerializer,
)
from .schedule import attendee_join_max_live_hours, get_live_class_schedule_snapshot, live_session_is_stale
from .recording import services as class_recording_services
from .recording.serializers import SessionModuleUpdateSerializer
from .services import (
    apply_live_presenter_permission_update,
    apply_live_speaker_permission_update,
    build_participant_metadata,
    cache_room_participant_count,
    delete_recording_assets,
    LiveKitEgressError,
    LiveKitConfigError,
    OwncastAdminError,
    OwncastConfigError,
    build_recording_filepath,
    build_host_publisher_identity,
    build_host_publisher_token,
    build_meet_embed_url,
    build_participant_token,
    extract_recording_output,
    fetch_owncast_chat_messages_admin,
    fetch_owncast_disabled_chat_users,
    fetch_owncast_ip_bans,
    fetch_owncast_moderator_chat_users,
    get_broadcast_egress_status,
    get_room_participant_count,
    is_livekit_configured,
    owncast_ban_ip_address,
    owncast_remove_ip_ban,
    owncast_set_chat_message_visibility,
    owncast_set_chat_user_enabled,
    owncast_set_chat_user_moderator,
    resolve_recording_local_path,
    resolve_livekit_client_url,
    resolve_obs_stream_server_url,
    resolve_broadcast_urls,
    refresh_obs_session_stream_health,
    register_owncast_chat_user,
    release_expired_owncast_chat_timeouts,
    sync_owncast_chat_identities_from_recent_messages,
    sync_owncast_chat_settings,
    set_owncast_chat_enabled,
    start_room_recording_egress,
    start_room_broadcast_egress,
    stop_room_recording_egress,
    stop_room_broadcast_egress,
    sync_owncast_stream_key,
)

User = get_user_model()
realtime_ops_logger = logging.getLogger("ops.realtime")
_OWNCAST_CHAT_BRIDGE_SIGNING_SALT = "realtime.owncast-chat-bridge"
_OWNCAST_CHAT_BRIDGE_NEXT_PATH = "/embed/chat/readwrite/"
_OWNCAST_STREAM_BRIDGE_SIGNING_SALT = "realtime.owncast-stream-bridge"
_OWNCAST_STREAM_ACCESS_SIGNING_SALT = "realtime.owncast-stream-access"
_OWNCAST_STREAM_BRIDGE_NEXT_PATH = "/embed/video/"
_OWNCAST_PENDING_DISPLAY_NAME = "Pending Owncast handle"


def _owncast_chat_bridge_ttl_seconds():
    configured = int(getattr(settings, "OWNCAST_CHAT_BRIDGE_TTL_SECONDS", 9000) or 9000)
    return max(30, configured)


def _owncast_stream_access_ttl_seconds():
    configured = int(
        getattr(
            settings,
            "OWNCAST_STREAM_ACCESS_TTL_SECONDS",
            _owncast_chat_bridge_ttl_seconds(),
        )
        or _owncast_chat_bridge_ttl_seconds()
    )
    return max(60, configured)


def _owncast_stream_access_cookie_name():
    return str(getattr(settings, "OWNCAST_STREAM_ACCESS_COOKIE_NAME", "") or "").strip() or "owncast_stream_access"


def _owncast_stream_auth_cache_ttl_seconds():
    configured = int(getattr(settings, "REALTIME_OWNCAST_STREAM_AUTH_CACHE_TTL_SECONDS", 15) or 15)
    return max(1, min(configured, 30))


def _owncast_stream_auth_cache_key(cookie_value):
    digest = hashlib.sha256(str(cookie_value or "").encode("utf-8")).hexdigest()
    return f"realtime:owncast:stream-access:{digest}"


def _set_owncast_stream_access_cookie(response, *, session_id, user_id, request):
    """Grant the stream host a short-lived, HttpOnly viewer authorization cookie."""
    cookie_payload = signing.dumps(
        {
            "session_id": int(session_id),
            "user_id": int(user_id),
            "issued_at": int(time.time()),
        },
        salt=_OWNCAST_STREAM_ACCESS_SIGNING_SALT,
        compress=True,
    )
    secure_cookie = _is_secure_request(request)
    response.set_cookie(
        _owncast_stream_access_cookie_name(),
        cookie_payload,
        max_age=_owncast_stream_access_ttl_seconds(),
        path="/",
        secure=secure_cookie,
        httponly=True,
        samesite="None" if secure_cookie else "Lax",
    )
    return response


def _resolve_owncast_chat_origin(chat_embed_url):
    parsed = urlparse(str(chat_embed_url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _resolve_owncast_stream_next_path(stream_embed_url):
    parsed = urlparse(str(stream_embed_url or "").strip())
    path = parsed.path or _OWNCAST_STREAM_BRIDGE_NEXT_PATH
    if path == "/embed/video":
        path = "/embed/video/"
    if not path.startswith("/") or path.startswith("//"):
        return _OWNCAST_STREAM_BRIDGE_NEXT_PATH
    if parsed.query:
        return f"{path}?{parsed.query}"
    return path


def _request_user_agent_hash(request):
    user_agent = str(request.META.get("HTTP_USER_AGENT", "") or "")
    if not user_agent:
        return ""
    return hashlib.sha256(user_agent.encode("utf-8")).hexdigest()


def _is_secure_request(request):
    return bool(
        request.is_secure()
        or str(request.META.get("HTTP_X_FORWARDED_PROTO", "") or "").split(",", 1)[0].strip().lower() == "https"
    )


def _build_owncast_stream_launch_url(*, session, user, request, stream_embed_url):
    stream_origin = _resolve_owncast_chat_origin(stream_embed_url)
    if not stream_origin:
        return ""

    next_path = _resolve_owncast_stream_next_path(stream_embed_url)
    if session.is_moderator_allowed(user) and "initiallyMuted=" not in next_path:
        # The host's studio monitor starts muted: playing the class back on the
        # host's speakers feeds the delayed stream into the microphone (the
        # host hears an echo of their own voice, and so do the students).
        next_path = f"{next_path}{'&' if '?' in next_path else '?'}initiallyMuted=true"

    bridge_payload = signing.dumps(
        {
            "session_id": int(session.id),
            "user_id": int(user.id),
            "next_path": next_path,
            "user_agent_hash": _request_user_agent_hash(request),
        },
        salt=_OWNCAST_STREAM_BRIDGE_SIGNING_SALT,
        compress=True,
    )
    return f"{stream_origin}/api/realtime/owncast/stream-bridge/?token={quote(bridge_payload, safe='')}"


def _build_same_origin_owncast_stream_urls(*, session, user, request):
    bridge_payload = signing.dumps(
        {
            "session_id": int(session.id),
            "user_id": int(user.id),
            "next_path": "/live-stream-ready/",
            "user_agent_hash": _request_user_agent_hash(request),
        },
        salt=_OWNCAST_STREAM_BRIDGE_SIGNING_SALT,
        compress=True,
    )
    return {
        "launch_url": (
            "/api/realtime/owncast/stream-bridge/"
            f"?token={quote(bridge_payload, safe='')}"
        ),
        "hls_url": "/hls/stream.m3u8",
    }


def _resolve_owncast_display_name(user):
    """The account name the bridge keeps OUT of Owncast chat (staff moderation
    data only). Chat itself shows the viewer's Owncast handle, never this name:
    the bridge clears a stored chat name equal to it (owner privacy rule)."""
    full_name = str(getattr(user, "full_name", "") or "").strip()
    if full_name:
        return full_name[:80]

    email = str(getattr(user, "email", "") or "").strip()
    if email:
        local_part = email.split("@", 1)[0].strip()
        if local_part:
            return local_part[:80]

    return "Viewer"


def _owncast_chat_handle(user):
    """The Owncast chat name a NEW chat identity is registered with.

    Owner privacy rule (handle only): other students see a student's profile
    handle in live-class chat, never the real name. Staff and instructors get
    Owncast's own generated name (their account name is the platform name the
    bridge keeps out of chat)."""
    from apps.profiles.handles import is_staff_like, public_handle

    if user is None or is_staff_like(user):
        return ""
    return public_handle(user)[:80]


def _clean_owncast_display_name(value, *, max_length=80):
    return " ".join(strip_tags(str(value or "")).split())[:max_length]


def _same_owncast_display_name(left, right):
    return _clean_owncast_display_name(left).casefold() == _clean_owncast_display_name(right).casefold()


def _is_placeholder_owncast_display_name(value):
    normalized = _clean_owncast_display_name(value).casefold()
    return normalized in {"", "owncast viewer", _OWNCAST_PENDING_DISPLAY_NAME.casefold()}


def _owncast_display_name_for_storage(value, *, platform_display_name):
    cleaned = _clean_owncast_display_name(value, max_length=120)
    if _is_placeholder_owncast_display_name(cleaned):
        return ""
    if platform_display_name and _same_owncast_display_name(cleaned, platform_display_name):
        return ""
    return cleaned


def _decode_owncast_chat_bridge_payload(token):
    return signing.loads(
        token,
        max_age=_owncast_chat_bridge_ttl_seconds(),
        salt=_OWNCAST_CHAT_BRIDGE_SIGNING_SALT,
    )


def _is_owncast_chat_identity_disabled(identity):
    return bool(identity and identity.owncast_disabled_at)


def _owncast_chat_disabled_response():
    return api_response(
        success=False,
        message="Broadcast chat access is disabled.",
        errors={"detail": "A moderator disabled chat access for this account."},
        status_code=status.HTTP_403_FORBIDDEN,
    )


def _owncast_chat_session_disabled_response():
    return api_response(
        success=False,
        message="Broadcast chat is disabled.",
        errors={"detail": "Live chat has been disabled by a moderator for this broadcast."},
        status_code=status.HTTP_403_FORBIDDEN,
    )


def _owncast_chat_bridge_session(payload):
    try:
        session_id = int(payload.get("session_id") or 0)
    except (TypeError, ValueError):
        session_id = 0
    if session_id <= 0:
        return None
    return (
        RealtimeSession.objects.filter(
            pk=session_id,
            session_type=RealtimeSession.TYPE_BROADCASTING,
        )
        .only("id", "chat_enabled")
        .first()
    )


def _owncast_chat_bridge_frame_ancestors():
    ancestors = ["'self'", "https://alsyedinitiative.com", "https://www.alsyedinitiative.com"]
    configured_sources = [
        getattr(settings, "FRONTEND_URL", ""),
        getattr(settings, "FRONTEND_PUBLIC_ORIGIN", ""),
        *getattr(settings, "CORS_ALLOWED_ORIGINS", []),
        *getattr(settings, "CSRF_TRUSTED_ORIGINS", []),
    ]
    for source in configured_sources:
        parsed = urlparse(str(source or "").strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in ancestors:
            ancestors.append(origin)
    return " ".join(ancestors)


def _render_owncast_chat_bridge_html(*, bridge_token, access_token, display_name, platform_display_name, next_path):
    html = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Opening chat...</title>
    <style>
      html, body {{
        margin: 0;
        padding: 0;
        background: #0b0f19;
        color: #d8dbe3;
        font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      }}
      main {{
        min-height: 100vh;
        display: grid;
        place-items: center;
        text-align: center;
        padding: 24px;
      }}
      p {{ margin: 0.5rem 0; }}
      a {{ color: #ffffff; }}
    </style>
  </head>
  <body>
    <main>
      <div>
        <p>Preparing Owncast chat session...</p>
        <p>If you are not redirected automatically, <a href="{next_path}">open chat</a>.</p>
      </div>
    </main>
    <script>
      (() => {{
        const accessToken = {json.dumps(access_token)};
        const displayName = {json.dumps(display_name)};
        const platformDisplayName = {json.dumps(platform_display_name)};
        const nextPath = {json.dumps(next_path)};
        const bridgeToken = {json.dumps(bridge_token)};
        const syncPath = "/api/realtime/owncast/chat-bridge/";
        const normalizeName = (value) => String(value || "").replace(/\\s+/g, " ").trim().slice(0, 80);
        const sameName = (left, right) => normalizeName(left).toLocaleLowerCase() === normalizeName(right).toLocaleLowerCase();
        let storedUsername = "";
        try {{
          storedUsername = normalizeName(localStorage.getItem("username"));
        }} catch (error) {{
          storedUsername = "";
        }}
        const normalizedDisplayName = normalizeName(displayName);
        const normalizedPlatformName = normalizeName(platformDisplayName);
        if (storedUsername && normalizedPlatformName && sameName(storedUsername, normalizedPlatformName)) {{
          storedUsername = "";
          try {{
            localStorage.removeItem("username");
          }} catch (error) {{
            // best effort only
          }}
        }}
        const displayNameLooksLikePlatformName =
          normalizedDisplayName && normalizedPlatformName && sameName(normalizedDisplayName, normalizedPlatformName);
        const effectiveDisplayName = storedUsername || (displayNameLooksLikePlatformName ? "" : normalizedDisplayName);
        try {{
          localStorage.setItem("accessToken", accessToken);
          if (effectiveDisplayName) {{
            localStorage.setItem("username", effectiveDisplayName);
          }}
        }} catch (error) {{
          // best effort only
        }}
        if (effectiveDisplayName && effectiveDisplayName !== normalizeName(displayName)) {{
          const payload = JSON.stringify({{ token: bridgeToken, display_name: effectiveDisplayName }});
          try {{
            if (navigator.sendBeacon) {{
              navigator.sendBeacon(syncPath, new Blob([payload], {{ type: "application/json" }}));
            }} else {{
              fetch(syncPath, {{
                method: "POST",
                headers: {{ "Content-Type": "application/json" }},
                body: payload,
                credentials: "omit",
                keepalive: true,
              }}).catch(() => {{}});
            }}
          }} catch (error) {{
            // best effort only
          }}
        }}
        window.location.replace(nextPath);
      }})();
    </script>
  </body>
</html>
"""
    response = HttpResponse(html, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store, max-age=0"
    response["Content-Security-Policy"] = (
        "default-src 'none'; "
        "script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        f"frame-ancestors {_owncast_chat_bridge_frame_ancestors()}"
    )
    response["Cross-Origin-Embedder-Policy"] = "unsafe-none"
    response["Cross-Origin-Opener-Policy"] = "unsafe-none"
    response["Cross-Origin-Resource-Policy"] = "cross-origin"
    response.xframe_options_exempt = True
    return response


def _can_manage_session(user, session):
    allowed = bool(getattr(session, "is_moderator_allowed", None) and session.is_moderator_allowed(user))
    if not allowed and _teaching_switch_refuses(user, session):
        # Teachers section off: say so (403 feature_disabled) instead of a bare refusal.
        raise teaching.disabled_error()
    return allowed


def _teaching_switch_refuses(user, session):
    """True when only the Teachers section switch stops this instructor managing ``session``."""
    if not teaching.acts_as_instructor(user) or teaching.teaching_enabled():
        return False
    user_id = getattr(user, "id", None)
    return bool(user_id and user_id in {session.host_id, session.get_instructor_user_id()})


def _build_session_list_cache_key(
    *,
    user_id,
    is_admin,
    session_type,
    status_filter,
    paginate,
    page,
    page_size,
):
    normalized_session_type = session_type or "-"
    normalized_status = status_filter or "-"
    normalized_paginate = 1 if paginate else 0
    normalized_page = int(page or 1)
    normalized_page_size = int(page_size or 20)
    return (
        "realtime-session-list:"
        f"user={user_id}:"
        f"admin={1 if is_admin else 0}:"
        f"session_type={normalized_session_type}:"
        f"status={normalized_status}:"
        f"paginate={normalized_paginate}:"
        f"page={normalized_page}:"
        f"page_size={normalized_page_size}"
    )


def _emit_realtime_telemetry(
    *,
    event,
    level,
    request,
    session,
    participant_state,
    **extra,
):
    if not bool(getattr(settings, "REALTIME_TELEMETRY_ENABLED", True)):
        return
    window_seconds = max(10, int(getattr(settings, "REALTIME_TELEMETRY_LOG_WINDOW_SECONDS", 60)))
    throttle_key = f"realtime-telemetry:{event}:session={session.id}"
    if not cache.add(throttle_key, 1, timeout=window_seconds):
        return

    payload = {
        "event": event,
        "request_id": getattr(request, "request_id", None),
        "session_id": session.id,
        "session_type": session.session_type,
        "status": session.status,
        "meeting_capacity": session.meeting_capacity,
        "participant_count": participant_state.participant_count,
        "participant_count_source": participant_state.participant_count_source,
        "overflow_triggered": participant_state.overflow_triggered,
        "user_id": getattr(getattr(request, "user", None), "id", None),
        **extra,
    }

    if str(level).lower() == "warning":
        realtime_ops_logger.warning("REALTIME_TELEMETRY %s", payload)
    else:
        realtime_ops_logger.info("REALTIME_TELEMETRY %s", payload)


def _get_active_session_recording(session):
    return (
        RealtimeSessionRecording.objects.filter(
            session=session,
            status__in=RealtimeSessionRecording.ACTIVE_STATUSES,
        )
        .select_related("started_by")
        .order_by("-created_at")
        .first()
    )


def _record_join_metric(*, result, mode, reason):
    record_realtime_join(result=result, mode=mode, reason=reason)


def _record_recording_metric(*, action, result, reason):
    record_realtime_recording_operation(action=action, result=result, reason=reason)


def _sync_owncast_chat_settings_non_blocking(*, session):
    if str(getattr(session, "session_type", "")).strip() != RealtimeSession.TYPE_BROADCASTING:
        return
    if not str(getattr(settings, "OWNCAST_ADMIN_PASSWORD", "") or "").strip():
        return
    try:
        result = sync_owncast_chat_settings()
        if not session.chat_enabled:
            set_owncast_chat_enabled(enabled=False)
        warnings = result.get("warnings") or []
        if warnings:
            realtime_ops_logger.warning(
                "Realtime broadcast chat sync warnings. session_id=%s warnings=%s",
                getattr(session, "id", None),
                warnings,
            )
    except (OwncastConfigError, OwncastAdminError) as exc:
        realtime_ops_logger.warning(
            "Realtime broadcast chat sync skipped. session_id=%s error=%s",
            getattr(session, "id", None),
            str(exc),
        )


def _superseded_note(session):
    """A note naming the classes this start ended (one class on air)."""
    titles = [str(getattr(other, "title", "") or "").strip() for other in getattr(session, "superseded_sessions", None) or []]
    titles = [title for title in titles if title]
    if not titles:
        return ""
    quoted = ", ".join(f"'{title}'" for title in titles)
    return f" Ended {quoted} so only this class is on air."


def _rotate_obs_stream_key_if_enabled(*, session, force=False):
    if (
        session.session_type != RealtimeSession.TYPE_BROADCASTING
        or session.stream_service != RealtimeSession.STREAM_SERVICE_OBS
    ):
        return {"rotated": False, "error": ""}

    # Fixed-key mode for Owncast OBS ingest:
    # always sync and use canonical key from settings/target, never rotate per session.
    fixed_key = str(session.default_obs_stream_key() or "").strip()
    if not fixed_key:
        return {"rotated": False, "error": "Unable to resolve fixed OBS stream key."}

    try:
        sync_owncast_stream_key(fixed_key)
    except (OwncastConfigError, OwncastAdminError) as exc:
        return {"rotated": False, "error": str(exc)}

    session.obs_stream_key = fixed_key
    session.save(update_fields=["obs_stream_key", "updated_at"])
    return {"rotated": True, "error": ""}


def _start_class_recording_non_blocking(*, session, request):
    """Recording must never block or fail the live stream itself."""
    try:
        class_recording_services.ensure_server_recording(session, user=request.user, request=request)
    except Exception:
        realtime_ops_logger.exception("Class recording start failed. session_id=%s", session.id)


def _finalize_class_recording_non_blocking(*, session, request, reason):
    try:
        class_recording_services.request_finalize(session, reason=reason, request=request)
    except Exception:
        realtime_ops_logger.exception("Class recording finalize request failed. session_id=%s", session.id)


def _publish_egress_recording_non_blocking(*, recording, request):
    try:
        class_recording_services.enqueue_egress_publish(recording, request=request)
    except Exception:
        realtime_ops_logger.exception("Egress class recording publish failed. recording_id=%s", recording.id)


class RealtimeSessionListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ClientIpScopedRateThrottle]
    throttle_scope = "realtime_session_create"

    def get_throttles(self):
        if self.request.method.upper() == "POST":
            return super().get_throttles()
        return []

    def get(self, request):
        disallowed_query_params = find_disallowed_query_params(
            request,
            {"session_type", "status", "paginate", "page", "page_size"},
        )
        if disallowed_query_params:
            log_security_event(
                "request.query_params_blocked",
                request=request,
                endpoint="realtime_session_list",
                blocked_keys=disallowed_query_params[:20],
            )
            return api_response(
                success=False,
                message="Invalid request query.",
                errors={"detail": "Unsupported query parameters."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        session_type = (request.query_params.get("session_type") or "").strip().lower()
        if session_type not in {RealtimeSession.TYPE_MEETING, RealtimeSession.TYPE_BROADCASTING}:
            session_type = ""  # unknown values were always ignored; keep cache keys bounded
        paginate_requested = str(request.query_params.get("paginate", "")).strip().lower() in {
            "1",
            "true",
            "yes",
        }
        page = request.query_params.get("page", "1")
        page_size = request.query_params.get("page_size", "20")
        is_admin = bool(getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False))
        # Omitted status means active sessions only; "all" stays a staff view.
        status_filter = normalize_session_list_status(request.query_params.get("status"), is_admin=is_admin)

        payload = None
        if (
            not paginate_requested
            and status_filter in session_list.SHARED_STATUSES
            and not session_list.is_privileged_user(request.user)
        ):
            rows = session_list.shared_rows(request=request, session_type=session_type, status_filter=status_filter)
            payload = session_list.personalise_shared_rows(rows, request.user)
        if payload is None:
            payload = self._direct_payload(
                request,
                session_type=session_type,
                status_filter=status_filter,
                is_admin=is_admin,
                paginate_requested=paginate_requested,
                page=page,
                page_size=page_size,
            )

        etag = session_list.build_etag(payload)
        if session_list.if_none_match_matches(request, etag):
            return session_list.not_modified(etag)
        response = api_response(success=True, message="Realtime sessions fetched.", data=payload)
        response["ETag"] = etag
        return response

    def _direct_payload(self, request, *, session_type, status_filter, is_admin, paginate_requested, page, page_size):
        """Per-user rows: staff, instructors, session moderators and paginated lists."""
        cache_ttl = max(0, int(getattr(settings, "REALTIME_SESSION_LIST_CACHE_TTL_SECONDS", 5)))
        cache_key = _build_session_list_cache_key(
            user_id=request.user.id,
            is_admin=is_admin,
            session_type=session_type,
            status_filter=status_filter,
            paginate=paginate_requested,
            page=page,
            page_size=page_size,
        )

        if cache_ttl > 0:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

        queryset = list_queryset(
            session_type=session_type,
            status_filter=status_filter,
            user=request.user,
        )
        paged_queryset, page_meta = apply_optional_pagination(
            request,
            queryset,
            default_page_size=20,
            max_page_size=100,
        )
        if page_meta is None:
            paged_queryset = paged_queryset[: session_list.max_rows()]
        sessions = list(paged_queryset)
        # Cached Owncast status, applied in memory: a GET never writes.
        session_list.apply_in_memory_stream_health(sessions)
        serializer = RealtimeSessionListSerializer(sessions, many=True, context={"request": request})
        payload = (
            {"results": serializer.data, "pagination": page_meta}
            if page_meta is not None
            else serializer.data
        )
        if cache_ttl > 0:
            cache.set(cache_key, payload, timeout=cache_ttl)
        return payload

    def post(self, request):
        if not request.user or not request.user.is_authenticated:
            return api_response(
                success=False,
                message="Authentication required.",
                errors={"detail": "Authentication credentials were not provided."},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        is_admin = bool(getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False))
        # Teachers section off: a non-staff instructor gets 403 feature_disabled
        # with the reason; classes already on air are not affected.
        teaching.require_teaching(request.user)
        is_instructor = teaching.teaching_allowed(request.user)
        if not (is_admin or is_instructor):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only admin or instructor accounts can create live sessions."},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        serializer = RealtimeSessionCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                success=False,
                message="Realtime session creation failed.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        linked_live_class = serializer.validated_data.get("linked_live_class")
        if not is_admin:
            linked_course = getattr(linked_live_class, "linked_course", None)
            if not linked_course or linked_course.instructor_id != request.user.id:
                return api_response(
                    success=False,
                    message="Access denied.",
                    errors={
                        "detail": (
                            "Instructors can create sessions only for live classes assigned to their courses."
                        )
                    },
                    status_code=status.HTTP_403_FORBIDDEN,
                )

        payload = session_payload_for_create(serializer.validated_data)

        session = RealtimeSession.objects.create(host=request.user, **payload)
        _sync_owncast_chat_settings_non_blocking(session=session)
        if (
            session.session_type == RealtimeSession.TYPE_BROADCASTING
            and session.stream_service == RealtimeSession.STREAM_SERVICE_OBS
        ):
            stream_key = str(session.default_obs_stream_key() or "").strip()
            if not stream_key:
                session.delete()
                return api_response(
                    success=False,
                    message="Unable to create OBS broadcast session.",
                    errors={"detail": "Fixed OBS stream key is not configured."},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )
            session.obs_stream_key = stream_key
            session.save(update_fields=["obs_stream_key", "updated_at"])
            try:
                sync_owncast_stream_key(stream_key)
            except (OwncastConfigError, OwncastAdminError) as exc:
                session.delete()
                return api_response(
                    success=False,
                    message="Unable to create OBS broadcast session.",
                    errors={"detail": str(exc)},
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(
            success=True,
            message="Realtime session created.",
            data=data,
            status_code=status.HTTP_201_CREATED,
        )


class RealtimeSessionDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )
        # Cached Owncast status applied in memory only: viewer polls never
        # write stream_status (the periodic stream-health hook does).
        refresh_obs_session_stream_health(session, persist=False)
        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="Realtime session fetched.", data=data)

    @extend_schema(
        operation_id="realtime_sessions_partial_update_by_id",
        request=SessionModuleUpdateSerializer,
        responses={200: OpenApiTypes.OBJECT, 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT},
        description="Update the session's target module (the module that receives its class recording).",
    )
    def patch(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can update this session."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        serializer = SessionModuleUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                success=False,
                message="Realtime session update failed.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        session.target_module = serializer.validated_data["target_module"]
        try:
            session.validate_target_module()
        except DjangoValidationError as exc:
            return api_response(
                success=False,
                message="Realtime session update failed.",
                errors={"target_module_id": exc.message_dict.get("target_module", exc.messages)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        session.save(update_fields=["target_module", "updated_at"])
        log_security_event(
            "realtime.session_target_module_updated",
            request=request,
            session_id=session.id,
            target_module_id=session.target_module_id,
        )
        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="Realtime session updated.", data=data)


def build_stable_meeting_identity(*, user_id, slot_id=None, device_id=""):
    """``user-<id>-<device>``: the same browser always rejoins as the same
    participant, so LiveKit replaces its stale connection (no ghost
    participants counted against meeting capacity, D9). The session slot is
    preferred (one per signed-in device); the client's stable device id is
    the fallback; the legacy per-join timestamp is the last resort.
    ``_LIVEKIT_USER_IDENTITY_RE`` (``user-<digits>-``) still parses it."""
    raw = str(slot_id or "").strip() or str(device_id or "").strip()
    if raw:
        digest = hashlib.sha256(f"{user_id}:{raw}".encode()).hexdigest()[:12]
        return f"user-{user_id}-{digest}"
    return f"user-{user_id}-{int(time.time())}"


class RealtimeSessionJoinView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    # Per account with a high per-IP ceiling: a whole class behind one NAT
    # reconnecting at once must not lock everyone out.
    throttle_classes = [RealtimeJoinUserRateThrottle, RealtimeJoinIpCeilingThrottle]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        if session.status == RealtimeSession.STATUS_ENDED:
            _record_join_metric(result="failure", mode="meeting", reason="session_ended")
            return api_response(
                success=False,
                message="Session has ended.",
                errors={"detail": "This session is no longer active."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        serializer = RealtimeSessionJoinSerializer(data=request.data)
        if not serializer.is_valid():
            _record_join_metric(result="failure", mode="meeting", reason="invalid_payload")
            return api_response(
                success=False,
                message="Unable to join session.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        prefer_broadcast = bool(serializer.validated_data.get("prefer_broadcast", False))

        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            _record_join_metric(result="failure", mode="meeting", reason="access_denied")
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )
        is_session_manager = bool(
            access_decision.is_host
            or access_decision.is_admin
            or access_decision.is_instructor_owner
        )
        schedule_snapshot = get_live_class_schedule_snapshot()
        if not is_session_manager and session.status == RealtimeSession.STATUS_SCHEDULED:
            _record_join_metric(result="failure", mode="meeting", reason="session_not_live")
            return api_response(
                success=False,
                message="Live class has not started.",
                errors={"detail": f"Your class schedule is {schedule_snapshot['label']}."},
                status_code=status.HTTP_409_CONFLICT,
            )
        if not is_session_manager and live_session_is_stale(session):
            # The host never ended it: an abandoned room must not stay joinable
            # (and unmoderated) indefinitely. Managers can still enter and end it.
            _record_join_metric(result="failure", mode="meeting", reason="session_abandoned")
            max_hours = attendee_join_max_live_hours()
            return api_response(
                success=False,
                message="This live class has already finished.",
                errors={
                    "detail": (
                        f"It started more than {max_hours:g} hours ago. "
                        "Ask your instructor to start a new session."
                    )
                },
                status_code=status.HTTP_409_CONFLICT,
            )
        # From here on an attendee's session is live (scheduled ones were refused
        # above, ended ones at the top). The host started it, so the class is
        # open whatever the wall clock says: a meeting rejoin at 20:05 IST and a
        # make-up class both work (the weekly window only labels the schedule).
        # A broadcast is admitted even while its encoder is offline or
        # reconnecting; the player shows its own "waiting for video" state.
        #
        # Cached, single-flight Owncast status applied in memory only: a whole
        # class joining at once costs one Owncast call and no row writes.
        if session.status == RealtimeSession.STATUS_SCHEDULED:
            live_lifecycle.open_session_for_start(session)
        refresh_obs_session_stream_health(session, persist=False)
        # If a newer sign-in evicts this device mid-class, it finishes this
        # class with a banner (apps/users/live_grace.py).
        note_live_class_attendance(request.user, request.auth, session.pk)
        # Attendance (apps.attendance): starts the student's clock in Redis only;
        # fail-safe, never raises and never queries the database.
        try:
            from apps.attendance.hooks import on_live_join

            on_live_join(session=session, user=request.user, is_manager=is_session_manager)
        except Exception:  # noqa: BLE001 - attendance must never break joining a class
            pass
        room_name = session.livekit_room_name or session.room_name

        permissions_set = build_permission_set(session, request.user, access_decision)
        realtime_config = RealtimeConfiguration.get_solo()
        participant_state = resolve_participant_state(
            session,
            room_name=room_name,
            is_host=access_decision.is_host,
            participant_counter=get_room_participant_count,
        )
        if session.session_type == RealtimeSession.TYPE_MEETING:
            if bool(getattr(settings, "REALTIME_WARN_PARTICIPANT_FALLBACK_SOURCE", True)) and (
                participant_state.participant_count_source == "fallback"
            ):
                _emit_realtime_telemetry(
                    event="meeting.participant_count_source_fallback",
                    level="warning",
                    request=request,
                    session=session,
                    participant_state=participant_state,
                )
            capacity_threshold = float(getattr(settings, "REALTIME_CAPACITY_WARNING_RATIO", 0.8))
            safe_capacity = max(1, int(session.meeting_capacity or 1))
            capacity_ratio = participant_state.participant_count / safe_capacity
            if capacity_ratio >= capacity_threshold:
                _emit_realtime_telemetry(
                    event="meeting.capacity_threshold_reached",
                    level="warning",
                    request=request,
                    session=session,
                    participant_state=participant_state,
                    capacity_ratio=round(capacity_ratio, 3),
                    capacity_threshold=round(capacity_threshold, 3),
                )
            if participant_state.overflow_triggered:
                _emit_realtime_telemetry(
                    event="meeting.overflow_to_broadcast",
                    level="warning",
                    request=request,
                    session=session,
                    participant_state=participant_state,
                )

        should_use_broadcast = participant_state.should_use_broadcast
        if session.session_type == RealtimeSession.TYPE_BROADCASTING:
            if prefer_broadcast or not is_session_manager:
                # Broadcast attendees always watch Owncast. Historical speaker
                # or presenter flags must never route a student into LiveKit.
                should_use_broadcast = True
            elif permissions_set.can_publish:
                # Hosts and administrators may still enter the interactive
                # production room when they do not explicitly request playback.
                should_use_broadcast = False

        if should_use_broadcast:
            urls = resolve_broadcast_urls(session, request=request)
            _record_join_metric(
                result="success",
                mode="broadcast",
                reason="overflow" if participant_state.overflow_triggered else "broadcast_session",
            )
            data = {
                "mode": "broadcast",
                "overflow_triggered": participant_state.overflow_triggered,
                "participant_count": participant_state.participant_count,
                "participant_count_source": participant_state.participant_count_source,
                "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
                "broadcast": {
                    "stream_embed_url": urls["stream_embed_url"],
                    "stream_launch_url": _build_owncast_stream_launch_url(
                        session=session,
                        user=request.user,
                        request=request,
                        stream_embed_url=urls["stream_embed_url"],
                    ),
                    "stream_access_expires_in_seconds": _owncast_stream_access_ttl_seconds(),
                    "chat_embed_url": urls["chat_embed_url"],
                    "max_audience": session.max_audience,
                    "stream_status": session.stream_status,
                    "live_state": live_lifecycle.live_state_for(session),
                },
            }
            return api_response(success=True, message="Broadcast join payload created.", data=data)

        if not is_livekit_configured():
            _record_join_metric(result="failure", mode="meeting", reason="livekit_unconfigured")
            return api_response(
                success=False,
                message="Meeting service unavailable.",
                errors={
                    "detail": (
                        "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY, "
                        "and LIVEKIT_API_SECRET in backend environment variables."
                    )
                },
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        from apps.profiles.handles import is_staff_like, public_display_name

        # Owner privacy rule: other participants see a student's handle only (the
        # client-sent name is honoured for instructors and staff).
        display_name = (
            (serializer.validated_data.get("display_name") or public_display_name(request.user))
            if is_staff_like(request.user)
            else public_display_name(request.user)
        )
        identity = build_stable_meeting_identity(
            user_id=request.user.id,
            slot_id=token_session_slot(request.auth) if request.auth is not None else None,
            device_id=serializer.validated_data.get("device_id") or "",
        )
        participant_metadata = build_participant_metadata(user=request.user, request=request)

        try:
            token = build_participant_token(
                identity=identity,
                room_name=room_name,
                participant_name=display_name,
                can_publish=permissions_set.can_publish,
                can_subscribe=True,
                room_admin=permissions_set.can_manage_presenters,
                ttl_seconds=settings.REALTIME_JOIN_TOKEN_TTL_SECONDS,
                can_publish_sources=permissions_set.can_publish_sources,
                participant_metadata=participant_metadata,
            )
        except LiveKitConfigError as exc:
            _record_join_metric(result="failure", mode="meeting", reason="token_build_failed")
            return api_response(
                success=False,
                message="Meeting service unavailable.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        livekit_client_url = resolve_livekit_client_url(request=request)

        data = {
            "mode": "meeting",
            "overflow_triggered": False,
            "participant_count": participant_state.participant_count,
            "participant_count_source": participant_state.participant_count_source,
            "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
            "meeting": {
                "room_name": room_name,
                "livekit_url": livekit_client_url,
                "participant_identity": identity,
                "participant_name": display_name,
                "participant_profile_image_url": participant_metadata.get("profile_image_url") or "",
                "token": token,
                "meet_embed_url": build_meet_embed_url(token, livekit_client_url),
                "meeting_capacity": session.meeting_capacity,
                "media_profile": realtime_config.to_meeting_dict(
                    participant_count=participant_state.participant_count,
                    meeting_capacity=session.meeting_capacity,
                ),
                "permissions": {
                    "can_present": permissions_set.can_present,
                    "can_speak": permissions_set.can_speak,
                    "can_use_microphone": permissions_set.can_speak,
                    "can_use_camera": permissions_set.can_present,
                    "can_share_screen": permissions_set.can_present,
                    "can_manage_presenters": permissions_set.can_manage_presenters,
                    "can_manage_participants": permissions_set.can_manage_presenters,
                },
                "presenter_user_ids": session.get_presenter_user_ids(),
                "speaker_user_ids": session.get_speaker_user_ids(),
            },
        }
        cache_room_participant_count(room_name, participant_state.participant_count + 1)
        _record_join_metric(result="success", mode="meeting", reason="ok")
        return api_response(success=True, message="Meeting join payload created.", data=data)


def browser_and_device(user_agent):
    """A short, readable browser and device for admins (no fingerprinting)."""
    ua = str(user_agent or "")
    browser = "Other"
    for marker, name in (
        ("VivoBrowser", "Vivo Browser"), ("MiuiBrowser", "Xiaomi Browser"), ("HeyTapBrowser", "HeyTap Browser"),
        ("SamsungBrowser", "Samsung Internet"), ("UCBrowser", "UC Browser"), ("OPR/", "Opera"), ("Edg/", "Edge"),
        ("FBAN", "Facebook app"), ("FB_IAB", "Facebook app"), ("Instagram", "Instagram app"), ("; wv)", "Android WebView"),
        ("Firefox/", "Firefox"), ("CriOS", "Chrome (iOS)"), ("Chrome/", "Chrome"), ("Safari/", "Safari"),
    ):
        if marker in ua:
            browser = name
            break
    if "iPhone" in ua or "iPad" in ua:
        device = "iPhone/iPad"
    elif "Android" in ua:
        device = "Android"
    elif "Windows" in ua:
        device = "Windows"
    elif "Macintosh" in ua:
        device = "Mac"
    elif "Linux" in ua or "X11" in ua:
        device = "Linux"
    else:
        device = "Other"
    return browser, device


def _store_playback_issue_report(*, session, user, payload, request):
    """Keep the report for the admin's live view and CSV (never fails the request)."""
    from .models import PlaybackIssueReport

    try:
        if PlaybackIssueReport.objects.filter(session_ref_id=session.pk, user_id=getattr(user, "pk", None)).count() >= 500:
            return  # one broken device must not flood the table; the log still has it
        user_agent = str(request.META.get("HTTP_USER_AGENT", "") or "")[:300]
        browser, device = browser_and_device(user_agent)
        quality = str(payload.get("quality", "") or "")
        if quality and not quality.endswith("p"):
            quality = f"{quality}p"
        PlaybackIssueReport.objects.create(
            session=session,
            session_ref_id=session.pk,
            session_title=str(session.title or "")[:255],
            user=user if getattr(user, "is_authenticated", False) else None,
            reason=str(payload.get("reason") or "")[:20],
            hls_error_type=str(payload.get("hls_error_type") or "")[:80],
            hls_error_details=str(payload.get("hls_error_details") or "")[:80],
            http_status=payload.get("http_status") or None,
            retry_attempt=int(payload.get("retry_attempt") or 0),
            quality=quality[:16],
            browser=browser,
            device=device,
            user_agent=user_agent,
        )
    except Exception:  # noqa: BLE001 - diagnostics must never break playback
        realtime_ops_logger.warning("Playback issue report not stored. session_id=%s", getattr(session, "pk", None), exc_info=True)


class RealtimeSessionBroadcastPlaybackIssueView(APIView):
    """Record client playback failures without changing viewer authorization."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=RealtimeBroadcastPlaybackIssueSerializer, responses={204: None})
    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )
        if session.session_type != RealtimeSession.TYPE_BROADCASTING:
            return api_response(
                success=False,
                message="Playback diagnostics are unavailable.",
                errors={"detail": "This endpoint is available only for broadcasting sessions."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        serializer = RealtimeBroadcastPlaybackIssueSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        realtime_ops_logger.warning(
            "REALTIME_PLAYBACK_FAILURE %s",
            {
                "event": "broadcast.playback.failure",
                "request_id": getattr(request, "request_id", None),
                "session_id": session.id,
                "user_id": request.user.id,
                "reason": payload["reason"],
                "hls_error_type": payload.get("hls_error_type", ""),
                "http_status": payload.get("http_status"),
                "retry_attempt": payload.get("retry_attempt", 0),
                "hls_error_details": payload.get("hls_error_details", ""),
                "quality": payload.get("quality", ""),
            },
        )
        _store_playback_issue_report(session=session, user=request.user, payload=payload, request=request)
        return HttpResponse(status=status.HTTP_204_NO_CONTENT)


class RealtimeSessionConnectionEventView(APIView):
    """Accept bounded client connection diagnostics for authorized attendees."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ClientIpScopedRateThrottle]
    throttle_scope = "realtime_connection_telemetry"

    @extend_schema(request=RealtimeConnectionEventSerializer, responses={204: None})
    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )

        serializer = RealtimeConnectionEventSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        record_realtime_connection_event(
            event=payload["event"],
            reason=payload["reason"],
            transport=payload["transport"],
            network=payload["network"],
            platform=payload["platform"],
            quality=payload["quality"],
        )
        if payload["event"] in {"disconnected", "connection_failed", "relay_fallback"}:
            realtime_ops_logger.warning(
                "REALTIME_CONNECTION_EVENT %s",
                {
                    "event": payload["event"],
                    "request_id": getattr(request, "request_id", None),
                    "session_id": session.id,
                    "user_id": request.user.id,
                    "reason": payload["reason"],
                    "transport": payload["transport"],
                    "network": payload["network"],
                    "platform": payload["platform"],
                    "quality": payload["quality"],
                    "retry_attempt": payload["retry_attempt"],
                    "elapsed_ms": payload["elapsed_ms"],
                },
            )
        return HttpResponse(status=status.HTTP_204_NO_CONTENT)


class RealtimeSessionOwncastStreamLaunchView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )
        if session.session_type != RealtimeSession.TYPE_BROADCASTING and not session.allow_overflow_broadcast:
            return api_response(
                success=False,
                message="Broadcast stream launch unavailable.",
                errors={"detail": "This endpoint is available only for broadcast-enabled sessions."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if session.status == RealtimeSession.STATUS_ENDED:
            return api_response(
                success=False,
                message="Broadcast stream launch unavailable.",
                errors={"detail": "This live session has ended."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        urls = resolve_broadcast_urls(session, request=request)
        stream_embed_url = str(urls.get("stream_embed_url") or "").strip()
        if not stream_embed_url:
            return api_response(
                success=False,
                message="Broadcast stream launch unavailable.",
                errors={"detail": "Broadcast stream URL is not configured for this session."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        launch_url = _build_owncast_stream_launch_url(
            session=session,
            user=request.user,
            request=request,
            stream_embed_url=stream_embed_url,
        )
        if not launch_url:
            return api_response(
                success=False,
                message="Broadcast stream launch unavailable.",
                errors={"detail": "Broadcast stream URL must be a public http/https URL."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        same_origin_urls = _build_same_origin_owncast_stream_urls(
            session=session,
            user=request.user,
            request=request,
        )
        if session.status == RealtimeSession.STATUS_LIVE:
            note_live_class_attendance(request.user, request.auth, session.pk)

        return api_response(
            success=True,
            message="Owncast stream launch URL prepared.",
            data={
                "launch_url": launch_url,
                "stream_embed_url": stream_embed_url,
                "same_origin_launch_url": same_origin_urls["launch_url"],
                "same_origin_hls_url": same_origin_urls["hls_url"],
                "expires_in_seconds": _owncast_stream_access_ttl_seconds(),
            },
        )


class RealtimeSessionOwncastChatLaunchView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )
        if session.session_type != RealtimeSession.TYPE_BROADCASTING:
            return api_response(
                success=False,
                message="Broadcast chat launch unavailable.",
                errors={"detail": "This endpoint is available only for broadcasting sessions."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not session.chat_enabled:
            return _owncast_chat_session_disabled_response()
        if not bool(getattr(settings, "OWNCAST_CHAT_BRIDGE_ENABLED", False)):
            return api_response(
                success=False,
                message="Broadcast chat bridge is disabled.",
                errors={"detail": "Enable OWNCAST_CHAT_BRIDGE_ENABLED to use personalized Owncast chat launch."},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        # Expired chat timeouts are released by the periodic
        # ``realtime.chat_timeouts`` worker hook, never on this hot path.
        urls = resolve_broadcast_urls(session, request=request)
        chat_embed_url = str(urls.get("chat_embed_url") or "").strip()
        chat_origin = _resolve_owncast_chat_origin(chat_embed_url)
        if not chat_origin:
            return api_response(
                success=False,
                message="Broadcast chat launch unavailable.",
                errors={"detail": "Broadcast chat URL is not configured for this session."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        platform_display_name = _resolve_owncast_display_name(request.user)
        platform_user_id = int(request.user.id)
        chat_identity = (
            OwncastChatIdentity.objects.filter(platform_user_id=platform_user_id)
            .order_by("-updated_at", "-id")
            .first()
        )
        if _is_owncast_chat_identity_disabled(chat_identity):
            return _owncast_chat_disabled_response()

        access_token = chat_identity.reveal_access_token() if chat_identity else ""
        chat_user = {}

        if not access_token:
            try:
                chat_user = register_owncast_chat_user(display_name=_owncast_chat_handle(request.user))
            except (OwncastConfigError, OwncastAdminError) as exc:
                return api_response(
                    success=False,
                    message="Unable to prepare broadcast chat session.",
                    errors={"detail": str(exc)},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            access_token = str(chat_user.get("access_token") or "").strip()

        if not access_token:
            return api_response(
                success=False,
                message="Unable to prepare broadcast chat session.",
                errors={"detail": "Owncast did not return a chat access token."},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        def persist_chat_identity(identity, *, token, owncast_user):
            if owncast_user:
                resolved_name = _owncast_display_name_for_storage(
                    owncast_user.get("display_name"),
                    platform_display_name=platform_display_name,
                ) or _owncast_display_name_for_storage(
                    getattr(identity, "owncast_display_name", ""),
                    platform_display_name=platform_display_name,
                )
                owncast_user_id = str(owncast_user.get("owncast_user_id") or "").strip()[:120]
            else:
                resolved_name = _owncast_display_name_for_storage(
                    getattr(identity, "owncast_display_name", ""),
                    platform_display_name=platform_display_name,
                )
                owncast_user_id = str(getattr(identity, "owncast_user_id", "") or "").strip()[:120]

            bridge_display_name = resolved_name
            resolved_name = resolved_name or _OWNCAST_PENDING_DISPLAY_NAME
            token_hash = OwncastChatIdentity.hash_access_token(token)
            access_token_secret = (
                OwncastChatIdentity.seal_access_token(token)
                if owncast_user
                else getattr(identity, "access_token_secret", "")
                or ""
            )
            identity_defaults = {
                "user": request.user,
                "platform_user_id": platform_user_id,
                "platform_email": str(getattr(request.user, "email", "") or "")[:254],
                "platform_full_name": str(getattr(request.user, "full_name", "") or "")[:255],
                "platform_role": str(getattr(request.user, "role", "") or "")[:40],
                "platform_display_name": platform_display_name[:120],
                "owncast_display_name": resolved_name[:120],
                "owncast_display_color": str(
                    owncast_user.get("display_color")
                    if owncast_user
                    else getattr(identity, "owncast_display_color", "")
                    or ""
                )[:32],
                "owncast_authenticated": bool(
                    owncast_user.get("authenticated")
                    if owncast_user
                    else getattr(identity, "owncast_authenticated", False)
                ),
                "launch_ip": str(resolve_client_ip(request) or "")[:64],
                "user_agent": str(request.META.get("HTTP_USER_AGENT", "") or "")[:255],
            }

            if identity:
                for field, value in identity_defaults.items():
                    setattr(identity, field, value)
                identity.session = session
                identity.owncast_user_id = owncast_user_id
                identity.access_token_hash = token_hash
                identity.access_token_secret = access_token_secret
                identity.save(
                    update_fields=[
                        "session",
                        "user",
                        "platform_user_id",
                        "platform_email",
                        "platform_full_name",
                        "platform_role",
                        "platform_display_name",
                        "owncast_user_id",
                        "owncast_display_name",
                        "owncast_display_color",
                        "owncast_authenticated",
                        "access_token_hash",
                        "access_token_secret",
                        "launch_ip",
                        "user_agent",
                        "updated_at",
                    ]
                )
                return identity, resolved_name, bridge_display_name

            created_identity = OwncastChatIdentity.objects.create(
                session=session,
                owncast_user_id=owncast_user_id,
                access_token_hash=token_hash,
                access_token_secret=access_token_secret,
                **identity_defaults,
            )
            return created_identity, resolved_name, bridge_display_name

        try:
            chat_identity, resolved_display_name, bridge_display_name = persist_chat_identity(
                chat_identity,
                token=access_token,
                owncast_user=chat_user,
            )
        except IntegrityError:
            chat_identity = OwncastChatIdentity.objects.get(platform_user_id=platform_user_id)
            persisted_access_token = chat_identity.reveal_access_token()
            if persisted_access_token:
                access_token = persisted_access_token
                chat_user = {}
            chat_identity, resolved_display_name, bridge_display_name = persist_chat_identity(
                chat_identity,
                token=access_token,
                owncast_user=chat_user,
            )

        bridge_payload = signing.dumps(
            {
                "access_token": access_token,
                "display_name": bridge_display_name,
                "platform_display_name": platform_display_name,
                "next_path": _OWNCAST_CHAT_BRIDGE_NEXT_PATH,
                "session_id": int(session.id),
                "user_id": int(request.user.id),
                "identity_id": int(chat_identity.id),
            },
            salt=_OWNCAST_CHAT_BRIDGE_SIGNING_SALT,
            compress=True,
        )
        launch_url = f"{chat_origin}/api/realtime/owncast/chat-bridge/?token={quote(bridge_payload, safe='')}"
        return api_response(
            success=True,
            message="Owncast chat launch URL prepared.",
            data={
                "launch_url": launch_url,
                "chat_embed_url": chat_embed_url,
                "display_name": resolved_display_name,
                "expires_in_seconds": _owncast_chat_bridge_ttl_seconds(),
            },
        )


def _serialize_owncast_identity(identity, *, disabled_ids, moderator_ids):
    is_timeout_active = bool(
        identity.owncast_timeout_until
        and identity.owncast_timeout_until > timezone.now()
        and identity.owncast_disabled_at
    )
    return {
        "id": identity.id,
        "owncast_user_id": identity.owncast_user_id,
        "owncast_display_name": identity.owncast_display_name,
        "platform_user_id": identity.platform_user_id,
        "platform_email": identity.platform_email,
        "platform_full_name": identity.platform_full_name,
        "platform_role": identity.platform_role,
        "last_session_id": identity.session_id,
        "last_session_title": str(identity.session or "") if identity.session_id else "",
        "bridge_used_at": identity.bridge_used_at,
        "launch_ip": identity.launch_ip,
        "is_disabled": bool(identity.owncast_user_id in disabled_ids or identity.owncast_disabled_at),
        "is_timeout_active": is_timeout_active,
        "timeout_until": identity.owncast_timeout_until,
        "is_moderator": bool(identity.owncast_user_id in moderator_ids or identity.owncast_is_moderator),
        "updated_at": identity.updated_at,
        "is_platform_mapped": True,
    }


def _serialize_unmapped_owncast_identity(user_payload, *, disabled_ids, moderator_ids):
    owncast_user_id = str(user_payload.get("id") or "").strip()
    return {
        "id": f"owncast:{owncast_user_id}",
        "owncast_user_id": owncast_user_id,
        "owncast_display_name": str(user_payload.get("display_name") or "").strip(),
        "platform_user_id": None,
        "platform_email": "",
        "platform_full_name": "",
        "platform_role": "",
        "last_session_id": None,
        "last_session_title": "",
        "bridge_used_at": None,
        "launch_ip": "",
        "is_disabled": bool(owncast_user_id in disabled_ids or user_payload.get("is_disabled")),
        "is_timeout_active": False,
        "timeout_until": None,
        "is_moderator": bool(owncast_user_id in moderator_ids or user_payload.get("is_moderator")),
        "updated_at": None,
        "is_platform_mapped": False,
    }


def _build_owncast_chat_moderation_payload(*, session, request):
    release_expired_owncast_chat_timeouts()
    sync_result = sync_owncast_chat_identities_from_recent_messages(limit=500, timeout=5)
    messages = fetch_owncast_chat_messages_admin(limit=100, timeout=5)
    disabled_users = fetch_owncast_disabled_chat_users(timeout=5)
    moderator_users = fetch_owncast_moderator_chat_users(timeout=5)
    ip_bans = fetch_owncast_ip_bans(timeout=5)

    disabled_ids = {str(user.get("id") or "").strip() for user in disabled_users if user.get("id")}
    moderator_ids = {str(user.get("id") or "").strip() for user in moderator_users if user.get("id")}
    message_user_ids = {
        str(message.get("user", {}).get("id") or "").strip()
        for message in messages
        if message.get("user", {}).get("id")
    }
    relevant_user_ids = disabled_ids | moderator_ids | message_user_ids

    identities = OwncastChatIdentity.objects.select_related("session", "user")
    if relevant_user_ids:
        identities = identities.filter(Q(owncast_user_id__in=relevant_user_ids) | Q(session=session))
    else:
        identities = identities.filter(session=session)
    identities = identities.exclude(owncast_user_id="").order_by("-updated_at", "-id")[:200]

    serialized_identities = [
        _serialize_owncast_identity(
            identity,
            disabled_ids=disabled_ids,
            moderator_ids=moderator_ids,
        )
        for identity in identities
    ]
    mapped_ids = {
        str(identity.get("owncast_user_id") or "").strip()
        for identity in serialized_identities
        if identity.get("owncast_user_id")
    }
    participant_users = {}
    for message in messages:
        user_payload = message.get("user") if isinstance(message.get("user"), dict) else {}
        user_id = str(user_payload.get("id") or "").strip()
        if user_id:
            participant_users[user_id] = user_payload
    for user_payload in disabled_users + moderator_users:
        user_id = str(user_payload.get("id") or "").strip()
        if user_id:
            participant_users[user_id] = {**participant_users.get(user_id, {}), **user_payload}
    serialized_identities.extend(
        _serialize_unmapped_owncast_identity(
            user_payload,
            disabled_ids=disabled_ids,
            moderator_ids=moderator_ids,
        )
        for user_id, user_payload in participant_users.items()
        if user_id not in mapped_ids
    )

    return {
        "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
        "chat_enabled": bool(session.chat_enabled),
        "sync": sync_result,
        "identities": serialized_identities,
        "recent_messages": messages,
        "disabled_users": disabled_users,
        "moderator_users": moderator_users,
        "ip_bans": ip_bans,
        "available_actions": [
            "ban_user",
            "unban_user",
            "timeout_user",
            "grant_moderator",
            "revoke_moderator",
            "hide_messages",
            "show_messages",
            "ban_ip",
            "unban_ip",
            "sync_handles",
            "enable_chat",
            "disable_chat",
        ],
    }


def _overlay_owncast_moderation_action(data, *, action, owncast_user_id="", message_ids=None):
    if not isinstance(data, dict):
        return data

    if action == RealtimeOwncastChatModerationActionSerializer.ACTION_ENABLE_CHAT:
        data["chat_enabled"] = True
    elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_DISABLE_CHAT:
        data["chat_enabled"] = False

    if action in {
        RealtimeOwncastChatModerationActionSerializer.ACTION_BAN_USER,
        RealtimeOwncastChatModerationActionSerializer.ACTION_UNBAN_USER,
        RealtimeOwncastChatModerationActionSerializer.ACTION_TIMEOUT_USER,
    }:
        disabled = action != RealtimeOwncastChatModerationActionSerializer.ACTION_UNBAN_USER
        for identity in data.get("identities") or []:
            if str(identity.get("owncast_user_id") or "").strip() == owncast_user_id:
                identity["is_disabled"] = disabled
                identity["is_timeout_active"] = (
                    action == RealtimeOwncastChatModerationActionSerializer.ACTION_TIMEOUT_USER
                )

    if action in {
        RealtimeOwncastChatModerationActionSerializer.ACTION_HIDE_MESSAGES,
        RealtimeOwncastChatModerationActionSerializer.ACTION_SHOW_MESSAGES,
    }:
        hidden = action == RealtimeOwncastChatModerationActionSerializer.ACTION_HIDE_MESSAGES
        target_ids = {str(message_id).strip() for message_id in (message_ids or [])}
        for message in data.get("recent_messages") or []:
            if str(message.get("id") or "").strip() in target_ids:
                message["is_hidden"] = hidden
                message["visible"] = not hidden
                message["hidden_at"] = timezone.now().isoformat() if hidden else ""
    return data


class RealtimeSessionOwncastChatModerationView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _get_session(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        if not _can_manage_session(request.user, session):
            return session, api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can moderate broadcast chat."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if session.session_type != RealtimeSession.TYPE_BROADCASTING:
            return session, api_response(
                success=False,
                message="Broadcast chat moderation unavailable.",
                errors={"detail": "Chat moderation is available only for broadcasting sessions."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return session, None

    def get(self, request, pk):
        session, error_response = self._get_session(request, pk)
        if error_response:
            return error_response
        try:
            data = _build_owncast_chat_moderation_payload(session=session, request=request)
        except (OwncastConfigError, OwncastAdminError) as exc:
            return api_response(
                success=False,
                message="Unable to load Owncast chat moderation state.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return api_response(success=True, message="Owncast chat moderation state fetched.", data=data)

    def post(self, request, pk):
        session, error_response = self._get_session(request, pk)
        if error_response:
            return error_response

        serializer = RealtimeOwncastChatModerationActionSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                success=False,
                message="Owncast chat moderation action failed.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        action = serializer.validated_data["action"]
        owncast_user_id = str(serializer.validated_data.get("owncast_user_id") or "").strip()
        message_ids = serializer.validated_data.get("message_ids") or []
        ip_address = str(serializer.validated_data.get("ip_address") or "").strip()
        duration_seconds = int(serializer.validated_data.get("duration_seconds") or 0)
        now = timezone.now()
        owncast_result = {}

        try:
            if action in {
                RealtimeOwncastChatModerationActionSerializer.ACTION_ENABLE_CHAT,
                RealtimeOwncastChatModerationActionSerializer.ACTION_DISABLE_CHAT,
            }:
                chat_enabled = action == RealtimeOwncastChatModerationActionSerializer.ACTION_ENABLE_CHAT
                owncast_result = set_owncast_chat_enabled(enabled=chat_enabled)
                RealtimeSession.objects.filter(pk=session.pk).update(
                    chat_enabled=chat_enabled,
                    updated_at=now,
                )
                session.chat_enabled = chat_enabled
                log_security_event(
                    "realtime.owncast_chat.toggled",
                    request=request,
                    session_id=session.id,
                    chat_enabled=chat_enabled,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_SYNC_HANDLES:
                sync_owncast_chat_identities_from_recent_messages(limit=500, timeout=5)
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_BAN_USER:
                owncast_result = owncast_set_chat_user_enabled(owncast_user_id=owncast_user_id, enabled=False)
                OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id).update(
                    owncast_disabled_at=now,
                    owncast_timeout_until=None,
                    updated_at=now,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_UNBAN_USER:
                owncast_result = owncast_set_chat_user_enabled(owncast_user_id=owncast_user_id, enabled=True)
                OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id).update(
                    owncast_disabled_at=None,
                    owncast_timeout_until=None,
                    updated_at=now,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_TIMEOUT_USER:
                timeout_until = now + timedelta(seconds=duration_seconds)
                owncast_result = owncast_set_chat_user_enabled(owncast_user_id=owncast_user_id, enabled=False)
                OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id).update(
                    owncast_disabled_at=now,
                    owncast_timeout_until=timeout_until,
                    updated_at=now,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_GRANT_MODERATOR:
                owncast_result = owncast_set_chat_user_moderator(
                    owncast_user_id=owncast_user_id,
                    is_moderator=True,
                )
                OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id).update(
                    owncast_is_moderator=True,
                    updated_at=now,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_REVOKE_MODERATOR:
                owncast_result = owncast_set_chat_user_moderator(
                    owncast_user_id=owncast_user_id,
                    is_moderator=False,
                )
                OwncastChatIdentity.objects.filter(owncast_user_id=owncast_user_id).update(
                    owncast_is_moderator=False,
                    updated_at=now,
                )
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_HIDE_MESSAGES:
                owncast_result = owncast_set_chat_message_visibility(message_ids=message_ids, visible=False)
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_SHOW_MESSAGES:
                owncast_result = owncast_set_chat_message_visibility(message_ids=message_ids, visible=True)
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_BAN_IP:
                owncast_result = owncast_ban_ip_address(ip_address=ip_address)
            elif action == RealtimeOwncastChatModerationActionSerializer.ACTION_UNBAN_IP:
                owncast_result = owncast_remove_ip_ban(ip_address=ip_address)
        except (OwncastConfigError, OwncastAdminError) as exc:
            return api_response(
                success=False,
                message="Owncast chat moderation action failed.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            data = _build_owncast_chat_moderation_payload(session=session, request=request)
        except (OwncastConfigError, OwncastAdminError):
            data = {"owncast_result": owncast_result}
        data = _overlay_owncast_moderation_action(
            data,
            action=action,
            owncast_user_id=owncast_user_id,
            message_ids=message_ids,
        )
        return api_response(success=True, message="Owncast chat moderation action applied.", data=data)


class RealtimeOwncastChatBridgeView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request):
        token = str(request.query_params.get("token") or "").strip()
        if not token:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Missing chat bridge token."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = _decode_owncast_chat_bridge_payload(token)
        except signing.BadSignature:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge token is invalid or expired."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        bridge_session = _owncast_chat_bridge_session(payload)
        if bridge_session is None:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge session could not be verified."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not bridge_session.chat_enabled:
            return _owncast_chat_session_disabled_response()

        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge token did not include an access token."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        display_name = str(payload.get("display_name") or "").strip()[:80]
        try:
            identity_id = int(payload.get("identity_id") or 0)
        except (TypeError, ValueError):
            identity_id = 0
        if identity_id > 0:
            identity = OwncastChatIdentity.objects.filter(pk=identity_id).first()
            if _is_owncast_chat_identity_disabled(identity):
                return _owncast_chat_disabled_response()
            now = timezone.now()
            OwncastChatIdentity.objects.filter(pk=identity_id).update(
                bridge_used_at=now,
                updated_at=now,
            )

        response = _render_owncast_chat_bridge_html(
            bridge_token=token,
            access_token=access_token,
            display_name=display_name,
            platform_display_name=str(payload.get("platform_display_name") or "").strip()[:80],
            next_path=_OWNCAST_CHAT_BRIDGE_NEXT_PATH,
        )
        try:
            user_id = int(payload.get("user_id") or 0)
        except (TypeError, ValueError):
            user_id = 0
        if user_id <= 0:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge token is missing user details."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return _set_owncast_stream_access_cookie(
            response,
            session_id=bridge_session.id,
            user_id=user_id,
            request=request,
        )

    def post(self, request):
        token = str(request.data.get("token") or "").strip()
        display_name = _clean_owncast_display_name(request.data.get("display_name"))
        if not token or not display_name:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge token and Owncast display name are required."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = _decode_owncast_chat_bridge_payload(token)
        except signing.BadSignature:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge token is invalid or expired."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        bridge_session = _owncast_chat_bridge_session(payload)
        if bridge_session is None:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge session could not be verified."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not bridge_session.chat_enabled:
            return _owncast_chat_session_disabled_response()

        try:
            identity_id = int(payload.get("identity_id") or 0)
            platform_user_id = int(payload.get("user_id") or 0)
        except (TypeError, ValueError):
            identity_id = 0
            platform_user_id = 0

        access_token = str(payload.get("access_token") or "").strip()
        display_name = _owncast_display_name_for_storage(
            display_name,
            platform_display_name=str(payload.get("platform_display_name") or ""),
        )
        if not display_name:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Owncast display name could not be verified as a chat handle."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        token_hash = OwncastChatIdentity.hash_access_token(access_token)
        identity = (
            OwncastChatIdentity.objects.filter(
                pk=identity_id,
                platform_user_id=platform_user_id,
            )
            .exclude(access_token_hash="")
            .first()
        )
        if not identity or identity.access_token_hash != token_hash:
            return api_response(
                success=False,
                message="Invalid chat bridge request.",
                errors={"detail": "Chat bridge identity could not be verified."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if _is_owncast_chat_identity_disabled(identity):
            return _owncast_chat_disabled_response()

        if identity.owncast_display_name != display_name:
            identity.owncast_display_name = display_name
            identity.updated_at = timezone.now()
            identity.save(update_fields=["owncast_display_name", "updated_at"])

        return api_response(
            success=True,
            message="Owncast display name synced.",
            data={"display_name": display_name},
        )


class RealtimeOwncastStreamBridgeView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request):
        token = str(request.query_params.get("token") or "").strip()
        if not token:
            return api_response(
                success=False,
                message="Invalid stream bridge request.",
                errors={"detail": "Missing stream bridge token."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payload = signing.loads(
                token,
                max_age=_owncast_stream_access_ttl_seconds(),
                salt=_OWNCAST_STREAM_BRIDGE_SIGNING_SALT,
            )
        except signing.BadSignature:
            return api_response(
                success=False,
                message="Invalid stream bridge request.",
                errors={"detail": "Stream bridge token is invalid or expired."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        expected_user_agent_hash = str(payload.get("user_agent_hash") or "").strip()
        if expected_user_agent_hash and expected_user_agent_hash != _request_user_agent_hash(request):
            return api_response(
                success=False,
                message="Invalid stream bridge request.",
                errors={"detail": "Stream bridge token does not match this browser."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            session_id = int(payload.get("session_id") or 0)
            user_id = int(payload.get("user_id") or 0)
        except (TypeError, ValueError):
            session_id = 0
            user_id = 0
        if session_id <= 0 or user_id <= 0:
            return api_response(
                success=False,
                message="Invalid stream bridge request.",
                errors={"detail": "Stream bridge token is missing session details."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        next_path = str(payload.get("next_path") or _OWNCAST_STREAM_BRIDGE_NEXT_PATH)
        if not next_path.startswith("/") or next_path.startswith("//"):
            next_path = _OWNCAST_STREAM_BRIDGE_NEXT_PATH

        response = HttpResponseRedirect(next_path)
        response["Cache-Control"] = "no-store, max-age=0"
        response["Cross-Origin-Resource-Policy"] = "cross-origin"
        response["Cross-Origin-Embedder-Policy"] = "unsafe-none"
        response["Cross-Origin-Opener-Policy"] = "unsafe-none"
        response.xframe_options_exempt = True
        return _set_owncast_stream_access_cookie(
            response,
            session_id=session_id,
            user_id=user_id,
            request=request,
        )


class RealtimeOwncastStreamAccessView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request):
        cookie_value = str(request.COOKIES.get(_owncast_stream_access_cookie_name()) or "").strip()
        if not cookie_value:
            return HttpResponse(status=401)

        try:
            payload = signing.loads(
                cookie_value,
                max_age=_owncast_stream_access_ttl_seconds(),
                salt=_OWNCAST_STREAM_ACCESS_SIGNING_SALT,
            )
            session_id = int(payload.get("session_id") or 0)
            user_id = int(payload.get("user_id") or 0)
        except (signing.BadSignature, TypeError, ValueError):
            return HttpResponse(status=401)

        cache_key = _owncast_stream_auth_cache_key(cookie_value)
        # An ended class skips the cache so its viewers are cut off at once.
        if cache.get(cache_key) == f"{session_id}:{user_id}" and not live_lifecycle.stream_closed(session_id):
            response = HttpResponse(status=204)
            response["Cache-Control"] = "no-store, max-age=0"
            return response

        session = RealtimeSession.objects.with_related().filter(pk=session_id).first()
        user = User.objects.filter(pk=user_id, is_active=True).first()
        if not session or not user or session.status == RealtimeSession.STATUS_ENDED:
            return HttpResponse(status=401)
        if session.session_type != RealtimeSession.TYPE_BROADCASTING and not session.allow_overflow_broadcast:
            return HttpResponse(status=401)

        access_decision = get_access_decision(session, user)
        if not access_decision.allowed:
            return HttpResponse(status=403)
        # One feed, one class on air: if a later class (another batch) is live,
        # this older class's viewers must not see it.
        if session.session_type == RealtimeSession.TYPE_BROADCASTING and live_lifecycle.newer_broadcast_on_air(session):
            return HttpResponse(status=403)

        cache.set(
            cache_key,
            f"{session_id}:{user_id}",
            timeout=_owncast_stream_auth_cache_ttl_seconds(),
        )
        response = HttpResponse(status=204)
        response["Cache-Control"] = "no-store, max-age=0"
        return response


class RealtimeSessionEndView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can end this session."},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        # Phase 2: the one idempotent End (CAS to ENDED, stream stopped,
        # recording finalize, OBS key re-sync, and a live.ended outbox event
        # that stops the LiveKit egress and deletes the room in the worker).
        is_admin = bool(getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False))
        reason = live_lifecycle.END_REASON_HOST
        if is_admin and request.user.id != session.host_id and not session.is_instructor_owner(request.user):
            reason = live_lifecycle.END_REASON_ADMIN
        result = live_lifecycle.end_session(session.pk, reason=reason, actor=request.user, request=request)
        session = RealtimeSession.objects.with_related().get(pk=result.session.pk)

        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="Realtime session ended.", data=data)


class RealtimeSessionPresenterPermissionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk, permission_action):
        return _update_participant_permission(
            request=request,
            pk=pk,
            permission_action=permission_action,
            permission_kind="presenter",
        )


class RealtimeSessionSpeakerPermissionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk, permission_action):
        return _update_participant_permission(
            request=request,
            pk=pk,
            permission_action=permission_action,
            permission_kind="speaker",
        )


def _update_participant_permission(*, request, pk, permission_action, permission_kind):
    session = get_object_or_404(RealtimeSession, pk=pk)
    if not _can_manage_session(request.user, session):
        return api_response(
            success=False,
            message="Access denied.",
            errors={"detail": "Only host, assigned instructor, or admin can manage participant permissions."},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if session.session_type not in {RealtimeSession.TYPE_MEETING, RealtimeSession.TYPE_BROADCASTING}:
        return api_response(
            success=False,
            message="Participant control unavailable.",
            errors={"detail": "Participant permissions are supported for meeting and broadcast sessions only."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if permission_action not in {"grant", "revoke"}:
        return api_response(
            success=False,
            message="Invalid participant permission action.",
            errors={"detail": "Action must be grant or revoke."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    serializer = RealtimePresenterPermissionSerializer(data=request.data)
    if not serializer.is_valid():
        return api_response(
            success=False,
            message="Participant permission update failed.",
            errors=serializer.errors,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target_user_id = serializer.validated_data["user_id"]
    target_user = User.objects.filter(pk=target_user_id, is_active=True).first()
    if not target_user:
        return api_response(
            success=False,
            message="Participant permission update failed.",
            errors={"detail": "Target user not found or inactive."},
            status_code=status.HTTP_404_NOT_FOUND,
        )

    target_label = "Stage" if permission_kind == "presenter" else "Mic"
    try:
        if permission_kind == "presenter":
            actor = session.grant_presenter if permission_action == "grant" else session.revoke_presenter
            presenter_ids = actor(target_user_id)
            speaker_ids = session.get_speaker_user_ids()
            allow_presenter = bool(
                session.is_moderator_allowed(target_user) or target_user_id in presenter_ids
            )
            allow_microphone = bool(
                session.is_moderator_allowed(target_user) or target_user_id in speaker_ids
            )
            live_update = apply_live_presenter_permission_update(
                session=session,
                target_user_id=target_user_id,
                allow_presenter=allow_presenter,
                allow_microphone=allow_microphone,
            )
        else:
            actor = session.grant_speaker if permission_action == "grant" else session.revoke_speaker
            speaker_ids = actor(target_user_id)
            presenter_ids = session.get_presenter_user_ids()
            allow_presenter = bool(
                session.is_moderator_allowed(target_user) or target_user_id in presenter_ids
            )
            allow_microphone = bool(
                session.is_moderator_allowed(target_user) or target_user_id in speaker_ids
            )
            live_update = apply_live_speaker_permission_update(
                session=session,
                target_user_id=target_user_id,
                allow_presenter=allow_presenter,
                allow_microphone=allow_microphone,
            )
    except DjangoValidationError as exc:
        error_payload = {"detail": str(exc)}
        if hasattr(exc, "message_dict") and exc.message_dict:
            error_payload = exc.message_dict
        return api_response(
            success=False,
            message="Participant permission update failed.",
            errors=error_payload,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if permission_action == "grant":
        message = f"{target_label} access granted."
    else:
        message = f"{target_label} access revoked."

    note = "Permission update saved."
    connected_matches = int(live_update.get("connected_matches") or 0)
    if connected_matches <= 0:
        note = "Permission saved. The user is not currently connected; it will apply on next join."
    elif live_update.get("applied"):
        note = "Permission applied instantly for connected participant sessions."
    elif permission_kind == "speaker":
        note = "Permission saved. Live update was partial; ask the participant to toggle microphone once."
    else:
        note = "Permission saved. Live update was partial; ask the participant to refresh camera/screen sharing."

    data = {
        "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
        "presenter_user_ids": presenter_ids,
        "speaker_user_ids": speaker_ids,
        "updated_user": {
            "id": target_user.id,
            "email": target_user.email,
            "full_name": target_user.full_name,
            "role": target_user.role,
        },
        "updated_permission": permission_kind,
        "note": note,
        "live_update": live_update,
    }
    return api_response(success=True, message=message, data=data)


class RealtimeSessionHostTokenView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can start browser publishing."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        realtime_config = RealtimeConfiguration.get_solo()
        canonical_obs_key = str(session.default_obs_stream_key() or "").strip()
        if session.stream_service == RealtimeSession.STREAM_SERVICE_OBS and canonical_obs_key:
            if str(session.obs_stream_key or "").strip() != canonical_obs_key:
                session.obs_stream_key = canonical_obs_key
                session.save(update_fields=["obs_stream_key", "updated_at"])
        if session.stream_service == RealtimeSession.STREAM_SERVICE_OBS:
            return api_response(
                success=True,
                message="OBS stream details ready.",
                data={
                    "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
                    "stream_service": session.stream_service,
                    "broadcast_profile": realtime_config.to_broadcast_dict(
                        audience_count=session.max_audience,
                        max_audience=session.max_audience,
                    ),
                    "obs": {
                        "stream_server_url": resolve_obs_stream_server_url(request=request, session=session),
                        "stream_key": canonical_obs_key,
                    },
                },
            )

        if not is_livekit_configured():
            return api_response(
                success=False,
                message="Meeting service unavailable.",
                errors={
                    "detail": (
                        "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY, "
                        "and LIVEKIT_API_SECRET in backend environment variables."
                    )
                },
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        token_payload = build_host_publisher_token(session=session, user=request.user)
        livekit_client_url = resolve_livekit_client_url(request=request)
        return api_response(
            success=True,
            message="Host publisher token created.",
            data={
                "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
                "stream_service": session.stream_service,
                "livekit_url": livekit_client_url,
                "room_name": session.livekit_room_name or session.room_name,
                "participant_identity": token_payload["identity"],
                "token": token_payload["token"],
                # Phase 2: readiness probe for the in-app host notice, and the
                # reconnect grace the studio can rely on.
                "preflight": _latest_preflight_or_none(),
                "host_grace_seconds": live_lifecycle.host_grace_seconds(),
                "broadcast_profile": realtime_config.to_broadcast_dict(
                    audience_count=session.max_audience,
                    max_audience=session.max_audience,
                ),
                "obs": {
                    "stream_server_url": resolve_obs_stream_server_url(request=request, session=session),
                    "stream_key": canonical_obs_key,
                },
            },
        )


def _latest_preflight_or_none():
    try:
        from .preflight import latest_preflight

        return latest_preflight()
    except Exception:  # noqa: BLE001
        return None


def _host_egress_lock_key(session_id):
    return f"realtime:host-egress:{session_id}:lock"


def _host_egress_check_cache_key(session_id):
    return f"realtime:host-egress:{session_id}:last-check"


def _host_egress_restart_count_cache_key(session_id):
    return f"realtime:host-egress:{session_id}:auto-restarts"


def _check_host_broadcast_egress(session):
    """LiveKit's view of the session's broadcast egress (never raises)."""
    if not str(session.livekit_egress_id or "").strip():
        return {"running": False, "status": "EGRESS_MISSING", "error": ""}
    try:
        return get_broadcast_egress_status(egress_id=session.livekit_egress_id)
    except (LiveKitConfigError, LiveKitEgressError) as exc:
        return {"running": None, "status": "EGRESS_UNVERIFIED", "error": str(exc)[:500]}


EGRESS_RESTART_STARTED = "started"
EGRESS_RESTART_BUSY = "busy"
EGRESS_RESTART_SUPERSEDED = "superseded"
EGRESS_RESTART_FAILED = "failed"


def _host_egress_state_matches(session_id, *, expected_stream_status, expected_egress_id):
    """Re-read the session under a row lock: is it still in the state the caller judged?

    The row lock is held only for this read (no network I/O inside it), so it
    orders this check against a concurrent Stop/End/restart write.
    """
    with transaction.atomic():
        row = (
            RealtimeSession.objects.select_for_update()
            .filter(pk=session_id)
            .values("status", "stream_status", "livekit_egress_id")
            .first()
        )
    if not row:
        return False
    return (
        row["status"] != RealtimeSession.STATUS_ENDED
        and row["stream_status"] == expected_stream_status
        and (row["livekit_egress_id"] or "") == expected_egress_id
    )


def _host_egress_compare_and_set(session_id, *, expected_stream_status, expected_egress_id, exclude_ended, **values):
    """Atomically update the session only if it is still in the expected stream state."""
    queryset = RealtimeSession.objects.filter(
        pk=session_id,
        stream_status=expected_stream_status,
        livekit_egress_id=expected_egress_id,
    )
    if exclude_ended:
        queryset = queryset.exclude(status=RealtimeSession.STATUS_ENDED)
    return queryset.update(updated_at=timezone.now(), **values) == 1


def _mark_host_stream_failed_if_current(session, *, expected_egress_id, message):
    """Mark a live Host Studio stream failed unless Stop/End/a restart moved it meanwhile."""
    updated = _host_egress_compare_and_set(
        session.id,
        expected_stream_status=RealtimeSession.STREAM_LIVE,
        expected_egress_id=expected_egress_id,
        exclude_ended=False,
        stream_status=RealtimeSession.STREAM_FAILED,
        livekit_egress_error=str(message or "")[:1000],
    )
    session.refresh_from_db()
    return updated


def _stop_orphan_host_egress(*, session_id, egress_id, reason):
    try:
        stop_room_broadcast_egress(egress_id=egress_id)
    except (LiveKitConfigError, LiveKitEgressError) as exc:
        realtime_ops_logger.error(
            "Could not stop superseded host broadcast egress. session_id=%s egress_id=%s reason=%s error=%s",
            session_id,
            egress_id,
            reason,
            exc,
        )
        return
    realtime_ops_logger.warning(
        "Stopped superseded host broadcast egress. session_id=%s egress_id=%s reason=%s",
        session_id,
        egress_id,
        reason,
    )


def _restart_host_broadcast_egress(*, session, request, rtmp_target_url, expected_stream_status, publisher_user_id=None):
    """Replace the session's broadcast egress with a new one (single-flight, compare-and-set).

    ``session`` is the caller's (possibly stale) snapshot: its ``livekit_egress_id``
    is the egress the caller judged dead and ``expected_stream_status`` the stream
    state it saw. The replacement only goes ahead -- and is only recorded -- while
    the database still shows exactly that state, so a Stop/End or another
    restarter that won the race is never overridden:

    * before touching LiveKit the session is re-read under a row lock (released
      before any network call) and the restart is abandoned if it moved;
    * the new egress is recorded with a conditional UPDATE on the same state; if
      that matches nothing (stopped, ended or replaced while LiveKit was starting
      it) the new egress is stopped again so nothing double-publishes to Owncast.

    Returns ``(outcome, error)`` with outcome one of ``EGRESS_RESTART_*``.
    ``request`` may be None (worker: async Go Live, live reconciler); then
    ``publisher_user_id`` names the host whose studio publishes.
    """
    expected_egress_id = session.livekit_egress_id or ""
    if publisher_user_id is None:
        publisher_user_id = getattr(getattr(request, "user", None), "id", None) or session.host_id
    lock_key = _host_egress_lock_key(session.id)
    lock_timeout = int(getattr(settings, "LIVEKIT_EGRESS_TWIRP_TIMEOUT_SECONDS", 60) or 60) * 2 + 10
    lock_token = uuid.uuid4().hex
    if not cache.add(lock_key, lock_token, timeout=lock_timeout):
        return EGRESS_RESTART_BUSY, ""
    try:
        if not _host_egress_state_matches(
            session.id,
            expected_stream_status=expected_stream_status,
            expected_egress_id=expected_egress_id,
        ):
            realtime_ops_logger.info(
                "Host broadcast egress restart abandoned; the stream changed meanwhile. session_id=%s egress_id=%s",
                session.id,
                expected_egress_id or "-",
            )
            return EGRESS_RESTART_SUPERSEDED, ""
        if expected_egress_id.strip():
            try:
                stop_room_broadcast_egress(egress_id=expected_egress_id.strip())
            except (LiveKitConfigError, LiveKitEgressError):
                pass  # Already ended; LiveKit refuses to stop a finished egress.
        try:
            egress_id = start_room_broadcast_egress(
                room_name=session.livekit_room_name or session.room_name,
                rtmp_target_url=rtmp_target_url,
                participant_identity=build_host_publisher_identity(publisher_user_id, session.id),
                session_id=session.id,
            )
        except (LiveKitConfigError, LiveKitEgressError) as exc:
            _host_egress_compare_and_set(
                session.id,
                expected_stream_status=expected_stream_status,
                expected_egress_id=expected_egress_id,
                exclude_ended=False,
                stream_status=RealtimeSession.STREAM_FAILED,
                livekit_egress_error=str(exc)[:1000],
            )
            return EGRESS_RESTART_FAILED, str(exc) or "LiveKit egress could not be started."
        claimed = _host_egress_compare_and_set(
            session.id,
            expected_stream_status=expected_stream_status,
            expected_egress_id=expected_egress_id,
            exclude_ended=True,
            stream_status=RealtimeSession.STREAM_LIVE,
            livekit_egress_id=egress_id or "",
            livekit_egress_error="",
            stream_interrupted_at=None,
        )
        if not claimed:
            # Stopped, ended or restarted elsewhere while LiveKit started this one.
            _stop_orphan_host_egress(session_id=session.id, egress_id=egress_id, reason="state_changed_during_start")
            return EGRESS_RESTART_SUPERSEDED, ""
        cache.delete(_host_egress_check_cache_key(session.id))
        realtime_ops_logger.info(
            "Host broadcast egress started. session_id=%s egress_id=%s replaced=%s",
            session.id,
            egress_id,
            expected_egress_id or "-",
        )
        return EGRESS_RESTART_STARTED, ""
    finally:
        if cache.get(lock_key) == lock_token:
            cache.delete(lock_key)


class RealtimeSessionStreamStartView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can start streaming."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if session.status == RealtimeSession.STATUS_ENDED:
            return api_response(
                success=False,
                message="Session has ended.",
                errors={"detail": "This session has ended. Create a new broadcast to go live again."},
                status_code=status.HTTP_409_CONFLICT,
            )

        rtmp_target_url = session.resolve_stream_target_url()
        if not rtmp_target_url:
            return api_response(
                success=False,
                message="Streaming target unavailable.",
                errors={
                    "detail": (
                        "Set OWNCAST_RTMP_TARGET in backend environment. "
                        "Example: rtmp://owncast:1935/live/<stream-key>"
                    )
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if session.stream_service == RealtimeSession.STREAM_SERVICE_OBS:
                return self._prepare_obs_stream(request, session)
            return self._start_host_studio_stream(request, session, rtmp_target_url)
        except InvalidRealtimeTransition as exc:
            # A concurrent start/stop moved the session underneath this request.
            return api_response(
                success=False,
                message="Stream state changed. Refresh and try again.",
                errors={"detail": " ".join(exc.messages)},
                status_code=status.HTTP_409_CONFLICT,
            )

    def _prepare_obs_stream(self, request, session):
        was_obs_marked_live = session.stream_status == RealtimeSession.STREAM_LIVE
        if was_obs_marked_live and session.status == RealtimeSession.STATUS_LIVE:
            health = refresh_obs_session_stream_health(session, force_refresh=True)
            if session.stream_status == RealtimeSession.STREAM_LIVE and health.get("online") is True:
                # Idempotent: OBS is publishing right now. Re-syncing the key or
                # touching the recording would only put the live feed at risk.
                return api_response(
                    success=True,
                    message="OBS is already live. Nothing to re-prepare.",
                    data=RealtimeSessionListSerializer(session, context={"request": request}).data,
                )

        stream_key = str(session.default_obs_stream_key() or "").strip()
        if not stream_key:
            if session.stream_status != RealtimeSession.STREAM_LIVE:
                session.mark_stream_failed("Fixed OBS stream key is not configured.")
            return api_response(
                success=False,
                message="Unable to prepare OBS stream key.",
                errors={"detail": "Fixed OBS stream key is not configured."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        # While Owncast's offline grace still reports the session live, students
        # stay connected: re-preparing keeps it live instead of regressing it to
        # "starting" (live -> starting is not a valid transition).
        if session.stream_status != RealtimeSession.STREAM_LIVE:
            session.mark_stream_starting()
        session.obs_stream_key = stream_key
        session.save(update_fields=["obs_stream_key", "updated_at"])
        try:
            sync_owncast_stream_key(stream_key)
        except (OwncastConfigError, OwncastAdminError) as exc:
            if session.stream_status == RealtimeSession.STREAM_LIVE:
                session.livekit_egress_error = str(exc)[:1000]
                session.save(update_fields=["livekit_egress_error", "updated_at"])
            else:
                session.mark_stream_failed(str(exc))
            return api_response(
                success=False,
                message="Unable to prepare OBS stream key.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        # Start Live opens the class: students can join and wait for the feed,
        # and the reconciler (live sessions only) takes over from here.
        live_lifecycle.open_session_for_start(session)
        refresh_obs_session_stream_health(session, force_refresh=True)
        session.livekit_egress_error = ""
        session.save(update_fields=["livekit_egress_error", "updated_at"])
        _sync_owncast_chat_settings_non_blocking(session=session)
        _start_class_recording_non_blocking(session=session, request=request)
        live_lifecycle.mark_live_activity()
        try:
            from .resource_profile import nudge_resource_profile

            nudge_resource_profile()
        except Exception:  # noqa: BLE001
            realtime_ops_logger.debug("resource profile nudge failed", exc_info=True)
        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        message = "OBS stream prepared. Start streaming from OBS now."
        if was_obs_marked_live:
            message = (
                "OBS stream re-prepared. If OBS showed a disconnect warning, "
                "resume publishing with the same server URL and key now."
            )
        message += _superseded_note(session)
        return api_response(success=True, message=message, data=data)

    def _start_host_studio_stream(self, request, session, rtmp_target_url):
        if session.stream_status == RealtimeSession.STREAM_LIVE:
            egress = _check_host_broadcast_egress(session)
            if egress["running"] is not False:
                message = "Stream already live."
                if egress["running"] is None:
                    message = (
                        "Stream is marked live, but LiveKit did not confirm the delivery status. "
                        "Try again in a moment if viewers report a frozen stream."
                    )
                    realtime_ops_logger.warning(
                        "Host broadcast egress status unverified. session_id=%s egress_id=%s status=%s error=%s",
                        session.id,
                        session.livekit_egress_id,
                        egress["status"],
                        egress["error"],
                    )
                return api_response(
                    success=True,
                    message=message,
                    data=RealtimeSessionListSerializer(session, context={"request": request}).data,
                )
            realtime_ops_logger.warning(
                "Host broadcast egress found dead on Start Live; restarting. "
                "session_id=%s egress_id=%s status=%s error=%s",
                session.id,
                session.livekit_egress_id,
                egress["status"],
                egress["error"],
            )
            expected_stream_status = RealtimeSession.STREAM_LIVE
        else:
            ensure_stream_transition(session.stream_status, RealtimeSession.STREAM_STARTING)
            # Conditional: a double-clicked Start that already went live (or a
            # Stop/End in between) must not be dragged back to "starting".
            if not _host_egress_compare_and_set(
                session.id,
                expected_stream_status=session.stream_status,
                expected_egress_id=session.livekit_egress_id or "",
                exclude_ended=True,
                stream_status=RealtimeSession.STREAM_STARTING,
                livekit_egress_error="",
            ):
                raise InvalidRealtimeTransition({"stream_status": "The stream state changed while starting."})
            session.refresh_from_db()
            live_lifecycle.open_session_for_start(session)
            expected_stream_status = RealtimeSession.STREAM_STARTING

        outcome, error = _restart_host_broadcast_egress(
            session=session,
            request=request,
            rtmp_target_url=rtmp_target_url,
            expected_stream_status=expected_stream_status,
        )
        session.refresh_from_db()
        if outcome == EGRESS_RESTART_FAILED:
            return api_response(
                success=False,
                message="Unable to start live stream.",
                errors={"detail": error},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if outcome == EGRESS_RESTART_SUPERSEDED:
            return api_response(
                success=False,
                message="Stream state changed. Refresh and try again.",
                errors={"detail": "The stream was stopped, ended or restarted while this request was starting it."},
                status_code=status.HTTP_409_CONFLICT,
            )
        if outcome != EGRESS_RESTART_STARTED:
            return api_response(
                success=False,
                message="Live stream is already starting.",
                errors={"detail": "Another request is starting this stream. Wait a few seconds and check again."},
                status_code=status.HTTP_409_CONFLICT,
            )
        # A manual (re)start clears the automatic-restart budget.
        cache.delete(_host_egress_restart_count_cache_key(session.id))
        _sync_owncast_chat_settings_non_blocking(session=session)
        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="Live stream started.", data=data)


class RealtimeSessionStreamHeartbeatView(APIView):
    """Host Studio heartbeat: verifies the LiveKit egress and revives a dead one.

    LiveKit egress can end on its own (publisher dropped, encoder error,
    limit reached). With no egress webhook configured, the host's open studio
    polls this, so a dead egress is noticed within seconds and restarted while
    the host is still publishing.
    """

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        operation_id="realtime_session_stream_heartbeat",
        request=StreamHeartbeatSerializer,
        responses={
            200: StreamHeartbeatResponseSerializer,
            400: StreamHeartbeatResponseSerializer,
            403: StreamHeartbeatResponseSerializer,
        },
        description=(
            "Host Studio heartbeat. For live browser (LiveKit) broadcasts, checks the egress with LiveKit "
            "(at most every REALTIME_HOST_EGRESS_CHECK_INTERVAL_SECONDS) and restarts a dead egress when "
            "the caller reports it is still publishing; otherwise marks the stream failed."
        ),
    )
    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can send stream heartbeats."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        serializer = StreamHeartbeatSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                success=False,
                message="Invalid heartbeat.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        publishing = bool(serializer.validated_data.get("publishing", False))
        host_state = live_lifecycle.normalize_host_state(
            serializer.validated_data.get("state"), publishing=publishing
        )
        grace_active = False

        def respond(*, egress=None, restarted=False, message="Stream heartbeat recorded."):
            return api_response(
                success=True,
                message=message,
                data={
                    "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
                    "egress": egress,
                    "restarted": restarted,
                    "grace": grace_active,
                    "host_grace_seconds": live_lifecycle.host_grace_seconds(),
                },
            )

        if session.stream_service == RealtimeSession.STREAM_SERVICE_OBS:
            if session.status != RealtimeSession.STATUS_ENDED:
                # The OBS host has the Host Studio open: "present", so the
                # reconciler never auto-ends an attended class (OBS stopped
                # for a break or while fixing the encoder) as abandoned.
                live_lifecycle.record_host_heartbeat(
                    session.pk, state=live_lifecycle.HOST_CONNECTED, user_id=request.user.id
                )
            refresh_obs_session_stream_health(session)
            return respond()
        if session.status != RealtimeSession.STATUS_ENDED:
            # Phase 2: the live reconciler reads this (host grace, server-side
            # egress restart, abandoned-class auto-end).
            live_lifecycle.record_host_heartbeat(session.pk, state=host_state, user_id=request.user.id)
        if (
            session.status == RealtimeSession.STATUS_ENDED
            or session.stream_status != RealtimeSession.STREAM_LIVE
        ):
            return respond()

        check_interval = max(0, int(getattr(settings, "REALTIME_HOST_EGRESS_CHECK_INTERVAL_SECONDS", 10) or 0))
        check_cache_key = _host_egress_check_cache_key(session.id)
        cached = cache.get(check_cache_key) if check_interval > 0 else None
        if isinstance(cached, dict) and cached.get("egress_id") == session.livekit_egress_id:
            return respond(egress=cached.get("egress"))

        egress = _check_host_broadcast_egress(session)
        if egress["running"] is not False:
            if check_interval > 0:
                cache.set(
                    check_cache_key,
                    {"egress_id": session.livekit_egress_id, "egress": egress},
                    timeout=check_interval,
                )
            return respond(egress=egress)

        dead_egress_id = session.livekit_egress_id or ""
        dead_detail = egress["error"] or f"LiveKit egress status {egress['status']}"
        realtime_ops_logger.warning(
            "Host broadcast egress is not running. session_id=%s egress_id=%s status=%s error=%s publishing=%s",
            session.id,
            dead_egress_id,
            egress["status"],
            egress["error"],
            publishing,
        )
        # The LiveKit check above can take seconds: the host may have pressed
        # Stop, ended the class, or another tab may have restarted the egress
        # meanwhile. Act only on the state that was judged.
        if not _host_egress_state_matches(
            session.id,
            expected_stream_status=RealtimeSession.STREAM_LIVE,
            expected_egress_id=dead_egress_id,
        ):
            session.refresh_from_db()
            return respond(message="Stream state changed; nothing to restart.")
        if host_state == live_lifecycle.HOST_RECONNECTING:
            # D2: the host's LiveKit link is rejoining. Keep the class live
            # through the grace period instead of failing it for every viewer.
            # In enforce mode the reconciler owns live -> interrupted -> stopped
            # and restarts the egress once the host publishes again.
            reconnecting_for = live_lifecycle.host_reconnecting_for(session.pk) or 0.0
            if live_lifecycle.enforcing() or reconnecting_for < live_lifecycle.host_grace_seconds():
                grace_active = True
                return respond(egress=egress, message="Host reconnecting; the class stays live during the grace period.")
        if not publishing:
            _mark_host_stream_failed_if_current(
                session,
                expected_egress_id=dead_egress_id,
                message=(
                    f"Live delivery stopped ({dead_detail}). Reconnect your camera or screen and press Start Live."
                ),
            )
            return respond(egress=egress, message="Live delivery stopped.")

        restart_window_seconds = 600
        max_restarts = max(0, int(getattr(settings, "REALTIME_HOST_EGRESS_MAX_AUTO_RESTARTS", 5) or 0))
        restart_count_key = _host_egress_restart_count_cache_key(session.id)
        cache.add(restart_count_key, 0, timeout=restart_window_seconds)
        restart_count = int(cache.get(restart_count_key) or 0)
        if restart_count >= max_restarts:
            _mark_host_stream_failed_if_current(
                session,
                expected_egress_id=dead_egress_id,
                message=(
                    f"Live delivery stopped repeatedly ({dead_detail}). "
                    "Check the host connection, then press Start Live."
                ),
            )
            return respond(egress=egress, message="Live delivery stopped repeatedly; automatic restart paused.")
        try:
            cache.incr(restart_count_key)
        except ValueError:
            cache.set(restart_count_key, restart_count + 1, timeout=restart_window_seconds)

        rtmp_target_url = session.resolve_stream_target_url()
        if not rtmp_target_url:
            _mark_host_stream_failed_if_current(
                session,
                expected_egress_id=dead_egress_id,
                message="Streaming target unavailable. Set OWNCAST_RTMP_TARGET.",
            )
            return respond(egress=egress, message="Streaming target unavailable.")
        outcome, _error = _restart_host_broadcast_egress(
            session=session,
            request=request,
            rtmp_target_url=rtmp_target_url,
            expected_stream_status=RealtimeSession.STREAM_LIVE,
        )
        session.refresh_from_db()
        if outcome == EGRESS_RESTART_STARTED:
            return respond(
                egress={"running": True, "status": "EGRESS_STARTING", "error": ""},
                restarted=True,
                message="Live delivery restarted.",
            )
        if outcome == EGRESS_RESTART_FAILED:
            return respond(egress=egress, message="Live delivery could not be restarted.")
        if outcome == EGRESS_RESTART_SUPERSEDED:
            return respond(message="Stream state changed; nothing to restart.")
        return respond(egress=egress, message="Live delivery restart already in progress.")


class RealtimeSessionStreamStopView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can stop streaming."},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        if session.stream_service == RealtimeSession.STREAM_SERVICE_OBS:
            session.mark_stream_stopped()
            _finalize_class_recording_non_blocking(session=session, request=request, reason="stream_stopped")
            rotation_result = _rotate_obs_stream_key_if_enabled(session=session)
            if rotation_result["error"]:
                session.livekit_egress_error = str(rotation_result["error"])[:1000]
                session.save(update_fields=["livekit_egress_error", "updated_at"])
                data = RealtimeSessionListSerializer(session, context={"request": request}).data
                return api_response(
                    success=True,
                    message="Live stream stopped, but OBS key rotation failed. Check stream error details.",
                    data=data,
                )

            data = RealtimeSessionListSerializer(session, context={"request": request}).data
            return api_response(success=True, message="Live stream stopped.", data=data)

        # Record the stop first, under the row lock, and stop the egress the
        # database holds at that moment. A heartbeat/Start Live restart that is
        # in flight then fails its compare-and-set and stops its own new egress;
        # one that already finished is the egress read (and stopped) here.
        with transaction.atomic():
            session = RealtimeSession.objects.select_for_update().get(pk=session.pk)
            egress_id = session.livekit_egress_id or ""
            session.mark_stream_stopped()
        cache.delete(_host_egress_check_cache_key(session.id))
        try:
            stop_room_broadcast_egress(egress_id=egress_id.strip())
        except (LiveKitConfigError, LiveKitEgressError) as exc:
            # Keep the egress id so a retried Stop can reach it again.
            _host_egress_compare_and_set(
                session.id,
                expected_stream_status=RealtimeSession.STREAM_STOPPED,
                expected_egress_id="",
                exclude_ended=False,
                stream_status=RealtimeSession.STREAM_FAILED,
                livekit_egress_id=egress_id,
                livekit_egress_error=str(exc)[:1000],
            )
            return api_response(
                success=False,
                message="Unable to stop live stream cleanly.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="Live stream stopped.", data=data)


class RealtimeSessionStreamRotateKeyView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can rotate OBS stream key."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if session.stream_service != RealtimeSession.STREAM_SERVICE_OBS:
            return api_response(
                success=False,
                message="Key rotation unavailable.",
                errors={"detail": "OBS key rotation is available only for OBS stream mode sessions."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        rotation_result = _rotate_obs_stream_key_if_enabled(session=session, force=True)
        if rotation_result["error"]:
            session.livekit_egress_error = str(rotation_result["error"])[:1000]
            session.save(update_fields=["livekit_egress_error", "updated_at"])
            return api_response(
                success=False,
                message="Unable to rotate OBS stream key.",
                errors={"detail": rotation_result["error"]},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        session.livekit_egress_error = ""
        session.save(update_fields=["livekit_egress_error", "updated_at"])
        data = RealtimeSessionListSerializer(session, context={"request": request}).data
        return api_response(success=True, message="OBS stream key synced (fixed key mode).", data=data)


class RealtimeSessionRecordingListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        session = get_object_or_404(RealtimeSession.objects.with_related(), pk=pk)
        access_decision = get_access_decision(session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )

        recordings = (
            RealtimeSessionRecording.objects.filter(session=session)
            .select_related("started_by")
            .order_by("-created_at")
        )
        data = RealtimeSessionRecordingSerializer(recordings, many=True, context={"request": request}).data
        return api_response(success=True, message="Session recordings fetched.", data=data)


def _media_root_file(field_file):
    """Absolute path of a FileField's file when it is a regular file in MEDIA_ROOT."""
    from pathlib import Path

    name = str(getattr(field_file, "name", "") or "").replace("\\", "/").strip().lstrip("/")
    if not name or ".." in name.split("/"):
        return None
    media_root = Path(settings.MEDIA_ROOT).resolve()
    path = media_root / name
    try:
        path.resolve().relative_to(media_root)
    except (ValueError, OSError):
        return None
    if path.is_symlink() or not path.is_file():
        return None
    return path


class RealtimeSessionRecordingDownloadView(APIView):
    authentication_classes = [SessionAuthentication, CookieJWTAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, recording_id):
        recording = get_object_or_404(
            RealtimeSessionRecording.objects.select_related("session", "started_by"),
            pk=recording_id,
        )
        access_decision = get_access_decision(recording.session, request.user)
        if not access_decision.allowed:
            return api_response(
                success=False,
                message=access_decision.message,
                errors={"detail": access_decision.detail},
                status_code=access_decision.status_code,
            )

        stream = None
        filename = f"recording-{recording.id}.mp4"

        if recording.video_file:
            # Browser recordings live under MEDIA_ROOT/realtime_recordings/,
            # which is not public: nginx serves them via X-Accel-Redirect (with
            # byte ranges) only after the access check above.
            local_path = _media_root_file(recording.video_file)
            if local_path is not None:
                from .recording.media import staff_file_response

                return staff_file_response(request, local_path, download=request.GET.get("download") == "1")
            try:
                stream = recording.video_file.open("rb")
                filename = str(recording.video_file.name or filename).replace("\\", "/").split("/")[-1]
            except Exception:
                stream = None

        if stream is None:
            resolved_path = resolve_recording_local_path(recording.output_file_path)
            if not resolved_path or not resolved_path.exists() or not resolved_path.is_file():
                if recording.output_download_url:
                    return HttpResponseRedirect(recording.output_download_url)
                return api_response(
                    success=False,
                    message="Recording file not found.",
                    errors={"detail": "Recording asset is not available on storage."},
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            stream = resolved_path.open("rb")
            filename = resolved_path.name or filename

        content_type, _ = mimetypes.guess_type(filename)
        response = FileResponse(stream, content_type=content_type or "application/octet-stream")
        response["Content-Disposition"] = f'inline; filename="{filename}"'
        return response


class RealtimeSessionRecordingDeleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, recording_id):
        recording = get_object_or_404(
            RealtimeSessionRecording.objects.select_related("session", "started_by"),
            pk=recording_id,
        )
        if not _can_manage_session(request.user, recording.session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can delete recordings."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if recording.status in RealtimeSessionRecording.ACTIVE_STATUSES:
            return api_response(
                success=False,
                message="Recording is active.",
                errors={"detail": "Stop the recording before deleting it."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        recording_id_value = recording.id
        delete_recording_assets(recording)
        recording.delete()
        return api_response(
            success=True,
            message="Recording deleted.",
            data={"id": recording_id_value},
        )


class RealtimeSessionRecordingStartView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            _record_recording_metric(action="start", result="failure", reason="access_denied")
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can start recording."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if not bool(getattr(settings, "LIVEKIT_RECORDING_ENABLED", True)):
            _record_recording_metric(action="start", result="failure", reason="recording_disabled")
            return api_response(
                success=False,
                message="Recording is disabled.",
                errors={"detail": "LIVEKIT_RECORDING_ENABLED is disabled in backend environment."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not is_livekit_configured():
            _record_recording_metric(action="start", result="failure", reason="livekit_unconfigured")
            return api_response(
                success=False,
                message="Recording service unavailable.",
                errors={
                    "detail": (
                        "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY, "
                        "and LIVEKIT_API_SECRET in backend environment variables."
                    )
                },
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        active_recording = _get_active_session_recording(session)
        if active_recording:
            _record_recording_metric(action="start", result="noop", reason="already_active")
            data = RealtimeSessionRecordingSerializer(active_recording, context={"request": request}).data
            return api_response(
                success=True,
                message="Recording already in progress.",
                data=data,
            )

        output_file_path = build_recording_filepath(
            room_name=session.livekit_room_name or session.room_name,
            session_type=session.session_type,
        )
        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=session.session_type,
            started_by=request.user,
            status=RealtimeSessionRecording.STATUS_STARTING,
            output_file_path=output_file_path,
            started_at=timezone.now(),
        )

        try:
            result = start_room_recording_egress(
                room_name=session.livekit_room_name or session.room_name,
                output_file_path=output_file_path,
                layout=settings.LIVEKIT_EGRESS_LAYOUT,
            )
            recording.mark_recording(
                egress_id=result.get("egress_id", ""),
                payload={"start_response": result.get("response", {})},
            )
        except (LiveKitConfigError, LiveKitEgressError) as exc:
            recording.mark_failed(str(exc), payload={"start_error": str(exc)})
            _record_recording_metric(action="start", result="failure", reason="livekit_error")
            return api_response(
                success=False,
                message="Unable to start recording.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        data = RealtimeSessionRecordingSerializer(recording, context={"request": request}).data
        _record_recording_metric(action="start", result="success", reason="ok")
        return api_response(success=True, message="Recording started.", data=data)


class RealtimeSessionRecordingStopView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            _record_recording_metric(action="stop", result="failure", reason="access_denied")
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can stop recording."},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        recording = _get_active_session_recording(session)
        if not recording:
            _record_recording_metric(action="stop", result="failure", reason="no_active_recording")
            return api_response(
                success=False,
                message="No active recording.",
                errors={"detail": "There is no active recording for this session."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not recording.livekit_egress_id:
            recording.mark_failed("Missing LiveKit recording egress id.")
            _record_recording_metric(action="stop", result="failure", reason="missing_egress_id")
            return api_response(
                success=False,
                message="Unable to stop recording.",
                errors={"detail": "Recording egress id is missing."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        recording.mark_stopping()
        try:
            stop_payload = stop_room_recording_egress(egress_id=recording.livekit_egress_id)
            resolved_output = extract_recording_output(
                stop_payload=stop_payload,
                fallback_file_path=recording.output_file_path,
            )
            recording.mark_completed(
                file_path=resolved_output.get("file_path", ""),
                file_url=resolved_output.get("download_url", ""),
                payload={"stop_response": stop_payload},
            )
            _publish_egress_recording_non_blocking(recording=recording, request=request)
        except (LiveKitConfigError, LiveKitEgressError) as exc:
            recording.mark_failed(str(exc), payload={"stop_error": str(exc)})
            _record_recording_metric(action="stop", result="failure", reason="livekit_error")
            return api_response(
                success=False,
                message="Unable to stop recording cleanly.",
                errors={"detail": str(exc)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        data = RealtimeSessionRecordingSerializer(recording, context={"request": request}).data
        _record_recording_metric(action="stop", result="success", reason="ok")
        return api_response(success=True, message="Recording stopped.", data=data)


class RealtimeSessionBrowserRecordingUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can upload fallback recording."},
                status_code=status.HTTP_403_FORBIDDEN,
            )

        serializer = RealtimeSessionBrowserRecordingUploadSerializer(data=request.data)
        if not serializer.is_valid():
            return api_response(
                success=False,
                message="Fallback recording upload failed.",
                errors=serializer.errors,
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        started_at = serializer.validated_data.get("started_at")
        ended_at = serializer.validated_data.get("ended_at")
        video_file = serializer.validated_data["video_file"]

        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=session.session_type,
            started_by=request.user,
            status=RealtimeSessionRecording.STATUS_COMPLETED,
            started_at=started_at or timezone.now(),
            ended_at=ended_at or timezone.now(),
            video_file=video_file,
            livekit_payload={"source": "browser_fallback"},
        )
        data = RealtimeSessionRecordingSerializer(recording, context={"request": request}).data
        return api_response(
            success=True,
            message="Fallback recording uploaded.",
            data=data,
            status_code=status.HTTP_201_CREATED,
        )


# --- Phase 2: async Go Live and the pre-class probe ---------------------------


class RealtimeSessionGoLiveView(APIView):
    """Host Studio Go Live without holding a request thread on LiveKit (D7).

    POST moves the stream to "starting" (compare-and-set) and queues the
    egress start for the worker: **202** with the state to poll. GET is the
    poll: ``state`` is starting | live | failed | stopped | ended.
    """

    permission_classes = [permissions.IsAuthenticated]

    def _load(self, request, pk):
        session = get_object_or_404(RealtimeSession, pk=pk)
        if not _can_manage_session(request.user, session):
            return session, api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only host, assigned instructor, or admin can start streaming."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        return session, None

    def _payload(self, request, session):
        return {
            **live_lifecycle.go_live_status_payload(session),
            "session": RealtimeSessionListSerializer(session, context={"request": request}).data,
            "poll_after_ms": 1000,
        }

    @extend_schema(operation_id="realtime_session_go_live_status", responses={200: OpenApiTypes.OBJECT})
    def get(self, request, pk):
        session, denied = self._load(request, pk)
        if denied:
            return denied
        # A start stuck past the start timeout fails here in every reconciler
        # mode, so the studio shows the error and the host can press Go Live.
        live_lifecycle.expire_stuck_go_live(session)
        return api_response(success=True, message="Go Live status.", data=self._payload(request, session))

    @extend_schema(
        operation_id="realtime_session_go_live",
        request=None,
        responses={200: OpenApiTypes.OBJECT, 202: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT},
    )
    def post(self, request, pk):
        session, denied = self._load(request, pk)
        if denied:
            return denied
        if not getattr(settings, "REALTIME_ASYNC_GO_LIVE", True):
            # Kill switch: the studio falls back to the synchronous stream/start/.
            return api_response(
                success=False,
                message="Asynchronous Go Live is turned off.",
                errors={"detail": "Use stream/start/.", "code": "go_live_async_disabled"},
                status_code=status.HTTP_404_NOT_FOUND,
            )
        if session.status == RealtimeSession.STATUS_ENDED:
            return api_response(
                success=False,
                message="Session has ended.",
                errors={"detail": "This session has ended. Create a new broadcast to go live again."},
                status_code=status.HTTP_409_CONFLICT,
            )
        if session.session_type != RealtimeSession.TYPE_BROADCASTING or (
            session.stream_service == RealtimeSession.STREAM_SERVICE_OBS
        ):
            return api_response(
                success=False,
                message="Go Live is for Host Studio broadcasts.",
                errors={"detail": "OBS classes go live from OBS after Start (stream/start/)."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if not session.resolve_stream_target_url():
            return api_response(
                success=False,
                message="Streaming target unavailable.",
                errors={"detail": "Set OWNCAST_RTMP_TARGET in backend environment."},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        if session.stream_status == RealtimeSession.STREAM_LIVE:
            # Already live: the heartbeat/reconciler verify and revive the egress.
            return api_response(success=True, message="Stream already live.", data=self._payload(request, session))
        try:
            outcome = live_lifecycle.request_go_live(session, user=request.user)
        except InvalidRealtimeTransition as exc:
            return api_response(
                success=False,
                message="Stream state changed. Refresh and try again.",
                errors={"detail": " ".join(exc.messages)},
                status_code=status.HTTP_409_CONFLICT,
            )
        if outcome["queued"]:
            try:
                from .resource_profile import nudge_resource_profile

                nudge_resource_profile()
            except Exception:  # noqa: BLE001
                realtime_ops_logger.debug("resource profile nudge failed", exc_info=True)
        session.refresh_from_db()
        return api_response(
            success=True,
            message="Going live. The stream starts in a few seconds.",
            data=self._payload(request, session),
            status_code=status.HTTP_202_ACCEPTED,
        )


class RealtimePreflightView(APIView):
    """Latest pre-class readiness probe; managers may run a fresh one."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(operation_id="realtime_preflight", responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        user = request.user
        is_manager = bool(
            getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
            or getattr(user, "role", "") in {"instructor", "admin"}
        )
        if not is_manager:
            return api_response(
                success=False,
                message="Access denied.",
                errors={"detail": "Only instructors and admins can see the pre-class probe."},
                status_code=status.HTTP_403_FORBIDDEN,
            )
        from . import preflight

        result = preflight.latest_preflight()
        refresh = str(request.query_params.get("refresh") or "").strip().lower() in {"1", "true", "yes"}
        if refresh and cache.add(f"realtime:preflight:manual:{user.pk}", 1, timeout=30):
            result = preflight.run_preflight()
        return api_response(success=True, message="Pre-class probe.", data={"preflight": result})
