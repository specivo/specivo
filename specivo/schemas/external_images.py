"""The external images policy as the admin API reads and writes it."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from specivo.services.external_images import MAX_SITE_LENGTH, MAX_SITES, ExternalImagesMode


class ExternalImagesSettings(BaseModel):
    """``/api/v1/admin/settings/external-images/``: what happens to images from other sites.

    ``mode`` is ``blocked`` (the default: readers get a link instead),
    ``allowlist`` (images from ``sites`` load inline, and the CSP ``img-src``
    lists them) or ``copy`` (the worker downloads every other image once and
    Specivo serves its copy; ``sites`` still load inline). ``sites`` holds
    ``scheme://host[:port]`` entries, a host may start with ``*.`` for its
    subdomains; it is kept in every mode.
    """

    model_config = ConfigDict(extra="forbid")

    mode: ExternalImagesMode = ExternalImagesMode.BLOCKED
    sites: list[Annotated[str, StringConstraints(max_length=MAX_SITE_LENGTH)]] = Field(
        default_factory=list, max_length=MAX_SITES * 2
    )
