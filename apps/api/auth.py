"""Org-scoped Bearer API key authentication for DMR controllers."""

from typing import TYPE_CHECKING, Self

from django.utils import timezone
from dmr.exceptions import NotAuthenticatedError
from dmr.metadata import EndpointMetadata
from dmr.openapi.objects import Reference, SecurityRequirement, SecurityScheme
from dmr.security.base import SyncAuth
from typing_extensions import override

from apps.orgs import rbac
from apps.orgs.models import OrgApiKey

if TYPE_CHECKING:
    from dmr.controller import Controller
    from dmr.endpoint import Endpoint
    from dmr.serializer import BaseSerializer


class OrgApiKeySyncAuth(SyncAuth):
    """Authenticate external/CLI callers via `Authorization: Bearer dsk_...`.

    Leaves `request.user` unchanged (AnonymousUser for unauthenticated callers);
    controllers using this auth must authorize via `rbac.check_access()` or
    `rbac.current_session()`, never `request.user`.
    """

    __slots__ = ("security_scheme_name",)

    def __init__(self, *, security_scheme_name: str = "org_bearer") -> None:
        self.security_scheme_name = security_scheme_name

    @property
    @override
    def www_authenticate_challenge(self) -> str:
        return 'Bearer realm="api"'

    @override
    def security_schemes(
        self,
        metadata: EndpointMetadata,
        controller_cls: type["Controller[BaseSerializer]"],
    ) -> dict[str, SecurityScheme | Reference]:
        return {
            self.security_scheme_name: SecurityScheme(
                type="http",
                scheme="bearer",
                description="Organization-scoped Bearer API key (dsk_...)",
            )
        }

    @override
    def security_requirements(
        self,
        metadata: EndpointMetadata,
        controller_cls: type["Controller[BaseSerializer]"],
    ) -> list[SecurityRequirement]:
        return [{self.security_scheme_name: []}]

    @override
    def __call__(
        self,
        endpoint: "Endpoint",
        controller: "Controller[BaseSerializer]",
    ) -> Self | None:
        header = controller.request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None

        api_key = OrgApiKey.authenticate(token.strip())
        if api_key is None:
            raise NotAuthenticatedError("Invalid or expired API key.")

        rbac.activate_api_key(controller.request, api_key)
        now = timezone.now()
        if api_key.last_used_at is None or (now - api_key.last_used_at).total_seconds() > 60:
            OrgApiKey.objects.filter(pk=api_key.pk).update(last_used_at=now)
        return self
