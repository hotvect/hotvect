---
title: Python EMS client
description: Read and intentionally mutate a configured Experiment Management Service through Hotvect's generated typed Python client
tags: [reference, python, ems, experimentation]
---

# Python EMS client

`hotvect.experiment_management` provides a synchronous typed client for a configured Experiment Management Service
(EMS) endpoint. Its generated models and operations follow the bundled EMS OpenAPI contract.
Each variant selects one algorithm. The client validates known fields and ignores additional response fields,
including those in nested objects. The Python slot methods take global slot names. Project-scoped active-slot
reads are available through the Java serving client described in
[Connect an online runtime to EMS](../../guides/connect-online-runtime-to-ems/index.md#choose-the-ems-slot-namespace).
See the [EMS server API](../ems-server-api/index.md) for the schemas and paths.

## Create a client

Pass the service root explicitly and choose an authentication adapter. This example reads both values from the
environment and sets separate connection and response timeouts:

```python
import os

from hotvect.experiment_management import (
    ExperimentManagementClient,
    TokenProviderAuth,
)

client = ExperimentManagementClient(
    base_url=os.environ["EMS_URL"],
    auth=TokenProviderAuth(lambda: os.environ["EMS_TOKEN"]),
    connect_timeout=5.0,
    read_timeout=15.0,
)
```

`ExperimentManagementClient` owns HTTP transport and is the only public operation surface. It delegates its named
methods to generated internals. Requests raise the normal `requests` HTTP exception for every non-success response.

## Read surface

| Concern | Methods |
| --- | --- |
| Slots and serving state | `get_slots`, `get_slot`, `get_default_variant_and_active_experiments`, `get_slot_salts` |
| Experiments | `get_experiment`, `get_experiments`, `get_experiment_ramp_up_logs` |
| Algorithms and parameters | `get_algorithms`, `get_algorithm`, `get_active_algorithms`, `get_algorithms_with_active_variants`, `get_algorithm_definitions`, `get_latest_algorithm_parameter`, `get_algorithm_parameters`, `get_algorithm_parameters_by_algorithm`, `get_algorithm_parameter`, `get_algorithm_state_logs` |
| Variants and assignment history | `get_variants`, `get_variant`, `get_active_variants`, `get_variant_algorithm_logs`, `get_user_forced_assignments`, `get_user_forced_assignment` |
| Shards | `get_shards`, `get_shard`, `get_shard_logs` |
| Replay and incremental state | `get_slot_history`, `get_parameter_history`, `get_latest_snapshot`, `get_parameter_revisions` |

`hv exp` exposes inspection as JSON, handles configured online-result partitions, and provides typed mutation
commands with an EMS approval workflow. Prefer those commands for operator shell workflows.

`get_algorithm(name, version)` returns `AlgorithmWithLatestParameter`. Its `latest_algorithm_parameter` field is
always present: either an `AlgorithmParameterSummary` containing `algorithm_parameter_id` and
`absolute_s3_algorithm_parameter_path`, or `None`. `parameter_mode` distinguishes an untrained `REQUIRED` algorithm
from a `NONE` algorithm. Use `get_latest_algorithm_parameter(name, version)` to retrieve a
`LatestAlgorithmParameter` containing the target and its `parameter_revisions` inventory. The Python method expects
the catalogue fields on a successful read. It returns `None` for `NONE` algorithms and raises an HTTP error when a
`REQUIRED` algorithm has no parameter yet.

V12 writers send the artifact's explicit `training_cutoff_time`. Legacy snapshot writers using
`YYYY-MM-DD-<8 lowercase hex characters>` IDs can omit it, in which case EMS infers the following midnight
UTC. Patches and other ID formats require an explicit cutoff. EMS selects the latest record by stored cutoff,
breaking ties by bytewise parameter ID. Only the POST response (`AlgorithmParameterRegistrationResponse`)
keeps the legacy shape without a cutoff; every `AlgorithmParameter` read carries the cutoff and artifact type.
The `min_created_at` argument to `get_algorithm_parameters_by_algorithm`
filters by registration time. See the
[migration prerequisites](../../migrations/v11-to-v12/index.md#coordinate-ems-and-trainer-versions).

### Choose the history query

Pass timezone-aware `datetime` bounds. To reconstruct state at a logical cutoff, read the bootstrap snapshot
and revisions for the same algorithm. The endpoint returns available productions, which can include duplicates
and gaps. Hotvect resolves a continuous chain to the selected target during preparation.

| Method | Time and result |
| --- | --- |
| `get_latest_snapshot(name, version, through=end)` | Latest complete snapshot with cutoff at or before `end`, or `None` if none qualifies. |
| `get_parameter_revisions(name, version, start=start, through=end)` | All snapshots and patches with `start < training_cutoff_time <= end`, ordered by cutoff then bytewise parameter ID. |
| `get_parameter_history(name, version, start=start, through=end)` | Parameter available at `start` plus subsequent registrations before `end`. Registration time determines when a production becomes available for replay. |
| `get_slot_history(slot, start=start, through=end)` | Slot configuration effective at `start` and changes before `end`. Historical user-forced assignments are unavailable. |

For replay of logged requests across a window, see [Evaluate serving slots](../../guides/slot-evaluation/index.md).

## Mutation surface

These calls change configured control-plane state. The library methods send native requests and propagate EMS errors,
including `428 Precondition Required`; they do not register or replay approval requests. Use the
[`hv exp` approval workflow](../../guides/ems-dual-approval/index.md) to request and inspect protected writes, then
review and apply them in EMS UI.
Its operator inputs and generated library models follow the bundled EMS contract described above.

| Change | Methods |
| --- | --- |
| Experiment lifecycle | `create_experiment`, `terminate_experiment`, `change_ramp_up_percentage` |
| Algorithm release state | `create_algorithm`, `update_algorithm`, `create_algorithm_parameter` |
| Slot and variant configuration | `create_slot`, `refresh_slot_salt`, `update_variant_algorithm`, `promote_algorithm` |
| Forced assignments | `upsert_user_forced_assignment`, `delete_user_forced_assignment` |

!!! danger "Authorized mutation"

    Call mutation methods only with explicit authorization for the target EMS environment. Artifact publication is a
    separate operation: registering an algorithm or parameter record does not upload the referenced package. After a
    mutation, read the affected slot, experiment, variant, algorithm, and parameter records back and verify their exact
    identities before changing traffic.

Mutation names do not expose every cascade. In particular, creating a newer parameter changes all variants that
resolve that algorithm version after refresh, promotion terminates the previous default variant, and terminating a
variant removes its forced assignments. Read
[EMS operations and state transitions](../../components/experiment-management-operations/index.md) before automating
those calls.

## Model construction

Use the canonical generated request models: `AlgorithmCreate`, `AlgorithmParameterCreate`, `SlotInput`,
`ExperimentCreate`, `ExperimentVariantInput`, `AlgorithmPatch`, `ChangeRampUpPercentageInput`,
`UserForcedAssignmentInput`, and `VariantUpdateAlgorithmInput`. Request models reject unknown fields;
response models ignore additional server fields.

Register each immutable output after publishing it. Identify the producing algorithm, the UTC cutoff and
the artifact kind. For example, a patch advancing a snapshot by 15 minutes records the snapshot's cutoff as
its base. A snapshot uses `artifact_type="snapshot"` and omits `base_training_cutoff_time`.

```python
from datetime import datetime, timezone
from hotvect.experiment_management import AlgorithmParameterCreate, AlgorithmReference

client.create_algorithm_parameter(AlgorithmParameterCreate(
    algorithm_parameter_id="example-state-patch-001",
    algorithm=AlgorithmReference(algorithm_name="example-state", algorithm_version="1.0.0"),
    absolute_s3_path="s3://example-bucket/parameters/example-state/patch-001.zip",
    training_cutoff_time=datetime(2000, 1, 8, 0, 15, tzinfo=timezone.utc),
    artifact_type="patch",
    base_training_cutoff_time=datetime(2000, 1, 8, 0, 0, tzinfo=timezone.utc),
))
```

Generated operations serialize request timestamps in JSON mode and validate the saved parameter response.

Mutation-specific values remain inside their generated request models:

```python
from hotvect.experiment_management import (
    AlgorithmPatch,
    ChangeRampUpPercentageInput,
    SlotInput,
    UserForcedAssignmentInput,
    VariantUpdateAlgorithmInput,
)

client.change_ramp_up_percentage("example-slot", 42, ChangeRampUpPercentageInput(new_ramp_up_percentage=25))
client.promote_algorithm(
    "ranking",
    "4.2.0",
    SlotInput(
        slot_name="example-slot",
        num_shards=100,
        algorithm_name="ranking",
        algorithm_version="4.2.0",
    ),
)
client.update_algorithm("ranking", "4.2.0", AlgorithmPatch(state="ACTIVE"))
client.upsert_user_forced_assignment("example-slot", "user-123", UserForcedAssignmentInput(variant_id=17))
```

Updating a variant replaces its one algorithm:

```python
from hotvect.experiment_management import VariantUpdateAlgorithmInput

replacement = VariantUpdateAlgorithmInput(
    algorithm_name="ranking",
    algorithm_version="4.2.0",
)
client.update_variant_algorithm("example-slot", 17, replacement)
```

Use `model_dump(by_alias=True)` when release automation needs to retain the exact submitted payload as evidence. The
server response remains the source of truth; read it back after mutation rather than treating the request object as
proof of state.

## Boundaries

- The client does not publish JAR or parameter ZIP bytes.
- It does not perform Java runtime assignment; the serving runtime consumes the slot snapshot and assigns locally.
- It does not add retry or traffic policy around requests.
- `hv exp` provides an operator workflow for typed writes and approval requests. Calling a Python mutation
  sends the native request directly.

See [Configuration and experimentation](../../concepts/configuration-and-experimentation/index.md),
[`hv exp`](../cli/index.md#hv-exp), and
[Take a change to a live experiment](../../guides/change-to-live-experiment/index.md).
