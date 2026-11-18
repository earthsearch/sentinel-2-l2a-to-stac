"""Unit tests for individual task components.

All tests are local-only: no network, no live S3.  The session-wide
``_stub_stac_api`` fixture in conftest.py intercepts every STAC-API request;
``read_href`` and the module-level boto3 S3 clients are monkeypatched where
needed.
"""

import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import numpy as np
import pytest
import rasterio
import requests_mock as requests_mock_module
from botocore.exceptions import ClientError
from pystac import Asset, Item, MediaType
from pystac.extensions.file import FileExtension
from rasterio.transform import from_bounds
from returns.result import Failure, Success
from stactask.exceptions import InvalidInput

import sentinel_2_l2a_to_stac.task as task_module
from sentinel_2_l2a_to_stac.bands import (
    apply_asset_bands,
    ensure_band_extension_versions,
    get_asset_bands,
    resolve_asset_band_fields,
    set_asset_bands,
)
from sentinel_2_l2a_to_stac.cogify import (
    THUMBNAIL_ASSET_NAME,
    AssetMeasurement,
    CogFile,
    FileInfo,
    cogify,
    read_statistics,
    make_thumbnail,
)
from sentinel_2_l2a_to_stac.constants import (
    ALTERNATE_ASSETS_EXT,
    CANONICAL_L2A_IMAGE_PATHS,
)
from sentinel_2_l2a_to_stac.downgrade import downgrade_bands, downgrade_item
from sentinel_2_l2a_to_stac.metadata import parse_metadata
from sentinel_2_l2a_to_stac.safe import resolve_safe_layout
from sentinel_2_l2a_to_stac.task import (
    ASSET_FILENAMES,
    RasterMeasurements,
    Sentinel2ToStac,
    _earthsearch_href,
    _https_url,
    _parse_bucket_url,
    _validate_processing_baseline,
    find_existing_stac_doc_filename,
)

_BASELINE_SOURCE_METADATA = (
    Path(__file__).parent / "fixtures" / "source-metadata" / "tiles-19-T-DJ-2023-4-19-0"
)

# The Earth Search-style bucket the baseline_item_dict fixture (conftest.py)
# resolves its metadata_href against -- must match the literal there.
_BASELINE_BUCKET = "es-test-bucket"

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _minimal_task(payload_id: str = "test-unit") -> Sentinel2ToStac:
    """Minimal task instance — only needs metadata_href to pass validate()."""
    return Sentinel2ToStac(
        {
            "id": payload_id,
            "metadata_href": "s3://example-bucket/prefix/metadata.xml",
        },
        upload=False,
    )


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------

_S3_DIR = "s3://example-bucket/prefix"
_METADATA_HREF = f"{_S3_DIR}/metadata.xml"

_GRANULE_BYTES = b"<granule-metadata/>"
_PRODUCT_BYTES = b"<product-metadata/>"

_EXPECTED_HREFS = {
    f"{_S3_DIR}/product_metadata.xml": _PRODUCT_BYTES,
    f"{_S3_DIR}/metadata.xml": _GRANULE_BYTES,
}


def _make_download_task(
    tmp_path: Path, metadata_href: str = _METADATA_HREF
) -> Sentinel2ToStac:
    payload = {
        "metadata_href": metadata_href,
        "process": [
            {
                "id": "collection-0/workflow-workflow-1/item-1",
                "workflow": "workflow-1",
                "output_options": {"collections": {"collection-1": ".*"}},
                "tasks": {"sentinel-2-l2a-to-stac": {}},
            }
        ],
    }
    return Sentinel2ToStac(payload, workdir=tmp_path, upload=False)


def _fake_read_href_factory(calls: list[str]) -> Any:
    def _fake(self: Sentinel2ToStac, href: str) -> bytes:
        calls.append(href)
        return _EXPECTED_HREFS[href]

    return _fake


class _StubItem:
    """Minimal stand-in so process() can pass the is_newer and fileinfo stages.

    An empty `assets` dict lets apply_file_info iterate to a no-op.
    """

    id = "stub-item"
    collection_id = "stub-collection"
    assets: ClassVar[dict[str, Any]] = {}
    stac_version = "1.1.0"
    stac_extensions = "mock"

    def to_dict(self) -> dict[str, str]:
        return {"id": "stub-item"}


@dataclass(frozen=True)
class _StubMetadata:
    """Just enough of Metadata for process()'s processing-baseline gate and,
    for a SAFE (create_cogs=True) input, the post-cogify replace() rebuild.
    """

    metadata_dict: dict[str, str] = field(
        default_factory=lambda: {"s2:processing_baseline": "05.00"}
    )
    image_paths: list[str] = field(default_factory=list)
    image_media_type: str = "image/tiff"


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize metadata parsing + create_item + update_item +
    add_storage_and_alternates so download tests stay focused.

    The canned bytes above are not real Sentinel-2 metadata; those stages are
    covered by the item output / storage tests below against genuine local metadata.
    """
    monkeypatch.setattr(task_module, "parse_metadata", lambda *a, **k: _StubMetadata())
    monkeypatch.setattr(
        task_module, "create_item", lambda _workdir, metadata=None: _StubItem()
    )
    monkeypatch.setattr(Sentinel2ToStac, "data_geometry", lambda self, source: None)
    monkeypatch.setattr(
        Sentinel2ToStac, "fetch_source_images", lambda self, image_hrefs: None
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "measure_reference_images",
        lambda self, image_hrefs: RasterMeasurements(),
    )
    monkeypatch.setattr(
        Sentinel2ToStac, "measure_remote_statistics", lambda self, image_hrefs: {}
    )
    monkeypatch.setattr(Sentinel2ToStac, "update_item", lambda self, item: item)
    monkeypatch.setattr(
        Sentinel2ToStac, "add_storage_and_alternates", lambda self, item: item
    )
    # _StubItem is a bare stand-in, not a real pystac Item -- the reference-path
    # asset-rewriting helpers are exercised for real in the dedicated process()
    # tests below (against _synthetic_full_item), so no-op them here.
    monkeypatch.setattr(
        Sentinel2ToStac, "apply_earthsearch_hrefs", lambda self, item, s3_path: item
    )
    monkeypatch.setattr(
        Sentinel2ToStac, "add_thumbnail_asset", lambda self, item, s3_path: item
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "apply_file_info",
        lambda self, item, doc, measured: item,
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "list_bucket_filenames",
        lambda self, s3_path: set(ASSET_FILENAMES.values()),
    )


def test_download_fetches_both_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(Sentinel2ToStac, "read_href", _fake_read_href_factory(calls))
    _stub_pipeline(monkeypatch)
    task = _make_download_task(tmp_path)

    task.process()

    assert task.granule_metadata_xml_path.read_bytes() == _GRANULE_BYTES
    assert task.product_metadata_xml_path.read_bytes() == _PRODUCT_BYTES
    # Fetched directly from the granule prefix -- never a fallback elsewhere.
    assert set(calls) == set(_EXPECTED_HREFS)


def test_read_href_translates_nosuchkey_to_invalid_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(Bucket: str, Key: str, **kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "not found"}}, "GetObject"
        )

    monkeypatch.setattr(task_module._s3_client, "get_object", _raise)
    with pytest.raises(InvalidInput, match="Failed fetching href"):
        _make_download_task(tmp_path).read_href(
            "s3://example-bucket/does/not/exist.json"
        )


def test_read_href_reraises_other_client_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(Bucket: str, Key: str, **kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "nope"}}, "GetObject"
        )

    monkeypatch.setattr(task_module._s3_client, "get_object", _raise)
    with pytest.raises(ClientError):
        _make_download_task(tmp_path).read_href("s3://example-bucket/denied.json")


# ---------------------------------------------------------------------------
# bucket listing / existing-doc discovery / product-metadata resolution
# ---------------------------------------------------------------------------


def _fake_s3_client(keys: list[str]) -> Any:
    class _FakePaginator:
        def paginate(self, **kwargs: Any) -> Any:
            return [{"Contents": [{"Key": k} for k in keys]}]

    class _FakeClient:
        def get_paginator(self, name: str) -> Any:
            assert name == "list_objects_v2"
            return _FakePaginator()

    return _FakeClient()


def test_list_bucket_filenames_returns_basenames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        task_module,
        "_s3_client",
        _fake_s3_client(
            [
                "prefix/B02.tif",
                "prefix/tileInfo.json",
                "prefix/S2A_T19TDJ_L2A.json",
            ]
        ),
    )
    task = _minimal_task("test-list-bucket")
    assert task.list_bucket_filenames("s3://bucket/prefix") == {
        "B02.tif",
        "tileInfo.json",
        "S2A_T19TDJ_L2A.json",
    }


@pytest.mark.parametrize(
    ("prefix", "expected_key_prefix"),
    [
        ("s3://bucket", ""),
        ("s3://bucket/", ""),
        ("s3://bucket/X.SAFE", "X.SAFE/"),
        ("s3://bucket/X.SAFE/", "X.SAFE/"),
    ],
)
def test_list_files_never_lists_under_double_slash(
    monkeypatch: pytest.MonkeyPatch, prefix: str, expected_key_prefix: str
) -> None:
    listed_prefixes: list[str] = []

    class _RecordingPaginator:
        def paginate(self, **kwargs: Any) -> Any:
            listed_prefixes.append(kwargs["Prefix"])
            return [{"Contents": [{"Key": f"{kwargs['Prefix']}manifest.safe"}]}]

    class _RecordingClient:
        def get_paginator(self, name: str) -> Any:
            return _RecordingPaginator()

    monkeypatch.setattr(task_module, "_s3_client", _RecordingClient())
    task = _minimal_task("test-list-files")
    assert task.list_files(prefix) == [
        f"s3://bucket/{expected_key_prefix}manifest.safe"
    ]
    assert listed_prefixes == [expected_key_prefix]


def test_find_existing_stac_doc_filename_ignores_non_doc_files() -> None:
    # Only an exact `{item_id}.json` counts as the doc; any other JSON file
    # sitting alongside the COGs must never be mistaken for it.
    assert (
        find_existing_stac_doc_filename(
            {"metadata.xml", "some-other-file.json"}, "S2A_T19TDJ_L2A"
        )
        is None
    )


def test_load_existing_stac_doc_reads_via_read_href(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _fake_read_href(self: Sentinel2ToStac, href: str) -> bytes:
        calls.append(href)
        return json.dumps({"id": "S2A_T19TDJ_L2A"}).encode()

    monkeypatch.setattr(Sentinel2ToStac, "read_href", _fake_read_href)
    task = _minimal_task("test-load-doc")
    doc = task.load_existing_stac_doc("s3://bucket/prefix", "S2A_T19TDJ_L2A.json")
    assert doc == {"id": "S2A_T19TDJ_L2A"}
    assert calls == ["s3://bucket/prefix/S2A_T19TDJ_L2A.json"]


def test_resolve_image_hrefs_raises_when_cog_missing() -> None:
    bucket_filenames = set(ASSET_FILENAMES.values()) - {"B02.tif"}
    with pytest.raises(InvalidInput, match="Expected COG\\(s\\) not found"):
        Sentinel2ToStac.resolve_image_hrefs("s3://bucket/prefix", bucket_filenames)


def test_resolve_image_hrefs_returns_flat_earthsearch_layout() -> None:
    image_hrefs = Sentinel2ToStac.resolve_image_hrefs(
        "s3://bucket/prefix", set(ASSET_FILENAMES.values())
    )
    assert image_hrefs["blue"] == "s3://bucket/prefix/B02.tif"
    assert set(image_hrefs) == set(CANONICAL_L2A_IMAGE_PATHS)


def test_asset_filenames_map_matches_create_item_keys(
    baseline_item_dict: dict[str, Any],
) -> None:
    # ASSET_FILENAMES must cover exactly the canonical keys create_item produces
    # (thumbnail is added manually in the reference path, not by create_item).
    item = Item.from_dict(baseline_item_dict)
    assert set(ASSET_FILENAMES.keys()) == set(item.assets.keys()) | {"thumbnail"}


# ---------------------------------------------------------------------------
# reference path (create_cogs=False, existing doc present)
# ---------------------------------------------------------------------------


def _synthetic_item(keys: list[str]) -> Item:
    item = Item(
        id="test-item",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 4, 19, tzinfo=timezone.utc),
        properties={},
    )
    for key in keys:
        item.add_asset(key, Asset(href=f"placeholder-{key}", media_type="image/tiff"))
    return item


def test_apply_earthsearch_hrefs_rewrites_every_asset() -> None:
    item = _synthetic_item(["blue", "scl", "thumbnail"])
    result = _minimal_task("test-apply-hrefs").apply_earthsearch_hrefs(
        item, "s3://bucket/prefix"
    )
    assert (
        result.assets["blue"].href
        == "https://bucket.s3.us-west-2.amazonaws.com/prefix/B02.tif"
    )
    assert (
        result.assets["scl"].href
        == "https://bucket.s3.us-west-2.amazonaws.com/prefix/SCL.tif"
    )
    assert (
        result.assets["thumbnail"].href
        == "https://bucket.s3.us-west-2.amazonaws.com/prefix/L2A_PVI.jpg"
    )


def test_add_thumbnail_asset() -> None:
    item = _synthetic_item(["preview"])
    result = _minimal_task("test-add-thumbnail").add_thumbnail_asset(
        item, "s3://bucket/prefix"
    )
    thumb = result.assets["thumbnail"]
    assert thumb.roles == ["thumbnail"]
    assert thumb.media_type == MediaType.JPEG
    assert thumb.owner is result


def test_make_thumbnail_sets_asset_owner(tmp_path: Path) -> None:
    # Extension.ext(asset, add_if_missing=True) only registers the extension
    # URI on the Item when the asset has an owner, and apply_file_info
    # relies on that for the thumbnail.
    from PIL import Image

    preview = tmp_path / "L2A_PVI.tif"
    Image.new("RGB", (4, 4)).save(preview, "TIFF")
    item = Item(
        id="i",
        geometry=None,
        bbox=None,
        datetime=datetime(2024, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("preview", Asset(href=str(preview)))

    result = make_thumbnail(item)

    assert result.assets["thumbnail"].owner is result


def test_apply_file_info_reuses_from_doc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _synthetic_item(["blue"])
    item.assets["blue"].href = "s3://bucket/prefix/B02.tif"

    def _fail_if_called(self: Sentinel2ToStac, href: str) -> FileInfo:
        raise AssertionError(f"should not download when reusing: {href}")

    monkeypatch.setattr(Sentinel2ToStac, "remote_file_info", _fail_if_called)
    task = Sentinel2ToStac(
        {"id": "test-reuse", "metadata_href": "s3://bucket/prefix/x"},
        workdir=tmp_path,
        upload=False,
    )

    doc = {"assets": {"blue": {"file:size": 123, "file:checksum": "abc"}}}
    result = task.apply_file_info(item, doc, {})

    fext = FileExtension.ext(result.assets["blue"])
    assert fext.size == 123
    assert fext.checksum == "abc"


def test_apply_file_info_reuses_measured_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The footprint pass already hashed this raster; it must not be fetched again.
    item = _synthetic_item(["blue"])
    item.assets["blue"].href = "s3://bucket/prefix/B02.tif"

    def _fail_if_called(self: Sentinel2ToStac, href: str) -> FileInfo:
        raise AssertionError(f"should not download when measured: {href}")

    monkeypatch.setattr(Sentinel2ToStac, "remote_file_info", _fail_if_called)
    task = Sentinel2ToStac(
        {"id": "test-measured", "metadata_href": "s3://bucket/prefix/x"},
        workdir=tmp_path,
        upload=False,
    )

    measured = {"blue": AssetMeasurement(FileInfo(size=42, checksum="measured"))}
    result = task.apply_file_info(item, {"assets": {}}, measured)

    fext = FileExtension.ext(result.assets["blue"])
    assert fext.size == 42
    assert fext.checksum == "measured"


def test_apply_file_info_downloads_when_missing_from_doc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _synthetic_item(["blue"])
    item.assets["blue"].href = "s3://bucket/prefix/B02.tif"
    monkeypatch.setattr(
        Sentinel2ToStac,
        "remote_file_info",
        lambda self, href: FileInfo(size=14, checksum="fresh"),
    )
    task = Sentinel2ToStac(
        {"id": "test-download", "metadata_href": "s3://bucket/prefix/x"},
        workdir=tmp_path,
        upload=False,
    )

    result = task.apply_file_info(item, {"assets": {}}, {})

    fext = FileExtension.ext(result.assets["blue"])
    assert fext.size == 14
    assert fext.checksum == "fresh"


def test_apply_file_info_measures_metadata_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _synthetic_item(["granule_metadata"])
    item.assets["granule_metadata"].href = "s3://bucket/prefix/metadata.xml"
    monkeypatch.setattr(
        Sentinel2ToStac,
        "remote_file_info",
        lambda self, href: FileInfo(size=7, checksum="from-s3"),
    )
    task = Sentinel2ToStac(
        {"id": "test-cache", "metadata_href": "s3://bucket/prefix/x"},
        workdir=tmp_path,
        upload=False,
    )

    result = task.apply_file_info(item, {"assets": {}}, {})

    assert FileExtension.ext(result.assets["granule_metadata"]).size == 7


def test_apply_file_info_ignores_extra_doc_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _synthetic_item(["blue"])
    item.assets["blue"].href = "s3://bucket/prefix/B02.tif"
    monkeypatch.setattr(
        Sentinel2ToStac,
        "remote_file_info",
        lambda self, href: FileInfo(size=2, checksum="from-s3"),
    )
    task = Sentinel2ToStac(
        {"id": "test-extra", "metadata_href": "s3://bucket/prefix/x"},
        workdir=tmp_path,
        upload=False,
    )

    doc = {
        "assets": {
            "blue": {"file:size": 1, "file:checksum": "from-doc"},
            # "red" isn't one of item's own assets -- it must be ignored,
            # never consulted or otherwise acted on.
            "red": {"file:size": 999, "file:checksum": "should-not-be-used"},
        }
    }
    result = task.apply_file_info(item, doc, {})

    assert "red" not in result.assets
    fext = FileExtension.ext(result.assets["blue"])
    assert fext.size == 1
    assert fext.checksum == "from-doc"


def test_check_assets_in_bucket_raises_when_missing() -> None:
    item = _synthetic_item(["blue"])
    item.assets["blue"].href = "s3://bucket/prefix/B02.tif"
    with pytest.raises(InvalidInput, match="not found in the bucket"):
        _minimal_task("test-missing-from-bucket").check_assets_in_bucket(item, set())


_FULL_ITEM_ID = "S2A_T19TDJ_20230419T153818_L2A"
_FULL_ITEM_DOC_FILENAME = f"{_FULL_ITEM_ID}.json"


def _synthetic_full_item() -> Item:
    """An item shaped like update_item's output: every canonical asset key,
    plus what the freshness gate and update_item's collection lookup need."""
    item = Item(
        id=_FULL_ITEM_ID,
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 4, 19, tzinfo=timezone.utc),
        properties={"s2:generation_time": "2023-04-19T22:08:59.000000Z"},
    )
    item.collection_id = "sentinel-2-l2a"
    # create_item never produces a "thumbnail" asset -- only the reference
    # path (via add_thumbnail_asset) or the cog path (via make_thumbnail) do.
    for key, filename in ASSET_FILENAMES.items():
        if key == THUMBNAIL_ASSET_NAME:
            continue
        item.add_asset(key, Asset(href=f"local-{filename}", media_type="image/tiff"))
    return item


def _stub_pipeline_with_item(monkeypatch: pytest.MonkeyPatch, item: Item) -> None:
    monkeypatch.setattr(task_module, "parse_metadata", lambda *a, **k: _StubMetadata())
    monkeypatch.setattr(
        task_module, "create_item", lambda _workdir, metadata=None: item
    )
    monkeypatch.setattr(Sentinel2ToStac, "data_geometry", lambda self, source: None)
    monkeypatch.setattr(
        Sentinel2ToStac, "fetch_source_images", lambda self, image_hrefs: None
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "measure_reference_images",
        lambda self, image_hrefs: RasterMeasurements(),
    )
    monkeypatch.setattr(
        Sentinel2ToStac, "measure_remote_statistics", lambda self, image_hrefs: {}
    )
    monkeypatch.setattr(Sentinel2ToStac, "update_item", lambda self, item: item)
    monkeypatch.setattr(
        Sentinel2ToStac, "add_storage_and_alternates", lambda self, item: item
    )


_STUB_FILE_INFO = FileInfo(size=4, checksum="stub-checksum")


def _stub_metadata_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Sentinel2ToStac, "read_href", lambda self, href: b"<x/>")
    monkeypatch.setattr(
        Sentinel2ToStac, "remote_file_info", lambda self, href: _STUB_FILE_INFO
    )


def test_process_takes_reference_path_when_doc_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline_with_item(monkeypatch, _synthetic_full_item())
    _stub_metadata_reads(monkeypatch)
    monkeypatch.setattr(
        Sentinel2ToStac,
        "list_bucket_filenames",
        lambda self, s3_path: set(ASSET_FILENAMES.values()) | {_FULL_ITEM_DOC_FILENAME},
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "load_existing_stac_doc",
        lambda self, s3_path, filename: {"assets": {}},
    )

    upload_calls: list[list[str]] = []
    original_upload = Sentinel2ToStac.upload_item_assets_to_s3

    def _spy_upload(
        self: Sentinel2ToStac, item: Item, assets: list[str] | None = None
    ) -> Item:
        upload_calls.append(list(assets or []))
        return original_upload(self, item, assets)

    monkeypatch.setattr(Sentinel2ToStac, "upload_item_assets_to_s3", _spy_upload)

    result = _make_download_task(tmp_path).process()

    assert len(result) == 1
    # Every asset already lives in the bucket, so nothing is re-uploaded.
    assert upload_calls == [[]]
    out_item = result[0]
    assert out_item["assets"]["blue"]["href"].endswith("/B02.tif")
    assert "thumbnail" in out_item["assets"]
    assert out_item["assets"]["thumbnail"]["href"].endswith("/L2A_PVI.jpg")
    # No existing doc entries -> every asset is "missing from doc" -> measured.
    assert out_item["assets"]["blue"]["file:size"] == _STUB_FILE_INFO.size


def test_process_raises_when_thumbnail_missing_from_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline_with_item(monkeypatch, _synthetic_full_item())
    _stub_metadata_reads(monkeypatch)
    bucket_filenames = set(ASSET_FILENAMES.values()) - {"L2A_PVI.jpg"}
    monkeypatch.setattr(
        Sentinel2ToStac,
        "list_bucket_filenames",
        lambda self, s3_path: bucket_filenames | {_FULL_ITEM_DOC_FILENAME},
    )
    monkeypatch.setattr(
        Sentinel2ToStac,
        "load_existing_stac_doc",
        lambda self, s3_path, filename: {"assets": {}},
    )

    with pytest.raises(InvalidInput, match="not found in the bucket"):
        _make_download_task(tmp_path).process()


def test_process_safe_input_always_creates_cogs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A SAFE archive is never checked against a bucket listing at all -- COG
    # creation is unconditional, regardless of what (if anything) exists there.
    _stub_pipeline_with_item(monkeypatch, _synthetic_full_item())
    monkeypatch.setattr(
        Sentinel2ToStac,
        "resolve_source",
        lambda self: task_module.SourceProduct(
            prefix="/safe/root",
            image_hrefs={"blue": "/safe/root/B02.jp2"},
            bucket_filenames=set(),
            create_cogs=True,
        ),
    )
    cogify_calls: list[dict[str, str]] = []

    def _fake_cogify_source_images(
        self: Sentinel2ToStac, metadata: Any, image_hrefs: dict[str, str]
    ) -> dict[str, CogFile]:
        cogify_calls.append(image_hrefs)
        return {}

    monkeypatch.setattr(
        Sentinel2ToStac, "cogify_source_images", _fake_cogify_source_images
    )
    monkeypatch.setattr(task_module, "make_thumbnail", lambda item: item)

    task = Sentinel2ToStac(
        {"id": "test-safe-cogs", "safe_href": "/safe/root"},
        workdir=tmp_path,
        upload=False,
    )

    result = task.process()

    assert len(result) == 1
    assert cogify_calls == [{"blue": "/safe/root/B02.jp2"}]


# ---------------------------------------------------------------------------
# is_newer_than_existing
# ---------------------------------------------------------------------------

# Pinned in _check_is_newer so a STAC_API_URL set in the environment can't
# bypass the mock below.
_STAC_API_URL = "https://stac.example.com/v2"
_ITEM_URL = (
    f"{_STAC_API_URL}/collections/sentinel-2-l2a/items/S2A_T19TDJ_20230419T153818_L2A"
)
_BASELINE_GEN_TIME = "2023-04-19T22:08:59.000000Z"


def _check_is_newer(
    item: Item,
    *,
    status_code: int = 200,
    body: dict[str, Any] | None = None,
) -> Any:
    with (
        mock.patch.dict(os.environ, {"STAC_API_URL": _STAC_API_URL}),
        requests_mock_module.Mocker() as m,
    ):
        m.get(_ITEM_URL, status_code=status_code, text=json.dumps(body))
        return _minimal_task("regression-is-newer").is_newer_than_existing(item)


@pytest.mark.parametrize(
    "status_code, body, expected",
    [
        (404, None, Success(True)),
        (500, None, "Failure"),
        (200, {}, Success(True)),
        # Legacy key (`s2:generation_time`) on the existing Item.
        (
            200,
            {"properties": {"s2:generation_time": "2020-03-27T06:15:34Z"}},
            Success(True),
        ),
        (
            200,
            {"properties": {"s2:generation_time": _BASELINE_GEN_TIME}},
            Success(True),
        ),
        (
            200,
            {"properties": {"s2:generation_time": "2026-03-27T06:15:34Z"}},
            Success(False),
        ),
        # Renamed key (`processing:datetime`) on the existing Item.
        (
            200,
            {"properties": {"processing:datetime": "2020-03-27T06:15:34Z"}},
            Success(True),
        ),
        (
            200,
            {"properties": {"processing:datetime": _BASELINE_GEN_TIME}},
            Success(True),
        ),
        (
            200,
            {"properties": {"processing:datetime": "2026-03-27T06:15:34Z"}},
            Success(False),
        ),
        # Both present: the renamed key wins, so the legacy value is ignored.
        (
            200,
            {
                "properties": {
                    "processing:datetime": "2020-03-27T06:15:34Z",
                    "s2:generation_time": "2026-03-27T06:15:34Z",
                }
            },
            Success(True),
        ),
    ],
    ids=[
        "not-found",
        "server-error",
        "empty-body",
        "legacy-older",
        "legacy-same",
        "legacy-newer",
        "renamed-older",
        "renamed-same",
        "renamed-newer",
        "both-keys-renamed-wins",
    ],
)
def test_is_newer_than_existing(
    baseline_item_dict: dict[str, Any],
    status_code: int,
    body: dict[str, Any] | None,
    expected: Any,
) -> None:
    item = Item.from_dict(baseline_item_dict)
    result = _check_is_newer(item, status_code=status_code, body=body)
    if expected == "Failure":
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), Exception)
    else:
        assert result == expected


# ---------------------------------------------------------------------------
# item output / storage & alternates / URL helpers
# ---------------------------------------------------------------------------


def test_legacy_fields_absent(baseline_item_dict: dict[str, Any]) -> None:
    item = baseline_item_dict
    assert "providers" not in item["properties"]
    assert [link for link in item["links"] if link["rel"] == "license"] == []
    assert "classification:classes" not in item["assets"]["scl"]
    assert "eo:snow_cover" in item["properties"]
    assert not any("classification" in ext for ext in item["stac_extensions"])
    assert "proj:bbox" not in item["assets"]["blue"]


def test_storage_schemes_and_refs(baseline_item_dict: dict[str, Any]) -> None:
    # The baseline fixture simulates the existing-COGs flow: every asset is
    # rewritten to the Earth Search prefix, so only the "earthsearch" scheme
    # is ever produced -- this task never references any other bucket.
    item = baseline_item_dict
    assert (
        "https://stac-extensions.github.io/storage/v2.0.0/schema.json"
        in item["stac_extensions"]
    )
    _S3_SCHEME = {
        "type": "aws-s3",
        "platform": "https://{bucket}.s3.{region}.amazonaws.com",
        "region": "us-west-2",
        "requester_pays": False,
    }
    assert item["properties"]["storage:schemes"] == {
        "earthsearch": {**_S3_SCHEME, "bucket": _BASELINE_BUCKET},
    }
    assert "storage:platform" not in item["properties"]
    for name, asset in item["assets"].items():
        assert asset.get("storage:refs") == ["earthsearch"], name


_BASELINE_HTTPS = f"https://{_BASELINE_BUCKET}.s3.us-west-2.amazonaws.com/prefix"


def test_every_asset_has_https_href_and_s3_alternate(
    baseline_item_dict: dict[str, Any],
) -> None:
    item = baseline_item_dict
    assert ALTERNATE_ASSETS_EXT in item["stac_extensions"]
    for name, asset in item["assets"].items():
        filename = ASSET_FILENAMES[name]
        assert asset["href"] == f"{_BASELINE_HTTPS}/{filename}", name
        assert asset["alternate:name"] == "HTTPS", name
        assert asset["alternate"] == {
            "s3": {
                "href": f"s3://{_BASELINE_BUCKET}/prefix/{filename}",
                "alternate:name": "S3",
            }
        }, name


def test_v1_output_keeps_https_href_and_s3_alternate(
    baseline_item_dict: dict[str, Any],
) -> None:
    v1 = downgrade_item(baseline_item_dict)
    assert ALTERNATE_ASSETS_EXT in v1["stac_extensions"]
    blue = v1["assets"]["blue"]
    assert blue["href"] == f"{_BASELINE_HTTPS}/B02.tif"
    assert blue["alternate:name"] == "HTTPS"
    assert blue["alternate"] == {
        "s3": {
            "href": f"s3://{_BASELINE_BUCKET}/prefix/B02.tif",
            "alternate:name": "S3",
        }
    }


def test_add_storage_and_alternates_classifies_by_href() -> None:
    """Earth Search hrefs get the earthsearch scheme and an s3 alternate;
    local paths get the local scheme and no alternate."""
    item = Item(
        id="test",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    https = "https://earth-search-output.s3.us-west-2.amazonaws.com/a/b/x.tif"
    item.add_asset("es_asset", Asset(href=https))
    item.add_asset("es_asset_2", Asset(href=https.replace("x.tif", "y.tif")))
    item.add_asset("local_asset", Asset(href="/tmp/workdir/metadata.xml"))

    result = _minimal_task("test-storage").add_storage_and_alternates(item).to_dict()

    schemes = result["properties"]["storage:schemes"]
    assert set(schemes.keys()) == {"earthsearch", "local"}
    assert schemes["earthsearch"]["bucket"] == "earth-search-output"
    assert schemes["local"]["bucket"] == "local"
    assert all(s["type"] == "aws-s3" for s in schemes.values())
    assert any("storage" in ext for ext in result["stac_extensions"])

    assets = result["assets"]
    assert assets["es_asset"]["storage:refs"] == ["earthsearch"]
    assert assets["es_asset_2"]["storage:refs"] == ["earthsearch"]
    assert assets["local_asset"]["storage:refs"] == ["local"]

    es = result["assets"]["es_asset"]
    assert es["href"] == https
    assert es["alternate:name"] == "HTTPS"
    assert es["alternate"] == {
        "s3": {"href": "s3://earth-search-output/a/b/x.tif", "alternate:name": "S3"}
    }
    local = result["assets"]["local_asset"]
    assert local["href"] == "/tmp/workdir/metadata.xml"
    assert "alternate" not in local
    assert "alternate:name" not in local
    assert result["stac_extensions"].count(ALTERNATE_ASSETS_EXT) == 1


def test_add_storage_and_alternates_omits_extension_when_nothing_remote() -> None:
    item = Item(
        id="test",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("local_asset", Asset(href="/tmp/workdir/metadata.xml"))

    result = (
        _minimal_task("test-alternates-local")
        .add_storage_and_alternates(item)
        .to_dict()
    )

    assert ALTERNATE_ASSETS_EXT not in result.get("stac_extensions", [])


def test_add_storage_and_alternates_rejects_s3_href() -> None:
    # Unreachable via a payload (validate rejects `s3_urls`); defensive only.
    item = Item(
        id="test",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("es_asset", Asset(href="s3://earth-search-output/a/x.tif"))

    with pytest.raises(Exception, match="was not published as https"):
        _minimal_task("test-alternates-s3").add_storage_and_alternates(item)


def _remote_item(hrefs: dict[str, str]) -> Item:
    item = Item(
        id="test",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    for key, href in hrefs.items():
        item.add_asset(key, Asset(href=href))
    return item


def test_add_storage_and_alternates_merges_existing_alternate() -> None:
    https = "https://earth-search-output.s3.us-west-2.amazonaws.com/a/x.tif"
    item = _remote_item({"es_asset": https})
    mirror = {"href": "https://mirror.example.com/a/x.tif", "alternate:name": "M"}
    item.assets["es_asset"].extra_fields["alternate"] = {"mirror": mirror}

    result = _minimal_task("test-alternates-merge").add_storage_and_alternates(item)

    alternate = result.to_dict()["assets"]["es_asset"]["alternate"]
    assert alternate["mirror"] == mirror
    assert alternate["s3"]["href"] == "s3://earth-search-output/a/x.tif"


def test_add_storage_and_alternates_rejects_non_s3_https() -> None:
    item = _remote_item({"other": "https://example.com/a/x.tif"})
    with pytest.raises(ValueError, match="Not an s3:// or us-west-2 https S3 URL"):
        _minimal_task("test-non-s3").add_storage_and_alternates(item)


def test_add_storage_and_alternates_rejects_multiple_buckets() -> None:
    item = _remote_item(
        {
            "a": "https://bucket-a.s3.us-west-2.amazonaws.com/x.tif",
            "b": "https://bucket-b.s3.us-west-2.amazonaws.com/y.tif",
        }
    )
    with pytest.raises(Exception, match="Assets span multiple buckets"):
        _minimal_task("test-two-buckets").add_storage_and_alternates(item)


def test_add_storage_and_alternates_s3_alternate_uses_decoded_key() -> None:
    https = "https://earth-search-output.s3.us-west-2.amazonaws.com/a%20b/c%2Bd.tif"
    item = _remote_item({"es_asset": https})

    result = _minimal_task("test-decoded").add_storage_and_alternates(item)

    es = result.to_dict()["assets"]["es_asset"]
    assert es["href"] == https
    assert es["alternate"]["s3"]["href"] == "s3://earth-search-output/a b/c+d.tif"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("s3://bucket/a/b.tif", ("bucket", "a/b.tif")),
        (
            "https://bucket.s3.us-west-2.amazonaws.com/a/b.tif",
            ("bucket", "a/b.tif"),
        ),
        (
            "https://dotted.bucket.name.s3.us-west-2.amazonaws.com/a/b.tif",
            ("dotted.bucket.name", "a/b.tif"),
        ),
        # https keys are percent-decoded; s3:// keys are already raw.
        (
            "https://bucket.s3.us-west-2.amazonaws.com/a%20b/c%2Bd%25e%23f.tif",
            ("bucket", "a b/c+d%e#f.tif"),
        ),
        ("s3://bucket/a b/c+d%e#f.tif", ("bucket", "a b/c+d%e#f.tif")),
    ],
)
def test_parse_bucket_url_accepts_s3_and_virtual_hosted_https(
    url: str, expected: tuple[str, str]
) -> None:
    assert _parse_bucket_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        # Path-style S3.
        "https://s3.us-west-2.amazonaws.com/bucket/a/b.tif",
        # Another region.
        "https://bucket.s3.eu-central-1.amazonaws.com/a/b.tif",
        # Non-S3 https.
        "https://example.com/bucket/a/b.tif",
        # Local path.
        "/tmp/workdir/b.tif",
    ],
)
def test_parse_bucket_url_rejects_other_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Not an s3:// or us-west-2 https S3 URL"):
        _parse_bucket_url(url)


def test_parse_bucket_url_decode_false_keeps_raw_key() -> None:
    url = "https://bucket.s3.us-west-2.amazonaws.com/a%20b.tif"
    assert _parse_bucket_url(url, decode=False) == ("bucket", "a%20b.tif")


@pytest.mark.parametrize(
    "key",
    ["a/b.tif", "a b/c+d.tif", "a/100%.tif", "a/#1?.tif", "a/é.tif"],
)
def test_https_url_round_trips_through_parse(key: str) -> None:
    url = _https_url("bucket", key)
    assert url.startswith("https://bucket.s3.us-west-2.amazonaws.com/")
    assert " " not in url and "#" not in url and "?" not in url
    assert _parse_bucket_url(url) == ("bucket", key)


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("s3://bucket", "https://bucket.s3.us-west-2.amazonaws.com/B01.tif"),
        ("s3://bucket/", "https://bucket.s3.us-west-2.amazonaws.com/B01.tif"),
        ("s3://bucket/a/", "https://bucket.s3.us-west-2.amazonaws.com/a/B01.tif"),
        ("s3://bucket/a", "https://bucket.s3.us-west-2.amazonaws.com/a/B01.tif"),
        ("s3://bucket/a b", "https://bucket.s3.us-west-2.amazonaws.com/a%20b/B01.tif"),
        ("/data/prefix", "/data/prefix/B01.tif"),
    ],
)
def test_earthsearch_href_never_double_slashes(prefix: str, expected: str) -> None:
    assert _earthsearch_href(prefix, "B01.tif") == expected


# ---------------------------------------------------------------------------
# validate / upload
# ---------------------------------------------------------------------------


def _upload_payload(**upload_options: Any) -> dict[str, Any]:
    return {
        "id": "test-upload",
        "metadata_href": "s3://example-bucket/prefix/metadata.xml",
        "process": [
            {
                "upload_options": {
                    "path_template": "s3://out-bucket/${collection}/${id}",
                    **upload_options,
                },
                "tasks": {"sentinel-2-l2a-to-stac": {}},
            }
        ],
    }


def test_validate_rejects_s3_urls() -> None:
    with pytest.raises(InvalidInput, match="s3_urls"):
        Sentinel2ToStac(_upload_payload(s3_urls=True), upload=False)


def test_validate_rejects_collection_s3_urls() -> None:
    payload = _upload_payload()
    payload["process"][0]["collection_options"] = {
        "sentinel-2-l2a": {
            "upload_options": {"path_template": "s3://x/${id}", "s3_urls": True}
        }
    }
    with pytest.raises(InvalidInput, match="s3_urls"):
        Sentinel2ToStac(payload, upload=False)


class _StubS3:
    region: ClassVar[str] = ""
    buckets: ClassVar[list[str]] = []

    def get_bucket_region(self, bucket: str) -> str:
        _StubS3.buckets.append(bucket)
        return _StubS3.region


def _upload_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, region: str
) -> tuple[Sentinel2ToStac, Item, list[str]]:
    """Task with upload on, one local asset, and S3 + upload stubbed out."""
    monkeypatch.setattr(_StubS3, "region", region)
    monkeypatch.setattr(_StubS3, "buckets", [])
    monkeypatch.setattr(task_module, "s3", _StubS3)
    uploaded: list[str] = []

    def _fake_upload(self: Sentinel2ToStac, item: Item, keys: list[str]) -> Item:
        # stac-task's upload returns https with the key left unencoded.
        for key in keys:
            uploaded.append(key)
            item.assets[
                key
            ].href = "https://out-bucket.s3.us-west-2.amazonaws.com/c/a b+c.tif"
        return item

    monkeypatch.setattr(Sentinel2ToStac, "upload_item_assets_to_s3", _fake_upload)

    local_file = tmp_path / "B01.tif"
    local_file.write_bytes(b"fake")
    item = _remote_item({"blue": str(local_file)})
    item.collection_id = "sentinel-2-l2a"
    task = Sentinel2ToStac(_upload_payload(), workdir=tmp_path, upload=True)
    return task, item, uploaded


def test_upload_assets_rejects_other_region_before_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, item, uploaded = _upload_task(tmp_path, monkeypatch, "eu-central-1")
    with pytest.raises(InvalidInput, match="Upload bucket 'out-bucket' is in"):
        task.upload_assets(item)
    assert _StubS3.buckets == ["out-bucket"]
    assert uploaded == []


def test_upload_assets_encodes_uploaded_hrefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, item, uploaded = _upload_task(tmp_path, monkeypatch, "us-west-2")
    result = task.upload_assets(item)
    assert uploaded == ["blue"]
    assert (
        result.assets["blue"].href
        == "https://out-bucket.s3.us-west-2.amazonaws.com/c/a%20b%2Bc.tif"
    )


def test_upload_assets_skips_region_check_without_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_StubS3, "buckets", [])
    monkeypatch.setattr(task_module, "s3", _StubS3)
    local_file = tmp_path / "B01.tif"
    local_file.write_bytes(b"fake")
    item = _remote_item({"blue": str(local_file)})
    task = Sentinel2ToStac(_upload_payload(), workdir=tmp_path, upload=False)

    result = task.upload_assets(item)

    assert _StubS3.buckets == []
    assert result.assets["blue"].href == str(local_file)


# ---------------------------------------------------------------------------
# get_local_asset_keys
# ---------------------------------------------------------------------------


def test_get_local_asset_keys_selects_only_workdir_hrefs(tmp_path: Path) -> None:
    # Only assets whose href lives under the task workdir count as local. S3
    # hrefs and local paths *outside* the workdir are excluded. This is exactly
    # the key list handed to upload_item_assets_to_s3, so a misclassification
    # would upload (or skip) the wrong assets.
    task = Sentinel2ToStac(
        {"id": "test-local-keys", "metadata_href": "s3://example-bucket/x"},
        workdir=tmp_path,
        upload=False,
    )
    item = Item(
        id="test",
        geometry=None,
        bbox=None,
        datetime=datetime(2023, 4, 19, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("local_meta", Asset(href=str(tmp_path / "metadata.xml")))
    item.add_asset("local_cog", Asset(href=str(tmp_path / "R10m" / "B02.tif")))
    item.add_asset("remote", Asset(href="s3://example-bucket/prefix/B02.tif"))
    item.add_asset("outside", Asset(href="/some/other/dir/B01.tif"))

    assert task.get_local_asset_keys(item) == ["local_meta", "local_cog"]


# ---------------------------------------------------------------------------
# safe
# ---------------------------------------------------------------------------

_SAFE_ROOT = "/data/S2B_MSIL2A_20190704T103029_N0500_R108_T31SGV_20230624T153438.SAFE"
_SAFE_GRANULE = f"{_SAFE_ROOT}/GRANULE/L2A_T31SGV_A012146_20190704T103317"
_SAFE_LISTING = [
    f"{_SAFE_ROOT}/MTD_MSIL2A.xml",
    f"{_SAFE_ROOT}/INSPIRE.xml",
    f"{_SAFE_GRANULE}/MTD_TL.xml",
    f"{_SAFE_GRANULE}/QI_DATA/MSK_CLDPRB_20m.jp2",
    f"{_SAFE_GRANULE}/QI_DATA/MSK_CLDPRB_60m.jp2",
    f"{_SAFE_GRANULE}/QI_DATA/MSK_SNWPRB_20m.jp2",
    f"{_SAFE_GRANULE}/QI_DATA/MSK_DETFOO_B02.jp2",
    f"{_SAFE_GRANULE}/QI_DATA/T31SGV_20190704T103029_PVI.jp2",
] + [
    f"{_SAFE_GRANULE}/IMG_DATA/R{res}m/T31SGV_20190704T103029_{name}_{res}m.jp2"
    for res, names in (
        (10, ["AOT", "B02", "B03", "B04", "B08", "TCI", "WVP"]),
        (
            20,
            [
                "AOT",
                "B01",
                "B02",
                "B03",
                "B04",
                "B05",
                "B06",
                "B07",
                "B8A",
                "B11",
                "B12",
                "SCL",
                "TCI",
                "WVP",
            ],
        ),
        (60, ["AOT", "B01", "B09", "SCL", "TCI", "WVP"]),
    )
    for name in names
]


def test_resolve_safe_layout_maps_every_canonical_asset() -> None:
    layout = resolve_safe_layout(_SAFE_ROOT, _SAFE_LISTING)

    assert layout.product_metadata_href == f"{_SAFE_ROOT}/MTD_MSIL2A.xml"
    assert layout.granule_metadata_href == f"{_SAFE_GRANULE}/MTD_TL.xml"
    assert set(layout.image_hrefs) == set(CANONICAL_L2A_IMAGE_PATHS)
    # Native resolution wins where a band exists at several: B01 is 60m and
    # B02 is 10m, and TCI/SCL come from their published resolution.
    assert layout.image_hrefs["coastal"].endswith(
        "R60m/T31SGV_20190704T103029_B01_60m.jp2"
    )
    assert layout.image_hrefs["blue"].endswith(
        "R10m/T31SGV_20190704T103029_B02_10m.jp2"
    )
    assert layout.image_hrefs["visual"].endswith("_TCI_10m.jp2")
    assert layout.image_hrefs["scl"].endswith("_SCL_20m.jp2")
    assert layout.image_hrefs["cloud"].endswith("QI_DATA/MSK_CLDPRB_20m.jp2")
    assert layout.image_hrefs["snow"].endswith("QI_DATA/MSK_SNWPRB_20m.jp2")
    assert layout.image_hrefs["preview"].endswith("_PVI.jp2")


def test_resolve_safe_layout_raises_on_missing_file() -> None:
    listing = [h for h in _SAFE_LISTING if "MSK_SNWPRB_20m" not in h]
    with pytest.raises(InvalidInput, match="No file matching"):
        resolve_safe_layout(_SAFE_ROOT, listing)


# ---------------------------------------------------------------------------
# processing baseline / cogify_source_images / cogify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("processing_baseline", ["02.13", "04.99", "05.09", "06.00"])
def test_unsupported_baseline_raises(processing_baseline: str) -> None:
    with pytest.raises(
        InvalidInput,
        match=rf"Invalid processing baseline \({processing_baseline}\)",
    ):
        _validate_processing_baseline(processing_baseline)


@pytest.mark.parametrize("processing_baseline", ["05.00", "05.08", "05.10", "05.99"])
def test_supported_baseline_does_not_raise(processing_baseline: str) -> None:
    _validate_processing_baseline(processing_baseline)


def test_cogify_source_images_covers_the_canonical_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = parse_metadata(str(_BASELINE_SOURCE_METADATA))
    metadata.metadata_dict["s2:processing_baseline"] = "05.00"

    monkeypatch.setattr(
        Sentinel2ToStac, "fetch_source_images", lambda self, image_hrefs: None
    )
    monkeypatch.setattr(
        task_module,
        "cogify",
        lambda asset_name, asset: CogFile(
            Path(asset.href).with_suffix(".tif"),
            AssetMeasurement(FileInfo(1, "a")),
        ),
    )

    cogs = _minimal_task("test-cogify").cogify_source_images(
        metadata, {k: f"s3://bucket/{v}" for k, v in CANONICAL_L2A_IMAGE_PATHS.items()}
    )

    assert set(cogs) == set(CANONICAL_L2A_IMAGE_PATHS)
    assert cogs["blue"].filename == "B02.tif"
    assert cogs["cloud"].filename == "CLD_20m.tif"


def test_fetch_source_images_renames_to_canonical_filenames(tmp_path: Path) -> None:
    # A SAFE archive names its images after the tile and sensing time; they
    # must land in the workdir under the canonical flat filenames.
    safe_dir = tmp_path / "safe"
    safe_dir.mkdir()
    (safe_dir / "T31SGV_20190704T103029_B02_10m.jp2").write_bytes(b"blue")
    (safe_dir / "MSK_CLDPRB_20m.jp2").write_bytes(b"cloud")

    workdir = tmp_path / "work"
    workdir.mkdir()
    task = Sentinel2ToStac(
        {"id": "test-fetch", "safe_href": str(safe_dir)},
        workdir=workdir,
        upload=False,
    )

    task.fetch_source_images(
        {
            "blue": str(safe_dir / "T31SGV_20190704T103029_B02_10m.jp2"),
            "cloud": str(safe_dir / "MSK_CLDPRB_20m.jp2"),
        }
    )

    assert (workdir / "B02.jp2").read_bytes() == b"blue"
    assert (workdir / "CLD_20m.jp2").read_bytes() == b"cloud"


def test_measure_reference_images_discards_each_raster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reference path must not accumulate imagery in the workdir: each
    # raster is hashed and deleted before the next one is fetched.
    source = tmp_path / "source"
    source.mkdir()
    _make_synthetic_raster(source / "B02.tif")
    workdir = tmp_path / "work"
    workdir.mkdir()

    held: list[int] = []

    def _fake_fetch(self: Sentinel2ToStac, image_hrefs: dict[str, str]) -> None:
        for key, href in image_hrefs.items():
            shutil.copy(href, workdir / task_module.CANONICAL_IMAGE_FILENAMES[key])
        held.append(len(list(workdir.iterdir())))

    monkeypatch.setattr(Sentinel2ToStac, "fetch_source_images", _fake_fetch)
    task = Sentinel2ToStac(
        {"id": "test-measure", "metadata_href": _METADATA_HREF},
        workdir=workdir,
        upload=False,
    )

    measured = task.measure_reference_images(
        {
            "blue": str(source / "B02.tif"),
            # Not reflectance bands: never fetched or read here (neither file
            # exists, so any read would fail). AOT's stats come later, from
            # measure_remote_statistics after the freshness gate.
            "aot": str(source / "AOT.tif"),
            "scl": str(source / "SCL.tif"),
        }
    )

    assert set(measured.assets) == {"blue"}
    blue = measured.assets["blue"]
    assert blue.file_info is not None
    assert blue.file_info.size == (source / "B02.tif").stat().st_size
    assert blue.file_info.checksum
    assert blue.statistics is not None
    assert held == [1]
    assert list(workdir.iterdir()) == []


def test_measure_reference_images_fetches_and_footprints_only_reflectance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _make_synthetic_raster(source / "B02.tif")

    fetched: list[str] = []

    def _fake_fetch(self: Sentinel2ToStac, image_hrefs: dict[str, str]) -> None:
        for key, href in image_hrefs.items():
            fetched.append(key)
            shutil.copy(href, tmp_path / task_module.CANONICAL_IMAGE_FILENAMES[key])

    footprinted: list[str] = []

    def _fake_footprint(hrefs: Any) -> None:
        footprinted.extend(Path(h).name for h in hrefs)

    monkeypatch.setattr(Sentinel2ToStac, "fetch_source_images", _fake_fetch)
    monkeypatch.setattr(task_module, "data_footprint", _fake_footprint)
    task = Sentinel2ToStac(
        {"id": "test-footprint", "metadata_href": _METADATA_HREF},
        workdir=tmp_path,
        upload=False,
    )

    measured = task.measure_reference_images(
        {"blue": str(source / "B02.tif"), "wvp": str(source / "WVP.tif")}
    )

    assert fetched == ["blue"]
    assert [n.split(".")[0] for n in footprinted] == ["B02"]
    assert set(measured.assets) == {"blue"}


def test_measure_remote_statistics_reads_only_non_reflectance_stats_assets(
    tmp_path: Path,
) -> None:
    for name in ("AOT", "WVP"):
        _make_synthetic_raster(tmp_path / f"{name}.tif", nodata=0)
    task = _minimal_task("test-remote-stats")

    # B02/SCL don't exist, so reading either would raise.
    statistics = task.measure_remote_statistics(
        {
            "blue": str(tmp_path / "B02.tif"),
            "scl": str(tmp_path / "SCL.tif"),
            "aot": str(tmp_path / "AOT.tif"),
            "wvp": str(tmp_path / "WVP.tif"),
        }
    )

    assert set(statistics) == {"aot", "wvp"}
    assert all(m.file_info is None for m in statistics.values())


def test_process_skips_remote_statistics_when_not_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline_with_item(monkeypatch, _synthetic_full_item())
    _stub_metadata_reads(monkeypatch)
    monkeypatch.setattr(
        Sentinel2ToStac,
        "list_bucket_filenames",
        lambda self, s3_path: set(ASSET_FILENAMES.values()),
    )
    monkeypatch.setattr(
        Sentinel2ToStac, "is_newer_than_existing", lambda self, item: Success(False)
    )
    remote_calls: list[dict[str, str]] = []

    def _spy(self: Sentinel2ToStac, image_hrefs: dict[str, str]) -> dict[str, Any]:
        remote_calls.append(image_hrefs)
        return {}

    monkeypatch.setattr(Sentinel2ToStac, "measure_remote_statistics", _spy)

    assert _make_download_task(tmp_path).process() == []
    assert remote_calls == []


def _make_synthetic_raster(
    path: Path,
    *,
    width: int = 64,
    height: int = 64,
    nodata: int | None = None,
    data: np.ndarray | None = None,
) -> None:
    transform = from_bounds(0.0, 0.0, 1.0, 1.0, width, height)
    profile = {
        "driver": "GTiff",
        "dtype": "uint16",
        "width": width,
        "height": height,
        "count": 1,
        "crs": "EPSG:32619",
        "transform": transform,
        "nodata": nodata,
    }
    if data is None:
        data = np.arange(width * height, dtype=np.uint16).reshape(1, height, width)
    with rasterio.open(str(path), "w", **profile) as dst:
        dst.write(data)


def test_cogify_produces_valid_cog(tmp_path: Path) -> None:
    # Use a GeoTIFF with a .jp2 extension — rasterio doesn't validate the
    # extension, and JP2 encode/decode adds unnecessary test complexity.
    src_path = tmp_path / "B01.jp2"
    _make_synthetic_raster(src_path, width=64, height=64)

    cog = cogify("coastal", Asset(href=str(src_path), media_type="image/jp2"))

    assert cog.path.suffix == ".tif"
    assert cog.filename == "B01.tif"
    assert cog.measurement.file_info is not None
    assert cog.measurement.file_info.checksum
    assert cog.measurement.file_info.size > 0
    # arange data with no nodata: every pixel is valid.
    values = np.arange(64 * 64, dtype="float64")
    assert cog.measurement.statistics == {
        "minimum": 0.0,
        "maximum": float(values.max()),
        "mean": round(float(values.mean()), 4),
        "stddev": round(float(values.std()), 4),
        "valid_percent": 100.0,
    }

    with rasterio.open(str(cog.path)) as ds:
        assert ds.count == 1
        assert ds.width == 64
        assert ds.height == 64


def test_cogify_skips_statistics_for_non_statistics_assets(tmp_path: Path) -> None:
    # SCL/cloud/snow/visual stats are never published, so cogify never reads
    # them back (and a stats problem on one can't fail the task).
    src_path = tmp_path / "SCL.jp2"
    _make_synthetic_raster(src_path)

    cog = cogify("scl", Asset(href=str(src_path), media_type="image/jp2"))

    assert cog.measurement.statistics is None


# ---------------------------------------------------------------------------
# statistics
# ---------------------------------------------------------------------------


def test_read_statistics_computes_exact_excluding_nodata(tmp_path: Path) -> None:
    data = np.arange(64 * 64, dtype=np.uint16).reshape(1, 64, 64)
    data[:, :32] = 0  # top half is nodata
    path = tmp_path / "B02.tif"
    _make_synthetic_raster(path, nodata=0, data=data)

    valid = data[data != 0].astype("float64")
    assert read_statistics(path) == {
        "minimum": float(valid.min()),
        "maximum": float(valid.max()),
        "mean": round(float(valid.mean()), 4),
        "stddev": round(float(valid.std()), 4),
        "valid_percent": 50.0,
    }
    # Computing must not leave a PAM sidecar behind in the workdir.
    assert [p.name for p in tmp_path.iterdir()] == ["B02.tif"]


def test_read_statistics_prefers_stored_tags(tmp_path: Path) -> None:
    # COGs from write_cog/legacy carry exact STATISTICS_* tags; those are
    # returned as-is (header read) rather than recomputed from pixels.
    path = tmp_path / "B02.tif"
    _make_synthetic_raster(path, nodata=0)
    with rasterio.open(path, "r+") as dst:
        dst.update_tags(
            1,
            STATISTICS_MINIMUM="1",
            STATISTICS_MAXIMUM="2",
            STATISTICS_MEAN="1.234567",
            STATISTICS_STDDEV="0.5",
            STATISTICS_VALID_PERCENT="99.5",
        )

    assert read_statistics(path) == {
        "minimum": 1.0,
        "maximum": 2.0,
        "mean": 1.2346,
        "stddev": 0.5,
        "valid_percent": 99.5,
    }


def test_read_statistics_all_nodata_returns_none(tmp_path: Path) -> None:
    # GDAL reports an all-nodata band as zeros rather than raising.
    path = tmp_path / "B02.tif"
    _make_synthetic_raster(path, nodata=0, data=np.zeros((1, 64, 64), np.uint16))

    assert read_statistics(path) is None


def test_read_statistics_recomputes_when_valid_percent_missing(
    tmp_path: Path,
) -> None:
    # Stored tags from GDAL < 3.2 (or other tooling) lack VALID_PERCENT;
    # they're ignored in favour of an exact recompute rather than failing.
    path = tmp_path / "WVP.tif"
    _make_synthetic_raster(path)
    with rasterio.open(path, "r+") as dst:
        dst.update_tags(
            1,
            STATISTICS_MINIMUM="1",
            STATISTICS_MAXIMUM="2",
            STATISTICS_MEAN="1.5",
            STATISTICS_STDDEV="0.5",
        )

    values = np.arange(64 * 64, dtype="float64")
    assert read_statistics(path) == {
        "minimum": 0.0,
        "maximum": float(values.max()),
        "mean": round(float(values.mean()), 4),
        "stddev": round(float(values.std()), 4),
        "valid_percent": 100.0,
    }


def test_read_statistics_recomputes_when_approximate(tmp_path: Path) -> None:
    path = tmp_path / "AOT.tif"
    _make_synthetic_raster(path)
    with rasterio.open(path, "r+") as dst:
        dst.update_tags(
            1,
            STATISTICS_APPROXIMATE="YES",
            STATISTICS_MINIMUM="1",
            STATISTICS_MAXIMUM="2",
            STATISTICS_MEAN="1.5",
            STATISTICS_STDDEV="0.5",
            STATISTICS_VALID_PERCENT="100",
        )

    stats = read_statistics(path)

    assert stats is not None
    assert stats["minimum"] == 0.0
    assert stats["maximum"] == float(64 * 64 - 1)


def test_asset_statistics_raises_invalid_input_for_unreadable_cog(
    tmp_path: Path,
) -> None:
    # A corrupt upstream COG is the input's fault, not a retryable failure.
    path = tmp_path / "AOT.tif"
    path.write_bytes(b"not a tiff")

    with pytest.raises(InvalidInput, match="Cannot read statistics"):
        Sentinel2ToStac.asset_statistics(path)


def test_apply_statistics_sets_asset_level_field() -> None:
    item = _synthetic_full_item()
    stats = {
        "minimum": 1.0,
        "maximum": 2.0,
        "mean": 1.5,
        "stddev": 0.5,
        "valid_percent": 100.0,
    }

    _minimal_task("test-apply-stats").apply_statistics(
        # scl is outside STATISTICS_ASSET_KEYS; green has no valid pixels.
        item,
        {
            "blue": AssetMeasurement(statistics=stats),
            "scl": AssetMeasurement(statistics=stats),
            "green": AssetMeasurement(),
        },
    )

    assert item.assets["blue"].extra_fields["statistics"] == stats
    assert "statistics" not in item.assets["scl"].extra_fields
    assert "statistics" not in item.assets["green"].extra_fields


def test_downgrade_moves_statistics_into_raster_bands() -> None:
    stats = {"minimum": 1.0, "maximum": 2.0}
    item: dict[str, Any] = {
        "assets": {"blue": {"href": "x", "data_type": "uint16", "statistics": stats}}
    }

    downgrade_bands(item)

    assert item["assets"]["blue"]["raster:bands"] == [
        {"data_type": "uint16", "statistics": stats}
    ]
    assert "statistics" not in item["assets"]["blue"]


def test_process_cog_path_applies_statistics_to_statistics_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pipeline_with_item(monkeypatch, _synthetic_full_item())
    monkeypatch.setattr(
        Sentinel2ToStac,
        "resolve_source",
        lambda self: task_module.SourceProduct(
            prefix="/safe/root",
            image_hrefs={},
            bucket_filenames=set(),
            create_cogs=True,
        ),
    )
    stats = {
        "minimum": 1.0,
        "maximum": 4095.0,
        "mean": 2048.0,
        "stddev": 1182.0,
        "valid_percent": 99.9756,
    }
    # scl carries stats too, to prove the STATISTICS_ASSET_KEYS filter.
    cogs = {
        key: CogFile(
            tmp_path / ASSET_FILENAMES[key], AssetMeasurement(FileInfo(1, "c"), stats)
        )
        for key in ("blue", "scl")
    }
    monkeypatch.setattr(
        Sentinel2ToStac,
        "cogify_source_images",
        lambda self, metadata, image_hrefs: cogs,
    )
    monkeypatch.setattr(task_module, "make_thumbnail", lambda item: item)
    monkeypatch.setattr(
        Sentinel2ToStac, "remote_file_info", lambda self, href: _STUB_FILE_INFO
    )

    task = Sentinel2ToStac(
        {"id": "test-cog-stats", "safe_href": "/safe/root"},
        workdir=tmp_path,
        upload=False,
    )
    [out] = task.process()

    assert out["assets"]["blue"]["statistics"] == stats
    assert "statistics" not in out["assets"]["scl"]
    # COG file info comes from cogify; everything else is measured.
    assert out["assets"]["blue"]["file:checksum"] == "c"
    assert out["assets"]["aot"]["file:checksum"] == _STUB_FILE_INFO.checksum


def test_logger_prefixes_payload_id(caplog: pytest.LogCaptureFixture) -> None:
    # stactask 0.7.0 installs a TaskLoggerAdapter in Task.__init__ that
    # prefixes every log line with the payload id. Guard against a future
    # stactask change silently dropping the prefix from production logs.
    task = Sentinel2ToStac(
        {"id": "test-payload-123", "metadata_href": "x"}, upload=False
    )
    with caplog.at_level(logging.INFO):
        task.logger.info("processing tile")
    assert "[test-payload-123] processing tile" in caplog.text


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        ({"processing:datetime": "2026-01-02T00:00:00Z"}, "2026-01-02T00:00:00Z"),
        ({"s2:generation_time": "2025-01-02T00:00:00Z"}, "2025-01-02T00:00:00Z"),
        ({"processing:datetime": None}, ""),
        ({"processing:datetime": None, "s2:generation_time": "2025"}, "2025"),
        ({"processing:datetime": 1.5}, ""),
        ({}, ""),
    ],
)
def test_generation_time(properties: dict[str, Any], expected: str) -> None:
    assert task_module._generation_time(properties) == expected


# ---------------------------------------------------------------------------
# bands.py shim contract: must hold before and after adopting pystac's native
# bands API (see DEVELOPMENT.md, "Removing the bands shim").
# ---------------------------------------------------------------------------


def test_bands_shim_still_needed() -> None:
    """Tripwire: fails when a pystac bump brings native bands or eo/raster 2.0.

    That's the cue to follow DEVELOPMENT.md, "Removing the bands shim", and
    then delete this test.
    """
    import pystac
    from pystac.extensions import eo, raster

    hint = 'see DEVELOPMENT.md, "Removing the bands shim"'
    assert not hasattr(pystac, "Band"), f"pystac now ships Band; {hint}"
    assert not hasattr(pystac.Asset, "bands"), f"pystac now has Asset.bands; {hint}"
    assert eo.SCHEMA_URI.endswith("/eo/v1.1.0/schema.json"), (
        f"pystac-ext-eo now targets {eo.SCHEMA_URI}; {hint}"
    )
    assert raster.SCHEMA_URI.endswith("/raster/v1.1.0/schema.json"), (
        f"pystac-ext-raster now targets {raster.SCHEMA_URI}; {hint}"
    )


def test_asset_bands_round_trip_serializes_as_stac_1_1_bands() -> None:
    bands = [
        {"name": "B04", "eo:common_name": "red", "raster:scale": 0.0001},
        {"name": "B03", "eo:common_name": "green", "nodata": 0},
    ]
    asset = Asset(href="x.tif")
    set_asset_bands(asset, bands)

    assert get_asset_bands(asset) == bands
    assert asset.to_dict()["bands"] == bands


def test_asset_bands_absent_and_removed() -> None:
    asset = Asset(href="x.tif")
    assert get_asset_bands(asset) is None

    set_asset_bands(asset, [{"name": "B04"}])
    set_asset_bands(asset, None)
    assert get_asset_bands(asset) is None
    assert "bands" not in asset.to_dict()


def test_asset_bands_not_inherited_from_owning_item() -> None:
    # resolve_asset_band_fields uses get_asset_bands to tell single- from
    # multi-band assets, so it
    # must return only the asset's own bands, even if the Item has some.
    item = Item(
        id="i",
        geometry=None,
        bbox=None,
        datetime=datetime(2024, 1, 1, tzinfo=timezone.utc),
        properties={"bands": [{"name": "item-level"}]},
    )
    asset = Asset(href="x.tif")
    item.add_asset("a", asset)

    assert get_asset_bands(asset) is None


def test_ensure_band_extension_versions_bumps_only_eo_and_raster() -> None:
    item = Item(
        id="i",
        geometry=None,
        bbox=None,
        datetime=datetime(2024, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.stac_extensions = [
        "https://stac-extensions.github.io/eo/v1.1.0/schema.json",
        "https://stac-extensions.github.io/raster/v1.1.0/schema.json",
        "https://stac-extensions.github.io/file/v2.1.0/schema.json",
        "https://example.com/raster/tiles/v1.0.0/schema.json",
    ]
    ensure_band_extension_versions(item)
    assert item.stac_extensions == [
        "https://stac-extensions.github.io/eo/v2.0.0/schema.json",
        "https://stac-extensions.github.io/raster/v2.0.0/schema.json",
        "https://stac-extensions.github.io/file/v2.1.0/schema.json",
        "https://example.com/raster/tiles/v1.0.0/schema.json",
    ]


def test_apply_asset_bands_single_band_flattens_onto_asset() -> None:
    asset = Asset(href="x.tif")
    apply_asset_bands(asset, [{"nodata": 0, "raster:scale": 0.001}])

    assert get_asset_bands(asset) is None
    assert asset.to_dict()["raster:scale"] == 0.001
    assert resolve_asset_band_fields(asset, ["raster:scale", "raster:offset"]) == [
        {"raster:scale": 0.001, "raster:offset": None}
    ]


def test_apply_asset_bands_multi_band_moves_shared_fields_up() -> None:
    asset = Asset(href="x.tif")
    apply_asset_bands(
        asset,
        [
            {"name": "B04", "nodata": 0, "raster:scale": 0.0001},
            {"name": "B03", "nodata": 0, "raster:scale": 0.0002},
        ],
    )

    assert asset.extra_fields["nodata"] == 0
    assert get_asset_bands(asset) == [
        {"name": "B04", "raster:scale": 0.0001},
        {"name": "B03", "raster:scale": 0.0002},
    ]
    assert resolve_asset_band_fields(asset, ["nodata", "raster:scale"]) == [
        {"nodata": 0, "raster:scale": 0.0001},
        {"nodata": 0, "raster:scale": 0.0002},
    ]


def test_resolve_asset_band_fields_none_without_band_info() -> None:
    assert resolve_asset_band_fields(Asset(href="x.tif"), ["raster:scale"]) is None
