"""Strict inputs shared by the canonical Buyer Agent adapters."""
from typing import Annotated
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

UUIDText = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")]
ConfirmationHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Evidence(ToolInput):
    id: str = Field(max_length=128)
    claim: str = Field(max_length=1000)
    value: str = Field(max_length=4000)
    status: str = Field("published", max_length=80)


class Unconfirmed(ToolInput):
    id: str = Field(max_length=128)
    label: str = Field(max_length=400)


class ProductContext(ToolInput):
    page_path: str = Field(min_length=1, max_length=240)
    title: str = Field(min_length=1, max_length=400)
    product_name: str = Field("", max_length=300)
    product_id: str | None = Field(None, max_length=200)
    supplier_id: str | None = Field(None, max_length=200)
    knowledge_revision: str | None = Field(None, max_length=128)
    unconfirmed: list[Unconfirmed] = Field(default_factory=list, max_length=20)
    evidence: list[Evidence] = Field(default_factory=list, max_length=100)


class CaseFields(ToolInput):
    quantity: float | None = Field(None, gt=0, le=1_000_000_000, allow_inf_nan=False)
    unit: str | None = Field(None, min_length=1, max_length=10)
    application: str | None = Field(None, max_length=200)
    destination: str | None = Field(None, min_length=1, max_length=120)
    sample_request: bool | None = None

    @field_validator("quantity")
    @classmethod
    def exact_database_quantity(cls, value):
        if value is not None and Decimal(str(value)).normalize().as_tuple().exponent < -6:
            raise ValueError("Quantity supports at most six decimal places")
        return value

    @model_validator(mode="after")
    def has_changes(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Supply at least one non-null field")
        return self


class CaseUpdateFields(CaseFields):
    product_description: str | None = Field(None, min_length=1, max_length=4000)

    @field_validator("product_description")
    @classmethod
    def nonblank_description(cls, value):
        if value is not None and not value.strip():
            raise ValueError("Product description must not be blank")
        return value


class PrepareDraft(ToolInput):
    message: str = Field(min_length=1, max_length=2000)
    product_context: ProductContext | None = None
    start_new: bool = False


class EditDraft(ToolInput):
    draft_id: UUIDText
    revision: int = Field(ge=1)
    fields: CaseFields


class CreateCase(ToolInput):
    draft_id: UUIDText
    revision: int = Field(ge=1)
    idempotency_key: UUIDText


class GetCase(ToolInput):
    case_id: UUIDText


class UpdateCase(GetCase):
    expected_version: int = Field(ge=1)
    fields: CaseUpdateFields


class CaseUpdateBody(ToolInput):
    expected_version: int = Field(ge=1)
    fields: CaseUpdateFields


class DiscoverAgents(GetCase):
    mandate_id: UUIDText


class QualificationPreviewBody(ToolInput):
    supplier_id: UUIDText
    mandate_id: UUIDText


class PreviewQualification(GetCase, QualificationPreviewBody):
    pass


class GetQualification(GetCase):
    qualification_id: UUIDText


class ConfirmationBody(ToolInput):
    confirmation_hash: ConfirmationHash


class ConfirmQualification(GetQualification, ConfirmationBody):
    pass


class QuotePreviewBody(ToolInput):
    qualification_id: UUIDText


class PreviewQuote(GetCase, QuotePreviewBody):
    pass


class GetQuote(GetCase):
    dispatch_id: UUIDText


class RequestQuote(GetQuote, ConfirmationBody):
    pass


class EmptyInput(ToolInput):
    pass
