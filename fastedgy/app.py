# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from collections.abc import Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from typing import (
    Annotated,
    Any,
    TypeVar,
    cast,
)
from warnings import deprecated

from edgy import Instance, monkay
from fastapi import FastAPI, routing
from fastapi.applications import AppType
from fastapi.datastructures import Default
from fastapi.params import Depends
from fastapi.responses import JSONResponse, Response
from fastapi.utils import generate_unique_id
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.routing import BaseRoute
from starlette.types import ASGIApp, Lifespan
from typing_extensions import Doc

import fastedgy.models.data_record  # noqa: F401
from fastedgy.config import BaseSettings, init_settings
from fastedgy.dependencies import (
    Token,
    get_service,
    has_service,
    register_service,
)
from fastedgy.depends.hasher import HasherRegistry
from fastedgy.health import Health
from fastedgy.http import (
    ContextRequestMiddleware,
    DatabaseUnavailableMiddleware,
    DeployAwareSerializationMiddleware,
    MaintenanceModeMiddleware,
    TimezoneMiddleware,
)
from fastedgy.i18n import LocaleMiddleware
from fastedgy.logger import setup_logging
from fastedgy.models.custom_view import register_custom_view_signals, register_default_custom_view_model
from fastedgy.models.custom_view_favorite import (
    register_custom_view_favorite_signals,
    register_default_custom_view_favorite_model,
)
from fastedgy.models.user_api_token import register_default_user_api_token_model
from fastedgy.orm import Database, Registry, set_default_isolation_level
from fastedgy.orm.data_ref import DataRefs
from fastedgy.orm.registry import register_lazy_models
from fastedgy.orm.transaction import register_connection_invalidation, register_stale_plan_replay
from fastedgy.timezone import setup_timezone

T = TypeVar("T")


async def _start_extra_field_invalidator():
    """Open the channel that keeps every process's copy of the declared fields
    in step, and only where it is worth anything.

    No model open to custom fields, no cache asked for, or no concrete model to
    read: nothing is opened, and reading on every entry stays the behaviour."""
    from fastedgy.orm.extra_fields import (
        find_workspace_extra_field_model,
        has_extendable_models,
        watch_workspace_extra_fields,
    )

    settings = get_service(BaseSettings)

    if settings.workspace_extra_field_cache_seconds <= 0 or not has_extendable_models():
        return None

    if find_workspace_extra_field_model() is None:
        return None

    from fastedgy.orm.extra_field_invalidator import ExtraFieldInvalidator

    invalidator = ExtraFieldInvalidator(settings.workspace_extra_field_notify_channel)
    await invalidator.start()
    watch_workspace_extra_fields(invalidator)

    return invalidator


class FastEdgy[S: BaseSettings = BaseSettings](FastAPI):
    _realtime: bool = False

    def __init__(
        self: AppType,
        *,
        debug: Annotated[
            bool,
            Doc(
                """
                Boolean indicating if debug tracebacks should be returned on server
                errors.

                Read more in the
                [Starlette docs for Applications](https://www.starlette.io/applications/#instantiating-the-application).
                """
            ),
        ] = False,
        routes: Annotated[
            list[BaseRoute] | None,
            Doc(
                """
                **Note**: you probably shouldn't use this parameter, it is inherited
                from Starlette and supported for compatibility.

                ---

                A list of routes to serve incoming HTTP and WebSocket requests.
                """
            ),
            deprecated(
                """
                You normally wouldn't use this parameter with FastAPI, it is inherited
                from Starlette and supported for compatibility.

                In FastAPI, you normally would use the *path operation methods*,
                like `app.get()`, `app.post()`, etc.
                """
            ),
        ] = None,
        title: Annotated[
            str,
            Doc(
                """
                The title of the API.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(title="ChimichangApp")
                ```
                """
            ),
        ] = "FastAPI",
        summary: Annotated[
            str | None,
            Doc(
                """
                A short summary of the API.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(summary="Deadpond's favorite app. Nuff said.")
                ```
                """
            ),
        ] = None,
        description: Annotated[
            str,
            Doc(
                '''
                A description of the API. Supports Markdown (using
                [CommonMark syntax](https://commonmark.org/)).

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(
                    description="""
                                ChimichangApp API helps you do awesome stuff. 🚀

                                ## Items

                                You can **read items**.

                                ## Users

                                You will be able to:

                                * **Create users** (_not implemented_).
                                * **Read users** (_not implemented_).

                                """
                )
                ```
                '''
            ),
        ] = "",
        version: Annotated[
            str,
            Doc(
                """
                The version of the API.

                **Note** This is the version of your application, not the version of
                the OpenAPI specification nor the version of FastAPI being used.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(version="0.0.1")
                ```
                """
            ),
        ] = "0.1.0",
        openapi_url: Annotated[
            str | None,
            Doc(
                """
                The URL where the OpenAPI schema will be served from.

                If you set it to `None`, no OpenAPI schema will be served publicly, and
                the default automatic endpoints `/docs` and `/redoc` will also be
                disabled.

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#openapi-url).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(openapi_url="/api/v1/openapi.json")
                ```
                """
            ),
        ] = "/openapi.json",
        openapi_tags: Annotated[
            list[dict[str, Any]] | None,
            Doc(
                """
                A list of tags used by OpenAPI, these are the same `tags` you can set
                in the *path operations*, like:

                * `@app.get("/users/", tags=["users"])`
                * `@app.get("/items/", tags=["items"])`

                The order of the tags can be used to specify the order shown in
                tools like Swagger UI, used in the automatic path `/docs`.

                It's not required to specify all the tags used.

                The tags that are not declared MAY be organized randomly or based
                on the tools' logic. Each tag name in the list MUST be unique.

                The value of each item is a `dict` containing:

                * `name`: The name of the tag.
                * `description`: A short description of the tag.
                    [CommonMark syntax](https://commonmark.org/) MAY be used for rich
                    text representation.
                * `externalDocs`: Additional external documentation for this tag. If
                    provided, it would contain a `dict` with:
                    * `description`: A short description of the target documentation.
                        [CommonMark syntax](https://commonmark.org/) MAY be used for
                        rich text representation.
                    * `url`: The URL for the target documentation. Value MUST be in
                        the form of a URL.

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-tags).

                **Example**

                ```python
                from fastapi import FastAPI

                tags_metadata = [
                    {
                        "name": "users",
                        "description": "Operations with users. The **login** logic is also here.",
                    },
                    {
                        "name": "items",
                        "description": "Manage items. So _fancy_ they have their own docs.",
                        "externalDocs": {
                            "description": "Items external docs",
                            "url": "https://fastapi.tiangolo.com/",
                        },
                    },
                ]

                app = FastAPI(openapi_tags=tags_metadata)
                ```
                """
            ),
        ] = None,
        servers: Annotated[
            list[dict[str, str | Any]] | None,
            Doc(
                """
                A `list` of `dict`s with connectivity information to a target server.

                You would use it, for example, if your application is served from
                different domains and you want to use the same Swagger UI in the
                browser to interact with each of them (instead of having multiple
                browser tabs open). Or if you want to leave fixed the possible URLs.

                If the servers `list` is not provided, or is an empty `list`, the
                default value would be a `dict` with a `url` value of `/`.

                Each item in the `list` is a `dict` containing:

                * `url`: A URL to the target host. This URL supports Server Variables
                and MAY be relative, to indicate that the host location is relative
                to the location where the OpenAPI document is being served. Variable
                substitutions will be made when a variable is named in `{`brackets`}`.
                * `description`: An optional string describing the host designated by
                the URL. [CommonMark syntax](https://commonmark.org/) MAY be used for
                rich text representation.
                * `variables`: A `dict` between a variable name and its value. The value
                    is used for substitution in the server's URL template.

                Read more in the
                [FastAPI docs for Behind a Proxy](https://fastapi.tiangolo.com/advanced/behind-a-proxy/#additional-servers).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(
                    servers=[
                        {"url": "https://stag.example.com", "description": "Staging environment"},
                        {"url": "https://prod.example.com", "description": "Production environment"},
                    ]
                )
                ```
                """
            ),
        ] = None,
        dependencies: Annotated[
            Sequence[Depends] | None,
            Doc(
                """
                A list of global dependencies, they will be applied to each
                *path operation*, including in sub-routers.

                Read more about it in the
                [FastAPI docs for Global Dependencies](https://fastapi.tiangolo.com/tutorial/dependencies/global-dependencies/).

                **Example**

                ```python
                from fastapi import Depends, FastAPI

                from .dependencies import func_dep_1, func_dep_2

                app = FastAPI(dependencies=[Depends(func_dep_1), Depends(func_dep_2)])
                ```
                """
            ),
        ] = None,
        default_response_class: Annotated[
            type[Response],
            Doc(
                """
                The default response class to be used.

                Read more in the
                [FastAPI docs for Custom Response - HTML, Stream, File, others](https://fastapi.tiangolo.com/advanced/custom-response/#default-response-class).

                **Example**

                ```python
                from fastapi import FastAPI
                from fastapi.responses import ORJSONResponse

                app = FastAPI(default_response_class=ORJSONResponse)
                ```
                """
            ),
        ] = Default(JSONResponse),
        redirect_slashes: Annotated[
            bool,
            Doc(
                """
                Whether to detect and redirect slashes in URLs when the client doesn't
                use the same format.

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(redirect_slashes=True)  # the default

                @app.get("/items/")
                async def read_items():
                    return [{"item_id": "Foo"}]
                ```

                With this app, if a client goes to `/items` (without a trailing slash),
                they will be automatically redirected with an HTTP status code of 307
                to `/items/`.
                """
            ),
        ] = True,
        docs_url: Annotated[
            str | None,
            Doc(
                """
                The path to the automatic interactive API documentation.
                It is handled in the browser by Swagger UI.

                The default URL is `/docs`. You can disable it by setting it to `None`.

                If `openapi_url` is set to `None`, this will be automatically disabled.

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#docs-urls).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(docs_url="/documentation", redoc_url=None)
                ```
                """
            ),
        ] = "/docs",
        redoc_url: Annotated[
            str | None,
            Doc(
                """
                The path to the alternative automatic interactive API documentation
                provided by ReDoc.

                The default URL is `/redoc`. You can disable it by setting it to `None`.

                If `openapi_url` is set to `None`, this will be automatically disabled.

                Read more in the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#docs-urls).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(docs_url="/documentation", redoc_url="redocumentation")
                ```
                """
            ),
        ] = "/redoc",
        swagger_ui_oauth2_redirect_url: Annotated[
            str | None,
            Doc(
                """
                The OAuth2 redirect endpoint for the Swagger UI.

                By default it is `/docs/oauth2-redirect`.

                This is only used if you use OAuth2 (with the "Authorize" button)
                with Swagger UI.
                """
            ),
        ] = "/docs/oauth2-redirect",
        swagger_ui_init_oauth: Annotated[
            dict[str, Any] | None,
            Doc(
                """
                OAuth2 configuration for the Swagger UI, by default shown at `/docs`.

                Read more about the available configuration options in the
                [Swagger UI docs](https://swagger.io/docs/open-source-tools/swagger-ui/usage/oauth2/).
                """
            ),
        ] = None,
        middleware: Annotated[
            Sequence[Middleware] | None,
            Doc(
                """
                List of middleware to be added when creating the application.

                In FastAPI you would normally do this with `app.add_middleware()`
                instead.

                Read more in the
                [FastAPI docs for Middleware](https://fastapi.tiangolo.com/tutorial/middleware/).
                """
            ),
        ] = None,
        exception_handlers: Annotated[
            dict[int | type[Exception], Callable[[Request, Any], Coroutine[Any, Any, Response]]] | None,
            Doc(
                """
                A dictionary with handlers for exceptions.

                In FastAPI, you would normally use the decorator
                `@app.exception_handler()`.

                Read more in the
                [FastAPI docs for Handling Errors](https://fastapi.tiangolo.com/tutorial/handling-errors/).
                """
            ),
        ] = None,
        on_startup: Annotated[
            Sequence[Callable[[], Any]] | None,
            Doc(
                """
                A list of startup event handler functions.

                You should instead use the `lifespan` handlers.

                Read more in the [FastAPI docs for `lifespan`](https://fastapi.tiangolo.com/advanced/events/).
                """
            ),
        ] = None,
        on_shutdown: Annotated[
            Sequence[Callable[[], Any]] | None,
            Doc(
                """
                A list of shutdown event handler functions.

                You should instead use the `lifespan` handlers.

                Read more in the
                [FastAPI docs for `lifespan`](https://fastapi.tiangolo.com/advanced/events/).
                """
            ),
        ] = None,
        lifespan: Annotated[
            Lifespan[AppType] | None,
            Doc(
                """
                A `Lifespan` context manager handler. This replaces `startup` and
                `shutdown` functions with a single context manager.

                Read more in the
                [FastAPI docs for `lifespan`](https://fastapi.tiangolo.com/advanced/events/).
                """
            ),
        ] = None,
        terms_of_service: Annotated[
            str | None,
            Doc(
                """
                A URL to the Terms of Service for your API.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more at the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                app = FastAPI(terms_of_service="http://example.com/terms/")
                ```
                """
            ),
        ] = None,
        contact: Annotated[
            dict[str, str | Any] | None,
            Doc(
                """
                A dictionary with the contact information for the exposed API.

                It can contain several fields.

                * `name`: (`str`) The name of the contact person/organization.
                * `url`: (`str`) A URL pointing to the contact information. MUST be in
                    the format of a URL.
                * `email`: (`str`) The email address of the contact person/organization.
                    MUST be in the format of an email address.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more at the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                app = FastAPI(
                    contact={
                        "name": "Deadpoolio the Amazing",
                        "url": "http://x-force.example.com/contact/",
                        "email": "dp@x-force.example.com",
                    }
                )
                ```
                """
            ),
        ] = None,
        license_info: Annotated[
            dict[str, str | Any] | None,
            Doc(
                """
                A dictionary with the license information for the exposed API.

                It can contain several fields.

                * `name`: (`str`) **REQUIRED** (if a `license_info` is set). The
                    license name used for the API.
                * `identifier`: (`str`) An [SPDX](https://spdx.dev/) license expression
                    for the API. The `identifier` field is mutually exclusive of the `url`
                    field. Available since OpenAPI 3.1.0, FastAPI 0.99.0.
                * `url`: (`str`) A URL to the license used for the API. This MUST be
                    the format of a URL.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more at the
                [FastAPI docs for Metadata and Docs URLs](https://fastapi.tiangolo.com/tutorial/metadata/#metadata-for-api).

                **Example**

                ```python
                app = FastAPI(
                    license_info={
                        "name": "Apache 2.0",
                        "url": "https://www.apache.org/licenses/LICENSE-2.0.html",
                    }
                )
                ```
                """
            ),
        ] = None,
        openapi_prefix: Annotated[
            str,
            Doc(
                """
                A URL prefix for the OpenAPI URL.
                """
            ),
            deprecated(
                """
                "openapi_prefix" has been deprecated in favor of "root_path", which
                follows more closely the ASGI standard, is simpler, and more
                automatic.
                """
            ),
        ] = "",
        root_path: Annotated[
            str,
            Doc(
                """
                A path prefix handled by a proxy that is not seen by the application
                but is seen by external clients, which affects things like Swagger UI.

                Read more about it at the
                [FastAPI docs for Behind a Proxy](https://fastapi.tiangolo.com/advanced/behind-a-proxy/).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(root_path="/api/v1")
                ```
                """
            ),
        ] = "",
        root_path_in_servers: Annotated[
            bool,
            Doc(
                """
                To disable automatically generating the URLs in the `servers` field
                in the autogenerated OpenAPI using the `root_path`.

                Read more about it in the
                [FastAPI docs for Behind a Proxy](https://fastapi.tiangolo.com/advanced/behind-a-proxy/#disable-automatic-server-from-root_path).

                **Example**

                ```python
                from fastapi import FastAPI

                app = FastAPI(root_path_in_servers=False)
                ```
                """
            ),
        ] = True,
        responses: Annotated[
            dict[int | str, dict[str, Any]] | None,
            Doc(
                """
                Additional responses to be shown in OpenAPI.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more about it in the
                [FastAPI docs for Additional Responses in OpenAPI](https://fastapi.tiangolo.com/advanced/additional-responses/).

                And in the
                [FastAPI docs for Bigger Applications](https://fastapi.tiangolo.com/tutorial/bigger-applications/#include-an-apirouter-with-a-custom-prefix-tags-responses-and-dependencies).
                """
            ),
        ] = None,
        callbacks: Annotated[
            list[BaseRoute] | None,
            Doc(
                """
                OpenAPI callbacks that should apply to all *path operations*.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more about it in the
                [FastAPI docs for OpenAPI Callbacks](https://fastapi.tiangolo.com/advanced/openapi-callbacks/).
                """
            ),
        ] = None,
        webhooks: Annotated[
            routing.APIRouter | None,
            Doc(
                """
                Add OpenAPI webhooks. This is similar to `callbacks` but it doesn't
                depend on specific *path operations*.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                **Note**: This is available since OpenAPI 3.1.0, FastAPI 0.99.0.

                Read more about it in the
                [FastAPI docs for OpenAPI Webhooks](https://fastapi.tiangolo.com/advanced/openapi-webhooks/).
                """
            ),
        ] = None,
        deprecated: Annotated[
            bool | None,
            Doc(
                """
                Mark all *path operations* as deprecated. You probably don't need it,
                but it's available.

                It will be added to the generated OpenAPI (e.g. visible at `/docs`).

                Read more about it in the
                [FastAPI docs for Path Operation Configuration](https://fastapi.tiangolo.com/tutorial/path-operation-configuration/).
                """
            ),
        ] = None,
        include_in_schema: Annotated[
            bool,
            Doc(
                """
                To include (or not) all the *path operations* in the generated OpenAPI.
                You probably don't need it, but it's available.

                This affects the generated OpenAPI (e.g. visible at `/docs`).

                Read more about it in the
                [FastAPI docs for Query Parameters and String Validations](https://fastapi.tiangolo.com/tutorial/query-params-str-validations/#exclude-parameters-from-openapi).
                """
            ),
        ] = True,
        swagger_ui_parameters: Annotated[
            dict[str, Any] | None,
            Doc(
                """
                Parameters to configure Swagger UI, the autogenerated interactive API
                documentation (by default at `/docs`).

                Read more about it in the
                [FastAPI docs about how to Configure Swagger UI](https://fastapi.tiangolo.com/how-to/configure-swagger-ui/).
                """
            ),
        ] = None,
        generate_unique_id_function: Annotated[
            Callable[[routing.APIRoute], str],
            Doc(
                """
                Customize the function used to generate unique IDs for the *path
                operations* shown in the generated OpenAPI.

                This is particularly useful when automatically generating clients or
                SDKs for your API.

                Read more about it in the
                [FastAPI docs about how to Generate Clients](https://fastapi.tiangolo.com/advanced/generate-clients/#custom-generate-unique-id-function).
                """
            ),
        ] = Default(generate_unique_id),
        separate_input_output_schemas: Annotated[
            bool,
            Doc(
                """
                Whether to generate separate OpenAPI schemas for request body and
                response body when the results would be more precise.

                This is particularly useful when automatically generating clients.

                For example, if you have a model like:

                ```python
                from fastedgy.schemas import BaseModel

                class Item(BaseModel):
                    name: str
                    tags: list[str] = []
                ```

                When `Item` is used for input, a request body, `tags` is not required,
                the client doesn't have to provide it.

                But when using `Item` for output, for a response body, `tags` is always
                available because it has a default value, even if it's just an empty
                list. So, the client should be able to always expect it.

                In this case, there would be two different schemas, one for input and
                another one for output.
                """
            ),
        ] = True,
        system_user_data_key: Annotated[
            str | None,
            Doc(
                """
                Key of the data record naming the account the application acts
                under - the author of what it writes on nobody's behalf.

                It is the key a `data/*.py` file declares through `id("...")`,
                not an id: the record keeps its key across databases while its
                id is whatever the sequence handed out. Read it through the
                `DataRefs` service (`await get_service(DataRefs).system_user_id()`).

                Left out, the application declares no such account and the
                service answers None - there is no fallback to the first user
                of the table.

                **Example**

                ```python
                app = FastEdgy(system_user_data_key="user_system")
                ```
                """
            ),
        ] = None,
        user_api_tokens: Annotated[
            bool,
            Doc(
                """
                Whether the application declares personal API keys.

                Off by default: an application only gets a key-based way in
                when it asks for one. Turned on, a concrete `UserApiToken`
                model is registered unless the application declared its own,
                and a `fet_...` key stands in for a JWT everywhere a bearer
                token is read - which is what a machine client, the MCP server
                included, connects with.

                **Example**

                ```python
                app = FastEdgy(user_api_tokens=True)
                ```
                """
            ),
        ] = False,
        custom_views: Annotated[
            bool,
            Doc(
                """
                Whether the application keeps custom views of its lists.

                Off by default. Turned on, concrete `CustomView` and
                `CustomViewFavorite` models are registered unless the
                application declared its own: a filter, an order and, for the
                applications that have them, a grouping and columns, kept under
                a name, global or for one workspace, shared or private, with the
                view a list opens on for everyone and for each user.

                **Example**

                ```python
                app = FastEdgy(custom_views=True)
                ```
                """
            ),
        ] = False,
        realtime: Annotated[
            bool,
            Doc(
                """
                Whether the application announces its writes over WebSocket.

                Off by default: it costs a LISTEN connection and a pool of
                consumers per worker holding sockets, which an application with
                nothing to announce should not pay. Turned on,
                `WebSocketManager`, `WebSocketBroadcaster` and `RealtimeAuth`
                are registered. A worker starts listening with the first socket
                it takes and stops with the application, so a process that
                holds none, a queue worker or a command, publishes without ever
                listening.

                The `/ws` route itself is mounted like every other FastEdgy
                router, on whichever public router the application builds, and
                a model announces its writes with `@realtime_model`.

                **Example**

                ```python
                from fastedgy.api import realtime

                app = FastEdgy(realtime=True)
                public_router.include_router(realtime.router)
                ```
                """
            ),
        ] = False,
        **extra: Annotated[
            Any,
            Doc(
                """
                Extra keyword arguments to be stored in the app, not used by FastAPI
                anywhere.
                """
            ),
        ],
    ) -> None:
        settings = init_settings()
        composed_lifespan = cast("FastEdgy[S]", self)._compose_lifespan(lifespan)

        super().__init__(
            debug=debug,
            routes=routes,
            title=settings.title,
            summary=summary,
            description=description,
            version=version,
            openapi_url=openapi_url,
            openapi_tags=openapi_tags,
            servers=servers,
            dependencies=dependencies,
            default_response_class=default_response_class,
            docs_url=docs_url,
            redoc_url=redoc_url,
            swagger_ui_oauth2_redirect_url=swagger_ui_oauth2_redirect_url,
            swagger_ui_init_oauth=swagger_ui_init_oauth,
            middleware=middleware,
            exception_handlers=exception_handlers,
            on_startup=on_startup,
            on_shutdown=on_shutdown,
            lifespan=composed_lifespan,
            terms_of_service=terms_of_service,
            contact=contact,
            license_info=license_info,
            root_path=root_path or openapi_prefix,
            root_path_in_servers=root_path_in_servers,
            responses=responses,
            callbacks=callbacks,
            webhooks=webhooks,
            deprecated=deprecated,
            include_in_schema=include_in_schema,
            swagger_ui_parameters=swagger_ui_parameters,
            generate_unique_id_function=generate_unique_id_function,
            separate_input_output_schemas=separate_input_output_schemas,
            **extra,
        )

        setup_timezone(settings.timezone)
        setup_logging(
            level=settings.log_level,
            output=settings.log_output,
            format=settings.log_format,
            log_file=settings.log_path,
        )

        set_default_isolation_level(settings.database_isolation_level)
        register_connection_invalidation()
        register_stale_plan_replay()

        register_service(HasherRegistry)

        db = Database(
            settings.database_url,
            pool_size=settings.computed_database_pool_size,
            max_overflow=settings.computed_database_max_overflow,
        )
        registry = Registry(db)

        monkay.settings.migration_directory = settings.db_migration_path
        monkay.set_instance(Instance(registry=registry), apply_extensions=False)
        monkay.evaluate_settings(on_conflict="keep")

        register_service(db)
        register_service(registry)
        register_service(DataRefs(system_user_data_key))

        monkay.set_instance(Instance(registry=registry, app=self))

        if user_api_tokens:
            register_default_user_api_token_model()

        if custom_views:
            register_default_custom_view_model()
            register_default_custom_view_favorite_model()

        cast("FastEdgy[S]", self)._realtime = realtime

        if realtime:
            from fastedgy.realtime import RealtimeAuth, WebSocketBroadcaster, WebSocketManager

            register_service(WebSocketManager)
            register_service(WebSocketBroadcaster)
            register_service(RealtimeAuth)

        register_lazy_models(registry)

        if custom_views:
            register_custom_view_signals()
            register_custom_view_favorite_signals()

        from fastedgy.orm.signals.fulltext import register_all_fulltext_signals
        from fastedgy.queued_task.models.queued_task import register_all_queued_task_signals
        from fastedgy.storage.cleanup import register_file_cleanup_signals
        from fastedgy.storage.models.attachment import register_all_attachment_signals

        register_all_fulltext_signals()
        register_all_attachment_signals()
        register_all_queued_task_signals()
        register_file_cleanup_signals()

        # Add middlewares (order matters: Context first, then Locale and Timezone)
        self.add_middleware(TimezoneMiddleware)
        self.add_middleware(LocaleMiddleware)
        self.add_middleware(DatabaseUnavailableMiddleware)
        self.add_middleware(DeployAwareSerializationMiddleware)
        self.add_middleware(ContextRequestMiddleware)
        self.add_middleware(MaintenanceModeMiddleware)

    def _compose_lifespan(self, user_lifespan):
        """Compose user lifespan with FastEdgy native lifespan"""

        @asynccontextmanager
        async def composed_lifespan(app):
            async with self._native_lifespan(app):
                # Readiness flips ON only once the app's own startup
                # completed, and OFF before the app tears its services down —
                # the ASGI server has already closed its listeners and drained
                # in-flight traffic by then, so this is a state flip, not a
                # pause (the SIGTERM handler owns the actual serving drain).
                health = get_service(Health)
                if user_lifespan:
                    async with user_lifespan(app):
                        health.install_graceful_shutdown()
                        health.mark_ready()
                        try:
                            yield
                        finally:
                            health.mark_shutting_down()
                else:
                    health.install_graceful_shutdown()
                    health.mark_ready()
                    try:
                        yield
                    finally:
                        health.mark_shutting_down()

        return composed_lifespan

    @asynccontextmanager
    async def _native_lifespan(self, app):
        """FastEdgy native lifespan: DB + services"""
        db = get_service(Database)
        await db.connect()
        invalidator = await _start_extra_field_invalidator()

        if self._realtime:
            from fastedgy.realtime.revocation import watch_revocations

            watch_revocations()

        try:
            yield
        finally:
            if self._realtime:
                from fastedgy.realtime import WebSocketBroadcaster

                await get_service(WebSocketBroadcaster).stop()

            if invalidator is not None:
                await invalidator.stop()

            await app._flush_pending_services()

            # Deferred signal side effects are free-floating tasks holding
            # pooled connections: drained before the engine disposes, or
            # SQLAlchemy's GC reports non-checked-in connections at every
            # shutdown.
            from fastedgy.orm import drain_signal_side_effects

            try:
                await drain_signal_side_effects()
            except Exception:
                pass

            try:
                await db.disconnect()
            except Exception:
                pass

    async def _flush_pending_services(self):
        """Wait for all services with pending async operations"""
        try:
            from fastedgy.lifecycle import AppLifecycle

            lifecycle = self.get_service(AppLifecycle)
            await lifecycle.wait_all_unlocked()
        except Exception:
            pass  # Don't break lifespan for this

    def build_middleware_stack(self) -> ASGIApp:
        """The stack of the app, the CORS middlewares added by the project outermost.

        Starlette answers an unhandled error in ServerErrorMiddleware, outside
        every middleware the app adds: that 500 would leave without the CORS
        headers, and a browser on another origin would read a network failure
        instead of the error the server gave.
        """
        cors = [middleware for middleware in self.user_middleware if _is_cors(middleware)]

        if not cors:
            return super().build_middleware_stack()

        user_middleware = self.user_middleware
        self.user_middleware = [middleware for middleware in user_middleware if not _is_cors(middleware)]

        try:
            app = super().build_middleware_stack()
        finally:
            self.user_middleware = user_middleware

        for cls, args, kwargs in reversed(cors):
            app = cls(app, *args, **kwargs)

        return app

    def openapi(self) -> dict[str, Any]:
        from fastedgy.api_route_model.openapi import prune_orphan_schemas

        spec = super().openapi()
        prune_orphan_schemas(spec)
        return spec

    def initialize(self) -> None:
        pass

    def register(self, instance: T, key: type[T] | Token[T] | str | None = None) -> None:
        register_service(instance, key)

    def has_service(self, key: type[T] | Token[T] | str) -> bool:
        return has_service(key)

    def get_service(self, key: type[T] | Token[T] | str) -> T:
        return get_service(key)


def _is_cors(middleware: Middleware) -> bool:
    return isinstance(middleware.cls, type) and issubclass(middleware.cls, CORSMiddleware)


__all__ = [
    "FastEdgy",
]
