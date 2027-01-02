"""Public, authenticated image-list response; never expose storage coordinates."""
from pydantic import BaseModel, ConfigDict


class ImageAttachmentDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    image_url: str
    mime_type: str
    filename: str


class ImageAttachmentListOut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[ImageAttachmentDescriptor]
    legacy_pending: bool
