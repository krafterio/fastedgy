# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

from fastedgy.test.models.annotation import Annotation
from fastedgy.test.models.assignment import Assignment
from fastedgy.test.models.attachment import Attachment
from fastedgy.test.models.category import Category
from fastedgy.test.models.comment import Comment
from fastedgy.test.models.course import Course
from fastedgy.test.models.entry import Entry
from fastedgy.test.models.folder import Folder
from fastedgy.test.models.fs_optimize import (
    FsoBrand,
    FsoCategory,
    FsoProduct,
    FsoReview,
    FsoTag,
)
from fastedgy.test.models.global_filter import (
    GfArticle,
    GfDraft,
    GfLink,
    GfOwnedMixin,
    GfPrivateDoc,
    GfRemark,
    GfReply,
    GfSharedDoc,
)
from fastedgy.test.models.login_throttle import LoginThrottle
from fastedgy.test.models.note import Note
from fastedgy.test.models.product import Product
from fastedgy.test.models.queued_task import QueuedTask
from fastedgy.test.models.queued_task_log import QueuedTaskLog
from fastedgy.test.models.queued_task_worker import QueuedTaskWorker
from fastedgy.test.models.realtime import (
    RtBoard,
    RtChild,
    RtMember,
    RtNote,
    RtOwned,
    RtPost,
    RtProject,
    RtProjectMember,
    RtReaction,
    RtRecord,
    RtSecret,
    RtStep,
    RtTask,
    RtThread,
)
from fastedgy.test.models.tag import Tag
from fastedgy.test.models.ticket import Ticket
from fastedgy.test.models.user import User
from fastedgy.test.models.workspace import Workspace
from fastedgy.test.models.workspace_extra_field import WorkspaceExtraField
from fastedgy.test.models.workspace_user import WorkspaceUser

STANDARD_MODELS = [
    User,
    Workspace,
    WorkspaceUser,
    WorkspaceExtraField,
    Attachment,
    QueuedTask,
    QueuedTaskLog,
    QueuedTaskWorker,
]

DEMO_MODELS = [
    Tag,
    Category,
    Product,
    Comment,
    Note,
    Annotation,
    Ticket,
    Course,
]

ALL_MODELS = STANDARD_MODELS + DEMO_MODELS


__all__ = [
    "ALL_MODELS",
    "DEMO_MODELS",
    "STANDARD_MODELS",
    "Annotation",
    "Assignment",
    "Attachment",
    "Category",
    "Comment",
    "Course",
    "Entry",
    "Folder",
    "FsoBrand",
    "FsoCategory",
    "FsoProduct",
    "FsoReview",
    "FsoTag",
    "GfArticle",
    "GfDraft",
    "GfLink",
    "GfOwnedMixin",
    "GfPrivateDoc",
    "GfRemark",
    "GfReply",
    "GfSharedDoc",
    "LoginThrottle",
    "Note",
    "Product",
    "QueuedTask",
    "QueuedTaskLog",
    "QueuedTaskWorker",
    "RtBoard",
    "RtChild",
    "RtMember",
    "RtNote",
    "RtOwned",
    "RtPost",
    "RtProject",
    "RtProjectMember",
    "RtReaction",
    "RtRecord",
    "RtSecret",
    "RtStep",
    "RtTask",
    "RtThread",
    "Tag",
    "Ticket",
    "User",
    "Workspace",
    "WorkspaceExtraField",
    "WorkspaceUser",
]
