# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).


from fastedgy import context
from fastedgy.models.base import BaseModel
from fastedgy.models.mixins import SearchableMixin, WorkspaceableMixin
from fastedgy.orm import fields
from fastedgy.orm.filter import R, global_filter
from fastedgy.test.models.user import User


@global_filter(lambda: R("is_active", "is true"))
@global_filter(lambda: R("stock", ">", 0))
class GfArticle(BaseModel, WorkspaceableMixin):
    title = fields.CharField(max_length=200)
    is_active = fields.BooleanField(default=True)
    stock = fields.IntegerField(default=0)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_articles"


@global_filter(
    lambda: R("owner", "=", context.get_user_id()) if context.get_user_id() else None,
    apply=lambda cls: cls.__name__ != "GfSharedDoc",
)
class GfOwnedMixin(WorkspaceableMixin):
    class Meta:
        abstract = True

    owner: User | None = fields.ForeignKey(User, null=True, related_name="+")


class GfPrivateDoc(BaseModel, GfOwnedMixin):
    name = fields.CharField(max_length=200)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_private_docs"


class GfSharedDoc(BaseModel, GfOwnedMixin):
    name = fields.CharField(max_length=200)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_shared_docs"


@global_filter(lambda: R("author", "=", context.get_user_id()) if context.get_user_id() else None)
class GfDraft(BaseModel, WorkspaceableMixin, SearchableMixin):
    """Read by its author alone, under an article everyone reads."""

    body = fields.CharField(max_length=200)
    article = fields.ForeignKey(GfArticle, null=True, related_name="drafts")
    author: User | None = fields.ForeignKey(User, null=True, related_name=False)

    class Meta(BaseModel.Meta, SearchableMixin.Meta):
        tablename = "test_gf_drafts"


class GfLink(BaseModel, WorkspaceableMixin):
    label = fields.CharField(max_length=200, null=True)
    doc = fields.ForeignKey(GfPrivateDoc, null=True, related_name="links")
    user: User | None = fields.ForeignKey(User, null=True, related_name=False, workspace_member=True)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_links"


@global_filter(lambda: R("about", "is readable"))
class GfRemark(BaseModel, WorkspaceableMixin):
    """Read by whoever reads the record it is about."""

    text = fields.CharField(max_length=200)
    about = fields.GenericForeignKey(to=[GfArticle, GfDraft, GfLink], related_name="remarks", null=True)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_remarks"


@global_filter(lambda: R("about", "is readable"))
class GfReply(BaseModel, WorkspaceableMixin):
    """Read by whoever reads the remark it answers, hence the record this one is about."""

    text = fields.CharField(max_length=200)
    about = fields.GenericForeignKey(to=[GfRemark, GfDraft], null=True)

    class Meta(BaseModel.Meta):
        tablename = "test_gf_replies"


__all__ = [
    "GfArticle",
    "GfDraft",
    "GfLink",
    "GfOwnedMixin",
    "GfPrivateDoc",
    "GfRemark",
    "GfReply",
    "GfSharedDoc",
]
