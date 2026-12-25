"""The external images policy as the admin API reads and writes it."""

from pydantic import BaseModel, ConfigDict, Field

from specivo.services.external_images import MAX_SITES, ExternalImagesMode


class ExternalImagesSettings(BaseModel):
    """``/api/v1/admin/settings/external-images/``: what happens to images from other sites.

    ``mode`` is ``blocked`` (the default: readers get a link instead) or
    ``allowlist`` (images from ``sites`` load inline, and the CSP ``img-src``
    lists them). ``sites`` holds ``scheme://host[:port]`` entries, a host may
    start with ``*.`` for its subdomains; it is kept in both modes.
    """

    model_config = ConfigDict(extra="forbid")

    mode: ExternalImagesMode = ExternalImagesMode.BLOCKED
    sites: list[str] = Field(default_factory=list, max_length=MAX_SITES * 2)
