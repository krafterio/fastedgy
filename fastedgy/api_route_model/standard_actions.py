# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from fastedgy.api_route_model.action import ApiRouteActionRegistry
from fastedgy.api_route_model.actions.batch_create_action import BatchCreateApiRouteAction
from fastedgy.api_route_model.actions.batch_delete_action import BatchDeleteApiRouteAction
from fastedgy.api_route_model.actions.batch_duplicate_action import BatchDuplicateApiRouteAction
from fastedgy.api_route_model.actions.batch_patch_action import BatchPatchApiRouteAction
from fastedgy.api_route_model.actions.create_action import CreateApiRouteAction
from fastedgy.api_route_model.actions.delete_action import DeleteApiRouteAction
from fastedgy.api_route_model.actions.export_action import ExportApiRouteAction
from fastedgy.api_route_model.actions.get_action import GetApiRouteAction
from fastedgy.api_route_model.actions.import_action import ImportApiRouteAction
from fastedgy.api_route_model.actions.import_template_action import (
    ImportTemplateApiRouteAction,
)
from fastedgy.api_route_model.actions.list_action import ListApiRouteAction
from fastedgy.api_route_model.actions.patch_action import PatchApiRouteAction
from fastedgy.api_route_model.actions.siblings_action import SiblingsApiRouteAction
from fastedgy.api_route_model.actions.sync_action import SyncApiRouteAction
from fastedgy.api_route_model.actions.translations_action import TranslationsApiRouteAction
from fastedgy.dependencies import get_service


def register_standard_api_route_model_actions():
    """Register all standard api route model actions."""
    arar = get_service(ApiRouteActionRegistry)
    arar.register_action(ListApiRouteAction)
    arar.register_action(ExportApiRouteAction)
    arar.register_action(ImportApiRouteAction)
    arar.register_action(ImportTemplateApiRouteAction)
    # Before the routes on /{item_id}, which would take /batch for an id.
    arar.register_action(BatchCreateApiRouteAction)
    arar.register_action(BatchPatchApiRouteAction)
    arar.register_action(BatchDeleteApiRouteAction)
    arar.register_action(BatchDuplicateApiRouteAction)
    arar.register_action(GetApiRouteAction)
    arar.register_action(CreateApiRouteAction)
    arar.register_action(PatchApiRouteAction)
    arar.register_action(DeleteApiRouteAction)
    arar.register_action(SyncApiRouteAction)
    arar.register_action(SiblingsApiRouteAction)
    arar.register_action(TranslationsApiRouteAction)


__all__ = [
    "register_standard_api_route_model_actions",
]
