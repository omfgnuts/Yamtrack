"""Views shared by the media, season and episode routes.

Tracked media, seasons and episodes have the same sub-resources: their
consumption history, their changes history and the lists they are in. The views
of this module implement each of them once. A route subclasses one of them with
its scope, which also decorates the subclass with the scope's OpenAPI schema:

    class MediaSeasonListsView(ItemListsView, scope=SEASON):
        '''Season lists view.'''
"""

from dataclasses import dataclass
from http import HTTPStatus as HTTP  # noqa: N814

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
    extend_schema_view,
)
from rest_framework import views as drf_views
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from api.changes_history_processor import get_changes_history_entries
from api.examples import (
    ADDED_TO_LIST_EXAMPLE,
    CONSUMPTION_EXAMPLE,
    CONSUMPTION_HISTORY_EXAMPLE,
    EPISODE_CHANGES_HISTORY_EXAMPLE,
    EPISODE_WATCHES_EXAMPLE,
    MEDIA_CHANGES_HISTORY_EXAMPLE,
    MEDIA_LISTS_EXAMPLE,
    SEASON_CHANGES_HISTORY_EXAMPLE,
)
from api.exceptions import ApiError
from api.helpers import (
    fetch_episode_metadata,
    get_custom_list,
    get_form_errors,
    get_item_lists,
    paginate_data,
    parse_limit_offset,
    require_update_fields,
    save_update,
    validate_media_path,
    validate_update,
)
from api.schemas import (
    EPISODE_PATH_PARAMS,
    MEDIA_PATH_PARAMS,
    PAGINATION_PARAMS,
    SEASON_PATH_PARAMS,
    BadGatewayResponse,
    BadRequestResponse,
    ForbiddenResponse,
    ListIdParam,
    NotFoundResponse,
    consumption_id_param,
)
from api.serializers import (
    UPDATE_MEDIA_SERIALIZERS,
    ChangesHistoryEntrySerializer,
    HistorySerializer,
    ListMinimizedSerializer,
    PaginatedChangesHistoryResponseSerializer,
    PaginatedHistoryResponseSerializer,
    PaginatedListsMinimizedResponseSerializer,
    UpdateEpisodeSerializer,
    UpdateSeasonSerializer,
    WatchEpisodeSerializer,
    WatchMediaSerializer,
    WatchSeasonSerializer,
)
from app import tracking
from app.forms import EpisodeForm
from app.models import BasicMedia, Item, MediaTypes
from app.providers import services
from lists.models import CustomList, CustomListItem
from users.models import MediaStatusChoices


@dataclass(frozen=True)
class MediaScope:
    """The kind of tracked object that a route points to."""

    # "media", "season" or "episode", used in the schema and its operation ids
    name: str
    # "a" or "an", the article of the name
    article: str
    # The media type of seasons and episodes, None for media
    child_type: str | None
    path_params: list
    # Serializer of the consumption updates, None to pick it by media type
    update_serializer: type | None
    # Serializer of the requests that add a consumption
    watch_serializer: type
    changes_history_example: OpenApiExample

    @property
    def update_request(self):
        """Return the request schema of the consumption updates."""
        return self.update_serializer or PolymorphicProxySerializer(
            component_name="HistoryUpdateRequest",
            serializers=list(UPDATE_MEDIA_SERIALIZERS.values()),
            resource_type_field_name=None,
        )


MEDIA = MediaScope(
    name="media",
    article="a",
    child_type=None,
    path_params=MEDIA_PATH_PARAMS,
    update_serializer=None,
    watch_serializer=WatchMediaSerializer,
    changes_history_example=MEDIA_CHANGES_HISTORY_EXAMPLE,
)
SEASON = MediaScope(
    name="season",
    article="a",
    child_type=MediaTypes.SEASON.value,
    path_params=SEASON_PATH_PARAMS,
    update_serializer=UpdateSeasonSerializer,
    watch_serializer=WatchSeasonSerializer,
    changes_history_example=SEASON_CHANGES_HISTORY_EXAMPLE,
)
EPISODE = MediaScope(
    name="episode",
    article="an",
    child_type=MediaTypes.EPISODE.value,
    path_params=EPISODE_PATH_PARAMS,
    update_serializer=UpdateEpisodeSerializer,
    watch_serializer=WatchEpisodeSerializer,
    changes_history_example=EPISODE_CHANGES_HISTORY_EXAMPLE,
)


@dataclass(frozen=True)
class TrackedPath:
    """The media, season or episode identified by the path of a request."""

    media_type: str
    source: str
    media_id: str
    # The season_number and episode_number of seasons and episodes
    numbers: dict

    def user_medias(self, user):
        """Return the user's consumptions of the object."""
        return BasicMedia.objects.filter_media(
            user,
            self.media_id,
            self.media_type,
            self.source,
            **self.numbers,
        )

    def lists(self, user):
        """Return the lists of the user that contain the object."""
        return get_item_lists(
            user,
            self.media_id,
            self.source,
            self.media_type,
            **self.numbers,
        )


class ScopedView(drf_views.APIView):
    """Base of the views shared by the media, season and episode routes."""

    scope: MediaScope

    def __init_subclass__(cls, scope=None, **kwargs):
        """Set the scope of a route view and decorate it with its schema."""
        super().__init_subclass__(**kwargs)
        if scope is not None:
            cls.scope = scope
            extend_schema_view(**cls.get_schemas(scope))(cls)

    @classmethod
    def get_schemas(cls, scope):
        """Return the `extend_schema` of each method of the view for a scope."""
        raise NotImplementedError

    def get_path(self, media_type, source, media_id, **numbers):
        """Validate the path of the request and return the object it points to."""
        validate_media_path(media_type, source, child_type=self.scope.child_type)
        return TrackedPath(
            media_type=self.scope.child_type or media_type,
            source=source,
            media_id=media_id,
            numbers=numbers,
        )

    def get_tracked_medias(self, user, path):
        """Return the user's consumptions of the object, raise a 404 if untracked."""
        user_medias = path.user_medias(user)
        if not user_medias:
            msg = f"{self.scope.name.capitalize()} not found or not tracked."
            raise ApiError(msg, HTTP.NOT_FOUND)
        return user_medias


def _operation(
    scope,
    operation,
    summary,
    description,
    responses,
    parameters=(),
    **kwargs,
):
    """Build the schema of an operation of a scoped view.

    Every operation has the path parameters of the scope, and can fail with a 400
    and a 404. `kwargs` are passed to `extend_schema`.
    """
    return extend_schema(
        operation_id=f"{scope.name}_{operation}",
        summary=summary,
        description=description,
        parameters=[*scope.path_params, *parameters],
        responses={**responses, 400: BadRequestResponse, 404: NotFoundResponse},
        **kwargs,
    )


class ChangesHistoryView(ScopedView):
    """Changes history of a media, season or episode."""

    serializer_class = PaginatedChangesHistoryResponseSerializer

    @classmethod
    def get_schemas(cls, scope):
        """Return the schema of the changes history operation."""
        return {
            "get": _operation(
                scope,
                "changes_history_get",
                f"Get {scope.name} changes history",
                "Retrieve changes history timeline entries for a specific "
                f"{scope.name}.",
                {
                    200: OpenApiResponse(
                        PaginatedChangesHistoryResponseSerializer,
                        description="Successful response",
                        examples=[scope.changes_history_example],
                    ),
                },
                PAGINATION_PARAMS,
            ),
        }

    def get(self, request, **kwargs):
        """Retrieve the changes history entries of the object."""
        limit, offset = parse_limit_offset(request)
        path = self.get_path(**kwargs)
        user_medias = self.get_tracked_medias(request.user, path)

        entries = get_changes_history_entries(user_medias, path.media_type)
        paginated_data = paginate_data(request, entries, limit, offset)
        paginated_data["results"] = ChangesHistoryEntrySerializer(
            paginated_data["results"],
            many=True,
            context={"media_type": path.media_type},
        ).data
        return Response(paginated_data, status=HTTP.OK)


# Summary, description and response of adding a consumption, by scope name
WATCH_OPERATIONS = {
    "media": (
        "Add a media consumption history entry",
        (
            "Records a new, distinct consumption (e.g. a re-watch, re-read or re-play) "
            "instead of updating the existing one. Defaults to status Completed with "
            "`end_date` set to now. The media must already be tracked (track it first "
            "with the media type list POST), otherwise 404. Not available for `tv` "
            "(record seasons or episodes)."
        ),
        OpenApiResponse(
            HistorySerializer,
            description="Consumption added successfully",
            examples=[CONSUMPTION_EXAMPLE],
        ),
    ),
    "season": (
        "Add season consumption history entries",
        (
            "Records a new watch entry for every episode of the season (or only for "
            "`episode_numbers` when given). Calling it again adds another entry per "
            "episode (re-watch). The season must already be tracked, otherwise 404."
        ),
        OpenApiResponse(
            HistorySerializer(many=True),
            description="Consumptions added successfully",
            examples=[EPISODE_WATCHES_EXAMPLE],
        ),
    ),
    "episode": (
        "Add an episode consumption history entry",
        (
            "Records a new, distinct watch of the episode. Calling it again adds "
            "another entry (re-watch) instead of updating the existing one. The parent "
            "season must already be tracked, otherwise 404."
        ),
        OpenApiResponse(
            HistorySerializer,
            description="Consumption added successfully",
            examples=[CONSUMPTION_EXAMPLE],
        ),
    ),
}


class ConsumptionHistoryView(ScopedView):
    """Consumption history of a media, season or episode."""

    serializer_class = PaginatedHistoryResponseSerializer

    @classmethod
    def get_schemas(cls, scope):
        """Return the schemas of the consumption history operations."""
        summary, description, response = WATCH_OPERATIONS[scope.name]
        return {
            "post": _operation(
                scope,
                "consumption_history_post",
                summary,
                description,
                {201: response, 502: BadGatewayResponse},
                request=scope.watch_serializer,
            ),
            "get": _operation(
                scope,
                "consumption_history_get",
                f"Get {scope.name} consumption history",
                f"Retrieve the history timeline for a specific {scope.name}.",
                {
                    200: OpenApiResponse(
                        PaginatedHistoryResponseSerializer,
                        description="Successful response",
                        examples=[CONSUMPTION_HISTORY_EXAMPLE],
                    ),
                },
                PAGINATION_PARAMS,
            ),
        }

    def get(self, request, **kwargs):
        """Retrieve the consumptions of the object."""
        limit, offset = parse_limit_offset(request)
        path = self.get_path(**kwargs)
        user_medias = self.get_tracked_medias(request.user, path)

        paginated_data = paginate_data(request, user_medias, limit, offset)
        paginated_data["results"] = HistorySerializer(
            paginated_data["results"],
            many=True,
        ).data
        return Response(paginated_data, status=HTTP.OK)

    def post(self, request, **kwargs):
        """Add a consumption of the object, or a watch of each episode of a season."""
        path = self.get_path(**kwargs)
        serializer = self.scope.watch_serializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)

        if self.scope.child_type == MediaTypes.SEASON.value:
            watches = self.watch_season(request.user, path, data)
            serialized_data = HistorySerializer(watches, many=True).data
        elif self.scope.child_type == MediaTypes.EPISODE.value:
            watch = self.watch_episode(request.user, path, data)
            serialized_data = HistorySerializer(watch).data
        else:
            consumption = self.add_media_consumption(request.user, path, data)
            serialized_data = HistorySerializer(consumption).data
        return Response(serialized_data, status=HTTP.CREATED)

    def add_media_consumption(self, user, path, data):
        """Add a consumption of a tracked media, completed now unless told otherwise."""
        if path.media_type == MediaTypes.TV.value:
            msg = "Consumptions of a tv show are recorded per season or episode."
            raise ApiError(msg, HTTP.BAD_REQUEST)

        item = self.get_tracked_medias(user, path).first().item
        data["status"] = data.get("status") or MediaStatusChoices.COMPLETED
        if data["status"] == MediaStatusChoices.COMPLETED:
            data.setdefault("end_date", timezone.now())
        try:
            return tracking.add_consumption(user, item, data)
        except tracking.InvalidFormError as error:
            raise ValidationError(get_form_errors(error.form)) from None

    def watch_season(self, user, path, data):
        """Add a watch of each episode of a tracked season, or of the requested ones."""
        season = self.get_tracked_medias(user, path).first()
        end_date, notes = clean_watch(data)

        metadata = services.get_media_metadata(
            MediaTypes.SEASON.value,
            path.media_id,
            path.source,
            [path.numbers["season_number"]],
        )
        available = {episode["episode_number"] for episode in metadata["episodes"]}
        if not available:
            msg = "Season not found."
            raise ApiError(msg, HTTP.NOT_FOUND)
        requested = set(data.get("episode_numbers") or available)
        unknown = sorted(requested - available)
        if unknown:
            msg = f"Episodes not found: {unknown}."
            raise ApiError(msg, HTTP.NOT_FOUND)

        # If a watch fails, the ones before it are rolled back
        with transaction.atomic():
            return [
                season.watch(number, end_date, notes) for number in sorted(requested)
            ]

    @staticmethod
    def watch_episode(user, path, data):
        """Add a watch of an episode of a tracked season."""
        season_number = path.numbers["season_number"]
        episode_number = path.numbers["episode_number"]
        season = BasicMedia.objects.filter_media(
            user,
            path.media_id,
            MediaTypes.SEASON.value,
            path.source,
            season_number=season_number,
        ).first()
        if season is None:
            msg = "Season not found or not tracked."
            raise ApiError(msg, HTTP.NOT_FOUND)

        end_date, notes = clean_watch(data)
        # Raise a 404 if the provider doesn't have the episode
        fetch_episode_metadata(
            path.media_id,
            path.source,
            season_number,
            episode_number,
        )
        return season.watch(episode_number, end_date, notes)


def clean_watch(data):
    """Validate the end date and notes of a watch, and return them.

    The end date is now when the request leaves it out.
    """
    form = EpisodeForm(
        {
            "end_date": data["end_date"] if "end_date" in data else timezone.now(),
            "notes": data.get("notes") or "",
        },
    )
    if not form.is_valid():
        raise ValidationError(get_form_errors(form))
    return form.cleaned_data["end_date"], form.cleaned_data["notes"]


class ConsumptionEntryDetailView(ScopedView):
    """A consumption of a media, season or episode."""

    serializer_class = HistorySerializer

    @classmethod
    def get_schemas(cls, scope):
        """Return the schemas of the consumption operations."""
        name, article = scope.name, scope.article
        entry = f"{article} {name} consumption history entry"
        description = "{} a specific consumption history entry for a specific {}."
        consumption = OpenApiResponse(
            HistorySerializer,
            description="Successful response",
            examples=[CONSUMPTION_EXAMPLE],
        )
        return {
            "delete": _operation(
                scope,
                "consumption_entry_delete",
                f"Delete {entry}",
                description.format("Delete", name),
                {
                    204: OpenApiResponse(
                        description="Consumption entry deleted successfully"
                    )
                },
                [consumption_id_param("delete")],
            ),
            "get": _operation(
                scope,
                "consumption_entry_get",
                f"Get {entry}",
                description.format("Retrieve", name),
                {200: consumption},
                [consumption_id_param("retrieve")],
            ),
            "patch": _operation(
                scope,
                "consumption_entry_patch",
                f"Update {entry}",
                description.format("Update", name),
                {200: consumption},
                [consumption_id_param("update")],
                request=scope.update_request,
            ),
        }

    def get_consumption(self, request, consumption_id, kwargs):
        """Return the requested consumption of the object, or raise a 404."""
        path = self.get_path(**kwargs)
        consumption = path.user_medias(request.user).filter(id=consumption_id).first()
        if not consumption:
            msg = "Consumption entry not found."
            raise ApiError(msg, HTTP.NOT_FOUND)
        return consumption

    def get_update_serializer_class(self, media_type):
        """Return the serializer of the consumption updates."""
        if self.scope.update_serializer is not None:
            return self.scope.update_serializer
        serializer_class = UPDATE_MEDIA_SERIALIZERS.get(media_type)
        if serializer_class is None:
            msg = "Unsupported media type."
            raise ApiError(msg, HTTP.BAD_REQUEST)
        return serializer_class

    def delete(self, request, consumption_id, **kwargs):
        """Delete a consumption of the object."""
        self.get_consumption(request, consumption_id, kwargs).delete()
        return Response(status=HTTP.NO_CONTENT)

    def get(self, request, consumption_id, **kwargs):
        """Retrieve a consumption of the object."""
        consumption = self.get_consumption(request, consumption_id, kwargs)
        return Response(HistorySerializer(consumption).data, status=HTTP.OK)

    def patch(self, request, consumption_id, **kwargs):
        """Update a consumption of the object."""
        consumption = self.get_consumption(request, consumption_id, kwargs)
        serializer_class = self.get_update_serializer_class(kwargs["media_type"])
        serializer = serializer_class(
            data=request.data,
            instance=consumption,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        require_update_fields(serializer.validated_data)
        form = validate_update(consumption, serializer.validated_data)
        save_update(form, HTTP.BAD_REQUEST.phrase)
        return Response(HistorySerializer(consumption).data, status=HTTP.OK)


class ItemListsView(ScopedView):
    """Lists that contain a media, season or episode."""

    serializer_class = PaginatedListsMinimizedResponseSerializer

    @classmethod
    def get_schemas(cls, scope):
        """Return the schema of the lists operation."""
        return {
            "get": _operation(
                scope,
                "lists_get",
                f"Get {scope.name} lists",
                f"Retrieve the lists that a specific {scope.name} is in.",
                {
                    200: OpenApiResponse(
                        PaginatedListsMinimizedResponseSerializer,
                        description="Successful response",
                        examples=[MEDIA_LISTS_EXAMPLE],
                    ),
                },
                PAGINATION_PARAMS,
            ),
        }

    def get(self, request, **kwargs):
        """Retrieve the lists that contain the object."""
        limit, offset = parse_limit_offset(request)
        path = self.get_path(**kwargs)
        lists = path.lists(request.user)
        return Response(paginate_data(request, lists, limit, offset), status=HTTP.OK)


class ItemListDetailView(ScopedView):
    """Add a media, season or episode to a list, or remove it."""

    serializer_class = ListMinimizedSerializer

    @classmethod
    def get_schemas(cls, scope):
        """Return the schemas of the list membership operations."""
        name = scope.name
        return {
            "delete": _operation(
                scope,
                "list_detail_delete",
                f"Remove {name} from list",
                f"Remove a specific {name} from a specific list.",
                {
                    204: OpenApiResponse(
                        description=f"{name.capitalize()} removed from list "
                        "successfully",
                    ),
                    403: ForbiddenResponse,
                },
                [ListIdParam],
            ),
            "put": _operation(
                scope,
                "list_detail_put",
                f"Add {name} to list",
                f"Add a specific {name} to a specific list.",
                {
                    200: OpenApiResponse(
                        ListMinimizedSerializer(many=True),
                        description=f"{name.capitalize()} added to list successfully",
                        examples=[ADDED_TO_LIST_EXAMPLE],
                    ),
                    403: ForbiddenResponse,
                },
                [ListIdParam],
                request=None,
            ),
        }

    def delete(self, request, list_id, **kwargs):
        """Remove the object from a list."""
        path = self.get_path(**kwargs)
        user_list = get_custom_list(list_id, request.user, CustomList.user_can_edit)
        try:
            list_item = user_list.get_list_item_by_media(
                path.media_id,
                path.source,
                path.media_type,
                **path.numbers,
            )
        except CustomListItem.DoesNotExist:
            msg = "Media not found in the list."
            raise ApiError(msg, HTTP.NOT_FOUND) from None

        list_item.delete()
        return Response(status=HTTP.NO_CONTENT)

    def put(self, request, list_id, **kwargs):
        """Add the object to a list."""
        path = self.get_path(**kwargs)
        user_list = get_custom_list(list_id, request.user, CustomList.user_can_edit)
        try:
            item = Item.objects.get(
                media_id=path.media_id,
                source=path.source,
                media_type=path.media_type,
                **path.numbers,
            )
        except Item.DoesNotExist:
            msg = "Media not found."
            raise ApiError(msg, HTTP.NOT_FOUND) from None

        if user_list.add_item(item) is None:
            msg = "Media already in the list."
            raise ApiError(msg, HTTP.CONFLICT)

        return Response(path.lists(request.user), status=HTTP.OK)
