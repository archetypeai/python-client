from __future__ import annotations

import importlib
import sys
from pathlib import Path
from unittest import mock

import pytest

from archetypeai import ApiError

# The examples are a package beside the tests, not part of the installed client.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
common = importlib.import_module("examples.agents.common")

PROJECT_ID = "prj_examples"
OVERRIDES = {"values": {"window_size": 360, "step_size": 360}}


def _client(copy: dict | None, reference_id: str | None = "blp_od_now") -> mock.MagicMock:
    """A client whose project holds copy under `od-w360-example`, or nothing when copy is None.

    `od` resolves to reference_id, or not at all when reference_id is None.
    """
    client = mock.MagicMock()

    def get(reference: str, project_id: str | None = None, include_yaml: bool | None = None) -> dict:
        if project_id == PROJECT_ID:
            if copy is None:
                raise ApiError({"errors": [{"code": "not_found", "message": "no such blueprint"}]}, status_code=404)
            return copy
        if reference_id is None:
            raise ApiError({"errors": [{"code": "not_found", "message": "no such blueprint"}]}, status_code=404)
        return {"id": reference_id, "blueprint_key": "od"}

    client.agents.blueprints.get.side_effect = get
    client.agents.blueprints.copy.return_value = {"id": "blp_new_copy"}
    return client


def _copy_of(source_id: str | None) -> dict:
    source = None if source_id is None else {"kind": "copy", "blueprint_id": source_id, "blueprint_key": "od"}
    return {"id": "blp_old_copy", "blueprint_key": "od-w360-example", "source": source}


def _get_or_copy(client: mock.MagicMock) -> str:
    return common.get_or_copy_blueprint(client, PROJECT_ID, "od", "od-w360-example", overrides=OVERRIDES)


def test_get_or_copy_blueprint_copies_when_absent():
    client = _client(copy=None)
    assert _get_or_copy(client) == "blp_new_copy"
    client.agents.blueprints.copy.assert_called_once_with(
        "od", project_id=PROJECT_ID, blueprint_key="od-w360-example", overrides=OVERRIDES
    )


def test_get_or_copy_blueprint_reuses_an_up_to_date_copy():
    client = _client(copy=_copy_of("blp_od_now"))
    assert _get_or_copy(client) == "blp_old_copy"
    client.agents.blueprints.copy.assert_not_called()
    client.agents.blueprints.delete.assert_not_called()


def test_get_or_copy_blueprint_recopies_a_stale_copy():
    # The copy was made from an older version of `od`, which a newer one has since replaced.
    client = _client(copy=_copy_of("blp_od_before"))
    assert _get_or_copy(client) == "blp_new_copy"
    client.agents.blueprints.delete.assert_called_once_with("blp_old_copy", project_id=PROJECT_ID)
    client.agents.blueprints.copy.assert_called_once_with(
        "od", project_id=PROJECT_ID, blueprint_key="od-w360-example", overrides=OVERRIDES
    )


def test_get_or_copy_blueprint_keeps_a_blueprint_that_is_not_a_copy():
    # A blueprint registered under the key by hand has no copy source: leave it alone.
    client = _client(copy=_copy_of(None))
    assert _get_or_copy(client) == "blp_old_copy"
    client.agents.blueprints.delete.assert_not_called()
    client.agents.blueprints.copy.assert_not_called()


def test_get_or_copy_blueprint_keeps_a_stale_copy_a_package_holds():
    client = _client(copy=_copy_of("blp_od_before"))
    client.agents.blueprints.delete.side_effect = ApiError(
        {"errors": [{"code": "conflict", "message": "a package holds this blueprint"}]}, status_code=409
    )
    assert _get_or_copy(client) == "blp_old_copy"
    client.agents.blueprints.copy.assert_not_called()


def test_get_or_copy_blueprint_keeps_a_copy_when_the_reference_does_not_resolve():
    client = _client(copy=_copy_of("blp_od_before"), reference_id=None)
    assert _get_or_copy(client) == "blp_old_copy"
    client.agents.blueprints.delete.assert_not_called()


def test_get_or_copy_blueprint_does_not_look_up_the_reference_for_a_blueprint_that_is_not_a_copy():
    client = _client(copy=_copy_of(None))
    _get_or_copy(client)
    client.agents.blueprints.get.assert_called_once_with("od-w360-example", project_id=PROJECT_ID)


def test_get_or_copy_blueprint_says_the_stale_copy_is_gone_when_the_recopy_fails(caplog):
    client = _client(copy=_copy_of("blp_od_before"))
    client.agents.blueprints.copy.side_effect = ApiError(
        {"errors": [{"code": "bad_request", "message": "unknown value step_size"}]}, status_code=400
    )
    with caplog.at_level("ERROR"), pytest.raises(ApiError):
        _get_or_copy(client)
    assert "od-w360-example" in caplog.text and "deleted" in caplog.text


def test_get_or_copy_blueprint_raises_when_the_lookup_fails():
    client = _client(copy=None)
    client.agents.blueprints.get.side_effect = ApiError({"errors": [{"code": "unavailable"}]}, status_code=503)
    with pytest.raises(ApiError):
        _get_or_copy(client)
    client.agents.blueprints.copy.assert_not_called()


def test_get_or_upload_file_raises_when_the_lookup_fails(tmp_path):
    client = mock.MagicMock()
    client.files.get_metadata.side_effect = ApiError({"errors": [{"code": "unavailable"}]}, status_code=503)
    data = tmp_path / "input.csv"
    data.write_text("timestamp,x\n0,1\n")
    with pytest.raises(ApiError):
        common.get_or_upload_file(client, str(data))
    client.files.local.upload.assert_not_called()
