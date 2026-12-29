"""Tests for OrgApiKey lifecycle, OrgApiKeySyncAuth, and org UI."""

from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from dmr.exceptions import NotAuthenticatedError

from apps.api.auth import OrgApiKeySyncAuth
from apps.orgs import rbac
from apps.orgs.models import ADMIN, MEMBER, OWNER, Membership, OrgApiKey, Organization, Role
from apps.users.models import User


class OrgApiKeyModelAndAuthTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="auth-owner@example.com", username="authowner", password="pw"
        )
        self.org = Organization.create_with_owner("Auth Org", self.owner).organization
        self.other_org = Organization.create_with_owner(
            "Other Org", self.owner
        ).organization
        self.member_role = Role.objects.get(name=MEMBER)
        self.admin_role = Role.objects.get(name=ADMIN)
        self.rf = RequestFactory()

    def test_issue_authenticate_expiry_and_revoke(self):
        key, raw = OrgApiKey.issue(
            organization=self.org, role=self.member_role, name="CLI"
        )
        assert raw.startswith("dsk_")
        assert key.prefix == raw[:12]
        assert OrgApiKey.authenticate(raw) == key
        assert OrgApiKey.authenticate("sk_wrong") is None
        assert OrgApiKey.authenticate("dsk_wrong") is None

        key.expires_at = timezone.now() - timedelta(minutes=1)
        key.save(update_fields=["expires_at"])
        assert OrgApiKey.authenticate(raw) is None

        key.expires_at = timezone.now() + timedelta(days=1)
        key.save(update_fields=["expires_at"])
        assert OrgApiKey.authenticate(raw) == key

        key.revoke()
        assert key.revoked_at is not None
        assert OrgApiKey.authenticate(raw) is None

    def test_sync_auth_activates_org_scoped_rbac(self):
        key, raw = OrgApiKey.issue(
            organization=self.org, role=self.admin_role, name="Agent"
        )
        auth = OrgApiKeySyncAuth()

        # Missing Authorization returns None (allows fallback auth).
        req_none = self.rf.get("/api/v1/test/")
        assert auth(None, SimpleNamespace(request=req_none)) is None

        # Invalid Bearer raises NotAuthenticatedError.
        req_bad = self.rf.get("/api/v1/test/", HTTP_AUTHORIZATION="Bearer dsk_bad")
        with self.assertRaises(NotAuthenticatedError):
            auth(None, SimpleNamespace(request=req_bad))

        # Case-insensitive Bearer activates RBAC session scoped to org.
        req_ok = self.rf.get("/api/v1/test/", HTTP_AUTHORIZATION=f"bearer {raw}")
        req_ok.user = AnonymousUser()
        result = auth(None, SimpleNamespace(request=req_ok))
        assert result is auth
        assert req_ok.user.is_anonymous
        assert rbac.check_access(req_ok, "orgs.manage_members", self.org)
        assert not rbac.check_access(req_ok, "orgs.delete_organization", self.org)
        assert not rbac.check_access(req_ok, "orgs.manage_members", self.other_org)

        key.refresh_from_db()
        assert key.last_used_at is not None

        with self.assertRaises(rbac.RBACError):
            rbac.add_active_role(req_ok, self.member_role)
        with self.assertRaises(rbac.RBACError):
            rbac.drop_active_role(req_ok, self.admin_role)


class OrgApiKeyUITests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@example.com", username="owner", password="pw"
        )
        self.admin = User.objects.create_user(
            email="admin@example.com", username="admin", password="pw"
        )
        self.member = User.objects.create_user(
            email="member@example.com", username="member", password="pw"
        )
        self.outsider = User.objects.create_user(
            email="outsider@example.com", username="outsider", password="pw"
        )
        self.org = Organization.create_with_owner("Key Org", self.owner).organization

        self.owner_role = Role.objects.get(name=OWNER)
        self.admin_role = Role.objects.get(name=ADMIN)
        self.member_role = Role.objects.get(name=MEMBER)

        admin_m = Membership.objects.create(organization=self.org, user=self.admin)
        rbac.assign_user(admin_m, self.admin_role)
        member_m = Membership.objects.create(organization=self.org, user=self.member)
        rbac.assign_user(member_m, self.member_role)

    def test_owner_issues_sees_once_and_revokes(self):
        self.client.force_login(self.owner)
        issue_url = reverse("org_api_key_issue", args=[self.org.pk])
        res = self.client.post(
            issue_url,
            {"name": "Deploy CLI", "role": str(self.member_role.pk), "expires_in": "90"},
            follow=True,
        )
        assert res.status_code == 200
        assert res.headers.get("Cache-Control") == "no-store"
        key = OrgApiKey.objects.get(organization=self.org, name="Deploy CLI")
        assert key.expires_at is not None
        raw = res.context["new_api_key"]["token"]
        assert raw.startswith("dsk_")
        assert raw.encode() in res.content

        # Second load never reveals raw token again.
        res2 = self.client.get(reverse("org_detail", args=[self.org.pk]))
        assert raw.encode() not in res2.content
        assert key.prefix.encode() in res2.content

        # Stale new_api_key in session (>120s) is discarded without rendering.
        session = self.client.session
        session["new_api_key"] = {
            "org_id": str(self.org.pk),
            "name": "Stale",
            "token": "dsk_stale_token",
            "issued_at": 0,
        }
        session.save()
        res3 = self.client.get(reverse("org_detail", args=[self.org.pk]))
        assert b"dsk_stale_token" not in res3.content

        # Owner revokes key.
        rev_res = self.client.post(
            reverse("org_api_key_revoke", args=[self.org.pk, key.pk]),
            follow=True,
        )
        assert rev_res.status_code == 200
        assert b"Revoked" in rev_res.content
        assert OrgApiKey.authenticate(raw) is None

    def test_delegated_rbac_for_admin_member_and_outsider(self):
        owner_key, _ = OrgApiKey.issue(
            organization=self.org, role=self.owner_role, name="Root Key"
        )
        admin_key, _ = OrgApiKey.issue(
            organization=self.org, role=self.admin_role, name="Admin Key"
        )

        # Admin can issue member key, cannot issue owner key, cannot revoke owner key.
        self.client.force_login(self.admin)
        assert (
            self.client.post(
                reverse("org_api_key_issue", args=[self.org.pk]),
                {"name": "Bot", "role": str(self.member_role.pk)},
            ).status_code
            == 302
        )
        assert OrgApiKey.objects.filter(organization=self.org, name="Bot").exists()

        self.client.post(
            reverse("org_api_key_issue", args=[self.org.pk]),
            {"name": "Escalated", "role": str(self.owner_role.pk)},
        )
        assert not OrgApiKey.objects.filter(organization=self.org, name="Escalated").exists()

        assert (
            self.client.post(
                reverse("org_api_key_revoke", args=[self.org.pk, owner_key.pk])
            ).status_code
            == 403
        )
        assert (
            self.client.post(
                reverse("org_api_key_revoke", args=[self.org.pk, admin_key.pk])
            ).status_code
            == 302
        )

        # Member sees no API keys card and gets 403 on issue/revoke.
        self.client.force_login(self.member)
        detail = self.client.get(reverse("org_detail", args=[self.org.pk]))
        assert b"Issue API key" not in detail.content
        assert (
            self.client.post(
                reverse("org_api_key_issue", args=[self.org.pk]),
                {"name": "X", "role": str(self.member_role.pk)},
            ).status_code
            == 403
        )
        assert (
            self.client.post(
                reverse("org_api_key_revoke", args=[self.org.pk, owner_key.pk])
            ).status_code
            == 403
        )

        # Outsider gets 404.
        self.client.force_login(self.outsider)
        assert (
            self.client.post(
                reverse("org_api_key_issue", args=[self.org.pk]),
                {"name": "X", "role": str(self.member_role.pk)},
            ).status_code
            == 404
        )
