"""The ``GET /v1/capabilities`` answer as Specivo keeps it: known fields only, every size bounded.

The snapshot is stored on the connection row and shown to administrators, so
an answer is never kept as the service sent it. :func:`parse_capabilities`
validates it against :class:`Capabilities` and returns only the fields named
here; unknown fields (a newer service) are dropped, and free-form objects of
the contract (a model's ``capabilities``, ``devices``, ``licence``) are not
kept at all. Strings, lists and numbers are bounded, so a misbehaving service
cannot fill the row or the admin answer. Values the contract lists as known
(``x-known-values``) stay plain bounded strings: a newer service may add one.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

#: A name, id or code of the contract.
Name = Annotated[str, Field(min_length=1, max_length=200)]
_Count = Annotated[int, Field(ge=0, le=1_000_000)]
_Bytes = Annotated[int, Field(ge=0, le=2**62)]
_LIST_MAX = 500


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Pool(_Part):
    name: Name
    available: Name | None = None
    workers: _Count = 0


class Model(_Part):
    id: Name
    label: Annotated[str, Field(max_length=200)] = ""
    kind: Name | None = None
    location: Name | None = None
    tier: Name | None = None
    languages: list[Name] = Field(default_factory=list, max_length=_LIST_MAX)
    pools: list[Name] = Field(default_factory=list, max_length=_LIST_MAX)
    gated: bool = False
    status: Name | None = None
    size_bytes: _Bytes | None = None


class Language(_Part):
    code: Annotated[str, Field(min_length=1, max_length=35)]
    recognizers: list[Name] = Field(default_factory=list, max_length=_LIST_MAX)
    aligners: list[Name] = Field(default_factory=list, max_length=_LIST_MAX)
    language_id: bool = False
    punctuators: list[Name] = Field(default_factory=list, max_length=_LIST_MAX)
    word_unit: Name | None = None


class Features(_Part):
    diarization: bool = False
    language_detection: bool = False
    word_timings: bool = False
    url_fetch: bool = False
    remote_engines: bool = False
    streaming: bool = False


class Limits(_Part):
    max_upload_bytes: _Bytes


class Preset(_Part):
    name: Name
    status: Name


class Format(_Part):
    codec: Name
    container: Name
    default_sample_rate: _Count | None = None
    default_kbps_per_channel: _Count | None = None
    status: Name


class Capabilities(_Part):
    """What the deployment can run now (the fields Specivo uses or shows)."""

    transcript_format_versions: list[Annotated[int, Field(ge=0, le=10_000)]] = Field(max_length=100)
    pools: list[Pool] = Field(default_factory=list, max_length=_LIST_MAX)
    models: list[Model] = Field(default_factory=list, max_length=_LIST_MAX)
    languages: list[Language] = Field(default_factory=list, max_length=_LIST_MAX)
    tiers: list[Name] = Field(default_factory=list, max_length=100)
    features: Features
    limits: Limits
    conversion_presets: list[Preset] = Field(default_factory=list, max_length=100)
    conversion_formats: list[Format] = Field(default_factory=list, max_length=100)


class CapabilitiesError(ValueError):
    """The answer is not a capabilities object of the contract; the message names the fields, never their values."""


def parse_capabilities(raw: Any) -> dict[str, Any]:
    """The answer reduced to :class:`Capabilities`, JSON-ready; :class:`CapabilitiesError` when it does not fit."""
    try:
        model = Capabilities.model_validate(raw)
    except ValidationError as exc:
        fields = sorted({".".join(str(part) for part in error["loc"]) or "(answer)" for error in exc.errors()})
        shown = ", ".join(fields[:5]) + (", ..." if len(fields) > 5 else "")
        raise CapabilitiesError(f"The capabilities do not match the contract ({shown})") from None
    return model.model_dump(mode="json")
