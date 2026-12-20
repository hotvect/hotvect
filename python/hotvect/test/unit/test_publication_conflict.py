import zipfile

import pytest
from botocore.exceptions import ClientError

from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.test.unit.test_training_execution import DAY, PREFIX, MemoryS3, archive, definition


@pytest.mark.parametrize("mounted", ["missing", "incompatible", "cached"])
def test_publication_conflict_verifies_remote_output_not_mounted_input(tmp_path, mounted):
    client = MemoryS3()
    expected = definition("child")
    requirement = ParameterRequirement(expected, DAY)
    output = archive(tmp_path, expected)
    remote = ParameterStore(PREFIX, client=client)
    binding = remote.publish(output, requirement)
    uri = remote.uri_for(requirement, binding.parameter_id)
    worker = ParameterStore(PREFIX, client=client, local_root=tmp_path / "mount")
    local = worker.local_root / uri[len(worker.prefix) :]
    if mounted != "missing":
        local.parent.mkdir(parents=True)
        incompatible = definition("child")
        incompatible["algorithm_version"] = "different"
        fixture = tmp_path / "fixture"
        fixture.mkdir()
        local.write_bytes(archive(fixture, incompatible).read_bytes())
        if mounted == "cached":
            worker.inspect(uri)
    before = dict(client.objects)
    assert worker.publish(output, requirement) == binding
    assert client.objects == before
    if mounted == "missing":
        with pytest.raises(FileNotFoundError):
            worker.inspect(uri)


@pytest.mark.parametrize("failure", ["incompatible", "corrupt", "denied"])
def test_publication_conflict_surfaces_remote_validation_errors(tmp_path, failure):
    client = MemoryS3()
    expected = definition("child")
    output = archive(tmp_path, expected)
    requirement = ParameterRequirement(expected, DAY)
    store = ParameterStore(PREFIX, client=client, local_root=tmp_path / "mount")
    uri = store.uri_for(requirement, "training_cutoff_time_20000916T000000Z-C42")
    key = uri.split("/", 3)[3]
    incompatible = definition("child")
    incompatible["algorithm_version"] = "different"
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    client.objects[key] = (
        b"not a zip" if failure == "corrupt" else archive(fixture, incompatible).read_bytes(),
        {},
    )
    if failure == "denied":

        def denied(**_):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

        client.get_object = denied
    exception = {"incompatible": ValueError, "corrupt": zipfile.BadZipFile, "denied": ClientError}[failure]
    with pytest.raises(exception):
        store.publish(output, requirement)
