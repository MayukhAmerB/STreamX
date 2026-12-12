import json
import hashlib
import hmac
import os
import shutil
import tempfile
from decimal import Decimal
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from unittest.mock import call, patch

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core import mail, signing
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.urls import reverse
from django.test import RequestFactory, override_settings
from rest_framework.test import APIClient, APITestCase
from PIL import Image

from config.url_utils import get_media_public_url
from apps.courses.models import (
    Course,
    Enrollment,
    GuideVideo,
    Lecture,
    LectureQuestion,
    LectureProgress,
    LectureResource,
    LiveClass,
    LiveClassEnrollment,
    PublicEnrollmentLead,
    Section,
)
from apps.courses.serializers import LectureSerializer
from apps.courses.services import transcode_lecture_to_hls
from apps.payments.models import Payment, PaymentWebhookEvent
from apps.payments.provisioning import provision_paid_payment
from apps.profiles.handles import public_handle
from apps.payments.services import RazorpayServiceError
from apps.realtime import domain as realtime_domain
from apps.realtime import services as realtime_services
from apps.realtime.models import (
    OwncastChatIdentity,
    RealtimeConfiguration,
    RealtimeSession,
    RealtimeSessionRecording,
)
from apps.notifications.models import Notification, NotificationRecipient, WebPushSubscription
from apps.users.async_jobs import run_pending_jobs
from apps.users.models import AsyncJob, User
from apps.users.serializers import ProfileUpdateSerializer
from apps.users.terms import TERMS_BODY, TERMS_VERSION


def razorpay_created_order(order_id, *, amount_paise, currency, receipt, response_amount=None):
    amount = amount_paise if response_amount is None else response_amount
    return {
        "id": order_id,
        "entity": "order",
        "amount": amount,
        "amount_paid": 0,
        "amount_due": amount,
        "currency": currency,
        "receipt": receipt,
        "status": "created",
    }


def mark_terms_accepted(*users):
    accepted_at = timezone.now()
    for user in users:
        user.terms_accepted_version = TERMS_VERSION
        user.terms_accepted_at = accepted_at
        user.terms_accepted_ip = "127.0.0.1"
        user.terms_accepted_user_agent = "test-client"
        user.notifications_consent_version = TERMS_VERSION
        user.notifications_consented_at = accepted_at
        user.save(
            update_fields=[
                "terms_accepted_version",
                "terms_accepted_at",
                "terms_accepted_ip",
                "terms_accepted_user_agent",
                "notifications_consent_version",
                "notifications_consented_at",
                "updated_at",
            ]
        )


class BaseAPITestCase(APITestCase):
    def setUp(self):
        # Reset throttling/cache state per test to avoid cross-test bleed.
        cache.clear()
        self.instructor = User.objects.create_user(
            email="instructor@test.com",
            password="StrongPass@123",
            full_name="Instructor Test",
            role=User.ROLE_INSTRUCTOR,
        )
        self.student = User.objects.create_user(
            email="student@test.com",
            password="StrongPass@123",
            full_name="Student Test",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(self.instructor, self.student)
        self.course = Course.objects.create(
            title="Test Course",
            description="Course description",
            price=Decimal("499.00"),
            instructor=self.instructor,
            is_published=True,
        )
        self.section = Section.objects.create(course=self.course, title="Section 1", order=1)
        self.lecture = Lecture.objects.create(
            section=self.section,
            title="Lecture 1",
            description="Intro lecture",
            video_key="videos/test.mp4",
            order=1,
            is_preview=False,
        )

    def login(self, email, password="StrongPass@123"):
        response = self.client.post(
            reverse("auth-login"),
            {"email": email, "password": password},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response


class NotificationTests(BaseAPITestCase):
    def test_course_video_upload_creates_bell_notification_for_paid_students(self):
        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )

        Lecture.objects.create(
            section=self.section,
            title="Fresh Lecture",
            description="Fresh upload",
            video_key="videos/fresh-lecture.mp4",
            order=2,
        )

        notification = Notification.objects.get(kind=Notification.KIND_COURSE_VIDEO_UPLOADED)
        self.assertEqual(notification.course, self.course)
        self.assertIn("Fresh Lecture", notification.body)
        self.assertTrue(
            NotificationRecipient.objects.filter(
                notification=notification,
                user=self.student,
                read_at__isnull=True,
            ).exists()
        )

        self.login(self.student.email)
        response = self.client.get(reverse("notification-list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["unread_count"], 1)
        self.assertEqual(response.data["data"]["results"][0]["notification"]["kind"], "course_video_uploaded")

    def test_live_class_start_creates_notification_for_approved_students(self):
        live_class = LiveClass.objects.create(
            title="Friday Live",
            description="Live session",
            price=Decimal("0.00"),
            linked_course=self.course,
        )
        LiveClassEnrollment.objects.create(
            user=self.student,
            live_class=live_class,
            status=LiveClassEnrollment.STATUS_APPROVED,
        )

        RealtimeSession.objects.create(
            title="Friday Live Room",
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            host=self.instructor,
            linked_live_class=live_class,
        )

        notification = Notification.objects.get(kind=Notification.KIND_LIVE_CLASS_STARTED)
        self.assertEqual(notification.live_class, live_class)
        self.assertTrue(
            NotificationRecipient.objects.filter(
                notification=notification,
                user=self.student,
            ).exists()
        )

    def test_notification_read_and_push_subscription_endpoints(self):
        notification = Notification.objects.create(
            kind=Notification.KIND_ANNOUNCEMENT,
            title="Platform update",
            body="A new update is ready.",
            event_key="test-announcement",
        )
        recipient = NotificationRecipient.objects.create(
            user=self.student,
            notification=notification,
        )
        self.login(self.student.email)

        read_response = self.client.post(reverse("notification-read", args=[recipient.pk]))
        self.assertEqual(read_response.status_code, 200)
        recipient.refresh_from_db()
        self.assertIsNotNone(recipient.read_at)

        subscription_response = self.client.post(
            reverse("notification-push-subscriptions"),
            {
                "endpoint": "https://push.example.test/subscription/1",
                "keys": {"p256dh": "p256dh-key", "auth": "auth-key"},
            },
            format="json",
            HTTP_USER_AGENT="push-test-agent",
        )
        self.assertEqual(subscription_response.status_code, 200)
        subscription = WebPushSubscription.objects.get(user=self.student)
        self.assertEqual(subscription.endpoint, "https://push.example.test/subscription/1")
        self.assertTrue(subscription.is_active)


class AuthTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_csrf_endpoint_returns_token_payload_and_cookie(self):
        response = self.client.get(reverse("auth-csrf"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("csrftoken", response.cookies)
        self.assertTrue(response.data["csrf_token"])
        self.assertEqual(response.headers.get("X-CSRFToken"), response.data["csrf_token"])

    def test_current_user_endpoint_unauthenticated_returns_401(self):
        response = self.client.get(reverse("auth-user"))
        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.data["success"])
        self.assertTrue(response.data["csrf_token"])

    def test_auth_config_endpoint_does_not_expose_registration_or_oauth(self):
        response = self.client.get(reverse("auth-config"))
        self.assertEqual(response.status_code, 200)
        data = response.data["data"]
        self.assertNotIn("registration_enabled", data)
        self.assertNotIn("google_login_enabled", data)
        self.assertNotIn("auth0_enabled", data)
        self.assertEqual(data["terms_version"], TERMS_VERSION)

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="test-site-key",
        TURNSTILE_SECRET_KEY="test-secret-key",
    )
    def test_auth_config_exposes_turnstile_public_site_key_only(self):
        response = self.client.get(reverse("auth-config"))
        self.assertEqual(response.status_code, 200)
        data = response.data["data"]
        self.assertTrue(data["turnstile_enabled"])
        self.assertEqual(data["turnstile_site_key"], "test-site-key")
        self.assertNotIn("test-secret-key", json.dumps(data))

    def test_terms_endpoint_returns_current_document(self):
        response = self.client.get(reverse("auth-terms"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["version"], TERMS_VERSION)
        self.assertIn("AFFIRMATIVE CONSENT", response.data["data"]["body"])
        self.assertEqual(response.data["data"]["body"], TERMS_BODY)

    def test_terms_acceptance_records_user_consent_and_unblocks_profile(self):
        user = User.objects.create_user(
            email="terms-user@test.com",
            password="StrongPass@123",
            full_name="Terms User",
            role=User.ROLE_STUDENT,
        )
        login_resp = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertTrue(login_resp.data["data"]["terms_acceptance_required"])

        blocked_profile = self.client.get(reverse("auth-profile"))
        self.assertEqual(blocked_profile.status_code, 403)

        accept_resp = self.client.post(
            reverse("auth-terms-accept"),
            {"accepted": True, "terms_version": TERMS_VERSION},
            format="json",
            HTTP_USER_AGENT="terms-test-agent",
            REMOTE_ADDR="203.0.113.5",
        )
        self.assertEqual(accept_resp.status_code, 200)
        self.assertFalse(accept_resp.data["data"]["terms_acceptance_required"])
        user.refresh_from_db()
        self.assertEqual(user.terms_accepted_version, TERMS_VERSION)
        self.assertEqual(user.notifications_consent_version, TERMS_VERSION)
        self.assertIsNotNone(user.terms_accepted_at)
        self.assertIsNotNone(user.notifications_consented_at)
        self.assertEqual(user.terms_acceptances.count(), 1)

        allowed_profile = self.client.get(reverse("auth-profile"))
        self.assertEqual(allowed_profile.status_code, 200)

    def test_terms_acceptance_requires_explicit_agreement(self):
        user = User.objects.create_user(
            email="terms-reject@test.com",
            password="StrongPass@123",
            full_name="Terms Reject",
            role=User.ROLE_STUDENT,
        )
        self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        response = self.client.post(
            reverse("auth-terms-accept"),
            {"accepted": False, "terms_version": TERMS_VERSION},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertEqual(user.terms_accepted_version, "")

    def test_admin_created_user_login_sets_jwt_cookies(self):
        User.objects.create_user(
            email="newuser@test.com",
            full_name="New User",
            password="StrongPass@123",
            role=User.ROLE_STUDENT,
        )
        login_resp = self.client.post(
            reverse("auth-login"),
            {"email": "newuser@test.com", "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertTrue(login_resp.data["success"])
        self.assertIn("csrftoken", login_resp.cookies)

    def test_login_accepts_lowercased_email_for_mixed_case_stored_account(self):
        user = User.objects.create_user(
            email="Ad195@Test.com",
            password="StrongPass@123",
            full_name="Mixed Case User",
            role=User.ROLE_STUDENT,
        )
        self.assertEqual(user.email, "ad195@test.com")

        login_resp = self.client.post(
            reverse("auth-login"),
            {"email": "ad195@test.com", "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertTrue(login_resp.data["success"])

    def test_public_registration_and_oauth_routes_are_absent(self):
        for endpoint in (
            "/api/auth/register/",
            "/api/auth/google/",
            "/api/auth/auth0/",
            "/api/auth/auth0/link/",
        ):
            response = self.client.post(endpoint, {}, format="json")
            self.assertEqual(response.status_code, 404)

    def test_logout_blacklists_refresh_token(self):
        user = User.objects.create_user(
            email="logoutblacklist@test.com",
            full_name="Logout Blacklist",
            password="StrongPass@123",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(user)
        self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        issued_refresh = self.client.cookies.get("refresh_token").value

        logout_resp = self.client.post(reverse("auth-logout"), format="json")
        self.assertEqual(logout_resp.status_code, 200)

        attack_client = self.client_class()
        attack_client.cookies["refresh_token"] = issued_refresh
        refresh_resp = attack_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(refresh_resp.status_code, 401)

    @override_settings(MAX_CONCURRENT_SESSIONS_PER_STUDENT=2)
    def test_student_login_past_the_session_cap_invalidates_the_oldest_device_session(self):
        user = User.objects.create_user(
            email="single-session@test.com",
            password="StrongPass@123",
            full_name="Single Session User",
            role=User.ROLE_STUDENT,
        )

        first_client = self.client_class()
        first_login = first_client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(first_login.status_code, 200)
        first_refresh = first_client.cookies.get("refresh_token").value

        second_client = self.client_class()
        second_login = second_client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(second_login.status_code, 200)
        self.assertEqual(first_client.get(reverse("auth-user")).status_code, 200)

        third_client = self.client_class()
        third_login = third_client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(third_login.status_code, 200)

        stale_current_user = first_client.get(reverse("auth-user"))
        self.assertEqual(stale_current_user.status_code, 401)

        first_client.cookies["refresh_token"] = first_refresh
        stale_refresh = first_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(stale_refresh.status_code, 401)
        self.assertFalse(stale_refresh.data["success"])
        self.assertEqual(stale_refresh.data["errors"]["code"], "session_replaced")

        self.assertEqual(second_client.get(reverse("auth-user")).status_code, 200)
        self.assertEqual(third_client.get(reverse("auth-user")).status_code, 200)

    def test_admin_can_keep_concurrent_sessions_across_devices(self):
        admin_user = User.objects.create_user(
            email="admin-multi@test.com",
            password="StrongPass@123",
            full_name="Admin Multi Session",
            role=User.ROLE_INSTRUCTOR,
            is_staff=True,
        )

        first_client = self.client_class()
        first_login = first_client.post(
            reverse("auth-login"),
            {"email": admin_user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(first_login.status_code, 200)
        first_refresh = first_client.cookies.get("refresh_token").value

        second_client = self.client_class()
        second_login = second_client.post(
            reverse("auth-login"),
            {"email": admin_user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(second_login.status_code, 200)

        first_current_user = first_client.get(reverse("auth-user"))
        self.assertEqual(first_current_user.status_code, 200)

        first_client.cookies["refresh_token"] = first_refresh
        first_refresh_response = first_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(first_refresh_response.status_code, 200)

        second_current_user = second_client.get(reverse("auth-user"))
        self.assertEqual(second_current_user.status_code, 200)

    @override_settings(AUTH_CONCURRENT_SESSION_EMAILS=["allowed-admin@test.com"])
    def test_configured_admin_email_can_keep_concurrent_sessions_across_devices(self):
        admin_user = User.objects.create_user(
            email="allowed-admin@test.com",
            password="StrongPass@123",
            full_name="Configured Admin Multi Session",
            role=User.ROLE_INSTRUCTOR,
            is_staff=False,
            is_superuser=False,
        )

        first_client = self.client_class()
        first_login = first_client.post(
            reverse("auth-login"),
            {"email": admin_user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(first_login.status_code, 200)
        first_refresh = first_client.cookies.get("refresh_token").value

        second_client = self.client_class()
        second_login = second_client.post(
            reverse("auth-login"),
            {"email": admin_user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(second_login.status_code, 200)

        first_current_user = first_client.get(reverse("auth-user"))
        self.assertEqual(first_current_user.status_code, 200)

        first_client.cookies["refresh_token"] = first_refresh
        first_refresh_response = first_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(first_refresh_response.status_code, 200)

        second_current_user = second_client.get(reverse("auth-user"))
        self.assertEqual(second_current_user.status_code, 200)

    @override_settings(ACCOUNT_SELF_SERVICE_CREDENTIALS_ENABLED=True)
    def test_change_password_revokes_preexisting_refresh_tokens(self):
        user = User.objects.create_user(
            email="changepass@test.com",
            password="StrongPass@123",
            full_name="Change Password User",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(user)
        login_resp = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200)
        issued_refresh = self.client.cookies.get("refresh_token").value

        change_resp = self.client.post(
            reverse("auth-change-password"),
            {"current_password": "StrongPass@123", "new_password": "NewStrongPass@123"},
            format="json",
        )
        self.assertEqual(change_resp.status_code, 200)

        stale_client = self.client_class()
        stale_client.cookies["refresh_token"] = issued_refresh
        stale_refresh = stale_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(stale_refresh.status_code, 401)

    def test_register_route_is_not_available(self):
        response = self.client.post(
            "/api/auth/register/",
            {
                "email": "blocked@test.com",
                "full_name": "Blocked User",
                "password": "StrongPass@123",
                "role": "student",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_login_rejects_credentials_in_url_query_string(self):
        user = User.objects.create_user(
            email="querylogin@test.com",
            password="StrongPass@123",
            full_name="Query Login",
            role=User.ROLE_STUDENT,
        )
        response = self.client.post(
            f"{reverse('auth-login')}?email={user.email}&password=StrongPass@123",
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.assertEqual(
            response.data["errors"]["detail"],
            "Credentials must not be sent in URL query parameters.",
        )

    def test_login_rejects_sqli_payload(self):
        user = User.objects.create_user(
            email="sqli-login@test.com",
            password="StrongPass@123",
            full_name="SQLi Login",
            role=User.ROLE_STUDENT,
        )
        response = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "' OR 1=1 --"},
            format="json",
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload["success"])

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="test-site-key",
        TURNSTILE_SECRET_KEY="test-secret-key",
    )
    def test_login_requires_turnstile_token_when_enabled(self):
        user = User.objects.create_user(
            email="turnstile-login@test.com",
            password="StrongPass@123",
            full_name="Turnstile Login",
            role=User.ROLE_STUDENT,
        )
        response = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "turnstile_required")

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="test-site-key",
        TURNSTILE_SECRET_KEY="test-secret-key",
    )
    @patch("config.turnstile._call_siteverify")
    def test_login_accepts_valid_turnstile_token(self, mock_siteverify):
        mock_siteverify.return_value = {
            "success": True,
            "hostname": "alsyedinitiative.com",
            "action": "auth",
        }
        user = User.objects.create_user(
            email="turnstile-valid@test.com",
            password="StrongPass@123",
            full_name="Turnstile Valid",
            role=User.ROLE_STUDENT,
        )
        response = self.client.post(
            reverse("auth-login"),
            {
                "email": user.email,
                "password": "StrongPass@123",
                "turnstile_token": "valid-token",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["success"])
        mock_siteverify.assert_called_once()

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        CONTACT_RECEIVER_EMAIL="contact@test.com",
    )
    def test_contact_endpoint_sends_email(self):
        response = self.client.post(
            reverse("auth-contact"),
            {
                "name": "Visitor",
                "email": "visitor@test.com",
                "subject": "Need help",
                "message": "I want to know more about your courses and pricing.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["success"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("[Contact] Need help", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["contact@test.com"])

    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="test-site-key",
        TURNSTILE_SECRET_KEY="test-secret-key",
    )
    def test_contact_endpoint_requires_turnstile_when_enabled(self):
        response = self.client.post(
            reverse("auth-contact"),
            {
                "name": "Visitor",
                "email": "visitor@test.com",
                "subject": "Need help",
                "message": "I want to know more about your courses and pricing.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "turnstile_required")

    @override_settings(
        ACCOUNT_SELF_SERVICE_CREDENTIALS_ENABLED=True,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        FRONTEND_URL="http://localhost:5173",
    )
    def test_password_reset_request_and_confirm_updates_password(self):
        user = User.objects.create_user(
            email="resetme@test.com",
            password="StrongPass@123",
            full_name="Reset Me",
            role=User.ROLE_STUDENT,
        )
        request_resp = self.client.post(
            reverse("auth-password-reset"),
            {"email": user.email},
            format="json",
        )
        self.assertEqual(request_resp.status_code, 200)
        self.assertTrue(request_resp.data["success"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Reset your Al syed Initiative password", mail.outbox[0].subject)

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)

        stale_client = self.client_class()
        login_before_reset = stale_client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(login_before_reset.status_code, 200)
        stale_refresh_token = stale_client.cookies.get("refresh_token").value

        confirm_resp = self.client.post(
            reverse("auth-password-reset-confirm"),
            {
                "uid": uid,
                "token": token,
                "new_password": "NewStrongPass@123",
            },
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, 200)

        stale_client.cookies["refresh_token"] = stale_refresh_token
        stale_refresh = stale_client.post(reverse("auth-refresh"), {}, format="json")
        self.assertEqual(stale_refresh.status_code, 401)
        self.client.post(reverse("auth-logout"))
        login_resp = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "NewStrongPass@123"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200)

    @override_settings(
        ACCOUNT_SELF_SERVICE_CREDENTIALS_ENABLED=True,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        FRONTEND_URL="https://alsyedinitiative.com",
        CORS_ALLOWED_ORIGINS=["https://alsyedinitiative.com", "https://app.owlcognito.example"],
    )
    def test_password_reset_link_uses_the_trusted_request_origin(self):
        user = User.objects.create_user(
            email="owl-reset@test.com",
            password="StrongPass@123",
            full_name="Owl Reset",
            role=User.ROLE_STUDENT,
        )
        response = self.client.post(
            reverse("auth-password-reset"),
            {"email": user.email},
            format="json",
            HTTP_ORIGIN="https://app.owlcognito.example",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("https://app.owlcognito.example/reset-password?", mail.outbox[0].body)

    @override_settings(ACCOUNT_SELF_SERVICE_CREDENTIALS_ENABLED=False)
    def test_admin_managed_credentials_block_all_self_service_password_updates(self):
        user = User.objects.create_user(
            email="admin-managed@test.com",
            password="AdminIssuedPass@123",
            full_name="Admin Managed User",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(user)

        reset_request = self.client.post(
            reverse("auth-password-reset"),
            {"email": user.email},
            format="json",
        )
        self.assertEqual(reset_request.status_code, 403)
        self.assertEqual(reset_request.data["errors"]["detail"], "Password management is handled by admin.")

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        reset_confirm = self.client.post(
            reverse("auth-password-reset-confirm"),
            {
                "uid": uid,
                "token": token,
                "new_password": "UserChosenPass@123",
            },
            format="json",
        )
        self.assertEqual(reset_confirm.status_code, 403)
        self.assertTrue(user.check_password("AdminIssuedPass@123"))

        login_response = self.client.post(
            reverse("auth-login"),
            {"email": user.email, "password": "AdminIssuedPass@123"},
            format="json",
        )
        self.assertEqual(login_response.status_code, 200)
        change_response = self.client.post(
            reverse("auth-change-password"),
            {
                "current_password": "AdminIssuedPass@123",
                "new_password": "UserChosenPass@123",
            },
            format="json",
        )
        self.assertEqual(change_response.status_code, 403)
        user.refresh_from_db()
        self.assertTrue(user.check_password("AdminIssuedPass@123"))


class AdminPasswordVerificationTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.superuser = User.objects.create_superuser(
            email="superadmin@test.com",
            password="StrongPass@123",
            full_name="Super Admin",
        )
        self.staff_user = User.objects.create_user(
            email="staffonly@test.com",
            password="StrongPass@123",
            full_name="Staff User",
            is_staff=True,
            role=User.ROLE_INSTRUCTOR,
        )
        self.target_user = User.objects.create_user(
            email="verifyme@test.com",
            password="VerifyMe@123",
            full_name="Verify Me",
            role=User.ROLE_STUDENT,
        )

    def test_superuser_can_open_password_verification_page(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:users_user_verify_password", args=[self.target_user.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Verify password")
        self.assertContains(response, self.target_user.email)

    def test_superuser_can_verify_existing_user_password(self):
        self.client.force_login(self.superuser)
        candidate_password = "VerifyMe@123"
        response = self.client.post(
            reverse("admin:users_user_verify_password", args=[self.target_user.pk]),
            {"password": candidate_password},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "matches the stored password hash")
        self.assertNotContains(response, candidate_password)
        self.assertTrue(
            LogEntry.objects.filter(
                user_id=self.superuser.pk,
                object_id=str(self.target_user.pk),
                change_message__contains="Password verification attempted.",
            ).exists()
        )

    def test_superuser_sees_failure_for_wrong_password(self):
        self.client.force_login(self.superuser)
        response = self.client.post(
            reverse("admin:users_user_verify_password", args=[self.target_user.pk]),
            {"password": "WrongPassword@123"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not match the stored password hash")

    def test_non_superuser_cannot_access_password_verification_page(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("admin:users_user_verify_password", args=[self.target_user.pk]))
        self.assertEqual(response.status_code, 403)


class RateLimitTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="ratelimit@test.com",
            password="StrongPass@123",
            full_name="Rate Limit User",
            role=User.ROLE_STUDENT,
        )

    def test_login_endpoint_is_throttled(self):
        status_codes = []
        max_failures = int(getattr(settings, "AUTH_LOGIN_MAX_FAILURES", 10))
        for _ in range(max_failures + 1):
            response = self.client.post(
                reverse("auth-login"),
                {"email": self.user.email, "password": "WrongPass@123"},
                format="json",
            )
            status_codes.append(response.status_code)
        self.assertEqual(status_codes[:max_failures], [400] * max_failures)
        self.assertEqual(status_codes[max_failures], 429)

    @override_settings(AUTH_LOGIN_MAX_FAILURES=1, AUTH_LOGIN_LOCKOUT_SECONDS=120)
    def test_login_is_temporarily_locked_after_repeated_failures(self):
        first = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
        )
        self.assertEqual(first.status_code, 400)

        second = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
        )
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.data["errors"]["code"], "login_temporarily_locked")

    @override_settings(AUTH_LOGIN_MAX_FAILURES=2, AUTH_LOGIN_LOCKOUT_SECONDS=120)
    def test_login_lockout_is_scoped_to_target_email(self):
        other_user = User.objects.create_user(
            email="other-login@test.com",
            password="StrongPass@123",
            full_name="Other Login User",
            role=User.ROLE_STUDENT,
        )

        first = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
        )
        second = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
        )
        third = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
        )

        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(third.status_code, 429)
        self.assertEqual(third.data["errors"]["code"], "login_temporarily_locked")

        other_login = self.client.post(
            reverse("auth-login"),
            {"email": other_user.email, "password": "StrongPass@123"},
            format="json",
        )
        self.assertEqual(other_login.status_code, 200)

    @override_settings(AUTH_LOGIN_MAX_FAILURES=2, AUTH_LOGIN_LOCKOUT_SECONDS=120)
    def test_login_lockout_is_scoped_to_email_plus_client_ip(self):
        first = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
            REMOTE_ADDR="198.51.100.10",
        )
        second = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
            REMOTE_ADDR="198.51.100.10",
        )
        locked = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "WrongPass@123"},
            format="json",
            REMOTE_ADDR="198.51.100.10",
        )
        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 400)
        self.assertEqual(locked.status_code, 429)

        unaffected_ip_login = self.client.post(
            reverse("auth-login"),
            {"email": self.user.email, "password": "StrongPass@123"},
            format="json",
            REMOTE_ADDR="203.0.113.44",
        )
        self.assertEqual(unaffected_ip_login.status_code, 200)

    @override_settings(
        AUTH_LOGIN_MAX_FAILURES=100,
        AUTH_LOGIN_LOCKOUT_SECONDS=3600,
        TRUST_X_FORWARDED_FOR=False,
    )
    def test_login_throttle_ignores_untrusted_x_forwarded_for_header(self):
        status_codes = []
        for idx in range(11):
            response = self.client.post(
                reverse("auth-login"),
                {"email": self.user.email, "password": "WrongPass@123"},
                format="json",
                REMOTE_ADDR="198.51.100.77",
                HTTP_X_FORWARDED_FOR=f"203.0.113.{idx}, 198.51.100.10",
            )
            status_codes.append(response.status_code)

        self.assertEqual(status_codes[:10], [400] * 10)
        self.assertEqual(status_codes[10], 429)


class UploadValidationTests(APITestCase):
    @staticmethod
    def _make_profile_image(name="avatar.jpg", image_format="JPEG", content_type="image/jpeg"):
        buffer = BytesIO()
        Image.new("RGB", (16, 16), color="white").save(buffer, format=image_format)
        return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)

    def test_lecture_serializer_rejects_invalid_video_extension(self):
        instructor = User.objects.create_user(
            email="vid@test.com",
            password="StrongPass@123",
            full_name="Vid Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        course = Course.objects.create(
            title="Video Course",
            description="Course description",
            price=Decimal("100.00"),
            instructor=instructor,
            is_published=True,
        )
        section = Section.objects.create(course=course, title="Module 1", order=1)
        bad_video = SimpleUploadedFile("bad.exe", b"not-a-video", content_type="application/octet-stream")

        serializer = LectureSerializer(
            data={
                "section": section.id,
                "title": "Bad Lecture",
                "description": "Invalid file",
                "order": 1,
                "is_preview": False,
                "video_file": bad_video,
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("video_file", serializer.errors)

    def test_profile_serializer_rejects_invalid_image_extension(self):
        user = User.objects.create_user(
            email="profile@test.com",
            password="StrongPass@123",
            full_name="Profile User",
            role=User.ROLE_STUDENT,
        )
        bad_image = SimpleUploadedFile("avatar.gif", b"GIF89a", content_type="image/gif")
        serializer = ProfileUpdateSerializer(
            user,
            data={"full_name": "Profile User", "profile_image": bad_image},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("profile_image", serializer.errors)

    def test_profile_serializer_rejects_non_image_payload_with_jpg_extension(self):
        user = User.objects.create_user(
            email="profile-binary@test.com",
            password="StrongPass@123",
            full_name="Profile User Binary",
            role=User.ROLE_STUDENT,
        )
        fake_jpg = SimpleUploadedFile("avatar.jpg", b"<script>alert('x')</script>", content_type="image/jpeg")
        serializer = ProfileUpdateSerializer(
            user,
            data={"full_name": "Profile User Binary", "profile_image": fake_jpg},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("profile_image", serializer.errors)

    def test_profile_serializer_rejects_dangerous_double_extension_image_name(self):
        user = User.objects.create_user(
            email="profile-double-ext@test.com",
            password="StrongPass@123",
            full_name="Profile User Double Extension",
            role=User.ROLE_STUDENT,
        )
        disguised_image = self._make_profile_image(name="avatar.php.jpg")
        serializer = ProfileUpdateSerializer(
            user,
            data={"full_name": "Profile User Double Extension", "profile_image": disguised_image},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("profile_image", serializer.errors)
        self.assertIn("embedded executable or script extensions", str(serializer.errors["profile_image"][0]))

    def test_profile_serializer_rejects_jpeg_extension_even_for_valid_image_binary(self):
        user = User.objects.create_user(
            email="profile-jpeg@test.com",
            password="StrongPass@123",
            full_name="Profile User Jpeg",
            role=User.ROLE_STUDENT,
        )
        jpeg_image = self._make_profile_image(name="avatar.jpeg")
        serializer = ProfileUpdateSerializer(
            user,
            data={"full_name": "Profile User Jpeg", "profile_image": jpeg_image},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("profile_image", serializer.errors)
        self.assertIn("Only JPG or PNG profile images are allowed.", str(serializer.errors["profile_image"][0]))

    def test_profile_serializer_rejects_profile_image_url_value(self):
        user = User.objects.create_user(
            email="profile-url@test.com",
            password="StrongPass@123",
            full_name="Profile User Url",
            role=User.ROLE_STUDENT,
        )
        serializer = ProfileUpdateSerializer(
            user,
            data={"full_name": "Profile User Url", "profile_image": "https://evil.example/avatar.jpg"},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("profile_image", serializer.errors)

    def test_lecture_serializer_rejects_non_video_payload_with_mp4_extension(self):
        instructor = User.objects.create_user(
            email="vid-binary@test.com",
            password="StrongPass@123",
            full_name="Vid Instructor Binary",
            role=User.ROLE_INSTRUCTOR,
        )
        course = Course.objects.create(
            title="Video Binary Course",
            description="Course description",
            price=Decimal("100.00"),
            instructor=instructor,
            is_published=True,
        )
        section = Section.objects.create(course=course, title="Module 1", order=1)
        fake_video = SimpleUploadedFile("bad.mp4", b"not-a-real-video-container", content_type="video/mp4")

        serializer = LectureSerializer(
            data={
                "section": section.id,
                "title": "Bad Lecture Binary",
                "description": "Invalid video binary",
                "order": 1,
                "is_preview": False,
                "video_file": fake_video,
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("video_file", serializer.errors)

    def test_lecture_resource_rejects_invalid_document_extension(self):
        instructor = User.objects.create_user(
            email="resource@test.com",
            password="StrongPass@123",
            full_name="Resource Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        course = Course.objects.create(
            title="Resource Course",
            description="Course description",
            price=Decimal("100.00"),
            instructor=instructor,
            is_published=True,
        )
        section = Section.objects.create(course=course, title="Module 1", order=1)
        lecture = Lecture.objects.create(
            section=section,
            title="Lecture With Resources",
            description="Lecture description",
            video_key="videos/resource.mp4",
            order=1,
            is_preview=False,
        )
        resource = LectureResource(
            lecture=lecture,
            title="Bad Resource",
            resource_file=SimpleUploadedFile(
                "malware.exe",
                b"not-a-document",
                content_type="application/octet-stream",
            ),
            order=1,
        )

        with self.assertRaisesMessage(Exception, "Only TXT, PDF, PPT, PPTX, DOC, or DOCX files are allowed."):
            resource.full_clean()


class SecurityHeaderTests(APITestCase):
    def test_api_responses_include_security_headers(self):
        response = self.client.get(reverse("course-list-create"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'none'", response["Content-Security-Policy"])
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertIn("payment=()", response["Permissions-Policy"])


class CourseCardFeatureAPITests(APITestCase):
    def test_public_course_list_exposes_default_card_features(self):
        course = Course.objects.create(
            title="Feature Card Course",
            description="Feature API regression test.",
            price=Decimal("3500.00"),
            is_published=True,
        )

        response = self.client.get(reverse("course-list-create"))

        self.assertEqual(response.status_code, 200)
        returned_course = next(item for item in response.data["data"] if item["id"] == course.id)
        self.assertEqual(len(returned_course["course_card_features"]), 6)
        self.assertEqual(returned_course["course_card_features"][0]["title"], "Live Sessions")


class RequestFirewallTests(APITestCase):
    def test_blocks_sqli_in_query_params(self):
        response = self.client.get(
            reverse("course-list-create"),
            {"search": "' OR 1=1 --"},
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Request blocked by security policy.")

    def test_blocks_url_encoded_sqli_payload(self):
        response = self.client.get(
            reverse("course-list-create"),
            {"search": "%27%20OR%201%3D1%20--"},
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Request blocked by security policy.")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        CONTACT_RECEIVER_EMAIL="contact@test.com",
    )
    def test_blocks_sqli_in_json_body(self):
        response = self.client.post(
            reverse("auth-contact"),
            {
                "name": "Visitor",
                "email": "visitor@test.com",
                "subject": "Need help",
                "message": "' UNION SELECT password FROM auth_user --",
            },
            format="json",
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["message"], "Request blocked by security policy.")


class PaginationTests(APITestCase):
    def setUp(self):
        self.instructor = User.objects.create_user(
            email="pagination-instructor@test.com",
            password="StrongPass@123",
            full_name="Pagination Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        for i in range(3):
            Course.objects.create(
                title=f"Course {i}",
                description="Course description",
                price=Decimal("100.00"),
                instructor=self.instructor,
                is_published=True,
            )
        for i in range(3):
            LiveClass.objects.create(
                title=f"Live Class {i}",
                description="Live class description",
                month_number=i + 1,
                level=LiveClass.LEVEL_BEGINNER if i == 0 else (LiveClass.LEVEL_INTERMEDIATE if i == 1 else LiveClass.LEVEL_ADVANCED),
                is_active=True,
            )

    def test_course_list_optional_pagination(self):
        response = self.client.get(reverse("course-list-create"), {"paginate": 1, "page": 1, "page_size": 2})
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.data["data"], dict)
        self.assertIn("results", response.data["data"])
        self.assertIn("pagination", response.data["data"])
        self.assertEqual(len(response.data["data"]["results"]), 2)
        self.assertEqual(response.data["data"]["pagination"]["total"], 3)

    def test_live_class_list_optional_pagination(self):
        response = self.client.get(reverse("live-class-list"), {"paginate": 1, "page": 1, "page_size": 2})
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.data["data"], dict)
        self.assertEqual(len(response.data["data"]["results"]), 2)
        self.assertEqual(response.data["data"]["pagination"]["total"], 3)

    def test_course_list_rejects_unknown_query_params(self):
        response = self.client.get(reverse("course-list-create"), {"unknown_field": "id"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.assertEqual(response.data["errors"]["detail"], "Unsupported query parameters.")

    def test_live_class_list_rejects_unknown_query_params(self):
        response = self.client.get(reverse("live-class-list"), {"order_by": "created_at"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.assertEqual(response.data["errors"]["detail"], "Unsupported query parameters.")


class PermissionTests(BaseAPITestCase):
    def test_anonymous_users_can_read_published_courses_but_cannot_mutate_them(self):
        list_response = self.client.get(reverse("course-list-create"))
        detail_response = self.client.get(
            reverse("course-detail", kwargs={"pk": self.course.id})
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(detail_response.status_code, 200)

        create_response = self.client.post(
            reverse("course-list-create"),
            {
                "title": "Anonymous Course",
                "description": "Must not be created",
                "price": "100.00",
                "is_published": False,
            },
            format="json",
        )
        update_response = self.client.patch(
            reverse("course-detail", kwargs={"pk": self.course.id}),
            {"title": "Anonymous Update"},
            format="json",
        )
        delete_response = self.client.delete(
            reverse("course-detail", kwargs={"pk": self.course.id})
        )

        self.assertIn(create_response.status_code, {401, 403})
        self.assertIn(update_response.status_code, {401, 403})
        self.assertIn(delete_response.status_code, {401, 403})
        self.course.refresh_from_db()
        self.assertEqual(self.course.title, "Test Course")

    def test_student_cannot_create_course_but_instructor_can(self):
        self.login(self.student.email)
        student_resp = self.client.post(
            reverse("course-list-create"),
            {
                "title": "Student Course",
                "description": "Not allowed",
                "price": "100.00",
                "thumbnail": "",
                "is_published": False,
            },
            format="json",
        )
        self.assertEqual(student_resp.status_code, 403)

        self.client.post(reverse("auth-logout"))
        self.login(self.instructor.email)
        instructor_resp = self.client.post(
            reverse("course-list-create"),
            {
                "title": "Instructor Course",
                "description": "Allowed",
                "price": "100.00",
                "thumbnail": "",
                "is_published": False,
            },
            format="json",
        )
        self.assertEqual(instructor_resp.status_code, 201)
        self.assertTrue(instructor_resp.data["success"])

    def test_instructor_cannot_create_course_with_private_thumbnail_url(self):
        self.login(self.instructor.email)
        response = self.client.post(
            reverse("course-list-create"),
            {
                "title": "Private Thumbnail URL",
                "description": "Should be blocked",
                "price": "100.00",
                "thumbnail": "http://127.0.0.1/internal-image.png",
                "is_published": False,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("thumbnail", response.data["errors"])


class HostingerMediaUploadTests(BaseAPITestCase):
    @staticmethod
    def _build_thumbnail_file():
        image_buffer = BytesIO()
        Image.new("RGB", (64, 64), color="#2b8a3e").save(image_buffer, format="JPEG")
        image_buffer.seek(0)
        return SimpleUploadedFile("thumbnail.jpg", image_buffer.read(), content_type="image/jpeg")

    def test_instructor_can_create_course_with_uploaded_thumbnail(self):
        self.login(self.instructor.email)
        thumbnail = self._build_thumbnail_file()
        response = self.client.post(
            reverse("course-list-create"),
            {
                "title": "Uploaded Thumbnail Course",
                "description": "Course with local thumbnail upload",
                "price": "149.00",
                "thumbnail": "",
                "thumbnail_file": thumbnail,
                "is_published": False,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        created_course = Course.objects.get(title="Uploaded Thumbnail Course")
        self.assertTrue(bool(created_course.thumbnail_file))

    def test_instructor_can_create_lecture_with_uploaded_video_file(self):
        self.login(self.instructor.email)
        video_file = SimpleUploadedFile(
            "lesson.mp4",
            b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
            content_type="video/mp4",
        )
        response = self.client.post(
            reverse("lecture-create"),
            {
                "section": self.section.id,
                "title": "Uploaded Lecture",
                "description": "Lecture with local file upload",
                "video_key": "",
                "video_file": video_file,
                "order": 2,
                "is_preview": False,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        lecture = Lecture.objects.get(title="Uploaded Lecture")
        self.assertTrue(bool(lecture.video_file))
        self.assertEqual(lecture.video_key, "")


class MediaPublicUrlTests(APITestCase):
    @override_settings(MEDIA_PUBLIC_BASE_URL="https://alsyedinitiative.com/media")
    def test_media_public_url_avoids_duplicate_media_prefix(self):
        self.assertEqual(
            get_media_public_url("/media/course_thumbnails/test.jpg"),
            "https://alsyedinitiative.com/media/course_thumbnails/test.jpg",
        )

    @override_settings(MEDIA_PUBLIC_BASE_URL="https://alsyedinitiative.com")
    def test_media_public_url_supports_origin_only_base(self):
        self.assertEqual(
            get_media_public_url("/media/course_thumbnails/test.jpg"),
            "https://alsyedinitiative.com/media/course_thumbnails/test.jpg",
        )

    def test_course_thumbnail_file_url_falls_back_to_thumbnail_when_file_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(
                MEDIA_ROOT=tmpdir,
                MEDIA_PUBLIC_BASE_URL="https://alsyedinitiative.com/media",
                ALLOWED_HOSTS=["api.alsyedinitiative.com", "testserver", "localhost"],
            ):
                instructor = User.objects.create_user(
                    email="thumb-fallback@test.com",
                    password="StrongPass@123",
                    full_name="Thumbnail Fallback Instructor",
                    role=User.ROLE_INSTRUCTOR,
                )
                image_buffer = BytesIO()
                Image.new("RGB", (80, 80), color="#303030").save(image_buffer, format="JPEG")
                image_buffer.seek(0)
                thumbnail_file = SimpleUploadedFile(
                    "thumb.jpg",
                    image_buffer.read(),
                    content_type="image/jpeg",
                )
                course = Course.objects.create(
                    title="Thumbnail Fallback Course",
                    description="Fallback behavior test",
                    price=Decimal("199.00"),
                    instructor=instructor,
                    is_published=True,
                    thumbnail="https://example.com/fallback-thumb.jpg",
                    thumbnail_file=thumbnail_file,
                )

                file_name = course.thumbnail_file.name
                self.assertTrue(course._has_accessible_thumbnail_file())
                self.assertEqual(
                    course.get_thumbnail_url(),
                    f"https://alsyedinitiative.com/media/{file_name}",
                )

                course.thumbnail_file.storage.delete(file_name)
                self.assertFalse(course._has_accessible_thumbnail_file())
                self.assertEqual(course.get_thumbnail_url(), "https://example.com/fallback-thumb.jpg")

    def test_course_thumbnail_endpoint_serves_uploaded_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(
                MEDIA_ROOT=tmpdir,
                MEDIA_PUBLIC_BASE_URL="https://alsyedinitiative.com/media",
            ):
                instructor = User.objects.create_user(
                    email="thumb-endpoint@test.com",
                    password="StrongPass@123",
                    full_name="Thumbnail Endpoint Instructor",
                    role=User.ROLE_INSTRUCTOR,
                )
                image_buffer = BytesIO()
                Image.new("RGB", (96, 96), color="#454545").save(image_buffer, format="JPEG")
                image_buffer.seek(0)
                thumbnail_file = SimpleUploadedFile(
                    "thumb-endpoint.jpg",
                    image_buffer.read(),
                    content_type="image/jpeg",
                )
                course = Course.objects.create(
                    title="Thumbnail Endpoint Course",
                    description="Thumbnail endpoint behavior test",
                    price=Decimal("149.00"),
                    instructor=instructor,
                    is_published=True,
                    thumbnail_file=thumbnail_file,
                )

                response = self.client.get(reverse("course-thumbnail", args=[course.id]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertIn("max-age=3600", response["Cache-Control"])
                self.assertGreater(sum(len(chunk) for chunk in response.streaming_content), 0)

    def test_course_thumbnail_url_uses_version_query_when_request_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(
                MEDIA_ROOT=tmpdir,
                MEDIA_PUBLIC_BASE_URL="https://alsyedinitiative.com/media",
                ALLOWED_HOSTS=["api.alsyedinitiative.com", "testserver", "localhost"],
            ):
                instructor = User.objects.create_user(
                    email="thumb-version@test.com",
                    password="StrongPass@123",
                    full_name="Thumbnail Version Instructor",
                    role=User.ROLE_INSTRUCTOR,
                )
                image_buffer = BytesIO()
                Image.new("RGB", (90, 90), color="#222222").save(image_buffer, format="JPEG")
                image_buffer.seek(0)
                thumbnail_file = SimpleUploadedFile(
                    "thumb-version.jpg",
                    image_buffer.read(),
                    content_type="image/jpeg",
                )
                course = Course.objects.create(
                    title="Thumbnail Version Course",
                    description="URL cache-busting behavior test",
                    price=Decimal("129.00"),
                    instructor=instructor,
                    is_published=True,
                    thumbnail_file=thumbnail_file,
                )

                request = RequestFactory().get(
                    "/",
                    secure=True,
                    HTTP_HOST="api.alsyedinitiative.com",
                )
                thumbnail_url = course.get_thumbnail_url(request=request)

                self.assertIn(f"/api/courses/{course.id}/thumbnail/", thumbnail_url)
                self.assertIn("?v=", thumbnail_url)


class InstructorDeletionSafetyTests(APITestCase):
    def test_deleting_instructor_keeps_course_with_null_instructor(self):
        instructor = User.objects.create_user(
            email="delete-instructor@test.com",
            password="StrongPass@123",
            full_name="Delete Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        course = Course.objects.create(
            title="Instructor Deletion Safe Course",
            description="Course should survive instructor deletion.",
            price=Decimal("199.00"),
            instructor=instructor,
            is_published=True,
            launch_status=Course.STATUS_COMING_SOON,
            category=Course.CATEGORY_OSINT,
            level=Course.LEVEL_BEGINNER,
        )

        instructor.delete()
        self.assertTrue(Course.objects.filter(pk=course.pk).exists())

        course.refresh_from_db()
        self.assertIsNone(course.instructor_id)

        response = self.client.get(reverse("course-list-create"))
        self.assertEqual(response.status_code, 200)
        returned_ids = {item["id"] for item in response.data["data"]}
        self.assertIn(course.id, returned_ids)


@override_settings(
    DIRECT_COURSE_PAYMENTS_ENABLED=True,
    RAZORPAY_KEY_ID="rzp_test_public",
    RAZORPAY_KEY_SECRET="test-secret",
    PAYMENT_SUPPORT_WHATSAPP_NUMBER="919970875040",
)
class PaymentVerificationTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.client.defaults["HTTP_IDEMPOTENCY_KEY"] = (
            f"test-checkout-{self._testMethodName}"
        )
        self.course.price = Decimal("3500.00")
        self.course.monthly_price = Decimal("1500.00")
        self.course.save(update_fields=("price", "monthly_price"))

    def checkout_payload(self, **overrides):
        payload = {
            "course_id": self.course.id,
            "buyer_name": "Test Student",
            "buyer_email": "buyer@example.com",
            "whatsapp_number": "+91 98765 43210",
            "alternate_number": "+91 91234 56789",
            "age": 24,
            "country": "India",
            "state": "West Bengal",
            "city": "Kolkata",
            "pincode": "700001",
        }
        payload.update(overrides)
        return payload

    def test_create_order_cors_preflight_allows_idempotency_header(self):
        response = self.client.options(
            reverse("payment-create-order"),
            HTTP_ORIGIN="http://localhost:5173",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type,idempotency-key,x-csrftoken",
        )

        self.assertEqual(response.status_code, 200)
        allowed_headers = {
            value.strip().lower()
            for value in response["Access-Control-Allow-Headers"].split(",")
        }
        self.assertIn("idempotency-key", allowed_headers)

    def test_create_order_requires_idempotency_key(self):
        client_without_checkout_key = APIClient()

        response = client_without_checkout_key.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["message"], "Invalid idempotency key.")
        self.assertFalse(Payment.objects.exists())

    def test_guest_monthly_payments_create_controlled_account_and_become_lifetime(self):
        unrelated = User.objects.create_user(
            email="buyer@example.com",
            password="MustNotBeReused@123",
            full_name="Existing Unrelated User",
            role=User.ROLE_STUDENT,
        )
        generated_user = None
        first_expiry = None

        for installment in range(1, 4):
            payment = Payment.objects.create(
                course=self.course,
                buyer_name="Guest Buyer",
                buyer_email="buyer@example.com",
                whatsapp_number="+91 98765 43210",
                amount=self.course.monthly_price,
                currency="INR",
                plan=Payment.PLAN_MONTHLY,
                status=Payment.STATUS_PAID,
                razorpay_order_id=f"order_guest_monthly_{installment}",
                razorpay_payment_id=f"pay_guest_monthly_{installment}",
                paid_at=timezone.now(),
            )

            enrollment = provision_paid_payment(payment)
            payment.refresh_from_db()
            enrollment.refresh_from_db()

            if generated_user is None:
                generated_user = payment.user
                first_expiry = enrollment.access_expires_at
                self.assertRegex(generated_user.email, r"^ADL\d{4,}@adlfront\.com$")
                self.assertFalse(generated_user.has_usable_password())
                self.assertNotEqual(generated_user.id, unrelated.id)
                self.assertEqual(enrollment.access_type, Enrollment.ACCESS_INSTALLMENT)
                self.assertTrue(enrollment.has_active_access())
            else:
                self.assertEqual(payment.user_id, generated_user.id)

            self.assertEqual(payment.installment_number, installment)
            self.assertEqual(enrollment.installments_paid, installment)

        self.assertEqual(enrollment.access_type, Enrollment.ACCESS_LIFETIME)
        self.assertIsNone(enrollment.access_expires_at)
        self.assertTrue(enrollment.has_active_access())
        self.assertGreater(first_expiry, timezone.now())

    def test_expired_installment_denies_access_without_deleting_enrollment(self):
        enrollment = Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
            access_type=Enrollment.ACCESS_INSTALLMENT,
            access_expires_at=timezone.now() - timedelta(seconds=1),
            installments_paid=1,
        )

        self.assertFalse(enrollment.has_active_access())
        self.login(self.student.email)
        response = self.client.get(reverse("my-courses"))
        self.assertEqual(response.status_code, 200)
        returned_ids = {item["id"] for item in response.data["data"]}
        self.assertNotIn(self.course.id, returned_ids)

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_uses_admin_course_price_and_returns_public_key(self, mock_create_order):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_server_priced", **kwargs
        )
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(amount=1),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["data"]["amount"], 350000)
        self.assertEqual(response.data["data"]["key_id"], "rzp_test_public")
        payment = Payment.objects.get()
        self.assertEqual(payment.amount, Decimal("3500.00"))
        self.assertEqual(payment.buyer_name, "Test Student")
        self.assertEqual(payment.buyer_email, "buyer@example.com")
        self.assertEqual(payment.whatsapp_number, "+91 98765 43210")
        self.assertEqual(payment.alternate_number, "+91 91234 56789")
        self.assertEqual(payment.age, 24)
        self.assertEqual(payment.country, "India")
        self.assertEqual(payment.state, "West Bengal")
        self.assertEqual(payment.city, "Kolkata")
        self.assertEqual(payment.pincode, "700001")
        self.assertEqual(payment.user_email_snapshot, self.student.email)
        self.assertEqual(payment.course_id_snapshot, self.course.id)
        self.assertEqual(payment.course_title_snapshot, self.course.title)
        self.assertEqual(payment.gateway_details["order"]["id"], "order_server_priced")
        self.assertTrue(payment.internal_reference)
        self.assertEqual(
            response.data["data"]["checkout_profile"],
            {
                "name": "Test Student",
                "email": "buyer@example.com",
                "contact": "+91 98765 43210",
            },
        )
        self.assertEqual(mock_create_order.call_args.kwargs["amount_paise"], 350000)

    @patch("apps.payments.views.fetch_razorpay_order")
    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_idempotency_key_replays_without_duplicate_gateway_order(
        self,
        mock_create_order,
        mock_fetch_order,
    ):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_idempotent_once", **kwargs
        )
        self.login(self.student.email)
        request_kwargs = {"HTTP_IDEMPOTENCY_KEY": "checkout-idempotency-0001"}

        first = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
            **request_kwargs,
        )
        payment = Payment.objects.get()
        mock_fetch_order.return_value = razorpay_created_order(
            payment.razorpay_order_id,
            amount_paise=int(payment.amount * 100),
            currency=payment.currency,
            receipt=f"p-{payment.internal_reference.hex[:24]}",
        )
        second = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
            **request_kwargs,
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.data["data"]["razorpay_order_id"],
            second.data["data"]["razorpay_order_id"],
        )
        self.assertEqual(
            first.data["data"]["checkout_reference"],
            second.data["data"]["checkout_reference"],
        )
        self.assertFalse(first.data["data"]["resumed"])
        self.assertTrue(second.data["data"]["resumed"])
        self.assertEqual(Payment.objects.count(), 1)
        mock_create_order.assert_called_once()

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_idempotency_key_rejects_different_payload(self, mock_create_order):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_idempotency_conflict", **kwargs
        )
        self.login(self.student.email)
        request_kwargs = {"HTTP_IDEMPOTENCY_KEY": "checkout-idempotency-0002"}

        first = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
            **request_kwargs,
        )
        second = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(buyer_name="Different Buyer"),
            format="json",
            **request_kwargs,
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(Payment.objects.count(), 1)
        mock_create_order.assert_called_once()

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_rejects_course_with_closed_registration(self, mock_create_order):
        self.course.registration_closed = True
        self.course.save(update_fields=["registration_closed"])
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["message"], "Course unavailable.")
        mock_create_order.assert_not_called()

    @patch("apps.payments.views.create_razorpay_order")
    def test_guest_can_create_monthly_order_without_linking_an_existing_user(self, mock_create_order):
        existing_user = User.objects.create_user(
            email="buyer@example.com",
            password="ExistingUser@123",
            full_name="Existing User",
            role=User.ROLE_STUDENT,
        )
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_guest_monthly", **kwargs
        )

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(plan=Payment.PLAN_MONTHLY),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        payment = Payment.objects.get(razorpay_order_id="order_guest_monthly")
        self.assertIsNone(payment.user_id)
        self.assertEqual(payment.plan, Payment.PLAN_MONTHLY)
        self.assertEqual(payment.amount, Decimal("1500.00"))
        self.assertEqual(payment.buyer_email, existing_user.email)
        self.assertEqual(response.data["data"]["amount"], 150000)
        self.assertEqual(
            response.data["data"]["checkout_reference"],
            str(payment.internal_reference),
        )

    def test_guest_payment_verification_requires_checkout_reference(self):
        payment = Payment.objects.create(
            course=self.course,
            razorpay_order_id="order_guest_requires_reference",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )

        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_guest_requires_reference",
                "razorpay_signature": "signature",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["errors"]["detail"],
            "Checkout reference is required.",
        )

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_requires_short_checkout_profile(self, mock_create_order):
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            {"course_id": self.course.id},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("buyer_name", response.data["errors"])
        self.assertIn("whatsapp_number", response.data["errors"])
        self.assertIn("buyer_email", response.data["errors"])
        self.assertNotIn("pincode", response.data["errors"])
        self.assertFalse(Payment.objects.exists())
        mock_create_order.assert_not_called()

    @patch("apps.payments.views.create_razorpay_order")
    def test_guest_short_checkout_profile_keeps_legacy_fields_blank(self, mock_create_order):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_short_profile", **kwargs
        )

        response = self.client.post(
            reverse("payment-create-order"),
            {
                "course_id": self.course.id,
                "plan": Payment.PLAN_FULL,
                "buyer_name": "Short Profile",
                "buyer_email": "short@example.com",
                "whatsapp_number": "+91 98765 43210",
                "alternate_number": "",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        payment = Payment.objects.get(razorpay_order_id="order_short_profile")
        self.assertEqual(payment.amount, Decimal("3500.00"))
        self.assertIsNone(payment.age)
        self.assertEqual(payment.country, "")
        self.assertEqual(payment.state, "")
        self.assertEqual(payment.city, "")
        self.assertEqual(payment.pincode, "")

    @patch("apps.payments.views.create_razorpay_order")
    def test_gateway_order_failure_is_retained_as_failed_purchase_attempt(self, mock_create_order):
        mock_create_order.side_effect = RazorpayServiceError("Gateway unavailable.")
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["errors"]["detail"], "Gateway unavailable.")
        payment = Payment.objects.get()
        self.assertEqual(payment.status, Payment.STATUS_FAILED)
        self.assertEqual(payment.gateway_status, "order_creation_failed")
        self.assertEqual(payment.failure_reason, "Gateway unavailable.")
        self.assertEqual(payment.user_email_snapshot, self.student.email)
        self.assertEqual(payment.course_title_snapshot, self.course.title)
        self.assertEqual(payment.razorpay_order_id, "")

    @patch("apps.payments.views.create_razorpay_order")
    def test_gateway_order_amount_mismatch_fails_closed(self, mock_create_order):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_wrong_gateway_amount", response_amount=1, **kwargs
        )
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.data["errors"]["detail"],
            "The payment gateway returned an invalid order.",
        )
        payment = Payment.objects.get()
        self.assertEqual(payment.status, Payment.STATUS_FAILED)
        self.assertEqual(payment.gateway_status, "order_creation_failed")
        self.assertEqual(payment.razorpay_order_id, "")

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_rejects_active_content_in_buyer_profile(self, mock_create_order):
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(city="<script>alert(1)</script>"),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.exists())
        mock_create_order.assert_not_called()

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_rejects_encoded_active_content(self, mock_create_order):
        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(
                buyer_name="Test Student",
                city="&lt;svg onload=alert(1)&gt;",
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.exists())
        mock_create_order.assert_not_called()

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_rejects_sql_like_profile_payload(self, mock_create_order):
        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(buyer_name="Robert'; DROP TABLE payments_payment;--"),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.exists())
        self.assertTrue(Course.objects.filter(pk=self.course.pk).exists())
        mock_create_order.assert_not_called()

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_rejects_duplicate_contact_numbers(self, mock_create_order):
        response = self.client.post(
            reverse("payment-create-order"),
            self.checkout_payload(
                whatsapp_number="+91 98765 43210",
                alternate_number="91-98765-43210",
            ),
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("alternate_number", response.data["errors"])
        self.assertFalse(Payment.objects.exists())
        mock_create_order.assert_not_called()

    def test_verify_payment_rejects_malformed_gateway_identifiers(self):
        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "checkout_reference": "4b50880b-260b-440c-b5ea-71d33e1af378",
                "razorpay_order_id": "<script>alert(1)</script>",
                "razorpay_payment_id": "not-a-payment-id",
                "razorpay_signature": "short",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.exists())

    @patch("apps.payments.views.create_razorpay_order")
    def test_create_order_requires_csrf_for_browser_requests(self, mock_create_order):
        mock_create_order.side_effect = lambda **kwargs: razorpay_created_order(
            "order_csrf_protected", **kwargs
        )
        csrf_client = APIClient(enforce_csrf_checks=True)

        blocked = csrf_client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertFalse(Payment.objects.exists())

        csrf_response = csrf_client.get(reverse("auth-csrf"))
        csrf_token = csrf_response.data["csrf_token"]
        allowed = csrf_client.post(
            reverse("payment-create-order"),
            self.checkout_payload(),
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
            HTTP_IDEMPOTENCY_KEY="checkout-csrf-protected-0001",
        )
        self.assertEqual(allowed.status_code, 201)
        self.assertTrue(Payment.objects.exists())

    @patch("apps.payments.views.fetch_razorpay_payment")
    @patch("apps.payments.views.verify_razorpay_signature")
    def test_verify_payment_creates_enrollment(self, mock_verify, mock_fetch_payment):
        mock_verify.return_value = True
        live_class = LiveClass.objects.create(
            title="Included Live Class",
            description="Included with the paid course.",
            linked_course=self.course,
        )
        RealtimeSession.objects.create(
            title="Included Live Session",
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            host=self.instructor,
            linked_course=self.course,
            linked_live_class=live_class,
        )
        denied_cache_key = (
            f"realtime:join-access:user={self.student.id}:"
            f"course={self.course.id}:live-class={live_class.id}"
        )
        cache.set(denied_cache_key, False, timeout=60)
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_test_123",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        mock_fetch_payment.return_value = {
            "id": "pay_test_123",
            "order_id": payment.razorpay_order_id,
            "status": "captured",
            "amount": int(payment.amount * 100),
            "currency": payment.currency,
            "method": "upi",
            "vpa": "must-not-be-stored@example",
            "card": {"last4": "1111"},
        }
        self.login(self.student.email)
        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_test_123",
                "razorpay_signature": "sig_test_123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.data["data"]["support_whatsapp_url"].startswith(
                "https://wa.me/919970875040?"
            )
        )
        self.assertEqual(response.data["data"]["course_title"], self.course.title)
        self.assertEqual(response.data["data"]["transaction_id"], "pay_test_123")
        self.assertEqual(response.data["data"]["plan"], Payment.PLAN_FULL)
        self.assertEqual(
            response.data["data"]["plan_label"],
            "Plan 2 - One-Time Payment",
        )
        self.assertEqual(
            response.data["data"]["access_duration"],
            "Lifetime course access",
        )
        self.assertEqual(response.data["data"]["amount"], "3500.00")
        self.assertEqual(response.data["data"]["currency"], "INR")
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(payment.gateway_status, "captured")
        self.assertEqual(payment.payment_method, "upi")
        self.assertIsNotNone(payment.paid_at)
        self.assertNotIn("vpa", payment.gateway_details["payment"])
        self.assertNotIn("card", payment.gateway_details["payment"])
        self.assertTrue(
            Enrollment.objects.filter(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            ).exists()
        )
        self.assertIsNone(cache.get(denied_cache_key))

    @patch("apps.payments.views.verify_razorpay_signature")
    def test_invalid_client_signature_does_not_poison_payment_order(self, mock_verify):
        mock_verify.side_effect = RazorpayServiceError("Invalid payment signature.")
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_invalid_callback",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_untrusted_callback",
                "razorpay_signature": "invalid-signature",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertIsNone(payment.razorpay_payment_id)
        self.assertIsNone(payment.razorpay_signature)

    @patch("apps.payments.views.fetch_razorpay_payment")
    @patch("apps.payments.views.verify_razorpay_signature")
    def test_signed_but_uncaptured_payment_does_not_create_enrollment(
        self,
        mock_verify,
        mock_fetch_payment,
    ):
        mock_verify.return_value = True
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_authorized_only",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        mock_fetch_payment.return_value = {
            "id": "pay_authorized_only",
            "order_id": payment.razorpay_order_id,
            "status": "authorized",
            "amount": int(payment.amount * 100),
            "currency": payment.currency,
        }
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_authorized_only",
                "razorpay_signature": "sig_authorized_only",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())

    @patch("apps.payments.views.fetch_razorpay_payment")
    @patch("apps.payments.views.verify_razorpay_signature")
    def test_captured_payment_with_mismatched_amount_does_not_create_enrollment(
        self,
        mock_verify,
        mock_fetch_payment,
    ):
        mock_verify.return_value = True
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_gateway_amount_mismatch",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        mock_fetch_payment.return_value = {
            "id": "pay_gateway_amount_mismatch",
            "order_id": payment.razorpay_order_id,
            "status": "captured",
            "amount": int(payment.amount * 100) - 1,
            "currency": payment.currency,
        }
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_gateway_amount_mismatch",
                "razorpay_signature": "sig_gateway_amount_mismatch",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())

    @patch("apps.payments.views.fetch_razorpay_payment")
    @patch("apps.payments.views.verify_razorpay_signature")
    def test_captured_payment_from_another_order_does_not_create_enrollment(
        self,
        mock_verify,
        mock_fetch_payment,
    ):
        mock_verify.return_value = True
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_expected",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        mock_fetch_payment.return_value = {
            "id": "pay_wrong_order",
            "order_id": "order_different",
            "status": "captured",
            "amount": int(payment.amount * 100),
            "currency": payment.currency,
        }
        self.login(self.student.email)

        response = self.client.post(
            reverse("payment-verify"),
            {
                "course_id": self.course.id,
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": "pay_wrong_order",
                "razorpay_signature": "sig_wrong_order",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_marks_payment_paid_and_creates_enrollment(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_123",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_123",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(Decimal(self.course.price) * 100),
                        "currency": payment.currency,
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"]["processed"])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertEqual(payment.razorpay_payment_id, "pay_webhook_123")
        self.assertEqual(payment.gateway_status, "captured")
        self.assertEqual(payment.last_webhook_event, "payment.captured")
        self.assertIsNotNone(payment.paid_at)
        self.assertTrue(
            Enrollment.objects.filter(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            ).exists()
        )

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_event_id_is_idempotent(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_duplicate",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_duplicate",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(Decimal(self.course.price) * 100),
                        "currency": payment.currency,
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
        request_kwargs = {
            "data": body,
            "content_type": "application/json",
            "HTTP_X_RAZORPAY_SIGNATURE": signature,
            "HTTP_X_RAZORPAY_EVENT_ID": "event_duplicate_123",
        }

        first = self.client.post(reverse("payment-webhook"), **request_kwargs)
        second = self.client.post(reverse("payment-webhook"), **request_kwargs)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.data["data"]["duplicate"])
        self.assertEqual(
            PaymentWebhookEvent.objects.filter(event_id="event_duplicate_123").count(),
            1,
        )
        self.assertEqual(
            Enrollment.objects.filter(user=self.student, course=self.course).count(),
            1,
        )

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_duplicate_does_not_race_inflight_event(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_inflight",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_inflight",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(Decimal(self.course.price) * 100),
                        "currency": payment.currency,
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
        PaymentWebhookEvent.objects.create(
            event_id="event_inflight_123",
            event_type="payment.captured",
            payload_hash=hashlib.sha256(body).hexdigest(),
        )

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="event_inflight_123",
        )

        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.data["data"]["duplicate"])
        self.assertTrue(response.data["data"]["processing"])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)

    @override_settings(
        RAZORPAY_WEBHOOK_SECRET="whsec_test",
        ASYNC_JOBS_ENABLED=True,
        ASYNC_PAYMENT_PROVISION_MAX_ATTEMPTS=8,
    )
    def test_payment_webhook_queues_access_provisioning(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_async",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_async",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(Decimal(self.course.price) * 100),
                        "currency": payment.currency,
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="event_async_123",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"]["provisioning_queued"])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)
        self.assertFalse(
            Enrollment.objects.filter(user=self.student, course=self.course).exists()
        )
        self.assertEqual(
            AsyncJob.objects.filter(
                job_type=AsyncJob.TYPE_PAYMENT_PROVISION,
                status=AsyncJob.STATUS_PENDING,
            ).count(),
            1,
        )

        stats = run_pending_jobs(batch_size=10)

        self.assertEqual(stats["succeeded"], 1)
        self.assertTrue(
            Enrollment.objects.filter(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            ).exists()
        )

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_rejects_invalid_signature(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_bad_sig",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_bad_sig",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(Decimal(self.course.price) * 100),
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="invalid-signature",
        )

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(
            Enrollment.objects.filter(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            ).exists()
        )

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_rejects_currency_mismatch(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_currency_mismatch",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_currency_mismatch",
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                        "amount": int(self.course.price * 100),
                        "currency": "USD",
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_failed_webhook_retains_failure_details_without_enrollment(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_webhook_failed",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_webhook_failed",
                        "order_id": payment.razorpay_order_id,
                        "status": "failed",
                        "amount": int(Decimal(self.course.price) * 100),
                        "currency": payment.currency,
                        "method": "card",
                        "error_code": "BAD_REQUEST_ERROR",
                        "error_description": "Payment was declined.",
                        "card": {"last4": "1111"},
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_FAILED)
        self.assertEqual(payment.gateway_status, "failed")
        self.assertEqual(payment.payment_method, "card")
        self.assertEqual(payment.failure_reason, "Payment was declined.")
        self.assertEqual(payment.last_webhook_event, "payment.failed")
        self.assertNotIn("card", payment.gateway_details["payment"])
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())

    def test_payment_audit_survives_user_and_course_deletion(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_retained_history",
            razorpay_payment_id="pay_retained_history",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_PAID,
        )
        student_email = self.student.email
        course_id = self.course.id
        course_title = self.course.title

        self.student.delete()
        self.course.delete()

        payment.refresh_from_db()
        self.assertIsNone(payment.user_id)
        self.assertIsNone(payment.course_id)
        self.assertEqual(payment.user_email_snapshot, student_email)
        self.assertEqual(payment.course_id_snapshot, course_id)
        self.assertEqual(payment.course_title_snapshot, course_title)

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec_test")
    def test_payment_webhook_rejects_incomplete_captured_payload(self):
        payment = Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_incomplete_capture",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_CREATED,
        )
        payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "order_id": payment.razorpay_order_id,
                        "status": "captured",
                    }
                }
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("payment-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_CREATED)
        self.assertFalse(Enrollment.objects.filter(user=self.student, course=self.course).exists())


class MyCoursesViewTests(BaseAPITestCase):
    def test_my_courses_returns_purchased_and_granted_courses_for_current_user(self):
        granted_course = Course.objects.create(
            title="Granted Course",
            description="Approved directly by admin.",
            price=Decimal("299.00"),
            instructor=self.instructor,
            is_published=True,
        )

        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        LectureProgress.objects.create(
            user=self.student,
            lecture=self.lecture,
            completed=True,
        )
        Payment.objects.create(
            user=self.student,
            course=self.course,
            razorpay_order_id="order_paid_library",
            razorpay_payment_id="pay_paid_library",
            razorpay_signature="sig_paid_library",
            amount=self.course.price,
            currency="INR",
            status=Payment.STATUS_PAID,
        )
        Enrollment.objects.create(
            user=self.student,
            course=granted_course,
            payment_status=Enrollment.STATUS_PAID,
        )
        Enrollment.objects.create(
            user=self.instructor,
            course=granted_course,
            payment_status=Enrollment.STATUS_PAID,
        )

        self.login(self.student.email)
        response = self.client.get(reverse("my-courses"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]), 2)

        returned = {item["id"]: item for item in response.data["data"]}
        self.assertEqual(returned[self.course.id]["access_source"], "purchased")
        self.assertEqual(returned[self.course.id]["access_label"], "Purchased")
        self.assertEqual(returned[self.course.id]["section_count"], 1)
        self.assertEqual(returned[self.course.id]["lecture_count"], 1)
        self.assertEqual(returned[self.course.id]["started_lecture_count"], 1)
        self.assertEqual(returned[self.course.id]["completed_lecture_count"], 1)
        self.assertEqual(returned[self.course.id]["progress_percent"], 100)
        self.assertIn("duration", returned[self.course.id])
        self.assertIn("schedule", returned[self.course.id])
        self.assertIn("course_card_features", returned[self.course.id])

        self.assertEqual(returned[granted_course.id]["access_source"], "granted")
        self.assertEqual(returned[granted_course.id]["access_label"], "Granted Access")

    def test_my_courses_progress_ignores_unpublished_lectures(self):
        draft = Lecture.objects.create(section=self.section, title="Draft lecture", order=99, is_published=False)
        Enrollment.objects.create(user=self.student, course=self.course, payment_status=Enrollment.STATUS_PAID)
        LectureProgress.objects.create(user=self.student, lecture=self.lecture, completed=True)
        LectureProgress.objects.create(user=self.student, lecture=draft, completed=True)

        self.login(self.student.email)
        response = self.client.get(reverse("my-courses"))

        self.assertEqual(response.status_code, 200)
        course = {item["id"]: item for item in response.data["data"]}[self.course.id]
        self.assertEqual(course["lecture_count"], 1)
        self.assertEqual(course["started_lecture_count"], 1)
        self.assertEqual(course["completed_lecture_count"], 1)
        self.assertEqual(course["progress_percent"], 100)

    def test_my_courses_excludes_pending_enrollments(self):
        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PENDING,
        )

        self.login(self.student.email)
        response = self.client.get(reverse("my-courses"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"], [])


class CourseListAccessTests(BaseAPITestCase):
    def test_current_catalog_only_shows_upcoming_or_open_registration_batches(self):
        self.course.batch = "Batch IV"
        self.course.save(update_fields=["batch"])
        open_course_without_batch_metadata = Course.objects.create(
            title="Open OSINT Course",
            description="Published open course whose batch metadata has not been populated.",
            price=Decimal("199.00"),
            instructor=self.instructor,
            is_published=True,
            launch_status=Course.STATUS_LIVE,
            registration_closed=False,
        )
        closed_batch = Course.objects.create(
            title="OSINT Batch III",
            batch="Batch III",
            description="A completed historical batch.",
            price=Decimal("299.00"),
            instructor=self.instructor,
            is_published=True,
            launch_status=Course.STATUS_LIVE,
            registration_closed=True,
        )
        upcoming_batch = Course.objects.create(
            title="Pentesting January 2027",
            batch="January 2027",
            description="An upcoming professional batch.",
            price=Decimal("399.00"),
            instructor=self.instructor,
            is_published=True,
            launch_status=Course.STATUS_COMING_SOON,
            registration_closed=True,
            category=Course.CATEGORY_WEB_PENTESTING,
        )

        response = self.client.get(reverse("course-list-create"), {"catalog": "current"})

        self.assertEqual(response.status_code, 200)
        returned_ids = {item["id"] for item in response.data["data"]}
        self.assertIn(self.course.id, returned_ids)
        self.assertIn(upcoming_batch.id, returned_ids)
        self.assertIn(open_course_without_batch_metadata.id, returned_ids)
        self.assertNotIn(closed_batch.id, returned_ids)

        Enrollment.objects.create(
            user=self.student,
            course=closed_batch,
            payment_status=Enrollment.STATUS_PAID,
        )
        self.login(self.student.email)
        library_response = self.client.get(reverse("my-courses"))
        library_ids = {item["id"] for item in library_response.data["data"]}
        self.assertIn(closed_batch.id, library_ids)

    def test_current_catalog_rejects_unknown_catalog_modes(self):
        response = self.client.get(reverse("course-list-create"), {"catalog": "archive"})

        self.assertEqual(response.status_code, 400)
        self.assertIn("catalog", response.data["errors"])

    def test_purchase_eligibility_cache_is_isolated_by_feature_flag(self):
        disabled_response = self.client.get(reverse("course-list-create"))

        with override_settings(DIRECT_COURSE_PAYMENTS_ENABLED=True):
            enabled_response = self.client.get(reverse("course-list-create"))

        disabled_course = next(
            item for item in disabled_response.data["data"] if item["id"] == self.course.id
        )
        enabled_course = next(
            item for item in enabled_response.data["data"] if item["id"] == self.course.id
        )
        self.assertFalse(disabled_course["purchase_available"])
        self.assertTrue(enabled_course["purchase_available"])

    @override_settings(DIRECT_COURSE_PAYMENTS_ENABLED=True)
    def test_course_list_exposes_backend_purchase_eligibility(self):
        response = self.client.get(reverse("course-list-create"))

        self.assertEqual(response.status_code, 200)
        returned = {item["id"]: item for item in response.data["data"]}
        self.assertTrue(returned[self.course.id]["purchase_available"])

        self.course.launch_status = Course.STATUS_COMING_SOON
        self.course.save(update_fields=["launch_status"])
        response = self.client.get(reverse("course-list-create"))
        returned = {item["id"]: item for item in response.data["data"]}
        self.assertFalse(returned[self.course.id]["purchase_available"])

    @override_settings(DIRECT_COURSE_PAYMENTS_ENABLED=True)
    def test_course_list_marks_closed_registration_as_unavailable(self):
        self.course.registration_closed = True
        self.course.save(update_fields=["registration_closed"])

        response = self.client.get(reverse("course-list-create"))

        self.assertEqual(response.status_code, 200)
        returned = {item["id"]: item for item in response.data["data"]}
        self.assertTrue(returned[self.course.id]["registration_closed"])
        self.assertFalse(returned[self.course.id]["purchase_available"])
        self.assertEqual(
            returned[self.course.id]["purchase_unavailable_reason"],
            "registration_closed",
        )

    def test_authenticated_course_list_includes_enrollment_access_flags(self):
        pending_course = Course.objects.create(
            title="Pending Access Course",
            description="Pending enrollment should stay pending in the catalog.",
            price=Decimal("299.00"),
            instructor=self.instructor,
            is_published=True,
        )
        no_access_course = Course.objects.create(
            title="No Access Course",
            description="No enrollment exists for this course.",
            price=Decimal("199.00"),
            instructor=self.instructor,
            is_published=True,
        )

        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        Enrollment.objects.create(
            user=self.student,
            course=pending_course,
            payment_status=Enrollment.STATUS_PENDING,
        )

        self.login(self.student.email)
        response = self.client.get(reverse("course-list-create"))

        self.assertEqual(response.status_code, 200)
        returned = {item["id"]: item for item in response.data["data"]}

        self.assertTrue(returned[self.course.id]["is_enrolled"])
        self.assertEqual(returned[self.course.id]["enrollment_status"], "approved")

        self.assertFalse(returned[pending_course.id]["is_enrolled"])
        self.assertEqual(returned[pending_course.id]["enrollment_status"], "pending")

        self.assertFalse(returned[no_access_course.id]["is_enrolled"])
        self.assertEqual(returned[no_access_course.id]["enrollment_status"], "none")


class LiveClassCourseFilterCacheTests(BaseAPITestCase):
    def test_anonymous_course_filter_uses_an_isolated_cache_entry(self):
        other_course = Course.objects.create(
            title="Other Live Course",
            description="A separate course with its own live class.",
            price=Decimal("399.00"),
            instructor=self.instructor,
            is_published=True,
        )
        first_live_class = LiveClass.objects.create(
            title="First Course Live Class",
            linked_course=self.course,
            is_active=True,
        )
        second_live_class = LiveClass.objects.create(
            title="Second Course Live Class",
            linked_course=other_course,
            is_active=True,
        )

        first_response = self.client.get(
            reverse("live-class-list"),
            {"course_id": self.course.id},
        )
        second_response = self.client.get(
            reverse("live-class-list"),
            {"course_id": other_course.id},
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in first_response.data["data"]],
            [first_live_class.id],
        )
        self.assertEqual(
            [item["id"] for item in second_response.data["data"]],
            [second_live_class.id],
        )


class GuideVideoAccessTests(BaseAPITestCase):
    def _guide_media_temp_root(self):
        temp_root = os.path.join(settings.BASE_DIR, ".tmp-tests")
        os.makedirs(temp_root, exist_ok=True)
        return temp_root

    def _guide_media_root(self, name):
        media_root = os.path.join(self._guide_media_temp_root(), name)
        shutil.rmtree(media_root, ignore_errors=True)
        os.makedirs(media_root, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(media_root, ignore_errors=True))
        return media_root

    def test_guide_list_requires_auth_and_returns_only_published_guides(self):
        GuideVideo.objects.create(
            title="Published Guide",
            description="Visible to authenticated users.",
            video_file=SimpleUploadedFile(
                "published-guide.mp4",
                b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64,
                content_type="video/mp4",
            ),
            order=1,
            is_published=True,
        )
        draft_guide = GuideVideo.objects.create(
            title="Draft Guide",
            description="Should stay hidden until published.",
            video_file=SimpleUploadedFile(
                "draft-guide.mp4",
                b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64,
                content_type="video/mp4",
            ),
            order=2,
            is_published=False,
        )

        unauthenticated = self.client.get(reverse("guide-list"))
        self.assertEqual(unauthenticated.status_code, 401)

        self.login(self.student.email)
        response = self.client.get(reverse("guide-list"))

        self.assertEqual(response.status_code, 200)
        returned = {item["title"] for item in response.data["data"]}
        self.assertIn("Published Guide", returned)
        self.assertNotIn(draft_guide.title, returned)

    def test_authenticated_user_can_get_protected_local_guide_playback_url(self):
        with override_settings(
            MEDIA_ROOT=self._guide_media_root("guide-playback-local"),
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            guide = GuideVideo.objects.create(
                title="Platform Walkthrough",
                description="How to use the dashboard.",
                video_file=SimpleUploadedFile(
                    "platform-guide.mp4",
                    b"guide-video-bytes",
                    content_type="video/mp4",
                ),
                order=1,
                is_published=True,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("guide-video", kwargs={"pk": guide.id}))

            self.assertEqual(response.status_code, 200)
            playback_url = response.data["data"]["playback_url"]
            self.assertIn(f"/api/guides/{guide.id}/playback/", playback_url)

            protected_response = self.client.get(urlparse(playback_url).path)
            self.assertEqual(protected_response.status_code, 200)
            self.assertEqual(
                protected_response.headers.get("X-Accel-Redirect"),
                f"/_protected_media/{guide.video_file.name}",
            )

    def test_guide_protected_playback_token_is_user_bound(self):
        with override_settings(
            MEDIA_ROOT=self._guide_media_root("guide-playback-user-bound"),
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            guide = GuideVideo.objects.create(
                title="User Bound Guide",
                description="Playback token should stay bound to the issuing user.",
                video_file=SimpleUploadedFile(
                    "user-bound-guide.mp4",
                    b"user-bound-guide-bytes",
                    content_type="video/mp4",
                ),
                order=1,
                is_published=True,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("guide-video", kwargs={"pk": guide.id}))
            self.assertEqual(response.status_code, 200)
            playback_path = urlparse(response.data["data"]["playback_url"]).path

            other_user = User.objects.create_user(
                email="guide-other-user@test.com",
                password="StrongPass@123",
                full_name="Guide Other User",
                role=User.ROLE_STUDENT,
            )
            mark_terms_accepted(other_user)
            other_client = self.client_class()
            other_login = other_client.post(
                reverse("auth-login"),
                {"email": other_user.email, "password": "StrongPass@123"},
                format="json",
            )
            self.assertEqual(other_login.status_code, 200)

            denied_response = other_client.get(playback_path)
            self.assertEqual(denied_response.status_code, 404)


class EnrollmentApprovalFlowTests(BaseAPITestCase):
    def test_course_enroll_request_creates_pending_enrollment(self):
        self.login(self.student.email)
        response = self.client.post(
            reverse("course-enroll"),
            {"course_id": self.course.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["enrollment_status"], Enrollment.STATUS_PENDING)
        self.assertFalse(response.data["data"]["is_enrolled"])
        enrollment = Enrollment.objects.get(user=self.student, course=self.course)
        self.assertEqual(enrollment.payment_status, Enrollment.STATUS_PENDING)

    def test_live_class_enroll_request_creates_pending_enrollment(self):
        live_class = LiveClass.objects.create(
            title="Approval Live Class",
            description="Live class approval flow",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
        )
        self.login(self.student.email)
        response = self.client.post(
            reverse("live-class-enroll"),
            {"live_class_id": live_class.id},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["enrollment_status"], LiveClassEnrollment.STATUS_PENDING)
        self.assertFalse(response.data["data"]["enrolled"])
        enrollment = LiveClassEnrollment.objects.get(user=self.student, live_class=live_class)
        self.assertEqual(enrollment.status, LiveClassEnrollment.STATUS_PENDING)


class PublicEnrollmentLeadTests(BaseAPITestCase):
    @override_settings(
        TURNSTILE_ENABLED=True,
        TURNSTILE_SITE_KEY="test-site-key",
        TURNSTILE_SECRET_KEY="test-secret-key",
    )
    def test_guest_enrollment_lead_requires_turnstile_when_enabled(self):
        response = self.client.post(
            reverse("public-enrollment-lead-create"),
            {
                "course_id": self.course.id,
                "email": "guest@test.com",
                "whatsapp_number": "+91 98765 43210",
                "phone_number": "+91 98765 43210",
                "message": "I want enrollment details.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"]["code"], "turnstile_required")

    def test_guest_can_submit_course_enrollment_lead(self):
        response = self.client.post(
            reverse("public-enrollment-lead-create"),
            {
                "course_id": self.course.id,
                "email": "guest@example.com",
                "phone_number": "+91 90000 11111",
                "whatsapp_number": "+91 90000 22222",
                "message": "I want to join this course to build practical OSINT skills.",
                "source_path": "/courses/1",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["success"])
        self.assertEqual(response.data["data"]["target_type"], "course")
        self.assertTrue(
            PublicEnrollmentLead.objects.filter(
                course=self.course,
                email="guest@example.com",
                status=PublicEnrollmentLead.STATUS_NEW,
            ).exists()
        )

    def test_guest_can_submit_live_class_enrollment_lead(self):
        live_class = LiveClass.objects.create(
            title="Guest Lead Live Class",
            description="Live class for guest lead test",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
        )
        response = self.client.post(
            reverse("public-enrollment-lead-create"),
            {
                "live_class_id": live_class.id,
                "email": "guest.live@example.com",
                "phone_number": "+91 95555 11111",
                "whatsapp_number": "+91 95555 22222",
                "message": "I prefer interactive live classes and want to enroll this month.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["data"]["target_type"], "live_class")
        self.assertTrue(
            PublicEnrollmentLead.objects.filter(
                live_class=live_class,
                email="guest.live@example.com",
            ).exists()
        )

    def test_guest_can_submit_general_enrollment_lead(self):
        response = self.client.post(
            reverse("public-enrollment-lead-create"),
            {
                "email": "guest.general@example.com",
                "phone_number": "+91 96666 11111",
                "whatsapp_number": "+91 96666 22222",
                "message": "I want to understand which cybersecurity course is right for me.",
                "source_path": "/",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["data"]["target_type"], "general")
        self.assertIsNone(response.data["data"]["target_id"])
        self.assertTrue(
            PublicEnrollmentLead.objects.filter(
                course__isnull=True,
                live_class__isnull=True,
                email="guest.general@example.com",
                source_path="/",
            ).exists()
        )

    def test_guest_enrollment_lead_rejects_multiple_targets(self):
        live_class = LiveClass.objects.create(
            title="Second Guest Lead Live Class",
            description="Live class for multiple-target validation.",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
        )
        response = self.client.post(
            reverse("public-enrollment-lead-create"),
            {
                "course_id": self.course.id,
                "live_class_id": live_class.id,
                "email": "invalid@example.com",
                "phone_number": "+91 90000 11111",
                "whatsapp_number": "+91 90000 22222",
                "message": "I should not be able to select two targets.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.assertIn("detail", response.data["errors"])

class LectureVideoAccessTests(BaseAPITestCase):
    def _prepare_media_root(self):
        temp_dir = os.path.join(settings.BASE_DIR, ".codex-temp-tests", self._testMethodName)
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(temp_dir, ignore_errors=True))
        return temp_dir

    @patch("apps.courses.views.generate_signed_video_url")
    def test_enrolled_student_can_get_signed_url_and_unenrolled_cannot(self, mock_signed):
        mock_signed.return_value = "https://signed.example.com/video"
        temp_dir = self._prepare_media_root()
        with override_settings(MEDIA_ROOT=temp_dir):
            self.login(self.student.email)
            denied = self.client.get(reverse("lecture-video", kwargs={"pk": self.lecture.id}))
            self.assertEqual(denied.status_code, 403)

            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )
            allowed = self.client.get(reverse("lecture-video", kwargs={"pk": self.lecture.id}))
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.data["data"]["signed_url"], "https://signed.example.com/video")

    def test_local_uploaded_lecture_returns_protected_playback_url(self):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            lecture = Lecture.objects.create(
                section=self.section,
                title="Uploaded Lecture",
                description="Protected local video",
                video_file=SimpleUploadedFile("lesson.mp4", b"fake video payload", content_type="video/mp4"),
                order=2,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            playback_url = response.data["data"]["playback_url"]
            self.assertIn(f"/api/lectures/{lecture.id}/playback/", playback_url)
            self.assertNotIn("/media/", playback_url)

            protected_response = self.client.get(urlparse(playback_url).path)
            self.assertEqual(protected_response.status_code, 200)
            self.assertEqual(
                protected_response.headers.get("X-Accel-Redirect"),
                f"/_protected_media/{lecture.video_file.name}",
            )

    def test_legacy_local_video_key_uses_expected_upload_directory(self):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            expected_rel_path = os.path.join(
                "lecture_videos",
                self.course.slug,
                f"module_{self.section.id}",
                "legacy-lesson.mp4",
            )
            expected_abs_path = os.path.join(temp_dir, expected_rel_path)
            os.makedirs(os.path.dirname(expected_abs_path), exist_ok=True)
            with open(expected_abs_path, "wb") as handle:
                handle.write(b"legacy-video")

            lecture = Lecture.objects.create(
                section=self.section,
                title="Legacy Uploaded Lecture",
                description="Legacy key points to local upload directory",
                video_key="qwerty",
                order=2,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            playback_url = response.data["data"]["playback_url"]
            self.assertIn(f"/api/lectures/{lecture.id}/playback/", playback_url)

            protected_response = self.client.get(urlparse(playback_url).path)
            self.assertEqual(protected_response.status_code, 200)
            self.assertEqual(
                protected_response.headers.get("X-Accel-Redirect"),
                f"/_protected_media/{expected_rel_path.replace(os.sep, '/')}",
            )

    def test_local_hls_manifest_returns_protected_playback_url(self):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            manifest_path = os.path.join("streams", "test-course", "lecture_99", "master.m3u8")
            segment_path = os.path.join("streams", "test-course", "lecture_99", "segment_000.ts")
            os.makedirs(os.path.dirname(os.path.join(temp_dir, manifest_path)), exist_ok=True)
            with open(os.path.join(temp_dir, manifest_path), "w", encoding="utf-8") as handle:
                handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_000.ts\n")
            with open(os.path.join(temp_dir, segment_path), "wb") as handle:
                handle.write(b"segment-bytes")

            lecture = Lecture.objects.create(
                section=self.section,
                title="HLS Lecture",
                description="Protected local HLS",
                video_key="videos/source.mp4",
                stream_status=Lecture.STREAM_READY,
                stream_manifest_key=manifest_path.replace("\\", "/"),
                order=3,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["data"]["playback_type"], "hls")
            playback_url = response.data["data"]["playback_url"]
            self.assertIn(f"/api/lectures/{lecture.id}/playback/", playback_url)

            protected_response = self.client.get(urlparse(playback_url).path)
            self.assertEqual(protected_response.status_code, 200)
            self.assertEqual(
                protected_response.headers.get("X-Accel-Redirect"),
                f"/_protected_media/{lecture.stream_manifest_key}",
            )

    def test_hls_protected_token_cannot_access_assets_outside_signed_root(self):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            stream_root = os.path.join("streams", "test-course", "lecture_100")
            manifest_path = os.path.join(stream_root, "master.m3u8")
            segment_path = os.path.join(stream_root, "segment_000.ts")
            outside_path = os.path.join("streams", "test-course", "lecture_999", "segment_000.ts")

            os.makedirs(os.path.dirname(os.path.join(temp_dir, manifest_path)), exist_ok=True)
            os.makedirs(os.path.dirname(os.path.join(temp_dir, outside_path)), exist_ok=True)
            with open(os.path.join(temp_dir, manifest_path), "w", encoding="utf-8") as handle:
                handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_000.ts\n")
            with open(os.path.join(temp_dir, segment_path), "wb") as handle:
                handle.write(b"segment-inside-root")
            with open(os.path.join(temp_dir, outside_path), "wb") as handle:
                handle.write(b"segment-outside-root")

            lecture = Lecture.objects.create(
                section=self.section,
                title="HLS Scoped Token Lecture",
                description="Token must stay inside signed HLS root",
                video_key="videos/source.mp4",
                stream_status=Lecture.STREAM_READY,
                stream_manifest_key=manifest_path.replace("\\", "/"),
                order=4,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            playback_path = urlparse(response.data["data"]["playback_url"]).path
            token = playback_path.split("/playback/", 1)[1].split("/", 1)[0]

            allowed_segment_response = self.client.get(
                reverse(
                    "lecture-playback-asset",
                    kwargs={
                        "pk": lecture.id,
                        "token": token,
                        "asset_path": segment_path.replace("\\", "/"),
                    },
                )
            )
            self.assertEqual(allowed_segment_response.status_code, 200)
            self.assertEqual(
                allowed_segment_response.headers.get("X-Accel-Redirect"),
                f"/_protected_media/{segment_path.replace(os.sep, '/')}",
            )

            denied_segment_response = self.client.get(
                reverse(
                    "lecture-playback-asset",
                    kwargs={
                        "pk": lecture.id,
                        "token": token,
                        "asset_path": outside_path.replace("\\", "/"),
                    },
                )
            )
            self.assertEqual(denied_segment_response.status_code, 404)

    def test_hls_protected_assets_are_not_blocked_by_global_request_throttle(self):
        temp_dir = self._prepare_media_root()
        throttled_rest_framework = {
            **settings.REST_FRAMEWORK,
            "DEFAULT_THROTTLE_RATES": {
                **settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
                "anon": "1/minute",
                "user": "1/minute",
                "lecture_playback": "20/minute",
            },
        }
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
            REST_FRAMEWORK=throttled_rest_framework,
        ):
            cache.clear()
            stream_root = os.path.join("streams", "test-course", "lecture_101")
            manifest_path = os.path.join(stream_root, "master.m3u8")
            segment_path = os.path.join(stream_root, "segment_001.ts")

            os.makedirs(os.path.dirname(os.path.join(temp_dir, manifest_path)), exist_ok=True)
            with open(os.path.join(temp_dir, manifest_path), "w", encoding="utf-8") as handle:
                handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_001.ts\n")
            with open(os.path.join(temp_dir, segment_path), "wb") as handle:
                handle.write(b"segment-bytes")

            lecture = Lecture.objects.create(
                section=self.section,
                title="HLS Throttle Safe Lecture",
                description="Segment delivery should bypass global request throttles.",
                video_key="videos/source.mp4",
                stream_status=Lecture.STREAM_READY,
                stream_manifest_key=manifest_path.replace("\\", "/"),
                order=5,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            playback_path = urlparse(response.data["data"]["playback_url"]).path
            token = playback_path.split("/playback/", 1)[1].split("/", 1)[0]

            manifest_response = self.client.get(playback_path)
            self.assertEqual(manifest_response.status_code, 200)

            segment_response = self.client.get(
                reverse(
                    "lecture-playback-asset",
                    kwargs={
                        "pk": lecture.id,
                        "token": token,
                        "asset_path": segment_path.replace("\\", "/"),
                    },
                )
            )
            self.assertEqual(segment_response.status_code, 200)

    def test_protected_playback_token_is_user_bound(self):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=True,
        ):
            lecture = Lecture.objects.create(
                section=self.section,
                title="User Bound Playback Lecture",
                description="Token must be bound to issuing user.",
                video_file=SimpleUploadedFile("bound.mp4", b"bound-video", content_type="video/mp4"),
                order=6,
                is_preview=False,
            )
            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )
            other_student = User.objects.create_user(
                email="token-other@test.com",
                password="StrongPass@123",
                full_name="Token Other Student",
                role=User.ROLE_STUDENT,
            )
            mark_terms_accepted(other_student)
            Enrollment.objects.create(
                user=other_student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )

            self.login(self.student.email)
            response = self.client.get(reverse("lecture-video", kwargs={"pk": lecture.id}))
            self.assertEqual(response.status_code, 200)
            playback_path = urlparse(response.data["data"]["playback_url"]).path

            self.client.post(reverse("auth-logout"))
            self.login(other_student.email)
            shared_attempt = self.client.get(playback_path)
            self.assertEqual(shared_attempt.status_code, 404)

    def test_course_detail_hides_uploaded_video_paths(self):
        temp_dir = self._prepare_media_root()
        with override_settings(MEDIA_ROOT=temp_dir):
            lecture = Lecture.objects.create(
                section=self.section,
                title="Uploaded Lecture",
                description="Should not leak file paths",
                video_file=SimpleUploadedFile("hidden.mp4", b"video", content_type="video/mp4"),
                order=2,
                is_preview=False,
            )

            response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))
            self.assertEqual(response.status_code, 200)
            lectures = response.data["data"]["sections"][0]["lectures"]
            payload = next(item for item in lectures if item["id"] == lecture.id)
            self.assertNotIn("video_file", payload)
            self.assertNotIn("video_file_url", payload)

    def test_live_class_approval_does_not_grant_course_video_access(self):
        linked_live_class = LiveClass.objects.create(
            title="Linked Live Class",
            description="Live access only",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
            linked_course=self.course,
        )
        LiveClassEnrollment.objects.create(
            user=self.student,
            live_class=linked_live_class,
            status=LiveClassEnrollment.STATUS_APPROVED,
        )

        self.login(self.student.email)
        denied = self.client.get(reverse("lecture-video", kwargs={"pk": self.lecture.id}))
        self.assertEqual(denied.status_code, 403)


class LectureResourceAccessTests(BaseAPITestCase):
    def _prepare_media_root(self):
        temp_dir = os.path.join(settings.BASE_DIR, ".codex-temp-tests", self._testMethodName)
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(temp_dir, ignore_errors=True))
        return temp_dir

    def test_course_detail_only_includes_resources_for_accessible_lectures(self):
        temp_dir = self._prepare_media_root()
        with override_settings(MEDIA_ROOT=temp_dir):
            resource = LectureResource.objects.create(
                lecture=self.lecture,
                title="Investigation Worksheet",
                resource_file=SimpleUploadedFile(
                    "worksheet.pdf",
                    b"%PDF-1.4 worksheet bytes",
                    content_type="application/pdf",
                ),
                order=1,
            )

            public_response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))
            self.assertEqual(public_response.status_code, 200)
            public_lecture_payload = public_response.data["data"]["sections"][0]["lectures"][0]
            self.assertEqual(public_lecture_payload["resources"], [])

            self.login(self.student.email)
            no_access_response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))
            self.assertEqual(no_access_response.status_code, 200)
            no_access_lecture_payload = no_access_response.data["data"]["sections"][0]["lectures"][0]
            self.assertEqual(no_access_lecture_payload["resources"], [])

            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )
            enrolled_response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))
            self.assertEqual(enrolled_response.status_code, 200)
            lecture_payload = enrolled_response.data["data"]["sections"][0]["lectures"][0]
            self.assertEqual(len(lecture_payload["resources"]), 1)
            self.assertEqual(lecture_payload["resources"][0]["title"], resource.title)
            self.assertIn(
                reverse(
                    "lecture-resource-download",
                    kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
                ),
                lecture_payload["resources"][0]["download_url"],
            )
            self.assertNotIn("resource_file", lecture_payload["resources"][0])

    def test_enrolled_student_can_download_lecture_resource_and_unenrolled_cannot(self):
        temp_dir = self._prepare_media_root()
        with override_settings(MEDIA_ROOT=temp_dir):
            resource = LectureResource.objects.create(
                lecture=self.lecture,
                title="Cheat Sheet",
                resource_file=SimpleUploadedFile(
                    "cheat-sheet.docx",
                    b"docx-resource-bytes",
                    content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ),
                order=1,
            )

            self.login(self.student.email)
            denied_response = self.client.get(
                reverse(
                    "lecture-resource-download",
                    kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
                )
            )
            self.assertEqual(denied_response.status_code, 403)

            Enrollment.objects.create(
                user=self.student,
                course=self.course,
                payment_status=Enrollment.STATUS_PAID,
            )
            allowed_response = self.client.get(
                reverse(
                    "lecture-resource-download",
                    kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
                )
            )
            self.assertEqual(allowed_response.status_code, 200)
            self.assertIn("attachment;", allowed_response["Content-Disposition"])
            # nginx serves the bytes from the internal location after this check;
            # /media/lecture_resources/ itself is not public.
            self.assertEqual(
                allowed_response["X-Accel-Redirect"],
                f"/_protected_media/{resource.resource_file.name}",
            )
            self.assertEqual(allowed_response["Cache-Control"], "private, max-age=300")

            # Without accel-redirect (local development) Django streams the file.
            with override_settings(COURSE_PROTECTED_MEDIA_USE_ACCEL_REDIRECT=False):
                streamed = self.client.get(
                    reverse(
                        "lecture-resource-download",
                        kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
                    )
                )
            self.assertEqual(streamed.status_code, 200)
            self.assertNotIn("X-Accel-Redirect", streamed)
            self.assertEqual(b"".join(streamed.streaming_content), b"docx-resource-bytes")

    def test_enrolled_student_can_access_url_based_lecture_resource(self):
        resource = LectureResource.objects.create(
            lecture=self.lecture,
            title="Reference Link",
            resource_url="https://example.com/osint-reference",
            order=1,
        )

        self.login(self.student.email)
        denied_response = self.client.get(
            reverse(
                "lecture-resource-download",
                kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
            )
        )
        self.assertEqual(denied_response.status_code, 403)

        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        allowed_response = self.client.get(
            reverse(
                "lecture-resource-download",
                kwargs={"lecture_pk": self.lecture.id, "pk": resource.id},
            )
        )
        self.assertEqual(allowed_response.status_code, 302)
        self.assertEqual(allowed_response["Location"], "https://example.com/osint-reference")

    def test_course_detail_serializes_url_based_lecture_resource_without_file_errors(self):
        LectureResource.objects.create(
            lecture=self.lecture,
            title="Reference Link",
            resource_url="https://example.com/osint-reference",
            order=1,
        )

        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        self.login(self.student.email)
        response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))

        self.assertEqual(response.status_code, 200)
        lecture_payload = response.data["data"]["sections"][0]["lectures"][0]
        self.assertEqual(len(lecture_payload["resources"]), 1)
        resource_payload = lecture_payload["resources"][0]
        self.assertEqual(resource_payload["title"], "Reference Link")
        self.assertEqual(resource_payload["resource_kind"], "url")
        self.assertEqual(resource_payload["file_size"], 0)
        self.assertEqual(resource_payload["download_url"], "https://example.com/osint-reference")


class LectureProgressTests(BaseAPITestCase):
    def test_enrolled_student_can_save_and_fetch_lecture_progress(self):
        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        self.login(self.student.email)

        update_response = self.client.put(
            reverse("lecture-progress", kwargs={"pk": self.lecture.id}),
            {
                "position_seconds": 147,
                "duration_seconds": 600,
            },
            format="json",
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(update_response.data["data"]["last_position_seconds"], 147)
        self.assertEqual(update_response.data["data"]["percent_complete"], 24)
        self.assertFalse(update_response.data["data"]["completed"])

        detail_response = self.client.get(reverse("course-detail", kwargs={"pk": self.course.id}))
        self.assertEqual(detail_response.status_code, 200)
        lecture_payload = detail_response.data["data"]["sections"][0]["lectures"][0]
        self.assertEqual(lecture_payload["progress"]["last_position_seconds"], 147)
        self.assertEqual(lecture_payload["progress"]["resume_position_seconds"], 147)

        fetch_response = self.client.get(reverse("lecture-progress", kwargs={"pk": self.lecture.id}))
        self.assertEqual(fetch_response.status_code, 200)
        self.assertEqual(fetch_response.data["data"]["last_position_seconds"], 147)

    def test_progress_update_marks_completion_and_blocks_unenrolled_student(self):
        self.login(self.student.email)
        denied = self.client.put(
            reverse("lecture-progress", kwargs={"pk": self.lecture.id}),
            {"position_seconds": 40, "duration_seconds": 120},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        completed = self.client.put(
            reverse("lecture-progress", kwargs={"pk": self.lecture.id}),
            {"position_seconds": 118, "duration_seconds": 120},
            format="json",
        )
        self.assertEqual(completed.status_code, 200)
        self.assertTrue(completed.data["data"]["completed"])

        progress = LectureProgress.objects.get(user=self.student, lecture=self.lecture)
        self.assertTrue(progress.completed)
        self.assertEqual(progress.resume_position_seconds(), 0)

    def test_identical_progress_update_is_a_noop_for_persistence(self):
        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        self.login(self.student.email)

        first = self.client.put(
            reverse("lecture-progress", kwargs={"pk": self.lecture.id}),
            {
                "position_seconds": 147,
                "duration_seconds": 600,
            },
            format="json",
        )
        self.assertEqual(first.status_code, 200)

        progress = LectureProgress.objects.get(user=self.student, lecture=self.lecture)
        first_updated_at = progress.updated_at

        second = self.client.put(
            reverse("lecture-progress", kwargs={"pk": self.lecture.id}),
            {
                "position_seconds": 147,
                "duration_seconds": 600,
            },
            format="json",
        )
        self.assertEqual(second.status_code, 200)

        progress.refresh_from_db()
        self.assertEqual(progress.last_position_seconds, 147)
        self.assertEqual(progress.duration_seconds, 600)
        self.assertEqual(progress.updated_at, first_updated_at)


class LectureQuestionSecurityTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        Enrollment.objects.create(
            user=self.student,
            course=self.course,
            payment_status=Enrollment.STATUS_PAID,
        )
        self.login(self.student.email)

    def test_lecture_question_rejects_sqli_payload(self):
        response = self.client.post(
            reverse("lecture-questions", kwargs={"pk": self.lecture.id}),
            {"question": "' OR 1=1 --"},
            format="json",
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(payload["errors"]["detail"], "Suspicious input detected.")
        self.assertEqual(LectureQuestion.objects.count(), 0)

    def test_lecture_question_rejects_active_content_payload(self):
        response = self.client.post(
            reverse("lecture-questions", kwargs={"pk": self.lecture.id}),
            {"question": "<script>alert('xss')</script>"},
            format="json",
        )
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(payload["errors"]["detail"], "Suspicious input detected.")
        self.assertEqual(LectureQuestion.objects.count(), 0)

    def test_lecture_question_accepts_plain_text_question(self):
        response = self.client.post(
            reverse("lecture-questions", kwargs={"pk": self.lecture.id}),
            {"question": "Can you explain the difference between passive and active OSINT?"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(LectureQuestion.objects.count(), 1)


class AdaptiveHLSTranscodeTests(BaseAPITestCase):
    def _prepare_media_root(self):
        temp_dir = os.path.join(settings.BASE_DIR, ".codex-temp-tests", self._testMethodName)
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(temp_dir, ignore_errors=True))
        return temp_dir

    @patch("apps.courses.services.subprocess.run")
    def test_transcode_lecture_to_hls_generates_master_playlist_and_duration(self, mock_run):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_HLS_SEGMENT_DURATION_SECONDS=4,
            COURSE_HLS_KEYFRAME_INTERVAL_SECONDS=4,
            COURSE_HLS_X264_PRESET="slow",
            COURSE_HLS_CRF=18,
            COURSE_HLS_SINGLE_PASS=False,  # the per-rendition (rollback) path
        ):
            lecture = Lecture.objects.create(
                section=self.section,
                title="Adaptive Lecture",
                description="Adaptive stream generation",
                video_file=SimpleUploadedFile("adaptive.mp4", b"source-bytes", content_type="video/mp4"),
                order=2,
            )
            ffmpeg_commands = []

            def fake_run(cmd, check=False, capture_output=False, text=False, timeout=None):
                executable = os.path.basename(str(cmd[0]))
                if executable == "ffprobe":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(
                            {
                                "streams": [
                                    {
                                        "codec_type": "video",
                                        "width": 1280,
                                        "height": 720,
                                        "avg_frame_rate": "30/1",
                                    },
                                    {"codec_type": "audio"},
                                ],
                                "format": {"duration": "612.4"},
                            }
                        ),
                        stderr="",
                    )

                ffmpeg_commands.append(cmd)
                output_path = cmd[-1]
                segment_pattern = cmd[cmd.index("-hls_segment_filename") + 1]
                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                with open(output_path, "w", encoding="utf-8") as handle:
                    handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_000.ts\n")
                with open(segment_pattern.replace("%03d", "000"), "wb") as handle:
                    handle.write(b"segment")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            mock_run.side_effect = fake_run
            transcode_lecture_to_hls(lecture)
            lecture.refresh_from_db()

            self.assertEqual(lecture.stream_status, Lecture.STREAM_READY)
            self.assertEqual(lecture.stream_duration_seconds, 612)
            self.assertTrue(lecture.stream_manifest_key.endswith("master.m3u8"))

            master_playlist_path = os.path.join(temp_dir, lecture.stream_manifest_key)
            self.assertTrue(os.path.exists(master_playlist_path))
            with open(master_playlist_path, "r", encoding="utf-8") as handle:
                master_playlist = handle.read()
            self.assertIn("360p/index.m3u8", master_playlist)
            self.assertIn("540p/index.m3u8", master_playlist)
            self.assertIn("720p/index.m3u8", master_playlist)
            self.assertNotIn("1080p/index.m3u8", master_playlist)
            self.assertEqual(len(ffmpeg_commands), 3)

            for cmd in ffmpeg_commands:
                self.assertEqual(cmd[cmd.index("-preset") + 1], "slow")
                self.assertEqual(cmd[cmd.index("-crf") + 1], "18")
                self.assertEqual(cmd[cmd.index("-hls_time") + 1], "4")
                self.assertEqual(cmd[cmd.index("-g") + 1], "120")
                self.assertEqual(cmd[cmd.index("-keyint_min") + 1], "120")
                self.assertEqual(
                    cmd[cmd.index("-force_key_frames") + 1],
                    "expr:gte(t,n_forced*4)",
                )

    @patch("apps.courses.services.subprocess.run")
    def test_transcode_lecture_to_hls_includes_1080p_variant_when_source_supports_it(self, mock_run):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_HLS_SEGMENT_DURATION_SECONDS=4,
            COURSE_HLS_KEYFRAME_INTERVAL_SECONDS=4,
            COURSE_HLS_X264_PRESET="slow",
            COURSE_HLS_CRF=18,
            COURSE_HLS_SINGLE_PASS=False,  # the per-rendition (rollback) path
        ):
            lecture = Lecture.objects.create(
                section=self.section,
                title="Full HD Lecture",
                description="1080p adaptive stream generation",
                video_file=SimpleUploadedFile("full-hd.mp4", b"source-bytes", content_type="video/mp4"),
                order=3,
            )
            ffmpeg_commands = []

            def fake_run(cmd, check=False, capture_output=False, text=False, timeout=None):
                executable = os.path.basename(str(cmd[0]))
                if executable == "ffprobe":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(
                            {
                                "streams": [
                                    {
                                        "codec_type": "video",
                                        "width": 1920,
                                        "height": 1080,
                                        "avg_frame_rate": "30/1",
                                    },
                                    {"codec_type": "audio"},
                                ],
                                "format": {"duration": "845.0"},
                            }
                        ),
                        stderr="",
                    )

                ffmpeg_commands.append(cmd)
                output_path = cmd[-1]
                segment_pattern = cmd[cmd.index("-hls_segment_filename") + 1]
                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                with open(output_path, "w", encoding="utf-8") as handle:
                    handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_000.ts\n")
                with open(segment_pattern.replace("%03d", "000"), "wb") as handle:
                    handle.write(b"segment")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            mock_run.side_effect = fake_run
            transcode_lecture_to_hls(lecture)
            lecture.refresh_from_db()

            self.assertEqual(lecture.stream_status, Lecture.STREAM_READY)
            self.assertEqual(lecture.stream_duration_seconds, 845)
            self.assertTrue(lecture.stream_manifest_key.endswith("master.m3u8"))

            master_playlist_path = os.path.join(temp_dir, lecture.stream_manifest_key)
            with open(master_playlist_path, "r", encoding="utf-8") as handle:
                master_playlist = handle.read()

            self.assertIn("360p/index.m3u8", master_playlist)
            self.assertIn("540p/index.m3u8", master_playlist)
            self.assertIn("720p/index.m3u8", master_playlist)
            self.assertIn("1080p/index.m3u8", master_playlist)
            self.assertEqual(len(ffmpeg_commands), 4)

    @patch("apps.courses.services.subprocess.run")
    def test_transcode_lecture_to_hls_omits_1080p_when_source_lacks_full_hd_width(self, mock_run):
        temp_dir = self._prepare_media_root()
        with override_settings(
            MEDIA_ROOT=temp_dir,
            COURSE_HLS_SEGMENT_DURATION_SECONDS=4,
            COURSE_HLS_KEYFRAME_INTERVAL_SECONDS=4,
            COURSE_HLS_X264_PRESET="slow",
            COURSE_HLS_CRF=18,
            COURSE_HLS_SINGLE_PASS=False,  # the per-rendition (rollback) path
        ):
            lecture = Lecture.objects.create(
                section=self.section,
                title="Width Constrained Lecture",
                description="1080-high source without full HD width",
                video_file=SimpleUploadedFile("width-constrained.mp4", b"source-bytes", content_type="video/mp4"),
                order=4,
            )
            ffmpeg_commands = []

            def fake_run(cmd, check=False, capture_output=False, text=False, timeout=None):
                executable = os.path.basename(str(cmd[0]))
                if executable == "ffprobe":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(
                            {
                                "streams": [
                                    {
                                        "codec_type": "video",
                                        "width": 1440,
                                        "height": 1080,
                                        "avg_frame_rate": "30/1",
                                    },
                                    {"codec_type": "audio"},
                                ],
                                "format": {"duration": "720.0"},
                            }
                        ),
                        stderr="",
                    )

                ffmpeg_commands.append(cmd)
                output_path = cmd[-1]
                segment_pattern = cmd[cmd.index("-hls_segment_filename") + 1]
                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                with open(output_path, "w", encoding="utf-8") as handle:
                    handle.write("#EXTM3U\n#EXTINF:6.0,\nsegment_000.ts\n")
                with open(segment_pattern.replace("%03d", "000"), "wb") as handle:
                    handle.write(b"segment")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            mock_run.side_effect = fake_run
            transcode_lecture_to_hls(lecture)
            lecture.refresh_from_db()

            self.assertEqual(lecture.stream_status, Lecture.STREAM_READY)
            self.assertEqual(lecture.stream_duration_seconds, 720)
            self.assertTrue(lecture.stream_manifest_key.endswith("master.m3u8"))

            master_playlist_path = os.path.join(temp_dir, lecture.stream_manifest_key)
            with open(master_playlist_path, "r", encoding="utf-8") as handle:
                master_playlist = handle.read()

            self.assertIn("360p/index.m3u8", master_playlist)
            self.assertIn("540p/index.m3u8", master_playlist)
            self.assertIn("720p/index.m3u8", master_playlist)
            self.assertNotIn("1080p/index.m3u8", master_playlist)
            self.assertEqual(len(ffmpeg_commands), 3)


class RealtimeSessionTests(APITestCase):
    def setUp(self):
        cache.clear()
        schedule_patcher = patch(
            "apps.realtime.views.get_live_class_schedule_snapshot",
            return_value={
                "is_open": True,
                "label": "Friday, Saturday and Sunday, 7:00 PM to 8:00 PM IST",
            },
        )
        self.schedule_snapshot_mock = schedule_patcher.start()
        self.addCleanup(schedule_patcher.stop)
        self.host = User.objects.create_user(
            email="host@test.com",
            password="StrongPass@123",
            full_name="Host User",
            role=User.ROLE_INSTRUCTOR,
            is_staff=True,
        )
        self.viewer = User.objects.create_user(
            email="viewer@test.com",
            password="StrongPass@123",
            full_name="Viewer User",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(self.host, self.viewer)
        self.meeting_course = Course.objects.create(
            title="Realtime Meeting Course",
            description="Course used to gate realtime meetings in tests.",
            price=Decimal("999.00"),
            instructor=self.host,
            is_published=True,
        )
        self.live_class = LiveClass.objects.create(
            title="Realtime Meeting Live Class",
            description="Live class linked to realtime meeting tests.",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
            linked_course=self.meeting_course,
        )
        LiveClassEnrollment.objects.create(
            user=self.viewer,
            live_class=self.live_class,
            status=LiveClassEnrollment.STATUS_APPROVED,
        )

    def login(self, email, password="StrongPass@123"):
        response = self.client.post(
            reverse("auth-login"),
            {"email": email, "password": password},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response

    def test_ended_realtime_session_cannot_be_reopened(self):
        session = RealtimeSession.objects.create(
            title="Ended State Machine Session",
            description="Ended sessions must remain terminal.",
            host=self.host,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_ENDED,
        )

        with self.assertRaises(ValidationError):
            session.mark_live()

    def test_stream_state_machine_allows_obs_recovery_after_stop(self):
        session = RealtimeSession.objects.create(
            title="OBS Recovery State Machine Session",
            description="Stopped OBS streams may reconnect without recreating the class.",
            host=self.host,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            stream_service=RealtimeSession.STREAM_SERVICE_OBS,
            stream_status=RealtimeSession.STREAM_STOPPED,
        )

        session.sync_stream_status(RealtimeSession.STREAM_LIVE)
        session.refresh_from_db()

        self.assertEqual(session.stream_status, RealtimeSession.STREAM_LIVE)

    @override_settings(REALTIME_ENROLLMENT_ACCESS_CACHE_TTL_SECONDS=30)
    def test_join_access_enrollment_lookup_is_cached(self):
        session = RealtimeSession.objects.create(
            title="Cached Enrollment Session",
            description="Enrollment cache should reduce repeated DB exists checks.",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=200,
            max_audience=500,
        )

        with patch(
            "apps.realtime.domain.user_has_live_class_access",
            wraps=realtime_domain.user_has_live_class_access,
        ) as mocked_access_check:
            first = realtime_domain.get_access_decision(session, self.viewer)
            second = realtime_domain.get_access_decision(session, self.viewer)

        self.assertTrue(first.allowed)
        self.assertTrue(second.allowed)
        self.assertEqual(mocked_access_check.call_count, 1)

    def test_paid_course_enrollment_grants_linked_live_session_access(self):
        LiveClassEnrollment.objects.filter(
            user=self.viewer,
            live_class=self.live_class,
        ).delete()
        Enrollment.objects.create(
            user=self.viewer,
            course=self.meeting_course,
            payment_status=Enrollment.STATUS_PAID,
        )
        session = RealtimeSession.objects.create(
            title="Course Bundled Live Session",
            description="Paid course ownership should include linked live access.",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=200,
            max_audience=500,
        )

        decision = realtime_domain.get_access_decision(session, self.viewer)
        visible_sessions = realtime_domain.list_queryset(
            session_type="all",
            status_filter="all",
            user=self.viewer,
        )

        self.assertTrue(decision.allowed)
        self.assertTrue(visible_sessions.filter(pk=session.pk).exists())

    def test_paid_course_enrollment_grants_direct_course_session_access(self):
        Enrollment.objects.create(
            user=self.viewer,
            course=self.meeting_course,
            payment_status=Enrollment.STATUS_PAID,
        )
        session = RealtimeSession.objects.create(
            title="Direct Course Live Session",
            description="Course-linked sessions should not require a duplicate live enrollment.",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=200,
            max_audience=500,
        )

        decision = realtime_domain.get_access_decision(session, self.viewer)

        self.assertTrue(decision.allowed)

    def test_course_detail_exposes_linked_live_classes_only_to_course_owner(self):
        self.login(self.viewer.email)
        response = self.client.get(reverse("course-detail", args=[self.meeting_course.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["live_classes"], [])

        Enrollment.objects.create(
            user=self.viewer,
            course=self.meeting_course,
            payment_status=Enrollment.STATUS_PAID,
        )
        response = self.client.get(reverse("course-detail", args=[self.meeting_course.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]["live_classes"]), 1)
        self.assertEqual(response.data["data"]["live_classes"][0]["id"], self.live_class.id)
        self.assertEqual(response.data["data"]["live_classes"][0]["access_source"], "course")

    @override_settings(
        OWNCAST_BASE_URL="https://stream.example.com",
        OWNCAST_STREAM_PUBLIC_BASE_URL="https://stream.example.com",
        OWNCAST_CHAT_PUBLIC_BASE_URL="https://stream.example.com",
        OWNCAST_DEFAULT_STREAM_PATH="/embed/video",
        OWNCAST_DEFAULT_CHAT_PATH="/embed/chat/readwrite",
        REALTIME_BROADCAST_URL_CACHE_TTL_SECONDS=30,
    )
    def test_resolve_broadcast_urls_uses_cache(self):
        session = RealtimeSession.objects.create(
            title="Broadcast URL Cache Session",
            description="Broadcast URL resolution should use short-TTL cache.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=200,
            max_audience=500,
        )

        with patch(
            "apps.realtime.services._resolve_public_service_base_url",
            wraps=realtime_services._resolve_public_service_base_url,
        ) as mocked_resolver:
            first = realtime_services.resolve_broadcast_urls(session)
            second = realtime_services.resolve_broadcast_urls(session)

        self.assertEqual(first, second)
        self.assertEqual(first["stream_embed_url"], "https://stream.example.com/embed/video/")
        self.assertEqual(first["chat_embed_url"], "https://stream.example.com/embed/chat/readwrite")
        self.assertNotIn(":8080", first["stream_embed_url"])
        self.assertNotIn(":8080", first["chat_embed_url"])
        # First call resolves stream + chat bases (2 calls), second call is cache hit.
        self.assertEqual(mocked_resolver.call_count, 2)

    def test_realtime_create_rejects_private_rtmp_target_url(self):
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Unsafe RTMP",
                "description": "Should be blocked",
                "session_type": "broadcasting",
                "linked_live_class_id": self.live_class.id,
                "meeting_capacity": 100,
                "max_audience": 500,
                "rtmp_target_url": "rtmp://127.0.0.1:1935/live/key",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("rtmp_target_url", response.data["errors"])

    def test_broadcast_create_requires_linked_live_class(self):
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Broadcast Without Live Class",
                "description": "Should be blocked",
                "session_type": "broadcasting",
                "meeting_capacity": 100,
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("linked_live_class_id", response.data["errors"])

    def test_meeting_create_rejects_capacity_above_200(self):
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Capacity Above Limit",
                "description": "Should be blocked",
                "session_type": "meeting",
                "linked_live_class_id": self.live_class.id,
                "meeting_capacity": 201,
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["errors"]["meeting_capacity"][0],
            "Meeting capacity cannot exceed 200.",
        )

    def test_meeting_create_rejects_max_audience_above_500(self):
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Audience Above Limit",
                "description": "Should be blocked",
                "session_type": "meeting",
                "linked_live_class_id": self.live_class.id,
                "meeting_capacity": 200,
                "max_audience": 501,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["errors"]["max_audience"][0],
            "Max audience cannot exceed 500.",
        )

    def test_instructor_can_create_session_for_assigned_live_class(self):
        instructor = User.objects.create_user(
            email="assigned-instructor@test.com",
            password="StrongPass@123",
            full_name="Assigned Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        mark_terms_accepted(instructor)
        assigned_course = Course.objects.create(
            title="Assigned Instructor Course",
            description="Instructor-owned course for realtime tests.",
            price=Decimal("499.00"),
            instructor=instructor,
            is_published=True,
        )
        assigned_live_class = LiveClass.objects.create(
            title="Assigned Instructor Live Class",
            description="Live class tied to assigned instructor course.",
            level=LiveClass.LEVEL_BEGINNER,
            month_number=1,
            is_active=True,
            linked_course=assigned_course,
        )

        self.login(instructor.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Instructor Meeting Session",
                "description": "Instructor should be allowed to create this session.",
                "session_type": "meeting",
                "linked_live_class_id": assigned_live_class.id,
                "meeting_capacity": 120,
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["data"]["host"]["id"], instructor.id)

    def test_instructor_cannot_create_session_for_unassigned_live_class(self):
        outsider_instructor = User.objects.create_user(
            email="outsider-instructor@test.com",
            password="StrongPass@123",
            full_name="Outsider Instructor",
            role=User.ROLE_INSTRUCTOR,
        )
        mark_terms_accepted(outsider_instructor)
        self.login(outsider_instructor.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Forbidden Instructor Session",
                "description": "Instructor should not create sessions for other instructors.",
                "session_type": "meeting",
                "linked_live_class_id": self.live_class.id,
                "meeting_capacity": 120,
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("assigned to their courses", response.data["errors"]["detail"])

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
    )
    @patch("apps.realtime.views.sync_owncast_stream_key")
    def test_broadcast_create_obs_mode_syncs_owncast_key(self, mock_sync_key):
        mock_sync_key.return_value = {"success": True}
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "OBS Create Session",
                "description": "Sync key on create",
                "session_type": "broadcasting",
                "linked_live_class_id": self.live_class.id,
                "stream_service": RealtimeSession.STREAM_SERVICE_OBS,
                "obs_stream_key": "CreateObsKey123",
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        session_id = response.data["data"]["id"]
        session = RealtimeSession.objects.get(pk=session_id)
        self.assertEqual(session.stream_service, RealtimeSession.STREAM_SERVICE_OBS)
        self.assertEqual(session.obs_stream_key, "default-key")
        mock_sync_key.assert_called_once_with("default-key")

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
    )
    @patch("apps.realtime.views.sync_owncast_stream_key")
    def test_broadcast_create_obs_mode_fails_when_owncast_sync_fails(self, mock_sync_key):
        mock_sync_key.side_effect = realtime_services.OwncastAdminError("Owncast sync failed")
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "OBS Create Failure Session",
                "description": "Should fail when sync fails",
                "session_type": "broadcasting",
                "linked_live_class_id": self.live_class.id,
                "stream_service": RealtimeSession.STREAM_SERVICE_OBS,
                "obs_stream_key": "CreateObsFailKey123",
                "max_audience": 500,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["message"], "Unable to create OBS broadcast session.")
        self.assertIn("Owncast sync failed", response.data["errors"]["detail"])
        self.assertFalse(RealtimeSession.objects.filter(title="OBS Create Failure Session").exists())

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
    )
    def test_realtime_session_payload_hides_obs_key_for_non_moderators(self):
        session = RealtimeSession.objects.create(
            title="OBS Hidden Key Session",
            description="OBS key must be hidden from non moderators.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_service=RealtimeSession.STREAM_SERVICE_OBS,
            obs_stream_key="HiddenObsKey123",
            max_audience=500,
        )

        self.login(self.viewer.email)
        response = self.client.get(reverse("realtime-session-detail", kwargs={"pk": session.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["obs_stream_key"], "")

        self.client.post(reverse("auth-logout"))
        self.login(self.host.email)
        host_response = self.client.get(reverse("realtime-session-detail", kwargs={"pk": session.id}))
        self.assertEqual(host_response.status_code, 200)
        self.assertEqual(host_response.data["data"]["obs_stream_key"], "default-key")

    def test_realtime_list_rejects_unknown_query_params(self):
        self.login(self.viewer.email)
        response = self.client.get(reverse("realtime-session-list-create"), {"filter": "host"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["success"])
        self.assertEqual(response.data["errors"]["detail"], "Unsupported query parameters.")

    def test_realtime_list_requires_authentication(self):
        response = self.client.get(reverse("realtime-session-list-create"), {"status": "all"})
        self.assertEqual(response.status_code, 401)

    def test_realtime_list_only_shows_permitted_sessions_for_student(self):
        permitted_live_class = self.live_class
        blocked_live_class = LiveClass.objects.create(
            title="Blocked Live Class",
            description="Blocked session",
            level=LiveClass.LEVEL_INTERMEDIATE,
            month_number=2,
            is_active=True,
        )
        allowed_session = RealtimeSession.objects.create(
            title="Allowed Session",
            description="Student should see this",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=permitted_live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        RealtimeSession.objects.create(
            title="Blocked Session",
            description="Student should not see this",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=blocked_live_class,
            status=RealtimeSession.STATUS_LIVE,
        )
        allowed_broadcast = RealtimeSession.objects.create(
            title="Allowed Broadcast",
            description="Student should see this broadcast",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=permitted_live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        blocked_broadcast = RealtimeSession.objects.create(
            title="Blocked Broadcast",
            description="Student should not see this broadcast",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=blocked_live_class,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.viewer.email)
        response = self.client.get(reverse("realtime-session-list-create"), {"status": "all"})
        self.assertEqual(response.status_code, 200)
        returned_ids = {item["id"] for item in response.data["data"]}
        self.assertIn(allowed_session.id, returned_ids)
        self.assertIn(allowed_broadcast.id, returned_ids)
        self.assertNotIn(blocked_broadcast.id, returned_ids)

    @patch("apps.realtime.serializers.get_live_class_schedule_snapshot")
    def test_all_enrolled_students_see_active_broadcast_as_joinable(self, mock_schedule_snapshot):
        mock_schedule_snapshot.return_value = {
            "is_open": False,
            "label": "Friday, Saturday and Sunday, 7:00 PM to 8:00 PM IST",
        }
        second_viewer = User.objects.create_user(
            email="second-viewer@test.com",
            password="StrongPass@123",
            full_name="Second Viewer",
            role=User.ROLE_STUDENT,
        )
        mark_terms_accepted(second_viewer)
        LiveClassEnrollment.objects.create(
            user=second_viewer,
            live_class=self.live_class,
            status=LiveClassEnrollment.STATUS_APPROVED,
        )
        session = RealtimeSession.objects.create(
            title="Active Broadcast For Every Viewer",
            description="Every entitled viewer must receive the same live state.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_status=RealtimeSession.STREAM_LIVE,
        )

        for viewer in (self.viewer, second_viewer):
            self.login(viewer.email)
            response = self.client.get(reverse("realtime-session-list-create"), {"status": "all"})
            self.assertEqual(response.status_code, 200)
            payload = next(item for item in response.data["data"] if item["id"] == session.id)
            self.assertTrue(payload["viewer_can_join_now"])
            self.client.post(reverse("auth-logout"))

    def test_unapproved_student_cannot_fetch_or_join_broadcast_session(self):
        blocked_user = User.objects.create_user(
            email="blocked-broadcast@test.com",
            password="StrongPass@123",
            full_name="Blocked Broadcast Viewer",
            role=User.ROLE_STUDENT,
        )
        session = RealtimeSession.objects.create(
            title="Restricted Broadcast",
            description="Only approved students allowed",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )

        self.login(blocked_user.email)
        detail_response = self.client.get(reverse("realtime-session-detail", kwargs={"pk": session.id}))
        self.assertEqual(detail_response.status_code, 403)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Blocked Broadcast Viewer"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 403)

    def test_unapproved_student_cannot_fetch_or_join_session(self):
        blocked_user = User.objects.create_user(
            email="blocked-viewer@test.com",
            password="StrongPass@123",
            full_name="Blocked Viewer",
            role=User.ROLE_STUDENT,
        )
        session = RealtimeSession.objects.create(
            title="Restricted Meeting",
            description="Only approved students allowed",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        self.login(blocked_user.email)
        detail_response = self.client.get(reverse("realtime-session-detail", kwargs={"pk": session.id}))
        self.assertEqual(detail_response.status_code, 403)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Blocked Viewer"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 403)

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
    )
    @patch("apps.realtime.views.build_participant_token", return_value="lk.token")
    @patch("apps.realtime.views.get_room_participant_count", return_value=3)
    def test_approved_student_can_rejoin_live_meeting_outside_schedule_window(self, _count, _token):
        # D1: a meeting that overruns 20:00 IST (or a make-up class) stays open
        # while the host has it live; the weekly window no longer gates rejoins.
        self.schedule_snapshot_mock.return_value = {
            "is_open": False,
            "label": "Friday, Saturday and Sunday, 7:00 PM to 8:00 PM IST",
        }
        session = RealtimeSession.objects.create(
            title="Overrunning Meeting",
            description="Students must be able to rejoin after 20:00 IST.",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["mode"], "meeting")
        self.assertTrue(response.data["data"]["session"]["viewer_can_join_now"])

    def test_student_cannot_join_scheduled_session_before_host_starts_it(self):
        # Scheduled-but-not-live keeps its clear refusal, inside or outside the
        # window, and an attendee's join never starts the session.
        for is_open in (True, False):
            self.schedule_snapshot_mock.return_value = {
                "is_open": is_open,
                "label": "Friday, Saturday and Sunday, 7:00 PM to 8:00 PM IST",
            }
            for session_type in (RealtimeSession.TYPE_MEETING, RealtimeSession.TYPE_BROADCASTING):
                session = RealtimeSession.objects.create(
                    title=f"Not started {session_type} {is_open}",
                    description="Waiting for the host.",
                    host=self.host,
                    session_type=session_type,
                    linked_live_class=self.live_class,
                    linked_course=self.meeting_course,
                    status=RealtimeSession.STATUS_SCHEDULED,
                )
                self.login(self.viewer.email)
                response = self.client.post(
                    reverse("realtime-session-join", kwargs={"pk": session.id}),
                    {"display_name": "Viewer User"},
                    format="json",
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data["message"], "Live class has not started.")
                self.assertIn("Friday, Saturday and Sunday", response.data["errors"]["detail"])
                session.refresh_from_db()
                self.assertEqual(session.status, RealtimeSession.STATUS_SCHEDULED)

    def test_approved_student_can_join_live_broadcast_outside_schedule(self):
        self.schedule_snapshot_mock.return_value = {
            "is_open": False,
            "label": "Friday, Saturday and Sunday, 7:00 PM to 8:00 PM IST",
        }
        session = RealtimeSession.objects.create(
            title="Make-up Broadcast",
            description="An explicitly live broadcast remains available outside the normal schedule.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["mode"], "broadcast")

    def test_blocked_user_join_does_not_mark_scheduled_session_live(self):
        blocked_user = User.objects.create_user(
            email="blocked-scheduled@test.com",
            password="StrongPass@123",
            full_name="Blocked Scheduled User",
            role=User.ROLE_STUDENT,
        )
        session = RealtimeSession.objects.create(
            title="Scheduled Restricted Meeting",
            description="Unauthorized join must not transition status",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_SCHEDULED,
        )

        self.login(blocked_user.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Blocked Scheduled User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 403)
        session.refresh_from_db()
        self.assertEqual(session.status, RealtimeSession.STATUS_SCHEDULED)

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_join_meeting_returns_livekit_payload(
        self,
        mock_participant_count,
        mock_build_token,
        mock_build_meet_url,
    ):
        mock_participant_count.return_value = 12
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"

        self.login(self.host.email)
        create_response = self.client.post(
            reverse("realtime-session-list-create"),
            {
                "title": "Blue Team Session",
                "description": "Interactive meeting session",
                "session_type": "meeting",
                "linked_live_class_id": self.live_class.id,
                "meeting_capacity": 100,
            },
            format="json",
        )
        self.assertEqual(create_response.status_code, 201)
        session_id = create_response.data["data"]["id"]

        self.client.post(reverse("auth-logout"))
        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session_id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "meeting")
        self.assertEqual(join_response.data["data"]["meeting"]["token"], "lk.token")
        self.assertFalse(join_response.data["data"]["meeting"]["permissions"]["can_speak"])
        self.assertFalse(join_response.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertEqual(mock_build_token.call_count, 1)
        self.assertFalse(mock_build_token.call_args.kwargs["can_publish"])
        self.assertIsNone(mock_build_token.call_args.kwargs["can_publish_sources"])
        self.assertEqual(mock_build_token.call_args.kwargs["participant_metadata"]["user_id"], self.viewer.id)
        self.assertEqual(mock_build_token.call_args.kwargs["participant_metadata"]["role"], User.ROLE_STUDENT)
        self.assertFalse(mock_build_token.call_args.kwargs["participant_metadata"]["is_admin"])
        self.assertEqual(join_response.data["data"]["meeting"]["participant_profile_image_url"], "")

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_join_meeting_low_quality_mode_returns_low_profile(
        self,
        mock_participant_count,
        mock_build_token,
        mock_build_meet_url,
    ):
        mock_participant_count.return_value = 10
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"

        config = RealtimeConfiguration.get_solo()
        config.meeting_quality_mode = RealtimeConfiguration.MEETING_QUALITY_MODE_LOW
        # Even if stale high values exist in DB, low mode must emit low profile.
        config.meeting_camera_capture_width = 1920
        config.meeting_camera_capture_height = 1080
        config.meeting_camera_capture_fps = 30
        config.meeting_camera_max_video_bitrate_kbps = 3500
        config.meeting_screen_capture_width = 1920
        config.meeting_screen_capture_height = 1080
        config.meeting_screen_capture_fps = 30
        config.meeting_screen_max_video_bitrate_kbps = 6000
        config.save(
            update_fields=[
                "meeting_quality_mode",
                "meeting_camera_capture_width",
                "meeting_camera_capture_height",
                "meeting_camera_capture_fps",
                "meeting_camera_max_video_bitrate_kbps",
                "meeting_screen_capture_width",
                "meeting_screen_capture_height",
                "meeting_screen_capture_fps",
                "meeting_screen_max_video_bitrate_kbps",
                "updated_at",
            ]
        )

        session = RealtimeSession.objects.create(
            title="Low Quality Meeting Session",
            description="Low mode should apply deterministic low profile",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )

        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        media_profile = join_response.data["data"]["meeting"]["media_profile"]
        self.assertEqual(media_profile["camera_capture_width"], 854)
        self.assertEqual(media_profile["camera_capture_height"], 480)
        self.assertEqual(media_profile["camera_fps"], 20)
        self.assertEqual(media_profile["camera_max_video_bitrate_kbps"], 850)
        self.assertEqual(media_profile["screen_capture_width"], 854)
        self.assertEqual(media_profile["screen_capture_height"], 480)
        self.assertEqual(media_profile["screen_fps"], 12)
        self.assertEqual(media_profile["screen_max_video_bitrate_kbps"], 1400)

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_join_meeting_adaptive_quality_mode_scales_profile_by_participant_load(
        self,
        mock_participant_count,
        mock_build_token,
        mock_build_meet_url,
    ):
        mock_participant_count.side_effect = [20, 220]
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"

        config = RealtimeConfiguration.get_solo()
        config.meeting_quality_mode = RealtimeConfiguration.MEETING_QUALITY_MODE_ADAPTIVE
        config.save(update_fields=["meeting_quality_mode", "updated_at"])

        session = RealtimeSession.objects.create(
            title="Adaptive Quality Meeting Session",
            description="Adaptive mode should tune profile by participant load",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )

        self.login(self.viewer.email)
        low_load_join = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(low_load_join.status_code, 200)
        low_load_profile = low_load_join.data["data"]["meeting"]["media_profile"]
        self.assertEqual(low_load_profile["camera_capture_width"], 1280)
        self.assertEqual(low_load_profile["camera_capture_height"], 720)
        self.assertEqual(low_load_profile["camera_fps"], 24)
        self.assertEqual(low_load_profile["camera_max_video_bitrate_kbps"], 1200)
        self.assertEqual(low_load_profile["screen_capture_width"], 1280)
        self.assertEqual(low_load_profile["screen_capture_height"], 720)
        self.assertEqual(low_load_profile["screen_fps"], 15)
        self.assertEqual(low_load_profile["screen_max_video_bitrate_kbps"], 2500)

        high_load_join = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(high_load_join.status_code, 200)
        high_load_profile = high_load_join.data["data"]["meeting"]["media_profile"]
        self.assertEqual(high_load_profile["camera_capture_width"], 854)
        self.assertEqual(high_load_profile["camera_capture_height"], 480)
        self.assertEqual(high_load_profile["camera_fps"], 20)
        self.assertEqual(high_load_profile["camera_max_video_bitrate_kbps"], 850)
        self.assertEqual(high_load_profile["screen_capture_width"], 854)
        self.assertEqual(high_load_profile["screen_capture_height"], 480)
        self.assertEqual(high_load_profile["screen_fps"], 12)
        self.assertEqual(high_load_profile["screen_max_video_bitrate_kbps"], 1400)

    @patch("apps.realtime.views.get_room_participant_count")
    def test_join_switches_to_broadcast_when_meeting_capacity_reached(self, mock_participant_count):
        mock_participant_count.return_value = 100

        session = RealtimeSession.objects.create(
            title="Overflow Session",
            description="Auto stream fallback",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=100,
            max_audience=500,
            allow_overflow_broadcast=True,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat",
        )

        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "broadcast")
        self.assertTrue(join_response.data["data"]["overflow_triggered"])
        self.assertEqual(
            join_response.data["data"]["broadcast"]["stream_embed_url"],
            "https://stream.example.com/embed/video",
        )

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    def test_broadcast_join_returns_meeting_mode_for_moderator(self, mock_build_token, mock_build_meet_url):
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"

        session = RealtimeSession.objects.create(
            title="Broadcast Moderator Session",
            description="Moderator should enter interactive stage room",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat",
        )

        self.login(self.host.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Admin Host"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "meeting")
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_speak"])
        self.assertEqual(
            mock_build_token.call_args.kwargs["can_publish_sources"],
            ["camera", "screen_share", "screen_share_audio", "microphone"],
        )

    def test_broadcast_join_returns_broadcast_mode_for_regular_viewer(self):
        session = RealtimeSession.objects.create(
            title="Broadcast Viewer Session",
            description="Viewer should stay in stream mode",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat",
        )

        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "broadcast")
        self.assertEqual(
            join_response.data["data"]["broadcast"]["stream_embed_url"],
            "https://stream.example.com/embed/video",
        )
        stream_launch_url = join_response.data["data"]["broadcast"]["stream_launch_url"]
        parsed_stream_launch_url = urlparse(stream_launch_url)
        self.assertEqual(parsed_stream_launch_url.scheme, "https")
        self.assertEqual(parsed_stream_launch_url.netloc, "stream.example.com")
        self.assertEqual(parsed_stream_launch_url.path, "/api/realtime/owncast/stream-bridge/")

    def test_broadcast_presenter_flag_does_not_open_meeting_for_student(self):
        session = RealtimeSession.objects.create(
            title="Broadcast Viewer With Historical Presenter Flag",
            description="A student presenter flag must not replace broadcast playback.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
            presenter_user_ids=[self.viewer.id],
        )

        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )

        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "broadcast")

    def test_broadcast_stream_launch_returns_stream_bridge_url(self):
        session = RealtimeSession.objects.create(
            title="Broadcast Stream Launch Session",
            description="Stream launch URL should be signed and scoped to the viewer.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-stream-launch", kwargs={"pk": session.id}),
            {},
            format="json",
            HTTP_USER_AGENT="viewer-browser",
        )

        self.assertEqual(response.status_code, 200)
        launch_url = response.data["data"]["launch_url"]
        parsed_launch_url = urlparse(launch_url)
        self.assertEqual(parsed_launch_url.scheme, "https")
        self.assertEqual(parsed_launch_url.netloc, "stream.example.com")
        self.assertEqual(parsed_launch_url.path, "/api/realtime/owncast/stream-bridge/")
        token = parse_qs(parsed_launch_url.query)["token"][0]
        signed_payload = signing.loads(
            token,
            max_age=9000,
            salt="realtime.owncast-stream-bridge",
        )
        self.assertEqual(signed_payload["session_id"], session.id)
        self.assertEqual(signed_payload["user_id"], self.viewer.id)
        self.assertEqual(signed_payload["next_path"], "/embed/video/")
        self.assertNotIn("client_ip", signed_payload)

    def test_host_studio_monitor_launches_muted(self):
        """The host's monitor must not play the class back on the host's speakers (echo)."""
        session = RealtimeSession.objects.create(
            title="Muted Monitor Session",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )
        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-owncast-stream-launch", kwargs={"pk": session.id}), {}, format="json",
            HTTP_USER_AGENT="host-browser",
        )
        self.assertEqual(response.status_code, 200)
        token = parse_qs(urlparse(response.data["data"]["launch_url"]).query)["token"][0]
        payload = signing.loads(token, max_age=9000, salt="realtime.owncast-stream-bridge")
        self.assertEqual(payload["next_path"], "/embed/video/?initiallyMuted=true")
        self.assertEqual(response.data["data"]["stream_embed_url"], "https://stream.example.com/embed/video")
        same_origin_launch_url = urlparse(response.data["data"]["same_origin_launch_url"])
        self.assertEqual(same_origin_launch_url.netloc, "")
        self.assertEqual(same_origin_launch_url.path, "/api/realtime/owncast/stream-bridge/")
        same_origin_token = parse_qs(same_origin_launch_url.query)["token"][0]
        same_origin_payload = signing.loads(
            same_origin_token,
            max_age=9000,
            salt="realtime.owncast-stream-bridge",
        )
        self.assertEqual(same_origin_payload["next_path"], "/live-stream-ready/")
        self.assertEqual(
            response.data["data"]["same_origin_hls_url"],
            "/hls/stream.m3u8",
        )

    def test_owncast_stream_bridge_sets_access_cookie_and_redirects(self):
        session = RealtimeSession.objects.create(
            title="Stream Cookie Session",
            description="Bridge should set the protected stream cookie.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )
        token = signing.dumps(
            {
                "session_id": session.id,
                "user_id": self.viewer.id,
                "next_path": "/embed/video/",
            },
            salt="realtime.owncast-stream-bridge",
            compress=True,
        )

        response = self.client.get(
            reverse("realtime-owncast-stream-bridge"),
            {"token": token},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/embed/video/")
        self.assertIn("owncast_stream_access", response.cookies)
        cookie = response.cookies["owncast_stream_access"]
        self.assertIn("HttpOnly", cookie.OutputString())
        self.assertEqual(cookie["path"], "/")

    def test_owncast_stream_bridge_allows_network_change_between_api_and_stream_hosts(self):
        session = RealtimeSession.objects.create(
            title="Stream Network Change Session",
            description="Cloudflare or mobile networks may present different IPs across subdomains.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )
        token = signing.dumps(
            {
                "session_id": session.id,
                "user_id": self.viewer.id,
                "next_path": "/embed/video/",
                "client_ip": "203.0.113.10",
            },
            salt="realtime.owncast-stream-bridge",
            compress=True,
        )

        response = self.client.get(
            reverse("realtime-owncast-stream-bridge"),
            {"token": token},
            REMOTE_ADDR="198.51.100.25",
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/embed/video/")
        self.assertIn("owncast_stream_access", response.cookies)

    def test_owncast_stream_access_rejects_missing_cookie(self):
        response = self.client.get(reverse("realtime-owncast-stream-access"))
        self.assertEqual(response.status_code, 401)

    def test_owncast_stream_access_allows_valid_cookie(self):
        session = RealtimeSession.objects.create(
            title="Stream Access Session",
            description="Valid stream cookie should pass nginx auth_request.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )
        cookie_value = signing.dumps(
            {
                "session_id": session.id,
                "user_id": self.viewer.id,
                "issued_at": int(timezone.now().timestamp()),
            },
            salt="realtime.owncast-stream-access",
            compress=True,
        )
        self.client.cookies["owncast_stream_access"] = cookie_value

        response = self.client.get(reverse("realtime-owncast-stream-access"))

        self.assertEqual(response.status_code, 204)

    @override_settings(REALTIME_OWNCAST_STREAM_AUTH_CACHE_TTL_SECONDS=15)
    @patch("apps.realtime.views.get_access_decision")
    def test_owncast_stream_access_reuses_short_positive_decision_cache(self, mock_access_decision):
        mock_access_decision.return_value = SimpleNamespace(allowed=True)
        session = RealtimeSession.objects.create(
            title="Cached Stream Access Session",
            description="Repeated HLS requests should not repeat database authorization work.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
        )
        cookie_value = signing.dumps(
            {
                "session_id": session.id,
                "user_id": self.viewer.id,
                "issued_at": int(timezone.now().timestamp()),
            },
            salt="realtime.owncast-stream-access",
            compress=True,
        )
        self.client.cookies["owncast_stream_access"] = cookie_value

        first_response = self.client.get(reverse("realtime-owncast-stream-access"))
        second_response = self.client.get(reverse("realtime-owncast-stream-access"))

        self.assertEqual(first_response.status_code, 204)
        self.assertEqual(second_response.status_code, 204)
        self.assertEqual(mock_access_decision.call_count, 1)

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_returns_stream_bridge_url(self, mock_register_chat_user):
        mock_register_chat_user.return_value = {
            "access_token": "bridge-access-token-123",
            "owncast_user_id": "owncast-user-123",
            "display_name": "agitated-rush",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        session = RealtimeSession.objects.create(
            title="Broadcast Chat Launch Session",
            description="Launch URL should point to stream chat bridge.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        launch_url = response.data["data"]["launch_url"]
        parsed_launch_url = urlparse(launch_url)
        self.assertEqual(parsed_launch_url.scheme, "https")
        self.assertEqual(parsed_launch_url.netloc, "stream.example.com")
        self.assertEqual(parsed_launch_url.path, "/api/realtime/owncast/chat-bridge/")

        token_values = parse_qs(parsed_launch_url.query).get("token") or []
        self.assertTrue(token_values)
        signed_payload = signing.loads(
            token_values[0],
            max_age=9000,
            salt="realtime.owncast-chat-bridge",
        )
        self.assertEqual(signed_payload["access_token"], "bridge-access-token-123")
        self.assertEqual(signed_payload["display_name"], "agitated-rush")
        self.assertEqual(signed_payload["platform_display_name"], "Viewer User")
        self.assertEqual(signed_payload["session_id"], session.id)
        self.assertEqual(signed_payload["user_id"], self.viewer.id)
        identity = OwncastChatIdentity.objects.get()
        self.assertEqual(signed_payload["identity_id"], identity.id)
        self.assertEqual(identity.session, session)
        self.assertEqual(identity.user, self.viewer)
        self.assertEqual(identity.platform_user_id, self.viewer.id)
        self.assertEqual(identity.platform_email, self.viewer.email)
        self.assertEqual(identity.platform_full_name, "Viewer User")
        self.assertEqual(identity.platform_display_name, "Viewer User")
        self.assertEqual(identity.owncast_user_id, "owncast-user-123")
        self.assertEqual(identity.owncast_display_name, "agitated-rush")
        self.assertEqual(identity.owncast_display_color, "#ffffff")
        self.assertNotEqual(identity.access_token_hash, "bridge-access-token-123")
        self.assertEqual(identity.access_token_hash, OwncastChatIdentity.hash_access_token("bridge-access-token-123"))
        self.assertNotIn("bridge-access-token-123", identity.access_token_secret)
        self.assertEqual(identity.reveal_access_token(), "bridge-access-token-123")
        mock_register_chat_user.assert_called_once_with(display_name=public_handle(self.viewer))

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_rejects_disabled_session(self, mock_register_chat_user):
        session = RealtimeSession.objects.create(
            title="Disabled Broadcast Chat",
            description="Video remains available while chat is disabled.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
            chat_enabled=False,
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["message"], "Broadcast chat is disabled.")
        mock_register_chat_user.assert_not_called()

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_does_not_store_platform_name_as_owncast_fallback(self, mock_register_chat_user):
        mock_register_chat_user.return_value = {
            "access_token": "pending-handle-token",
            "owncast_user_id": "owncast-user-pending-handle",
            "display_name": "",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        session = RealtimeSession.objects.create(
            title="Broadcast Pending Handle Session",
            description="Platform name should not be stored as the Owncast handle.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        identity = OwncastChatIdentity.objects.get()
        self.assertEqual(identity.platform_display_name, "Viewer User")
        self.assertEqual(identity.owncast_display_name, "Pending Owncast handle")
        launch_url = response.data["data"]["launch_url"]
        token = parse_qs(urlparse(launch_url).query)["token"][0]
        signed_payload = signing.loads(
            token,
            max_age=9000,
            salt="realtime.owncast-chat-bridge",
        )
        self.assertEqual(signed_payload["display_name"], "")
        self.assertEqual(signed_payload["platform_display_name"], "Viewer User")
        mock_register_chat_user.assert_called_once_with(display_name=public_handle(self.viewer))

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_reuses_permanent_user_handle_mapping(self, mock_register_chat_user):
        mock_register_chat_user.return_value = {
            "access_token": "permanent-access-token",
            "owncast_user_id": "stable-owncast-user",
            "display_name": "steady-hawk",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        first_session = RealtimeSession.objects.create(
            title="First Broadcast",
            description="First launch should register Owncast once.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        second_session = RealtimeSession.objects.create(
            title="Second Broadcast",
            description="Second launch should reuse the stored Owncast token.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        first_response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": first_session.id}),
            {},
            format="json",
        )
        self.assertEqual(first_response.status_code, 200)
        identity = OwncastChatIdentity.objects.get()
        identity.owncast_display_name = "agitated-rush"
        identity.save(update_fields=["owncast_display_name", "updated_at"])

        second_response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": second_session.id}),
            {},
            format="json",
        )
        self.assertEqual(second_response.status_code, 200)

        mock_register_chat_user.assert_called_once_with(display_name=public_handle(self.viewer))
        self.assertEqual(OwncastChatIdentity.objects.count(), 1)
        identity = OwncastChatIdentity.objects.get()
        self.assertEqual(identity.session, second_session)
        self.assertEqual(identity.owncast_user_id, "stable-owncast-user")
        self.assertEqual(identity.owncast_display_name, "agitated-rush")
        self.assertEqual(identity.reveal_access_token(), "permanent-access-token")

        second_launch_url = second_response.data["data"]["launch_url"]
        token = parse_qs(urlparse(second_launch_url).query)["token"][0]
        signed_payload = signing.loads(
            token,
            max_age=9000,
            salt="realtime.owncast-chat-bridge",
        )
        self.assertEqual(signed_payload["access_token"], "permanent-access-token")
        self.assertEqual(signed_payload["display_name"], "agitated-rush")
        self.assertEqual(signed_payload["identity_id"], identity.id)

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.services.owncast_set_chat_user_enabled")
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_expired_chat_timeouts_are_released_by_the_worker_not_chat_launch(
        self,
        mock_register_chat_user,
        mock_set_chat_user_enabled,
    ):
        mock_register_chat_user.return_value = {
            "access_token": "fresh-access-token",
            "owncast_user_id": "fresh-owncast-user",
            "display_name": "Viewer User",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        session = RealtimeSession.objects.create(
            title="Broadcast Chat Timeout Release",
            description="Chat launch should release expired temporary Owncast disables.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        timed_out_identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.host,
            platform_user_id=self.host.id,
            platform_email=self.host.email,
            platform_full_name=self.host.full_name,
            platform_role=self.host.role,
            platform_display_name=self.host.full_name,
            owncast_user_id="timed-out-owncast-user",
            owncast_display_name=self.host.full_name,
            owncast_disabled_at=timezone.now() - timedelta(minutes=15),
            owncast_timeout_until=timezone.now() - timedelta(minutes=5),
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        # Housekeeping is off the launch hot path (B7).
        mock_set_chat_user_enabled.assert_not_called()
        timed_out_identity.refresh_from_db()
        self.assertIsNotNone(timed_out_identity.owncast_timeout_until)

        # The periodic hook queues one release event; its handler re-enables.
        from apps.core.models import OutboxEvent
        from apps.core.outbox import drain_outbox
        from apps.realtime.periodic import EVENT_RELEASE_CHAT_TIMEOUTS, schedule_chat_timeout_release

        schedule_chat_timeout_release()
        schedule_chat_timeout_release()
        self.assertEqual(OutboxEvent.objects.filter(event_type=EVENT_RELEASE_CHAT_TIMEOUTS).count(), 1)
        drain_outbox(batch_size=10)
        mock_set_chat_user_enabled.assert_called_once_with(
            owncast_user_id="timed-out-owncast-user",
            enabled=True,
            timeout=4,
        )
        timed_out_identity.refresh_from_db()
        self.assertIsNone(timed_out_identity.owncast_disabled_at)
        self.assertIsNone(timed_out_identity.owncast_timeout_until)

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_rejects_banned_identity(self, mock_register_chat_user):
        session = RealtimeSession.objects.create(
            title="Banned Viewer Broadcast",
            description="A banned viewer must not receive another Owncast chat bridge.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="banned-owncast-user",
            owncast_display_name="agitated-rush",
            access_token_hash=OwncastChatIdentity.hash_access_token("banned-access-token"),
            access_token_secret=OwncastChatIdentity.seal_access_token("banned-access-token"),
            owncast_disabled_at=timezone.now(),
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["message"], "Broadcast chat access is disabled.")
        mock_register_chat_user.assert_not_called()

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_recovers_from_permanent_mapping_create_race(self, mock_register_chat_user):
        mock_register_chat_user.return_value = {
            "access_token": "race-access-token",
            "owncast_user_id": "race-owncast-user",
            "display_name": "Viewer User",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        session = RealtimeSession.objects.create(
            title="Race Broadcast",
            description="Concurrent launches should not 500 when one mapping wins first.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        def create_identity_then_raise_integrity_error(**kwargs):
            OwncastChatIdentity(**kwargs).save(force_insert=True)
            raise IntegrityError("duplicate key value violates unique constraint")

        self.login(self.viewer.email)
        with patch.object(
            OwncastChatIdentity.objects,
            "create",
            side_effect=create_identity_then_raise_integrity_error,
        ):
            response = self.client.post(
                reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(OwncastChatIdentity.objects.count(), 1)
        identity = OwncastChatIdentity.objects.get()
        self.assertEqual(identity.platform_user_id, self.viewer.id)
        self.assertEqual(identity.reveal_access_token(), "race-access-token")

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_rejects_missing_owncast_access_token(self, mock_register_chat_user):
        mock_register_chat_user.return_value = {
            "owncast_user_id": "owncast-user-without-token",
            "display_name": "Viewer User",
            "display_color": "#ffffff",
            "authenticated": False,
        }
        session = RealtimeSession.objects.create(
            title="Missing Token Broadcast",
            description="Owncast launch must fail safely if no reusable token is returned.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn("access token", response.data["errors"]["detail"])
        self.assertFalse(OwncastChatIdentity.objects.exists())

    @override_settings(OWNCAST_CHAT_BRIDGE_ENABLED=True)
    @patch("apps.realtime.views.register_owncast_chat_user")
    def test_broadcast_chat_launch_rejects_non_broadcast_session(self, mock_register_chat_user):
        session = RealtimeSession.objects.create(
            title="Meeting Session",
            description="Chat launch should be blocked for meeting sessions.",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-launch", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("broadcasting sessions", response.data["errors"]["detail"])
        mock_register_chat_user.assert_not_called()

    def test_owncast_chat_bridge_renders_local_storage_bootstrap_html(self):
        session = RealtimeSession.objects.create(
            title="Bridge Tracking Session",
            description="Bridge should mark the handle as used.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-user-bridge",
            owncast_display_name="agitated-rush",
            access_token_hash=OwncastChatIdentity.hash_access_token("bridge-access-token-123"),
        )
        signed_token = signing.dumps(
            {
                "access_token": "bridge-access-token-123",
                "display_name": "agitated-rush",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.get(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token},
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn('localStorage.setItem("accessToken"', html)
        self.assertIn('localStorage.removeItem("username")', html)
        self.assertIn("navigator.sendBeacon", html)
        self.assertIn("bridge-access-token-123", html)
        self.assertIn("agitated-rush", html)
        self.assertIn("/embed/chat/readwrite/", html)
        self.assertEqual(response["Cache-Control"], "no-store, max-age=0")
        self.assertNotIn("X-Frame-Options", response)
        self.assertIn("script-src 'unsafe-inline'", response["Content-Security-Policy"])
        self.assertIn("frame-ancestors", response["Content-Security-Policy"])
        self.assertIn("https://alsyedinitiative.com", response["Content-Security-Policy"])
        self.assertEqual(response["Cross-Origin-Resource-Policy"], "cross-origin")
        identity.refresh_from_db()
        self.assertIsNotNone(identity.bridge_used_at)

    def test_owncast_chat_bridge_rejects_existing_token_after_chat_is_disabled(self):
        session = RealtimeSession.objects.create(
            title="Chat Disabled After Launch",
            description="Issued bridge tokens must stop working when a moderator disables chat.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            chat_enabled=False,
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-user-disabled-session",
            owncast_display_name="agitated-rush",
            access_token_hash=OwncastChatIdentity.hash_access_token("disabled-session-token"),
        )
        signed_token = signing.dumps(
            {
                "access_token": "disabled-session-token",
                "display_name": "agitated-rush",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.get(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["message"], "Broadcast chat is disabled.")
        identity.refresh_from_db()
        self.assertIsNone(identity.bridge_used_at)

    def test_owncast_chat_bridge_rejects_banned_identity(self):
        session = RealtimeSession.objects.create(
            title="Banned Identity Session",
            description="Banned identities remain unable to use chat.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="banned-owncast-user",
            owncast_display_name="agitated-rush",
            access_token_hash=OwncastChatIdentity.hash_access_token("banned-access-token"),
            owncast_disabled_at=timezone.now(),
        )
        signed_token = signing.dumps(
            {
                "access_token": "banned-access-token",
                "display_name": "agitated-rush",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.get(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["message"], "Broadcast chat access is disabled.")
        identity.refresh_from_db()
        self.assertIsNone(identity.bridge_used_at)

    def test_owncast_chat_bridge_syncs_preserved_browser_username(self):
        session = RealtimeSession.objects.create(
            title="Bridge Sync Session",
            description="Bridge should sync the real browser Owncast handle.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-user-bridge-sync",
            owncast_display_name="Pending Owncast handle",
            access_token_hash=OwncastChatIdentity.hash_access_token("bridge-access-token-123"),
        )
        signed_token = signing.dumps(
            {
                "access_token": "bridge-access-token-123",
                "display_name": "",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.post(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token, "display_name": "<b>agitated-rush</b>"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        identity.refresh_from_db()
        self.assertEqual(identity.owncast_display_name, "agitated-rush")

    def test_owncast_chat_bridge_rejects_banned_identity_sync(self):
        session = RealtimeSession.objects.create(
            title="Banned Identity Sync Session",
            description="Banned identities remain unable to synchronize chat handles.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="banned-owncast-user",
            owncast_display_name="agitated-rush",
            access_token_hash=OwncastChatIdentity.hash_access_token("banned-access-token"),
            owncast_disabled_at=timezone.now(),
        )
        signed_token = signing.dumps(
            {
                "access_token": "banned-access-token",
                "display_name": "agitated-rush",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.post(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token, "display_name": "different-handle"},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["message"], "Broadcast chat access is disabled.")
        identity.refresh_from_db()
        self.assertEqual(identity.owncast_display_name, "agitated-rush")

    def test_owncast_chat_bridge_rejects_platform_name_as_synced_handle(self):
        session = RealtimeSession.objects.create(
            title="Rejected Platform Handle Session",
            description="Platform names cannot replace verified Owncast handles.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-user-bridge-reject-platform",
            owncast_display_name="Pending Owncast handle",
            access_token_hash=OwncastChatIdentity.hash_access_token("bridge-access-token-123"),
        )
        signed_token = signing.dumps(
            {
                "access_token": "bridge-access-token-123",
                "display_name": "",
                "platform_display_name": "Viewer User",
                "next_path": "/embed/chat/readwrite/",
                "session_id": session.id,
                "user_id": self.viewer.id,
                "identity_id": identity.id,
            },
            salt="realtime.owncast-chat-bridge",
            compress=True,
        )

        response = self.client.post(
            reverse("realtime-owncast-chat-bridge"),
            {"token": signed_token, "display_name": "Viewer User"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        identity.refresh_from_db()
        self.assertEqual(identity.owncast_display_name, "Pending Owncast handle")

    def test_owncast_chat_bridge_rejects_invalid_signature(self):
        response = self.client.get(
            reverse("realtime-owncast-chat-bridge"),
            {"token": "invalid-token"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["message"], "Invalid chat bridge request.")
        self.assertIn("invalid or expired", response.data["errors"]["detail"])

    @override_settings(
        OWNCAST_ADMIN_API_BASE_URL="http://owncast:8080",
        OWNCAST_ADMIN_PASSWORD="secret",
    )
    @patch("apps.realtime.services._resolve_owncast_admin_request_context")
    @patch("apps.realtime.services.urlopen")
    def test_sync_owncast_chat_identities_updates_recent_display_names(
        self,
        mock_urlopen,
        mock_admin_context,
    ):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def read(self):
                return json.dumps(
                    {
                        "messages": [
                            {
                                "timestamp": "2026-04-17T13:48:16.458393408Z",
                                "user": {
                                    "id": "51HsJA2DR",
                                    "displayName": "agitated-rush",
                                    "previousNames": ["agitated-rush"],
                                },
                                "body": "<p>hello</p>",
                            },
                            {
                                "timestamp": "2026-04-17T13:49:16.458393408Z",
                                "user": {
                                    "id": "unknown-owncast-user",
                                    "displayName": "unmapped-user",
                                },
                                "body": "<p>not mapped</p>",
                            },
                        ]
                    }
                ).encode("utf-8")

        mock_admin_context.return_value = (
            "http://owncast:8080",
            {"Authorization": "Basic token"},
        )
        mock_urlopen.return_value = FakeResponse()
        identity = OwncastChatIdentity.objects.create(
            session=None,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="51HsJA2DR",
            owncast_display_name="Viewer User",
            access_token_hash=OwncastChatIdentity.hash_access_token("bridge-access-token-123"),
        )

        result = realtime_services.sync_owncast_chat_identities_from_recent_messages(limit=100)

        identity.refresh_from_db()
        self.assertEqual(identity.owncast_display_name, "agitated-rush")
        self.assertEqual(
            result,
            {
                "scanned_users": 2,
                "matched_identities": 1,
                "updated_identities": 1,
            },
        )
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://owncast:8080/api/admin/chat/messages")

    def test_owncast_chat_message_normalization_honors_explicit_visibility(self):
        message = realtime_services._normalize_owncast_chat_message(
            {
                "id": "hidden-message",
                "visible": False,
                "user": {"id": "viewer-1", "displayName": "Viewer One"},
                "body": "hidden content",
            }
        )

        self.assertTrue(message["is_hidden"])
        self.assertFalse(message["visible"])
        self.assertEqual(message["user"]["display_name"], "Viewer One")

    @patch("apps.realtime.services._owncast_admin_get_json")
    @patch("apps.realtime.services._resolve_owncast_admin_request_context")
    def test_owncast_disabled_users_supports_wrapped_response(self, mock_admin_context, mock_admin_get):
        mock_admin_context.return_value = ("http://owncast:8080", {"Authorization": "Basic token"})
        mock_admin_get.return_value = {
            "data": {
                "users": [
                    {"id": "disabled-viewer", "displayName": "Disabled Viewer"},
                ]
            }
        }

        users = realtime_services.fetch_owncast_disabled_chat_users()

        self.assertEqual(users[0]["id"], "disabled-viewer")
        self.assertTrue(users[0]["is_disabled"])

    @patch("apps.realtime.views._build_owncast_chat_moderation_payload")
    @patch("apps.realtime.views.owncast_set_chat_user_enabled")
    def test_broadcast_chat_moderation_bans_user_for_session_manager(
        self,
        mock_set_chat_user_enabled,
        mock_build_payload,
    ):
        mock_set_chat_user_enabled.return_value = {"success": True}
        mock_build_payload.return_value = {
            "identities": [
                {"owncast_user_id": "owncast-viewer-ban", "is_disabled": False},
            ],
            "recent_messages": [],
        }
        session = RealtimeSession.objects.create(
            title="Moderated Broadcast",
            description="Host should be able to ban Owncast chat users.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-viewer-ban",
            owncast_display_name="Viewer User",
            access_token_hash=OwncastChatIdentity.hash_access_token("viewer-token"),
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "ban_user", "owncast_user_id": "owncast-viewer-ban"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        mock_set_chat_user_enabled.assert_called_once_with(
            owncast_user_id="owncast-viewer-ban",
            enabled=False,
        )
        identity.refresh_from_db()
        self.assertIsNotNone(identity.owncast_disabled_at)
        self.assertIsNone(identity.owncast_timeout_until)
        self.assertTrue(response.data["data"]["identities"][0]["is_disabled"])

    @patch("apps.realtime.views._build_owncast_chat_moderation_payload")
    @patch("apps.realtime.views.owncast_set_chat_user_enabled")
    def test_broadcast_chat_moderation_unbans_user_for_session_manager(
        self,
        mock_set_chat_user_enabled,
        mock_build_payload,
    ):
        mock_set_chat_user_enabled.return_value = {"success": True}
        mock_build_payload.return_value = {
            "identities": [
                {"owncast_user_id": "owncast-viewer-unban", "is_disabled": True},
            ],
            "recent_messages": [],
        }
        session = RealtimeSession.objects.create(
            title="Unban Moderated Broadcast",
            description="Host should be able to unban Owncast chat users.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-viewer-unban",
            owncast_display_name="Viewer User",
            access_token_hash=OwncastChatIdentity.hash_access_token("viewer-token"),
            owncast_disabled_at=timezone.now(),
            owncast_timeout_until=timezone.now() + timedelta(minutes=10),
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "unban_user", "owncast_user_id": "owncast-viewer-unban"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        mock_set_chat_user_enabled.assert_called_once_with(
            owncast_user_id="owncast-viewer-unban",
            enabled=True,
        )
        identity.refresh_from_db()
        self.assertIsNone(identity.owncast_disabled_at)
        self.assertIsNone(identity.owncast_timeout_until)
        self.assertFalse(response.data["data"]["identities"][0]["is_disabled"])

    @patch("apps.realtime.views.owncast_set_chat_user_enabled")
    def test_broadcast_chat_moderation_rejects_viewer(self, mock_set_chat_user_enabled):
        session = RealtimeSession.objects.create(
            title="Viewer Cannot Moderate",
            description="Viewers must not be able to moderate Owncast chat.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.viewer.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "ban_user", "owncast_user_id": "owncast-viewer-ban"},
            format="json",
        )

        self.assertEqual(response.status_code, 403)
        mock_set_chat_user_enabled.assert_not_called()

    @patch("apps.realtime.views._build_owncast_chat_moderation_payload")
    @patch("apps.realtime.views.set_owncast_chat_enabled")
    def test_broadcast_chat_moderation_can_disable_and_enable_chat(
        self,
        mock_set_chat_enabled,
        mock_build_payload,
    ):
        mock_set_chat_enabled.return_value = {"success": True}
        mock_build_payload.return_value = {
            "chat_enabled": True,
            "identities": [],
            "recent_messages": [],
        }
        session = RealtimeSession.objects.create(
            title="Toggle Moderated Broadcast",
            description="The host can disable and restore chat without stopping video.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.host.email)
        disable_response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "disable_chat"},
            format="json",
        )

        self.assertEqual(disable_response.status_code, 200)
        self.assertFalse(disable_response.data["data"]["chat_enabled"])
        session.refresh_from_db()
        self.assertFalse(session.chat_enabled)

        enable_response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "enable_chat"},
            format="json",
        )

        self.assertEqual(enable_response.status_code, 200)
        self.assertTrue(enable_response.data["data"]["chat_enabled"])
        session.refresh_from_db()
        self.assertTrue(session.chat_enabled)
        self.assertEqual(
            mock_set_chat_enabled.call_args_list,
            [call(enabled=False), call(enabled=True)],
        )

    @patch("apps.realtime.views._build_owncast_chat_moderation_payload")
    @patch("apps.realtime.views.owncast_set_chat_user_enabled")
    def test_broadcast_chat_moderation_times_out_user(
        self,
        mock_set_chat_user_enabled,
        mock_build_payload,
    ):
        mock_set_chat_user_enabled.return_value = {"success": True}
        mock_build_payload.return_value = {
            "identities": [],
            "recent_messages": [
                {"id": "msg-1", "is_hidden": False, "visible": True, "hidden_at": ""},
                {"id": "msg-2", "is_hidden": False, "visible": True, "hidden_at": ""},
            ],
        }
        session = RealtimeSession.objects.create(
            title="Timeout Broadcast",
            description="Host should be able to temporarily disable Owncast chat users.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )
        identity = OwncastChatIdentity.objects.create(
            session=session,
            user=self.viewer,
            platform_user_id=self.viewer.id,
            platform_email=self.viewer.email,
            platform_full_name=self.viewer.full_name,
            platform_role=self.viewer.role,
            platform_display_name="Viewer User",
            owncast_user_id="owncast-viewer-timeout",
            owncast_display_name="Viewer User",
            access_token_hash=OwncastChatIdentity.hash_access_token("viewer-token"),
        )
        before_request = timezone.now()

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {
                "action": "timeout_user",
                "owncast_user_id": "owncast-viewer-timeout",
                "duration_seconds": 600,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        mock_set_chat_user_enabled.assert_called_once_with(
            owncast_user_id="owncast-viewer-timeout",
            enabled=False,
        )
        identity.refresh_from_db()
        self.assertIsNotNone(identity.owncast_disabled_at)
        self.assertIsNotNone(identity.owncast_timeout_until)
        self.assertGreater(identity.owncast_timeout_until, before_request)

    @patch("apps.realtime.views._build_owncast_chat_moderation_payload")
    @patch("apps.realtime.views.owncast_set_chat_message_visibility")
    def test_broadcast_chat_moderation_hides_message(
        self,
        mock_set_message_visibility,
        mock_build_payload,
    ):
        mock_set_message_visibility.return_value = {"success": True}
        mock_build_payload.return_value = {
            "identities": [],
            "recent_messages": [
                {"id": "msg-1", "is_hidden": False, "visible": True, "hidden_at": ""},
                {"id": "msg-2", "is_hidden": False, "visible": True, "hidden_at": ""},
            ],
        }
        session = RealtimeSession.objects.create(
            title="Message Moderation Broadcast",
            description="Host should be able to hide Owncast chat messages.",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat/readwrite",
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-owncast-chat-moderation", kwargs={"pk": session.id}),
            {"action": "hide_messages", "message_ids": ["msg-1", "msg-2"]},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        mock_set_message_visibility.assert_called_once_with(
            message_ids=["msg-1", "msg-2"],
            visible=False,
        )
        self.assertTrue(response.data["data"]["recent_messages"][0]["is_hidden"])
        self.assertFalse(response.data["data"]["recent_messages"][0]["visible"])

    @override_settings(
        OWNCAST_ADMIN_API_BASE_URL="http://owncast:8080",
        OWNCAST_ADMIN_PASSWORD="secret",
    )
    @patch("apps.realtime.services.fetch_owncast_chat_messages_admin")
    @patch("apps.realtime.services._owncast_admin_post_json")
    def test_owncast_message_visibility_is_verified_after_hide(
        self,
        mock_admin_post,
        mock_fetch_messages,
    ):
        mock_admin_post.return_value = {"success": True, "message": "changed"}
        mock_fetch_messages.return_value = [
            {"id": "msg-1", "visible": False, "is_hidden": True},
            {"id": "msg-2", "visible": False, "is_hidden": True},
        ]

        result = realtime_services.owncast_set_chat_message_visibility(
            message_ids=["msg-1", "msg-1", "msg-2"],
            visible=False,
        )

        self.assertTrue(result["verified"])
        self.assertEqual(result["verifiedMessageIds"], ["msg-1", "msg-2"])
        self.assertEqual(mock_admin_post.call_count, 1)
        self.assertEqual(
            mock_admin_post.call_args.kwargs["payload"],
            {"idArray": ["msg-1", "msg-2"], "visible": False},
        )

    @override_settings(
        OWNCAST_ADMIN_API_BASE_URL="http://owncast:8080",
        OWNCAST_ADMIN_PASSWORD="secret",
    )
    @patch("apps.realtime.services.fetch_owncast_chat_messages_admin")
    @patch("apps.realtime.services._owncast_admin_post_json")
    def test_owncast_message_visibility_rejects_false_success(
        self,
        mock_admin_post,
        mock_fetch_messages,
    ):
        mock_admin_post.return_value = {"success": True, "message": "changed"}
        mock_fetch_messages.return_value = [
            {"id": "msg-1", "visible": True, "is_hidden": False},
        ]

        with self.assertRaisesRegex(
            realtime_services.OwncastAdminError,
            r"did not make message\(s\) msg-1 hidden",
        ):
            realtime_services.owncast_set_chat_message_visibility(
                message_ids=["msg-1"],
                visible=False,
            )

        self.assertEqual(mock_admin_post.call_count, 2)
        self.assertEqual(mock_fetch_messages.call_count, 2)

    @override_settings(
        OWNCAST_ADMIN_API_BASE_URL="http://owncast:8080",
        OWNCAST_ADMIN_PASSWORD="secret",
        OWNCAST_CHAT_REQUIRE_AUTHENTICATION=True,
    )
    @patch("apps.realtime.services._owncast_admin_post_json")
    def test_owncast_chat_sync_respects_require_authentication_setting(self, mock_admin_post):
        mock_admin_post.return_value = {"success": True}

        realtime_services.sync_owncast_chat_settings()

        require_auth_calls = [
            call
            for call in mock_admin_post.call_args_list
            if call.kwargs.get("endpoint_path") == "/api/admin/config/chat/requireauthentication"
        ]
        self.assertTrue(require_auth_calls)
        self.assertEqual(require_auth_calls[0].kwargs["payload"], {"value": True})

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.apply_live_presenter_permission_update")
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    def test_broadcast_presenter_grant_keeps_student_in_viewer_mode(
        self,
        mock_build_token,
        mock_build_meet_url,
        mock_apply_live_presenter_update,
    ):
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"
        mock_apply_live_presenter_update.return_value = {
            "applied": True,
            "connected_matches": 0,
            "updated_identities": [],
            "errors": [],
        }

        session = RealtimeSession.objects.create(
            title="Broadcast Stage Grant Session",
            description="Presenter grants should work for broadcasting too",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            stream_embed_url="https://stream.example.com/embed/video",
            chat_embed_url="https://stream.example.com/embed/chat",
        )

        self.login(self.host.email)
        grant_response = self.client.post(
            reverse(
                "realtime-session-presenter-permission",
                kwargs={"pk": session.id, "permission_action": "grant"},
            ),
            {"user_id": self.viewer.id},
            format="json",
        )
        self.assertEqual(grant_response.status_code, 200)
        self.assertIn(self.viewer.id, grant_response.data["data"]["presenter_user_ids"])

        self.client.post(reverse("auth-logout"))
        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertEqual(join_response.data["data"]["mode"], "broadcast")
        self.assertNotIn("meeting", join_response.data["data"])
        self.assertEqual(
            join_response.data["data"]["broadcast"]["stream_embed_url"],
            "https://stream.example.com/embed/video",
        )

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
    )
    @patch("apps.realtime.views.build_host_publisher_token")
    def test_host_token_endpoint_allows_only_host(self, mock_build_host_token):
        mock_build_host_token.return_value = {"identity": "host-1", "token": "token-1"}
        session = RealtimeSession.objects.create(
            title="Host Token Session",
            description="Host token checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.viewer.email)
        denied = self.client.post(reverse("realtime-session-host-token", kwargs={"pk": session.id}), {}, format="json")
        self.assertEqual(denied.status_code, 403)

        self.client.post(reverse("auth-logout"))
        self.login(self.host.email)
        allowed = self.client.post(reverse("realtime-session-host-token", kwargs={"pk": session.id}), {}, format="json")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.data["data"]["token"], "token-1")

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
    )
    @patch("apps.realtime.views.build_host_publisher_token")
    def test_host_token_uses_low_broadcast_profile_in_low_mode(self, mock_build_host_token):
        mock_build_host_token.return_value = {"identity": "host-1", "token": "token-1"}
        config = RealtimeConfiguration.get_solo()
        config.broadcast_quality_mode = RealtimeConfiguration.BROADCAST_QUALITY_MODE_LOW
        config.save(update_fields=["broadcast_quality_mode", "updated_at"])

        session = RealtimeSession.objects.create(
            title="Low Broadcast Profile Session",
            description="Low profile check",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            max_audience=500,
        )

        self.login(self.host.email)
        response = self.client.post(reverse("realtime-session-host-token", kwargs={"pk": session.id}), {}, format="json")
        self.assertEqual(response.status_code, 200)
        profile = response.data["data"]["broadcast_profile"]
        self.assertEqual(profile["capture_width"], 640)
        self.assertEqual(profile["capture_height"], 360)
        self.assertEqual(profile["fps"], 20)
        self.assertEqual(profile["max_video_bitrate_kbps"], 650)

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
    )
    @patch("apps.realtime.views.build_host_publisher_token")
    def test_host_token_uses_adaptive_broadcast_profile_for_high_audience(self, mock_build_host_token):
        mock_build_host_token.return_value = {"identity": "host-1", "token": "token-1"}
        config = RealtimeConfiguration.get_solo()
        config.broadcast_quality_mode = RealtimeConfiguration.BROADCAST_QUALITY_MODE_ADAPTIVE
        config.save(update_fields=["broadcast_quality_mode", "updated_at"])

        session = RealtimeSession.objects.create(
            title="Adaptive Broadcast Profile Session",
            description="Adaptive profile check",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            max_audience=500,
        )

        self.login(self.host.email)
        response = self.client.post(reverse("realtime-session-host-token", kwargs={"pk": session.id}), {}, format="json")
        self.assertEqual(response.status_code, 200)
        profile = response.data["data"]["broadcast_profile"]
        self.assertEqual(profile["capture_width"], 854)
        self.assertEqual(profile["capture_height"], 480)
        self.assertEqual(profile["fps"], 20)
        self.assertEqual(profile["max_video_bitrate_kbps"], 1100)

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://localhost:1935/live/stream-key",
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
    )
    @patch("apps.realtime.views.start_room_broadcast_egress")
    def test_start_stream_updates_session_status(self, mock_start_egress):
        mock_start_egress.return_value = "EG_test_123"
        session = RealtimeSession.objects.create(
            title="Go Live Session",
            description="Browser live stream session",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-stream-start", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.stream_status, RealtimeSession.STREAM_LIVE)
        self.assertEqual(session.livekit_egress_id, "EG_test_123")

    @patch("apps.realtime.services._twirp_post")
    @patch("apps.realtime.services._list_room_participants")
    def test_start_room_broadcast_egress_uses_participant_egress_even_with_screen_share(
        self,
        mock_list_participants,
        mock_twirp_post,
    ):
        # Track-composite egress was bound to one track SID, so switching
        # camera <-> screen (or the browser's "Stop sharing") ended the stream.
        # Participant egress follows the publisher instead.
        mock_list_participants.return_value = [
            {
                "identity": "host-1-session-77",
                "tracks": [
                    {"sid": "TR_screen_share", "source": "SCREEN_SHARE"},
                    {"sid": "TR_microphone", "source": "MICROPHONE"},
                ],
            }
        ]
        mock_twirp_post.return_value = {"egress_id": "EG_participant"}

        egress_id = realtime_services.start_room_broadcast_egress(
            room_name="screen-share-room",
            rtmp_target_url="rtmp://owncast:1935/live/test-key",
            participant_identity="host-1-session-77",
            session_id=77,
        )

        self.assertEqual(egress_id, "EG_participant")
        self.assertEqual(mock_twirp_post.call_count, 1)
        self.assertEqual(mock_twirp_post.call_args.args[0], "livekit.Egress/StartParticipantEgress")
        self.assertEqual(
            mock_twirp_post.call_args.args[1],
            {
                "room_name": "screen-share-room",
                "identity": "host-1-session-77",
                "stream_outputs": [{"urls": ["rtmp://owncast:1935/live/test-key"]}],
            },
        )

    @patch("apps.realtime.services._twirp_post")
    @patch("apps.realtime.services._list_room_participants")
    def test_start_room_broadcast_egress_falls_back_to_participant_egress_without_screen_share(
        self,
        mock_list_participants,
        mock_twirp_post,
    ):
        mock_list_participants.return_value = [
            {
                "identity": "host-1-session-77",
                "tracks": [
                    {"sid": "TR_camera", "source": "CAMERA"},
                    {"sid": "TR_microphone", "source": "MICROPHONE"},
                ],
            }
        ]
        mock_twirp_post.return_value = {"egress_id": "EG_participant_only"}

        egress_id = realtime_services.start_room_broadcast_egress(
            room_name="camera-room",
            rtmp_target_url="rtmp://owncast:1935/live/test-key",
            participant_identity="host-1-session-77",
        )

        self.assertEqual(egress_id, "EG_participant_only")
        self.assertEqual(mock_twirp_post.call_count, 1)
        self.assertEqual(mock_twirp_post.call_args.args[0], "livekit.Egress/StartParticipantEgress")
        self.assertEqual(
            mock_twirp_post.call_args.args[1],
            {
                "room_name": "camera-room",
                "identity": "host-1-session-77",
                "stream_outputs": [{"urls": ["rtmp://owncast:1935/live/test-key"]}],
            },
        )

    @patch("apps.realtime.services._twirp_post")
    @patch("apps.realtime.services._list_room_participants")
    def test_start_room_broadcast_egress_targets_the_manager_publishing_in_the_room(
        self,
        mock_list_participants,
        mock_twirp_post,
    ):
        # An admin pressing Start Live for the instructor's studio must stream
        # the instructor (the one publishing), not the admin's absent identity.
        mock_list_participants.return_value = [
            {"identity": "user-9-viewer", "tracks": []},
            {"identity": "host-5-session-77", "tracks": [{"sid": "TR_cam", "source": "CAMERA"}]},
        ]
        mock_twirp_post.return_value = {"egress_id": "EG_instructor"}

        egress_id = realtime_services.start_room_broadcast_egress(
            room_name="fallback-room",
            rtmp_target_url="rtmp://owncast:1935/live/test-key",
            participant_identity="host-1-session-77",
            session_id=77,
        )

        self.assertEqual(egress_id, "EG_instructor")
        self.assertEqual(mock_twirp_post.call_count, 1)
        self.assertEqual(mock_twirp_post.call_args.args[0], "livekit.Egress/StartParticipantEgress")
        self.assertEqual(mock_twirp_post.call_args.args[1]["identity"], "host-5-session-77")

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
        OWNCAST_OBS_STREAM_SERVER_URL="rtmp://obs.example.com:1935/live",
    )
    @patch("apps.realtime.views.refresh_obs_session_stream_health")
    @patch("apps.realtime.views.sync_owncast_stream_key")
    @patch("apps.realtime.views.start_room_broadcast_egress")
    def test_start_stream_obs_mode_skips_livekit_egress(self, mock_start_egress, mock_sync_key, mock_refresh_health):
        mock_sync_key.return_value = {"success": True}

        def mark_obs_stream_live(session, **kwargs):
            session.mark_stream_live("")
            return {"stream_status": RealtimeSession.STREAM_LIVE, "online": True, "changed": True}

        mock_refresh_health.side_effect = mark_obs_stream_live
        session = RealtimeSession.objects.create(
            title="OBS Mode Session",
            description="OBS ingest mode stream start",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            stream_service=RealtimeSession.STREAM_SERVICE_OBS,
            obs_stream_key="ObsStreamKey123",
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-stream-start", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.stream_status, RealtimeSession.STREAM_LIVE)
        self.assertEqual(session.livekit_egress_id, "")
        self.assertEqual(session.obs_stream_key, "default-key")
        mock_sync_key.assert_called_once_with("default-key")
        mock_refresh_health.assert_called_once_with(session, force_refresh=True)
        mock_start_egress.assert_not_called()

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
        OWNCAST_OBS_STREAM_SERVER_URL="rtmp://obs.example.com:1935/live",
    )
    @patch("apps.realtime.views.build_host_publisher_token")
    def test_host_token_returns_obs_payload_for_obs_mode(self, mock_build_host_token):
        mock_build_host_token.return_value = {"identity": "host-1", "token": "token-1"}
        session = RealtimeSession.objects.create(
            title="OBS Host Token Session",
            description="OBS host token payload",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            stream_service=RealtimeSession.STREAM_SERVICE_OBS,
            obs_stream_key="ObsTokenKey123",
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
        )

        self.login(self.host.email)
        response = self.client.post(reverse("realtime-session-host-token", kwargs={"pk": session.id}), {}, format="json")
        self.assertEqual(response.status_code, 200)
        payload = response.data["data"]
        self.assertEqual(payload["stream_service"], RealtimeSession.STREAM_SERVICE_OBS)
        self.assertEqual(payload["obs"]["stream_server_url"], "rtmp://obs.example.com:1935/live")
        self.assertEqual(payload["obs"]["stream_key"], "default-key")
        self.assertNotIn("token", payload)
        mock_build_host_token.assert_not_called()

    @override_settings(
        OWNCAST_RTMP_TARGET="rtmp://owncast:1935/live/default-key",
        OWNCAST_OBS_STREAM_SERVER_URL="rtmp://obs.example.com:1935/live",
    )
    @patch("apps.realtime.views.sync_owncast_stream_key")
    def test_rotate_obs_stream_key_endpoint_syncs_fixed_key(self, mock_sync_key):
        mock_sync_key.return_value = {"success": True}
        session = RealtimeSession.objects.create(
            title="Rotate OBS Key Session",
            description="Manual key rotation",
            host=self.host,
            session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE,
            stream_service=RealtimeSession.STREAM_SERVICE_OBS,
            obs_stream_key="RotateMe12345",
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-stream-rotate-key", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["message"], "OBS stream key synced (fixed key mode).")
        session.refresh_from_db()
        self.assertEqual(session.obs_stream_key, "default-key")
        self.assertEqual(session.stream_service, RealtimeSession.STREAM_SERVICE_OBS)
        mock_sync_key.assert_called_once_with("default-key")

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_RECORDING_ENABLED=True,
    )
    @patch("apps.realtime.views.start_room_recording_egress")
    def test_start_recording_creates_recording_entry(self, mock_start_recording):
        mock_start_recording.return_value = {
            "egress_id": "EG_recording_123",
            "output_file_path": "recordings/meeting/session-123.mp4",
            "response": {"egress_id": "EG_recording_123"},
        }
        session = RealtimeSession.objects.create(
            title="Meeting Recording Session",
            description="Recording flow",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-recording-start", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RealtimeSessionRecording.objects.filter(session=session).count(), 1)

        recording = RealtimeSessionRecording.objects.get(session=session)
        self.assertEqual(recording.status, RealtimeSessionRecording.STATUS_RECORDING)
        self.assertEqual(recording.livekit_egress_id, "EG_recording_123")

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_RECORDING_ENABLED=True,
    )
    @patch("apps.realtime.views.stop_room_recording_egress")
    def test_stop_recording_marks_recording_completed(self, mock_stop_recording):
        mock_stop_recording.return_value = {
            "egress_id": "EG_recording_999",
            "file_results": [
                {
                    "filename": "recordings/meeting/session-999.mp4",
                    "location": "https://media.example.com/recordings/meeting/session-999.mp4",
                }
            ],
        }
        session = RealtimeSession.objects.create(
            title="Meeting Recording Stop Session",
            description="Recording stop flow",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=RealtimeSession.TYPE_MEETING,
            started_by=self.host,
            status=RealtimeSessionRecording.STATUS_RECORDING,
            livekit_egress_id="EG_recording_999",
            output_file_path="recordings/meeting/session-999.mp4",
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-recording-stop", kwargs={"pk": session.id}),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        recording.refresh_from_db()
        self.assertEqual(recording.status, RealtimeSessionRecording.STATUS_COMPLETED)
        self.assertEqual(
            recording.output_download_url,
            "https://media.example.com/recordings/meeting/session-999.mp4",
        )

    def test_browser_fallback_upload_creates_completed_recording(self):
        session = RealtimeSession.objects.create(
            title="Browser Fallback Recording Session",
            description="Fallback upload flow",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        fallback_file = SimpleUploadedFile(
            "fallback-recording.webm",
            b"\x1a\x45\xdf\xa3\x9fB\x86\x81\x01",
            content_type="video/webm",
        )

        self.login(self.host.email)
        response = self.client.post(
            reverse("realtime-session-recording-browser-upload", kwargs={"pk": session.id}),
            {"video_file": fallback_file},
        )
        self.assertEqual(response.status_code, 201)
        recording = RealtimeSessionRecording.objects.get(session=session)
        self.assertEqual(recording.status, RealtimeSessionRecording.STATUS_COMPLETED)
        self.assertTrue(bool(recording.video_file))

    def test_recording_download_serves_local_egress_output(self):
        with tempfile.TemporaryDirectory() as recordings_root:
            meeting_dir = os.path.join(recordings_root, "meeting")
            os.makedirs(meeting_dir, exist_ok=True)
            file_name = "local-egress-recording.mp4"
            absolute_file_path = os.path.join(meeting_dir, file_name)
            file_bytes = b"\x00\x00\x00\x18ftypmp42test-recording-data"
            with open(absolute_file_path, "wb") as recording_file:
                recording_file.write(file_bytes)

            session = RealtimeSession.objects.create(
                title="Local Recording Download Session",
                description="Download endpoint should stream egress file",
                host=self.host,
                session_type=RealtimeSession.TYPE_MEETING,
                linked_live_class=self.live_class,
                linked_course=self.meeting_course,
                status=RealtimeSession.STATUS_LIVE,
            )
            recording = RealtimeSessionRecording.objects.create(
                session=session,
                recording_type=RealtimeSession.TYPE_MEETING,
                started_by=self.host,
                status=RealtimeSessionRecording.STATUS_COMPLETED,
                output_file_path=f"recordings/meeting/{file_name}",
            )

            self.login(self.host.email)
            with override_settings(LIVEKIT_RECORDING_LOCAL_OUTPUT_ROOT=recordings_root):
                response = self.client.get(
                    reverse(
                        "realtime-session-recording-download",
                        kwargs={"recording_id": recording.id},
                    )
                )
            self.assertEqual(response.status_code, 200)
            streamed_content = b"".join(response.streaming_content)
            self.assertEqual(streamed_content, file_bytes)

    def test_recording_download_allows_admin_session_authentication(self):
        recording_file = SimpleUploadedFile(
            "admin-session-recording.webm",
            b"\x1a\x45\xdf\xa3session-download-test",
            content_type="video/webm",
        )
        session = RealtimeSession.objects.create(
            title="Admin Session Recording Download",
            description="Admin should preview/download recordings from changelist",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=RealtimeSession.TYPE_MEETING,
            started_by=self.host,
            status=RealtimeSessionRecording.STATUS_COMPLETED,
            video_file=recording_file,
        )

        admin_user = User.objects.create_superuser(
            email="admin-recordings@test.com",
            password="StrongPass@123",
            full_name="Admin Recordings",
        )
        self.client.force_login(admin_user)
        response = self.client.get(
            reverse(
                "realtime-session-recording-download",
                kwargs={"recording_id": recording.id},
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.headers.get("Content-Disposition", "").startswith(
                f'inline; filename="{recording.video_file.name.split("/")[-1]}"'
            )
        )
        # Browser recordings are private media: nginx serves them from the
        # internal location after this access check.
        self.assertEqual(response["X-Accel-Redirect"], f"/_protected_media/{recording.video_file.name}")

    def test_recording_download_resolves_prefixed_absolute_output_path(self):
        with tempfile.TemporaryDirectory() as recordings_root:
            meeting_dir = os.path.join(recordings_root, "meeting")
            os.makedirs(meeting_dir, exist_ok=True)
            file_name = "prefixed-absolute-egress-recording.mp4"
            absolute_file_path = os.path.join(meeting_dir, file_name)
            file_bytes = b"\x00\x00\x00\x18ftypmp42prefixed-absolute-data"
            with open(absolute_file_path, "wb") as recording_file:
                recording_file.write(file_bytes)

            session = RealtimeSession.objects.create(
                title="Prefixed Absolute Recording Session",
                description="Download endpoint should resolve /recordings prefix to local root",
                host=self.host,
                session_type=RealtimeSession.TYPE_MEETING,
                linked_live_class=self.live_class,
                linked_course=self.meeting_course,
                status=RealtimeSession.STATUS_LIVE,
            )
            recording = RealtimeSessionRecording.objects.create(
                session=session,
                recording_type=RealtimeSession.TYPE_MEETING,
                started_by=self.host,
                status=RealtimeSessionRecording.STATUS_COMPLETED,
                output_file_path=f"/recordings/meeting/{file_name}",
            )

            self.login(self.host.email)
            with override_settings(
                LIVEKIT_RECORDING_LOCAL_OUTPUT_ROOT=recordings_root,
                LIVEKIT_RECORDING_FILEPATH_PREFIX="/recordings",
            ):
                response = self.client.get(
                    reverse(
                        "realtime-session-recording-download",
                        kwargs={"recording_id": recording.id},
                    )
                )
            self.assertEqual(response.status_code, 200)
            streamed_content = b"".join(response.streaming_content)
            self.assertEqual(streamed_content, file_bytes)

    def test_recording_download_resolves_host_absolute_output_path_containing_recordings_segment(self):
        with tempfile.TemporaryDirectory() as recordings_root:
            meeting_dir = os.path.join(recordings_root, "meeting")
            os.makedirs(meeting_dir, exist_ok=True)
            file_name = "host-absolute-egress-recording.mp4"
            absolute_file_path = os.path.join(meeting_dir, file_name)
            file_bytes = b"\x00\x00\x00\x18ftypmp42host-absolute-data"
            with open(absolute_file_path, "wb") as recording_file:
                recording_file.write(file_bytes)

            session = RealtimeSession.objects.create(
                title="Host Absolute Recording Session",
                description="Download endpoint should recover recordings segment from host paths",
                host=self.host,
                session_type=RealtimeSession.TYPE_MEETING,
                linked_live_class=self.live_class,
                linked_course=self.meeting_course,
                status=RealtimeSession.STATUS_LIVE,
            )
            recording = RealtimeSessionRecording.objects.create(
                session=session,
                recording_type=RealtimeSession.TYPE_MEETING,
                started_by=self.host,
                status=RealtimeSessionRecording.STATUS_COMPLETED,
                output_file_path=f"/opt/alsyed/StreamX/recordings/meeting/{file_name}",
            )

            self.login(self.host.email)
            with override_settings(
                LIVEKIT_RECORDING_LOCAL_OUTPUT_ROOT=recordings_root,
                LIVEKIT_RECORDING_FILEPATH_PREFIX="/recordings",
            ):
                response = self.client.get(
                    reverse(
                        "realtime-session-recording-download",
                        kwargs={"recording_id": recording.id},
                    )
                )
            self.assertEqual(response.status_code, 200)
            streamed_content = b"".join(response.streaming_content)
            self.assertEqual(streamed_content, file_bytes)

    def test_recording_download_redirects_to_public_output_url_when_local_file_is_missing(self):
        session = RealtimeSession.objects.create(
            title="Remote Recording Download Session",
            description="Redirect to public URL when local asset is unavailable",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=RealtimeSession.TYPE_MEETING,
            started_by=self.host,
            status=RealtimeSessionRecording.STATUS_COMPLETED,
            output_file_path="/recordings/meeting/missing-file.mp4",
            output_download_url="https://media.example.com/recordings/meeting/missing-file.mp4",
        )

        self.login(self.host.email)
        response = self.client.get(
            reverse(
                "realtime-session-recording-download",
                kwargs={"recording_id": recording.id},
            )
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers.get("Location"),
            "https://media.example.com/recordings/meeting/missing-file.mp4",
        )

    def test_recording_delete_removes_db_row_and_local_file(self):
        with tempfile.TemporaryDirectory() as recordings_root:
            meeting_dir = os.path.join(recordings_root, "meeting")
            os.makedirs(meeting_dir, exist_ok=True)
            file_name = "delete-me-recording.mp4"
            absolute_file_path = os.path.join(meeting_dir, file_name)
            with open(absolute_file_path, "wb") as recording_file:
                recording_file.write(b"delete-me")

            session = RealtimeSession.objects.create(
                title="Delete Recording Session",
                description="Delete flow",
                host=self.host,
                session_type=RealtimeSession.TYPE_MEETING,
                linked_live_class=self.live_class,
                linked_course=self.meeting_course,
                status=RealtimeSession.STATUS_LIVE,
            )
            recording = RealtimeSessionRecording.objects.create(
                session=session,
                recording_type=RealtimeSession.TYPE_MEETING,
                started_by=self.host,
                status=RealtimeSessionRecording.STATUS_COMPLETED,
                output_file_path=f"/recordings/meeting/{file_name}",
            )

            self.login(self.host.email)
            with override_settings(
                LIVEKIT_RECORDING_LOCAL_OUTPUT_ROOT=recordings_root,
                LIVEKIT_RECORDING_FILEPATH_PREFIX="/recordings",
            ):
                response = self.client.delete(
                    reverse(
                        "realtime-session-recording-delete",
                        kwargs={"recording_id": recording.id},
                    )
                )

            self.assertEqual(response.status_code, 200)
            self.assertFalse(
                RealtimeSessionRecording.objects.filter(id=recording.id).exists()
            )
            self.assertFalse(os.path.exists(absolute_file_path))

    def test_recording_delete_rejects_active_recording(self):
        session = RealtimeSession.objects.create(
            title="Active Recording Delete Session",
            description="Delete guard",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
        )
        recording = RealtimeSessionRecording.objects.create(
            session=session,
            recording_type=RealtimeSession.TYPE_MEETING,
            started_by=self.host,
            status=RealtimeSessionRecording.STATUS_RECORDING,
            livekit_egress_id="EG_active_test",
        )

        self.login(self.host.email)
        response = self.client.delete(
            reverse(
                "realtime-session-recording-delete",
                kwargs={"recording_id": recording.id},
            )
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(RealtimeSessionRecording.objects.filter(id=recording.id).exists())

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.apply_live_presenter_permission_update")
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_student_receives_stage_access_after_presenter_granted(
        self,
        mock_participant_count,
        mock_build_token,
        mock_build_meet_url,
        mock_apply_live_presenter_update,
    ):
        mock_participant_count.return_value = 1
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"
        mock_apply_live_presenter_update.return_value = {
            "applied": True,
            "connected_matches": 0,
            "updated_identities": [],
            "errors": [],
        }

        session = RealtimeSession.objects.create(
            title="Permission Session",
            description="Presenter control checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )

        self.login(self.viewer.email)
        before_grant = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(before_grant.status_code, 200)
        self.assertFalse(before_grant.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertFalse(before_grant.data["data"]["meeting"]["permissions"]["can_speak"])

        self.client.post(reverse("auth-logout"))
        self.login(self.host.email)
        grant_response = self.client.post(
            reverse(
                "realtime-session-presenter-permission",
                kwargs={"pk": session.id, "permission_action": "grant"},
            ),
            {"user_id": self.viewer.id},
            format="json",
        )
        self.assertEqual(grant_response.status_code, 200)
        self.assertIn(self.viewer.id, grant_response.data["data"]["presenter_user_ids"])

        self.client.post(reverse("auth-logout"))
        self.login(self.viewer.email)
        after_grant = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(after_grant.status_code, 200)
        self.assertTrue(after_grant.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertFalse(after_grant.data["data"]["meeting"]["permissions"]["can_speak"])
        self.assertEqual(mock_build_token.call_count, 2)
        self.assertEqual(
            mock_build_token.call_args_list[0].kwargs["can_publish_sources"],
            None,
        )
        self.assertEqual(
            mock_build_token.call_args_list[1].kwargs["can_publish_sources"],
            ["camera", "screen_share", "screen_share_audio"],
        )

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.apply_live_presenter_permission_update")
    def test_presenter_stage_limit_is_enforced(self, mock_apply_live_presenter_update):
        mock_apply_live_presenter_update.return_value = {
            "applied": True,
            "connected_matches": 0,
            "updated_identities": [],
            "errors": [],
        }
        session = RealtimeSession.objects.create(
            title="Stage Limit Session",
            description="Stage capacity checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )
        self.login(self.host.email)
        stage_users = [
            User.objects.create_user(
                email=f"stage{i}@test.com",
                password="StrongPass@123",
                full_name=f"Stage User {i}",
                role=User.ROLE_STUDENT,
            )
            for i in range(1, 7)
        ]
        for stage_user in stage_users[:5]:
            response = self.client.post(
                reverse(
                    "realtime-session-presenter-permission",
                    kwargs={"pk": session.id, "permission_action": "grant"},
                ),
                {"user_id": stage_user.id},
                format="json",
            )
            self.assertEqual(response.status_code, 200)
        overflow_response = self.client.post(
            reverse(
                "realtime-session-presenter-permission",
                kwargs={"pk": session.id, "permission_action": "grant"},
            ),
            {"user_id": stage_users[5].id},
            format="json",
        )
        self.assertEqual(overflow_response.status_code, 400)
        self.assertIn("Stage is full", str(overflow_response.data.get("errors")))

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.apply_live_speaker_permission_update")
    @patch("apps.realtime.views.build_meet_embed_url")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_student_joins_meeting_with_microphone_only_after_speaker_granted(
        self,
        mock_participant_count,
        mock_build_token,
        mock_build_meet_url,
        mock_apply_live_speaker_update,
    ):
        mock_participant_count.return_value = 1
        mock_build_token.return_value = "lk.token"
        mock_build_meet_url.return_value = "https://meet.livekit.io/?token=lk.token"
        mock_apply_live_speaker_update.return_value = {
            "applied": True,
            "connected_matches": 0,
            "updated_identities": [],
            "errors": [],
        }

        session = RealtimeSession.objects.create(
            title="Speaker Permission Session",
            description="Speaker control checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )

        self.login(self.host.email)
        grant_response = self.client.post(
            reverse(
                "realtime-session-speaker-permission",
                kwargs={"pk": session.id, "permission_action": "grant"},
            ),
            {"user_id": self.viewer.id},
            format="json",
        )
        self.assertEqual(grant_response.status_code, 200)
        self.assertIn(self.viewer.id, grant_response.data["data"]["speaker_user_ids"])
        self.assertNotIn(self.viewer.id, grant_response.data["data"]["presenter_user_ids"])

        self.client.post(reverse("auth-logout"))
        self.login(self.viewer.email)
        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Viewer User"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertFalse(join_response.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_speak"])
        self.assertEqual(mock_build_token.call_count, 1)
        self.assertTrue(mock_build_token.call_args.kwargs["can_publish"])
        self.assertEqual(mock_build_token.call_args.kwargs["can_publish_sources"], ["microphone"])

    @override_settings(
        LIVEKIT_URL="ws://livekit.test",
        LIVEKIT_API_KEY="devkey",
        LIVEKIT_API_SECRET="secret",
        LIVEKIT_MEET_URL="https://meet.livekit.io",
    )
    @patch("apps.realtime.views.apply_live_speaker_permission_update")
    @patch("apps.realtime.views.build_participant_token")
    @patch("apps.realtime.views.get_room_participant_count")
    def test_assigned_instructor_can_join_and_manage_permissions_without_being_host(
        self,
        mock_participant_count,
        mock_build_token,
        mock_apply_live_speaker_update,
    ):
        mock_participant_count.return_value = 1
        mock_build_token.return_value = "lk.token"
        mock_apply_live_speaker_update.return_value = {
            "applied": True,
            "connected_matches": 0,
            "updated_identities": [],
            "errors": [],
        }

        admin_host = User.objects.create_user(
            email="adminhost@test.com",
            password="StrongPass@123",
            full_name="Admin Host",
            role=User.ROLE_INSTRUCTOR,
            is_staff=True,
        )
        session = RealtimeSession.objects.create(
            title="Instructor Managed Session",
            description="Assigned instructor can moderate",
            host=admin_host,
            session_type=RealtimeSession.TYPE_MEETING,
            linked_live_class=self.live_class,
            linked_course=self.meeting_course,
            status=RealtimeSession.STATUS_LIVE,
            meeting_capacity=300,
            max_audience=500,
        )

        self.login(self.host.email)
        detail_response = self.client.get(reverse("realtime-session-detail", kwargs={"pk": session.id}))
        self.assertEqual(detail_response.status_code, 200)
        self.assertTrue(detail_response.data["data"]["can_manage"])

        join_response = self.client.post(
            reverse("realtime-session-join", kwargs={"pk": session.id}),
            {"display_name": "Assigned Instructor"},
            format="json",
        )
        self.assertEqual(join_response.status_code, 200)
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_present"])
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_speak"])
        self.assertTrue(join_response.data["data"]["meeting"]["permissions"]["can_manage_participants"])

        grant_response = self.client.post(
            reverse(
                "realtime-session-speaker-permission",
                kwargs={"pk": session.id, "permission_action": "grant"},
            ),
            {"user_id": self.viewer.id},
            format="json",
        )
        self.assertEqual(grant_response.status_code, 200)
        self.assertIn(self.viewer.id, grant_response.data["data"]["speaker_user_ids"])

    @override_settings(FRONTEND_PUBLIC_ORIGIN="https://academy.example.com")
    def test_session_join_url_prefers_frontend_public_origin(self):
        session = RealtimeSession.objects.create(
            title="Public Origin Session",
            description="URL generation checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            status=RealtimeSession.STATUS_LIVE,
        )
        self.login(self.host.email)
        response = self.client.get(
            reverse("realtime-session-list-create"),
            {"status": "all"},
            HTTP_HOST="localhost:8000",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"])
        self.assertEqual(
            response.data["data"][0]["join_url"],
            f"https://academy.example.com/join-live?session={session.id}",
        )

    @override_settings(
        FRONTEND_PUBLIC_ORIGIN="https://alsyedinitiative.com",
        CORS_ALLOWED_ORIGINS=["https://alsyedinitiative.com", "https://app.owlcognito.example"],
        CSRF_TRUSTED_ORIGINS=["https://alsyedinitiative.com", "https://app.owlcognito.example"],
    )
    def test_session_join_url_uses_the_trusted_frontend_host(self):
        request = RequestFactory().get(
            "/api/realtime/sessions/",
            HTTP_HOST="app.owlcognito.example",
            HTTP_ORIGIN="https://app.owlcognito.example",
        )
        self.assertEqual(
            realtime_services.build_session_join_url(42, request=request),
            "https://app.owlcognito.example/join-live?session=42",
        )

    @override_settings(
        FRONTEND_URL="http://localhost:5173",
        LIVEKIT_PUBLIC_URL="ws://203.0.113.20:7880",
    )
    def test_session_join_url_uses_livekit_host_when_frontend_url_is_localhost(self):
        session = RealtimeSession.objects.create(
            title="LiveKit Host Fallback Session",
            description="Fallback URL generation checks",
            host=self.host,
            session_type=RealtimeSession.TYPE_MEETING,
            status=RealtimeSession.STATUS_LIVE,
        )
        self.login(self.host.email)
        response = self.client.get(reverse("realtime-session-list-create"), {"status": "all"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"])
        self.assertEqual(
            response.data["data"][0]["join_url"],
            f"http://203.0.113.20:5173/join-live?session={session.id}",
        )



