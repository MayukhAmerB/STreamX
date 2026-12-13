from django.core.exceptions import ValidationError as DjangoValidationError
from django.conf import settings
from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from config.request_security import (
    contains_active_content,
    is_safe_public_http_url,
    is_safe_public_stream_url,
)
from config.upload_validators import validate_video_upload

from apps.courses.models import LiveClass, Section

from .models import RealtimeSession, RealtimeSessionRecording
from .recording.serializers import ModuleRefSerializer, module_ref
from .schedule import attendee_can_join_live_session, get_live_class_schedule_snapshot
from .lifecycle import live_state_for
from .services import build_session_join_url, resolve_broadcast_urls, resolve_obs_stream_server_url


class RealtimeSessionListSerializer(serializers.ModelSerializer):
    host = serializers.SerializerMethodField()
    is_host = serializers.SerializerMethodField()
    can_manage = serializers.SerializerMethodField()
    join_url = serializers.SerializerMethodField()
    linked_live_class = serializers.SerializerMethodField()
    linked_course = serializers.SerializerMethodField()
    obs_stream_server_url = serializers.SerializerMethodField()
    obs_stream_key = serializers.SerializerMethodField()
    stream_embed_url = serializers.SerializerMethodField()
    chat_embed_url = serializers.SerializerMethodField()
    live_schedule = serializers.SerializerMethodField()
    viewer_can_join_now = serializers.SerializerMethodField()
    target_module = serializers.SerializerMethodField()
    # Phase 2: viewer-facing lifecycle state ("Host reconnecting...").
    live_state = serializers.SerializerMethodField()
    host_reconnecting = serializers.SerializerMethodField()

    class Meta:
        model = RealtimeSession
        fields = (
            "id",
            "title",
            "slug",
            "description",
            "lecture_title",
            "session_type",
            "status",
            "host",
            "is_host",
            "can_manage",
            "linked_live_class",
            "linked_course",
            "target_module",
            "room_name",
            "livekit_room_name",
            "meeting_capacity",
            "max_audience",
            "allow_overflow_broadcast",
            "presenter_user_ids",
            "speaker_user_ids",
            "stream_service",
            "obs_stream_server_url",
            "obs_stream_key",
            "join_url",
            "stream_embed_url",
            "chat_embed_url",
            "chat_enabled",
            "live_schedule",
            "viewer_can_join_now",
            "stream_status",
            "livekit_egress_error",
            "live_state",
            "host_reconnecting",
            "stream_interrupted_at",
            "end_reason",
            "started_at",
            "ended_at",
            "created_at",
            "updated_at",
        )

    @extend_schema_field(
        serializers.ChoiceField(choices=["ended", "waiting", "live", "reconnecting", "paused"])
    )
    def get_live_state(self, obj):
        return live_state_for(obj)

    @extend_schema_field(serializers.BooleanField())
    def get_host_reconnecting(self, obj):
        return obj.status == obj.STATUS_LIVE and obj.stream_status == obj.STREAM_INTERRUPTED

    def get_host(self, obj):
        return {
            "id": obj.host_id,
            "full_name": obj.host.full_name,
            "email": obj.host.email,
        }

    def get_is_host(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        return request.user.id == obj.host_id

    def get_can_manage(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        return obj.is_moderator_allowed(request.user)

    def get_join_url(self, obj):
        request = self.context.get("request")
        return build_session_join_url(obj.id, request=request)

    def get_obs_stream_server_url(self, obj):
        request = self.context.get("request")
        return resolve_obs_stream_server_url(request=request, session=obj)

    def get_obs_stream_key(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not obj.is_moderator_allowed(user):
            return ""
        if obj.stream_service == RealtimeSession.STREAM_SERVICE_OBS:
            return str(obj.default_obs_stream_key() or "").strip()
        return str(obj.obs_stream_key or "")

    def _get_resolved_broadcast_urls(self, obj):
        cache_key = f"broadcast_urls:{obj.id}"
        cached = self.context.get(cache_key)
        if isinstance(cached, dict):
            return cached
        request = self.context.get("request")
        resolved = resolve_broadcast_urls(obj, request=request)
        self.context[cache_key] = resolved
        return resolved

    def get_stream_embed_url(self, obj):
        if obj.session_type != RealtimeSession.TYPE_BROADCASTING:
            return str(obj.stream_embed_url or "").strip()
        resolved = self._get_resolved_broadcast_urls(obj)
        return str(resolved.get("stream_embed_url") or "").strip()

    def get_chat_embed_url(self, obj):
        if obj.session_type != RealtimeSession.TYPE_BROADCASTING:
            return str(obj.chat_embed_url or "").strip()
        resolved = self._get_resolved_broadcast_urls(obj)
        return str(resolved.get("chat_embed_url") or "").strip()

    def get_linked_live_class(self, obj):
        live_class = getattr(obj, "linked_live_class", None)
        if not live_class:
            return None
        return {
            "id": live_class.id,
            "title": live_class.title,
            "slug": live_class.slug,
            "level": live_class.level,
            "month_number": live_class.month_number,
            "linked_course_id": live_class.linked_course_id,
            "linked_course_title": getattr(getattr(live_class, "linked_course", None), "title", ""),
        }

    def get_linked_course(self, obj):
        live_class = getattr(obj, "linked_live_class", None)
        if live_class and getattr(live_class, "linked_course", None):
            course = live_class.linked_course
        else:
            course = getattr(obj, "linked_course", None)
        if not course:
            return None
        return {
            "id": course.id,
            "title": course.title,
            "slug": course.slug,
            "category": course.category,
            "level": course.level,
            "instructor_id": course.instructor_id,
        }

    @extend_schema_field(ModuleRefSerializer(allow_null=True))
    def get_target_module(self, obj):
        return module_ref(getattr(obj, "target_module", None))

    def get_live_schedule(self, obj):
        cache_key = "live_class_schedule_snapshot"
        cached = self.context.get(cache_key)
        if isinstance(cached, dict):
            return cached
        snapshot = get_live_class_schedule_snapshot()
        self.context[cache_key] = snapshot
        return snapshot

    def get_viewer_can_join_now(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if obj.is_moderator_allowed(user):
            if obj.session_type == obj.TYPE_BROADCASTING:
                return obj.status == obj.STATUS_LIVE and obj.stream_status == obj.STREAM_LIVE
            return obj.status in {obj.STATUS_SCHEDULED, obj.STATUS_LIVE}
        return attendee_can_join_live_session(obj)


class RealtimeSessionCreateSerializer(serializers.ModelSerializer):
    linked_live_class_id = serializers.PrimaryKeyRelatedField(
        source="linked_live_class",
        queryset=LiveClass.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    target_module_id = serializers.PrimaryKeyRelatedField(
        source="target_module",
        queryset=Section.objects.all(),
        required=False,
        allow_null=True,
        help_text="Module (Section) of the live class's course that receives the class recording.",
    )

    class Meta:
        model = RealtimeSession
        fields = (
            "title",
            "description",
            "linked_live_class_id",
            "target_module_id",
            "session_type",
            "status",
            "room_name",
            "livekit_room_name",
            "meeting_capacity",
            "max_audience",
            "allow_overflow_broadcast",
            "stream_service",
            "obs_stream_key",
            "stream_embed_url",
            "chat_embed_url",
            "rtmp_target_url",
        )
        extra_kwargs = {
            "description": {"required": False, "allow_blank": True},
            "room_name": {"required": False, "allow_blank": True},
            "livekit_room_name": {"required": False, "allow_blank": True},
            "stream_embed_url": {"required": False, "allow_blank": True},
            "chat_embed_url": {"required": False, "allow_blank": True},
            "rtmp_target_url": {"required": False, "allow_blank": True, "write_only": True},
            "status": {"required": False},
            "meeting_capacity": {"required": False},
            "max_audience": {"required": False},
            "allow_overflow_broadcast": {"required": False},
            "stream_service": {"required": False},
            "obs_stream_key": {"required": False, "allow_blank": True},
        }

    def validate_title(self, value):
        if contains_active_content(value):
            raise serializers.ValidationError("Suspicious script or active-content payload detected.")
        return value

    def validate_description(self, value):
        if contains_active_content(value):
            raise serializers.ValidationError("Suspicious script or active-content payload detected.")
        return value

    def validate_room_name(self, value):
        if value and contains_active_content(value):
            raise serializers.ValidationError("Suspicious script or active-content payload detected.")
        return value

    def validate_livekit_room_name(self, value):
        if value and contains_active_content(value):
            raise serializers.ValidationError("Suspicious script or active-content payload detected.")
        return value

    def validate_stream_embed_url(self, value):
        if value and not is_safe_public_http_url(value):
            raise serializers.ValidationError(
                "Only public http/https URLs are allowed. Private/local/internal URLs are blocked."
            )
        return value

    def validate_chat_embed_url(self, value):
        if value and not is_safe_public_http_url(value):
            raise serializers.ValidationError(
                "Only public http/https URLs are allowed. Private/local/internal URLs are blocked."
            )
        return value

    def validate(self, attrs):
        session_type = attrs.get("session_type", RealtimeSession.TYPE_MEETING)
        linked_live_class = attrs.get("linked_live_class")
        meeting_capacity = attrs.get("meeting_capacity", RealtimeSession.MAX_MEETING_CAPACITY)
        default_max_audience = int(
            getattr(settings, "REALTIME_DEFAULT_MAX_AUDIENCE", RealtimeSession.MAX_AUDIENCE_LIMIT)
            or RealtimeSession.MAX_AUDIENCE_LIMIT
        )
        max_audience = attrs.get("max_audience", default_max_audience)

        if not linked_live_class:
            if session_type == RealtimeSession.TYPE_MEETING:
                detail = "Select a live class for this meeting session."
            else:
                detail = "Select a live class for this broadcast session."
            raise serializers.ValidationError({"linked_live_class_id": detail})
        target_module = attrs.get("target_module")
        if target_module is not None and target_module.course_id != linked_live_class.linked_course_id:
            raise serializers.ValidationError(
                {"target_module_id": "The module must belong to the live class's course."}
            )
        if (
            target_module is None
            and session_type == RealtimeSession.TYPE_BROADCASTING
            and bool(getattr(settings, "REALTIME_BROADCAST_REQUIRE_TARGET_MODULE", False))
        ):
            raise serializers.ValidationError(
                {"target_module_id": "Select the module that will receive this class recording."}
            )
        if meeting_capacity > RealtimeSession.MAX_MEETING_CAPACITY:
            raise serializers.ValidationError(
                {
                    "meeting_capacity": (
                        f"Meeting capacity cannot exceed {RealtimeSession.MAX_MEETING_CAPACITY}."
                    )
                }
            )
        if max_audience > RealtimeSession.MAX_AUDIENCE_LIMIT:
            raise serializers.ValidationError(
                {"max_audience": f"Max audience cannot exceed {RealtimeSession.MAX_AUDIENCE_LIMIT}."}
            )
        if max_audience < meeting_capacity:
            raise serializers.ValidationError(
                {"max_audience": "Max audience must be greater than or equal to meeting capacity."}
            )

        if session_type == RealtimeSession.TYPE_BROADCASTING:
            attrs.setdefault("meeting_capacity", RealtimeSession.MAX_MEETING_CAPACITY)
        if session_type == RealtimeSession.TYPE_MEETING:
            attrs["stream_service"] = RealtimeSession.STREAM_SERVICE_ALSYED

        rtmp_target_url = (attrs.get("rtmp_target_url") or "").strip()
        if rtmp_target_url and not is_safe_public_stream_url(rtmp_target_url):
            raise serializers.ValidationError(
                {
                    "rtmp_target_url": (
                        "Only public rtmp/rtmps URLs are allowed. "
                        "Private/local/internal URLs are blocked."
                    )
                }
            )

        return attrs


class RealtimeOwncastChatModerationActionSerializer(serializers.Serializer):
    ACTION_BAN_USER = "ban_user"
    ACTION_UNBAN_USER = "unban_user"
    ACTION_TIMEOUT_USER = "timeout_user"
    ACTION_GRANT_MODERATOR = "grant_moderator"
    ACTION_REVOKE_MODERATOR = "revoke_moderator"
    ACTION_HIDE_MESSAGES = "hide_messages"
    ACTION_SHOW_MESSAGES = "show_messages"
    ACTION_BAN_IP = "ban_ip"
    ACTION_UNBAN_IP = "unban_ip"
    ACTION_SYNC_HANDLES = "sync_handles"
    ACTION_ENABLE_CHAT = "enable_chat"
    ACTION_DISABLE_CHAT = "disable_chat"

    USER_ACTIONS = {
        ACTION_BAN_USER,
        ACTION_UNBAN_USER,
        ACTION_TIMEOUT_USER,
        ACTION_GRANT_MODERATOR,
        ACTION_REVOKE_MODERATOR,
    }
    MESSAGE_ACTIONS = {ACTION_HIDE_MESSAGES, ACTION_SHOW_MESSAGES}
    IP_ACTIONS = {ACTION_BAN_IP, ACTION_UNBAN_IP}

    action = serializers.ChoiceField(
        choices=(
            ACTION_BAN_USER,
            ACTION_UNBAN_USER,
            ACTION_TIMEOUT_USER,
            ACTION_GRANT_MODERATOR,
            ACTION_REVOKE_MODERATOR,
            ACTION_HIDE_MESSAGES,
            ACTION_SHOW_MESSAGES,
            ACTION_BAN_IP,
            ACTION_UNBAN_IP,
            ACTION_SYNC_HANDLES,
            ACTION_ENABLE_CHAT,
            ACTION_DISABLE_CHAT,
        )
    )
    owncast_user_id = serializers.CharField(required=False, allow_blank=True, max_length=120)
    message_ids = serializers.ListField(
        child=serializers.CharField(max_length=120),
        required=False,
        allow_empty=False,
        max_length=50,
    )
    ip_address = serializers.IPAddressField(required=False, protocol="both")
    duration_seconds = serializers.IntegerField(required=False, min_value=60, max_value=86400)

    def validate(self, attrs):
        action = attrs.get("action")
        if action in self.USER_ACTIONS and not str(attrs.get("owncast_user_id") or "").strip():
            raise serializers.ValidationError({"owncast_user_id": "Owncast user ID is required."})
        if action == self.ACTION_TIMEOUT_USER and not attrs.get("duration_seconds"):
            raise serializers.ValidationError({"duration_seconds": "Timeout duration is required."})
        if action in self.MESSAGE_ACTIONS and not attrs.get("message_ids"):
            raise serializers.ValidationError({"message_ids": "At least one message ID is required."})
        if action in self.IP_ACTIONS and not attrs.get("ip_address"):
            raise serializers.ValidationError({"ip_address": "IP address is required."})
        return attrs


class RealtimeSessionJoinSerializer(serializers.Serializer):
    display_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    prefer_broadcast = serializers.BooleanField(required=False, default=False)
    device_id = serializers.RegexField(
        r"^[A-Za-z0-9_-]{8,64}$",
        required=False,
        allow_blank=True,
        help_text=(
            "Stable per-browser id. With the session slot it keeps the meeting identity stable across "
            "rejoins, so LiveKit replaces a stale connection instead of leaving a ghost participant."
        ),
    )


class RealtimeBroadcastPlaybackIssueSerializer(serializers.Serializer):
    REASON_NETWORK = "network"
    REASON_AUTHORIZATION = "authorization"
    REASON_UPSTREAM = "upstream"
    REASON_MEDIA = "media"
    REASON_UNKNOWN = "unknown"

    reason = serializers.ChoiceField(
        choices=(REASON_NETWORK, REASON_AUTHORIZATION, REASON_UPSTREAM, REASON_MEDIA, REASON_UNKNOWN)
    )
    hls_error_type = serializers.CharField(max_length=80, required=False, allow_blank=True)
    hls_error_details = serializers.RegexField(r"^[A-Za-z0-9_.;=:-]{0,80}$", required=False, allow_blank=True)
    http_status = serializers.IntegerField(required=False, min_value=0, max_value=599)
    retry_attempt = serializers.IntegerField(required=False, min_value=0, max_value=100)
    quality = serializers.RegexField(r"^[0-9]{0,5}p?$", required=False, allow_blank=True)


class RealtimeConnectionEventSerializer(serializers.Serializer):
    event = serializers.ChoiceField(
        choices=(
            "connecting",
            "connected",
            "reconnecting",
            "reconnected",
            "disconnected",
            "connection_failed",
            "quality_changed",
            "relay_fallback",
        )
    )
    reason = serializers.ChoiceField(
        choices=(
            "none",
            "unknown",
            "client_initiated",
            "duplicate_identity",
            "server_shutdown",
            "participant_removed",
            "room_deleted",
            "state_mismatch",
            "join_failure",
            "migration",
            "signal_close",
            "room_closed",
            "user_unavailable",
            "user_rejected",
            "sip_trunk_failure",
            "connection_timeout",
            "media_failure",
            "connect_error",
        ),
        required=False,
        default="none",
    )
    transport = serializers.ChoiceField(choices=("auto", "relay", "unknown"), default="unknown")
    network = serializers.ChoiceField(
        choices=("slow_2g", "2g", "3g", "4g", "wifi", "ethernet", "unknown"),
        default="unknown",
    )
    platform = serializers.ChoiceField(choices=("mobile", "desktop", "unknown"), default="unknown")
    quality = serializers.ChoiceField(
        choices=("excellent", "good", "poor", "lost", "unknown"),
        default="unknown",
    )
    retry_attempt = serializers.IntegerField(required=False, min_value=0, max_value=20, default=0)
    elapsed_ms = serializers.IntegerField(required=False, min_value=0, max_value=86400000, default=0)


class RealtimePresenterPermissionSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(min_value=1)


class RealtimeSessionRecordingSerializer(serializers.ModelSerializer):
    started_by = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    playback_url = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()

    class Meta:
        model = RealtimeSessionRecording
        fields = (
            "id",
            "session",
            "recording_type",
            "status",
            "is_active",
            "started_by",
            "livekit_egress_id",
            "output_file_path",
            "output_download_url",
            "playback_url",
            "source",
            "error",
            "started_at",
            "ended_at",
            "created_at",
            "updated_at",
        )

    def get_started_by(self, obj):
        if not obj.started_by_id:
            return None
        return {
            "id": obj.started_by_id,
            "email": obj.started_by.email,
            "full_name": obj.started_by.full_name,
        }

    def get_is_active(self, obj):
        return obj.status in RealtimeSessionRecording.ACTIVE_STATUSES

    def get_playback_url(self, obj):
        request = self.context.get("request")
        if obj.output_download_url:
            return obj.output_download_url
        # Browser recordings (video_file) are private media: always go through
        # the access-checked download view, never a public /media/ URL.
        if (getattr(obj, "video_file", None) or obj.output_file_path) and obj.pk:
            url = reverse("realtime-session-recording-download", kwargs={"recording_id": obj.pk})
            if request:
                return request.build_absolute_uri(url)
            return url
        return ""

    def get_source(self, obj):
        payload = obj.livekit_payload if isinstance(obj.livekit_payload, dict) else {}
        source = str(payload.get("source") or "").strip().lower()
        if source:
            return source
        if getattr(obj, "video_file", None):
            return "browser_fallback"
        return "livekit_egress"


class RealtimeSessionBrowserRecordingUploadSerializer(serializers.Serializer):
    video_file = serializers.FileField(required=True)
    started_at = serializers.DateTimeField(required=False, allow_null=True)
    ended_at = serializers.DateTimeField(required=False, allow_null=True)

    def validate_video_file(self, value):
        try:
            validate_video_upload(value, "video_file")
        except DjangoValidationError as exc:
            detail = getattr(exc, "message_dict", {}).get("video_file")
            if isinstance(detail, list) and detail:
                raise serializers.ValidationError(detail[0])
            if isinstance(detail, str):
                raise serializers.ValidationError(detail)
            raise serializers.ValidationError("Invalid recording video file.")
        return value


class StreamHeartbeatSerializer(serializers.Serializer):
    publishing = serializers.BooleanField(
        required=False,
        default=False,
        help_text="True while the Host Studio has a connected room and a published video track.",
    )
    state = serializers.ChoiceField(
        choices=["publishing", "reconnecting", "connected"],
        required=False,
        help_text=(
            "Host link state. 'reconnecting' while LiveKit rejoins: the server keeps the class live for the "
            "grace period instead of marking delivery failed. Defaults from 'publishing'."
        ),
    )


class BroadcastEgressStatusSerializer(serializers.Serializer):
    running = serializers.BooleanField(
        allow_null=True,
        help_text="True while LiveKit reports the egress starting/active; null when it could not be verified.",
    )
    status = serializers.CharField(help_text="LiveKit EgressStatus name, e.g. EGRESS_ACTIVE or EGRESS_FAILED.")
    error = serializers.CharField(allow_blank=True)


class StreamHeartbeatDataSerializer(serializers.Serializer):
    session = serializers.DictField(
        help_text="The session, in the same shape as GET /api/realtime/sessions/{id}/ returns it.",
    )
    egress = BroadcastEgressStatusSerializer(
        allow_null=True,
        help_text="Null for OBS sessions and for streams that are not live.",
    )
    restarted = serializers.BooleanField(help_text="True when this heartbeat replaced a dead egress.")
    grace = serializers.BooleanField(
        required=False,
        help_text="True while the server is holding the class through a host reconnect.",
    )
    host_grace_seconds = serializers.IntegerField(required=False)


class StreamHeartbeatResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    message = serializers.CharField()
    data = StreamHeartbeatDataSerializer(allow_null=True)
    errors = serializers.JSONField(allow_null=True)
