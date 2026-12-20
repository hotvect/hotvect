import copy
import json
import zipfile

import pytest

from hotvect.parameter_store import ArtifactBinding, ParameterRequirement, inspect_archive
from hotvect.test.unit.test_training_execution import DAY, archive, definition


@pytest.fixture
def leaf_metadata(tmp_path):
    path = archive(
        tmp_path,
        definition("leaf", algorithm_parameters={"value": 1}),
        parameter_id="training_cutoff_time_20000916T000000Z-E5",
    )
    with zipfile.ZipFile(path) as source:
        return json.loads(source.read("leaf/algorithm-parameters.json"))


def diamond_archive(tmp_path, leaf_metadata, right_metadata, order):
    children = {name: definition(name, dependencies={"leaf@1.0.0": {"scope": "shared"}}) for name in ("left", "right")}
    root = definition("root", dependencies={f"{name}@1.0.0": {} for name in children})
    path = archive(
        tmp_path,
        root,
        parameter_id="training_cutoff_time_20000916T000000Z-P1",
        shared_parameters={"leaf": leaf_metadata},
    )
    with zipfile.ZipFile(path, "a") as destination:
        for name in order:
            child_path = archive(
                tmp_path,
                children[name],
                parameter_id=f"training_cutoff_time_20000916T000000Z-{name}",
                shared_parameters={"leaf": right_metadata if name == "right" else leaf_metadata},
            )
            with zipfile.ZipFile(child_path) as child:
                for member in child.namelist():
                    destination.writestr(member, child.read(member))
    leaf = ParameterRequirement(leaf_metadata["algorithm_definition"], DAY)
    requirement = ParameterRequirement(
        root, DAY, {name: ParameterRequirement(child, DAY, {"leaf": leaf}) for name, child in children.items()}
    )
    return path, requirement


@pytest.mark.parametrize("order", [("left", "right"), ("right", "left")])
@pytest.mark.parametrize(
    "difference",
    [
        {"parameter_id": "E6"},
        {"training_cutoff_time": "2000-09-15T00:00:00Z"},
        {"algorithm_definition": definition("leaf", algorithm_parameters={"value": True})},
    ],
    ids=["parameter-id", "logical-date", "boolean-definition"],
)
def test_archive_rejects_contradictory_shared_references(tmp_path, leaf_metadata, order, difference):
    right_metadata = {**leaf_metadata, **difference}
    path, _ = diamond_archive(tmp_path, leaf_metadata, right_metadata, order)

    with zipfile.ZipFile(path) as source, pytest.raises(ValueError, match="Conflicting shared parameter.*leaf"):
        inspect_archive(source, uri=str(path))


@pytest.mark.parametrize("order", [("left", "right"), ("right", "left")])
def test_archive_binds_agreeing_shared_references_with_equivalent_json_numbers(tmp_path, leaf_metadata, order):
    right_metadata = copy.deepcopy(leaf_metadata)
    right_metadata["algorithm_definition"]["algorithm_parameters"]["value"] = 1.0
    path, requirement = diamond_archive(tmp_path, leaf_metadata, right_metadata, order)

    with zipfile.ZipFile(path) as source:
        binding = inspect_archive(source, uri=str(path)).bind(requirement)

    assert binding == ArtifactBinding(
        "training_cutoff_time_20000916T000000Z-P1",
        {
            name: f"training_cutoff_time_20000916T000000Z-{suffix}"
            for name, suffix in {"left": "left", "right": "right", "leaf": "E5"}.items()
        },
    )


def test_namespace_consistency_trusts_algorithm_identity():
    children = {}
    for name, leaf_value in (("left", 1), ("right", 2)):
        leaf = ParameterRequirement(definition("leaf", algorithm_parameters={"value": leaf_value}), DAY)
        children[name] = ParameterRequirement(
            definition(name, dependencies={"leaf@1.0.0": {"scope": "shared"}}), DAY, {"leaf": leaf}
        )
    root = ParameterRequirement(definition("root"), DAY, children)

    assert set(root.namespaces()) == {"root", "left", "right", "leaf"}
