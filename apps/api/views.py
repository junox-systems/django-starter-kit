# apps/api/views.py

from http import HTTPStatus

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.paginator import Paginator
from dmr import Body, Controller
from dmr.components import Path, Query
from dmr.errors import ErrorModel
from dmr.metadata import ResponseSpec
from dmr.plugins.msgspec import MsgspecSerializer
from dmr.response import APIError
from dmr.security.django_session import DjangoSessionSyncAuth

from apps.context_library.models import ContextLibrary, ContextSource
from apps.context_library.services import (
    SourceValidationError,
    add_file_source,
    add_text_source,
    create_library,
    delete_library,
    delete_source,
    list_libraries,
    list_sources,
    retrieve,
    retry_source,
)
from apps.dashboard.panels import activity_payload
from apps.orgs import rbac
from apps.users.models import User

from .auth import OrgApiKeySyncAuth
from .schemas.context_library import (
    ChunkPageSchema,
    ChunkQueryParams,
    ChunkSchema,
    LibraryCreateBody,
    LibraryPathParams,
    LibraryQueryParams,
    LibrarySchema,
    RetrieveBody,
    RetrieveResultSchema,
    SourcePathParams,
    SourceQueryParams,
    SourceSchema,
    StatusSchema,
    TextSourceCreateBody,
)
from .schemas.dashboard import ActivityEntrySchema
from .schemas.user import UserPathParams, UserSchema


class UserListController(Controller[MsgspecSerializer]):
    """List all users. Staff only — it exposes every user's email."""

    auth = [DjangoSessionSyncAuth()]
    responses = [ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN)]

    def get(self) -> list[UserSchema]:
        if not self.request.user.is_staff:
            raise APIError(
                self.format_error("Forbidden"),
                status_code=HTTPStatus.FORBIDDEN,
            )
        users = User.objects.all()
        return [
            UserSchema(
                id=u.id,
                username=u.username,
                email=u.email,
                first_name=u.first_name,
                last_name=u.last_name,
            )
            for u in users
        ]


class UserDetailController(Controller[MsgspecSerializer]):
    """Retrieve a single user by ID. Own record only, unless staff."""

    auth = [DjangoSessionSyncAuth()]
    responses = [ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND)]

    def get(self, parsed_path: Path[UserPathParams]) -> UserSchema:
        user_id = parsed_path.user_id
        try:
            # 404, not 403, for someone else's ID: don't confirm it exists.
            if user_id != self.request.user.id and not self.request.user.is_staff:
                raise User.DoesNotExist
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            raise APIError(
                self.format_error("User not found"),
                status_code=HTTPStatus.NOT_FOUND,
            )
        return UserSchema(
            id=user.id,
            username=user.username,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
        )


class DashboardActivityController(Controller[MsgspecSerializer]):
    """Refresh the dashboard activity feed for the current user."""

    auth = [DjangoSessionSyncAuth()]

    def get(self) -> list[ActivityEntrySchema]:
        payload = activity_payload(self.request.user)
        return [ActivityEntrySchema(**entry) for entry in payload["entries"]]


CONTEXT_AUTH = [OrgApiKeySyncAuth(), DjangoSessionSyncAuth()]


def _organization(controller):
    session = rbac.current_session(controller.request)
    return session.organization if session else None


def _require_org_perm(controller, perm: str, obj=None):
    org = _organization(controller)
    target = org if obj is None else obj
    if org is None or target is None or not rbac.check_access(controller.request, perm, target):
        raise APIError(
            controller.format_error("Forbidden"),
            status_code=HTTPStatus.FORBIDDEN,
        )
    return org


def _get_library(
    controller,
    library_id,
    *,
    perm: str = "orgs.view_organization",
    annotated: bool = False,
) -> ContextLibrary:
    org = _require_org_perm(controller, perm)
    qs = list_libraries(org) if annotated else ContextLibrary.objects.for_org(org)
    library = qs.filter(pk=library_id).first()
    if library is None:
        raise APIError(
            controller.format_error("Library not found"),
            status_code=HTTPStatus.NOT_FOUND,
        )
    return library


def _get_source(controller, library_id, source_id, *, perm: str = "orgs.view_organization") -> ContextSource:
    library = _get_library(controller, library_id, perm=perm)
    source = ContextSource.objects.filter(pk=source_id, library=library).first()
    if source is None:
        raise APIError(
            controller.format_error("Source not found"),
            status_code=HTTPStatus.NOT_FOUND,
        )
    return source


def _library_schema(lib: ContextLibrary) -> LibrarySchema:
    source_count = getattr(lib, "source_count", None)
    if source_count is None:
        source_count = lib.sources.count()
    return LibrarySchema(
        id=lib.pk,
        name=lib.name,
        tags=list(lib.tags or ()),
        description=lib.description,
        source_count=source_count,
        chunk_count=getattr(lib, "chunk_count", 0),
        created_at=lib.created_at.isoformat(),
        updated_at=lib.updated_at.isoformat(),
    )


def _source_schema(src: ContextSource) -> SourceSchema:
    return SourceSchema(
        id=src.pk,
        library_id=src.library_id,
        title=src.title,
        tags=list(src.tags or ()),
        status=src.status,
        chunk_count=src.chunk_count,
        attempts=src.attempts,
        error_message=src.error_message,
        last_indexed_at=src.last_indexed_at.isoformat() if src.last_indexed_at else None,
        created_at=src.created_at.isoformat(),
    )


def _chunk_schema(chunk) -> ChunkSchema:
    return ChunkSchema(
        id=chunk.pk,
        source_id=chunk.source_id,
        chunk_index=chunk.chunk_index,
        heading=chunk.heading,
        content=chunk.content,
        char_count=chunk.char_count,
        signal_score=chunk.signal_score,
    )


class ContextLibraryListController(Controller[MsgspecSerializer]):
    """List or create ContextLibraries for the caller's organization."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(LibrarySchema, status_code=HTTPStatus.CREATED),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.UNPROCESSABLE_ENTITY),
    ]

    def get(self, parsed_query: Query[LibraryQueryParams]) -> list[LibrarySchema]:
        org = _require_org_perm(self, "orgs.view_organization")
        return [_library_schema(lib) for lib in list_libraries(org, tag=parsed_query.tag)]

    def post(self, parsed_body: Body[LibraryCreateBody]) -> LibrarySchema:
        org = _require_org_perm(self, "orgs.change_organization")
        try:
            lib = create_library(
                org,
                name=parsed_body.name,
                tags=parsed_body.tags,
                description=parsed_body.description,
            )
        except DjangoValidationError as exc:
            raise APIError(
                self.format_error(str(exc)),
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            )
        return self.to_response(_library_schema(lib), status_code=HTTPStatus.CREATED)


class ContextLibraryDetailController(Controller[MsgspecSerializer]):
    """Retrieve or delete a single ContextLibrary."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
    ]

    def get(self, parsed_path: Path[LibraryPathParams]) -> LibrarySchema:
        return _library_schema(_get_library(self, parsed_path.library_id, annotated=True))

    def delete(self, parsed_path: Path[LibraryPathParams]) -> StatusSchema:
        lib = _get_library(self, parsed_path.library_id, perm="orgs.delete_organization")
        delete_library(lib)
        return StatusSchema(status="deleted")


class ContextSourceListController(Controller[MsgspecSerializer]):
    """List sources or create a text/markdown source in a ContextLibrary."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(SourceSchema, status_code=HTTPStatus.CREATED),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.BAD_REQUEST),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.UNPROCESSABLE_ENTITY),
    ]

    def get(
        self,
        parsed_path: Path[LibraryPathParams],
        parsed_query: Query[SourceQueryParams],
    ) -> list[SourceSchema]:
        lib = _get_library(self, parsed_path.library_id)
        return [_source_schema(s) for s in list_sources(lib, tag=parsed_query.tag)]

    def post(
        self,
        parsed_path: Path[LibraryPathParams],
        parsed_body: Body[TextSourceCreateBody],
    ) -> SourceSchema:
        lib = _get_library(self, parsed_path.library_id, perm="orgs.change_organization")
        try:
            src = add_text_source(
                lib,
                title=parsed_body.title,
                body=parsed_body.body,
                tags=parsed_body.tags,
            )
        except SourceValidationError as exc:
            raise APIError(self.format_error(str(exc)), status_code=HTTPStatus.BAD_REQUEST)
        return self.to_response(_source_schema(src), status_code=HTTPStatus.CREATED)


class ContextSourceUploadController(Controller[MsgspecSerializer]):
    """Multipart file upload into a ContextLibrary."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(SourceSchema, status_code=HTTPStatus.CREATED),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.BAD_REQUEST),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
    ]

    def post(self, parsed_path: Path[LibraryPathParams]) -> SourceSchema:
        lib = _get_library(self, parsed_path.library_id, perm="orgs.change_organization")
        try:
            src = add_file_source(
                lib,
                self.request.FILES.get("file"),
                tags=self.request.POST.get("tags", ""),
            )
        except SourceValidationError as exc:
            raise APIError(self.format_error(str(exc)), status_code=HTTPStatus.BAD_REQUEST)
        return self.to_response(_source_schema(src), status_code=HTTPStatus.CREATED)


class ContextSourceDetailController(Controller[MsgspecSerializer]):
    """Retrieve or delete a ContextSource."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
    ]

    def get(self, parsed_path: Path[SourcePathParams]) -> SourceSchema:
        return _source_schema(
            _get_source(self, parsed_path.library_id, parsed_path.source_id)
        )

    def delete(self, parsed_path: Path[SourcePathParams]) -> StatusSchema:
        src = _get_source(
            self,
            parsed_path.library_id,
            parsed_path.source_id,
            perm="orgs.change_organization",
        )
        delete_source(src)
        return StatusSchema(status="deleted")


class ContextSourceRetryController(Controller[MsgspecSerializer]):
    """Re-queue a non-processing ContextSource for ingestion."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(SourceSchema, status_code=HTTPStatus.OK),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.CONFLICT),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
    ]

    def post(self, parsed_path: Path[SourcePathParams]) -> SourceSchema:
        src = _get_source(
            self,
            parsed_path.library_id,
            parsed_path.source_id,
            perm="orgs.change_organization",
        )
        if not retry_source(src):
            raise APIError(
                self.format_error("Source is already processing"),
                status_code=HTTPStatus.CONFLICT,
            )
        return self.to_response(_source_schema(src), status_code=HTTPStatus.OK)


class ContextChunkListController(Controller[MsgspecSerializer]):
    """List paginated chunks for a ContextSource."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.NOT_FOUND),
    ]

    def get(
        self,
        parsed_path: Path[SourcePathParams],
        parsed_query: Query[ChunkQueryParams],
    ) -> ChunkPageSchema:
        src = _get_source(self, parsed_path.library_id, parsed_path.source_id)
        page_size = max(1, min(100, parsed_query.page_size))
        paginator = Paginator(src.chunks.all(), page_size)
        page_obj = paginator.get_page(parsed_query.page)
        return ChunkPageSchema(
            total=paginator.count,
            page=page_obj.number,
            page_size=page_size,
            items=[_chunk_schema(c) for c in page_obj],
        )


class ContextRetrieveController(Controller[MsgspecSerializer]):
    """Query ParadeDB BM25 retrieval for an organization's ContextPack."""

    auth = CONTEXT_AUTH
    responses = [
        ResponseSpec(RetrieveResultSchema, status_code=HTTPStatus.OK),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.FORBIDDEN),
        ResponseSpec(ErrorModel, status_code=HTTPStatus.UNPROCESSABLE_ENTITY),
    ]

    def post(self, parsed_body: Body[RetrieveBody]) -> RetrieveResultSchema:
        org = _require_org_perm(self, "orgs.view_organization")
        if not parsed_body.query.strip():
            raise APIError(
                self.format_error("Query must not be empty"),
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            )
        if parsed_body.library_ids:
            owned = set(
                ContextLibrary.objects.for_org(org)
                .filter(pk__in=parsed_body.library_ids)
                .values_list("pk", flat=True)
            )
            if len(owned) != len(set(parsed_body.library_ids)):
                raise APIError(
                    self.format_error("Library not found in organization"),
                    status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                )
        pack = retrieve(
            parsed_body.query,
            organization=org,
            library_ids=parsed_body.library_ids,
            tags=parsed_body.tags,
            limit=max(1, min(50, parsed_body.limit)),
            max_chars=max(500, min(64000, parsed_body.max_chars)),
            expand_neighbors=parsed_body.expand_neighbors,
            caller=parsed_body.caller,
        )
        return self.to_response(
            RetrieveResultSchema(
                chunks=[_chunk_schema(c) for c in pack.chunks],
                total_chars=pack.total_chars,
                prompt_blocks=pack.as_prompt_blocks(),
            ),
            status_code=HTTPStatus.OK,
        )
