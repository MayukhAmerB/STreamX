"""Live class playback reports: stored for admins, live list, CSV and summary."""

from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.courses.models import Course, Enrollment, LiveClass
from apps.realtime.models import PlaybackIssueReport, RealtimeSession
from apps.realtime.views import browser_and_device
from apps.users.models import User

VIVO = "Mozilla/5.0 (Linux; Android 15; V2321) AppleWebKit/537.36 Chrome/123.0 Mobile Safari/537.36 VivoBrowser/15.1.0.3"


class PlaybackReportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(email="pb-admin@example.com", password="StrongPass@123")
        self.host = User.objects.create_user(email="pb-host@example.com", password="StrongPass@123", role=User.ROLE_INSTRUCTOR)
        self.student = User.objects.create_user(email="pb-student@example.com", password="StrongPass@123")
        course = Course.objects.create(title="Batch", description="d", price=Decimal("0"), instructor=self.host, is_published=True)
        live = LiveClass.objects.create(title="Batch live", description="d", month_number=1, is_active=True, linked_course=course)
        Enrollment.objects.create(user=self.student, course=course, payment_status=Enrollment.STATUS_PAID)
        self.session = RealtimeSession.objects.create(
            title="OSINT Batch IV · Sunday", host=self.host, session_type=RealtimeSession.TYPE_BROADCASTING,
            status=RealtimeSession.STATUS_LIVE, linked_course=course, linked_live_class=live,
        )
        self.url = reverse("realtime-session-broadcast-playback-issue", args=[self.session.pk])

    def report(self, **payload):
        self.client.force_authenticate(self.student)
        body = {"reason": "media", "hls_error_type": "mediaError", **payload}
        return self.client.post(self.url, body, format="json", HTTP_USER_AGENT=VIVO)

    def test_report_is_stored_with_error_details_quality_and_browser(self):
        response = self.report(hls_error_details="bufferStalledError", quality="480p", retry_attempt=2)
        self.assertEqual(response.status_code, 204)
        row = PlaybackIssueReport.objects.get()
        self.assertEqual(
            (row.session_ref_id, row.user_id, row.reason, row.hls_error_details, row.quality, row.browser, row.device),
            (self.session.pk, self.student.pk, "media", "bufferStalledError", "480p", "Vivo Browser", "Android"),
        )

    def test_bad_detail_values_are_refused(self):
        self.assertEqual(self.report(hls_error_details="<script>").status_code, 400)
        self.assertFalse(PlaybackIssueReport.objects.exists())

    def test_one_device_cannot_flood_the_table(self):
        PlaybackIssueReport.objects.bulk_create(
            [PlaybackIssueReport(session=self.session, session_ref_id=self.session.pk, user=self.student, reason="media") for _ in range(500)]
        )
        self.assertEqual(self.report().status_code, 204)
        self.assertEqual(PlaybackIssueReport.objects.count(), 500)

    def test_admin_live_list_csv_and_summary(self):
        self.report(hls_error_details="playbackFrozen13s", quality="360p")
        self.client.force_login(self.admin)
        changelist = self.client.get(reverse("admin:realtime_playbackissuereport_changelist") + "?live=1")
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, 'http-equiv="refresh"')
        self.assertContains(changelist, "Download CSV")
        csv = self.client.get(reverse("admin:realtime_playbackissuereport_export"))
        self.assertEqual(csv.status_code, 200)
        self.assertEqual(csv["Content-Type"], "text/csv; charset=utf-8")
        body = csv.content.decode()
        self.assertIn("playbackFrozen13s", body)
        self.assertNotIn("pb-student@example.com", body)  # handles only, never emails
        summary = self.client.get(reverse("admin:realtime_playbackissuereport_summary"))
        self.assertEqual(summary.status_code, 200)
        self.assertContains(summary, "playbackFrozen13s")
        self.assertContains(summary, "Vivo Browser")

    def test_students_cannot_open_the_admin_report(self):
        self.client.force_login(self.student)
        self.assertNotEqual(self.client.get(reverse("admin:realtime_playbackissuereport_export")).status_code, 200)

    def test_browser_and_device_names(self):
        self.assertEqual(browser_and_device(VIVO), ("Vivo Browser", "Android"))
        self.assertEqual(browser_and_device("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0 Safari/537.36"), ("Chrome", "Windows"))
        self.assertEqual(browser_and_device("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) Version/27 Safari/604.1"), ("Safari", "iPhone/iPad"))
