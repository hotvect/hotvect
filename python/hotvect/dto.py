"""Dictionary contracts for Hotvect training artifacts."""

from typing import Any, Literal, NotRequired, Required, TypedDict


class InputDataSpec(TypedDict):
    """Contract for a materialized data input and its optional remote location.

    Attributes:
        data_prefix: Input directory name under the configured data base path.
        uri: Source location or locations keyed by data environment (s3:, file: or table:).
        window: ISO-8601 duration of the input history.
        lag: ISO-8601 delay between the cutoff and the input window end.
        partition_duration: ISO-8601 duration of a committed input partition.
        partition: Optional strftime layout for committed partition labels.
        readiness: Opaque input_readiness provider arguments that replace _SUCCESS markers for scheduled readiness.
    """

    data_prefix: NotRequired[str]
    uri: NotRequired[str | dict[str, str]]
    window: NotRequired[str]
    lag: NotRequired[str]
    partition_duration: NotRequired[str]
    partition: NotRequired[str]
    readiness: NotRequired[dict[str, Any]]


class PredictionDataSpec(InputDataSpec):
    """Committed inference window ending at cutoff minus lag, and its output destination."""

    window: Required[str]
    lag: Required[str]
    partition_duration: Required[str]
    output_uri: Required[str | dict[str, str]]


class StateSourceDataSpec(InputDataSpec):
    """A named source read by snapshot and/or patch generation.

    Windowed sources use the committed partition fields on InputDataSpec.
    A patch-only source may omit window and declare patch_window instead.
    Static local sources omit the partition fields.
    """

    patch_window: NotRequired[str]
    read_by: NotRequired[Literal["snapshot", "patch"]]


class AlgorithmDefinition(TypedDict):
    """Shared parent contract for Hotvect algorithm definitions.

    Role-specific fields belong to the subclasses below. These DTOs describe
    selected fields; all other JSON fields remain in the underlying dictionary.

    Attributes:
        algorithm_name: Name of the algorithm.
        algorithm_version: Version of the algorithm artifact.
        algorithm_factory_classname: Optional runtime factory; generator-only state definitions omit it.
        hyperparameter_version: Optional hyperparameter version; it is part of the artifact directory name.
        hotvect_version: Optional Hotvect framework version provenance.
        git_describe: Optional source revision provenance.
        hotvect_execution_parameters: Optional pipeline execution settings.
        training_container: Algorithm-owned image used for SageMaker execution.
        sagemaker_training_job_definition: Optional SageMaker job configuration.
        sagemaker_execution_parameters: Optional legacy SageMaker configuration.
        dependencies: Optional direct dependency names or mappings to partial definition overrides.
    """

    algorithm_name: Required[str]
    algorithm_version: Required[str]
    outcome_generator_factory_classname: NotRequired[str]
    outcome_generator_parameters: NotRequired[dict[str, Any]]
    algorithm_factory_classname: NotRequired[str]
    hyperparameter_version: NotRequired[str]
    hotvect_version: NotRequired[str]
    git_describe: NotRequired[str]
    hotvect_execution_parameters: NotRequired[dict[str, Any]]
    training_container: NotRequired[str]
    sagemaker_training_job_definition: NotRequired[dict[str, Any]]
    sagemaker_execution_parameters: NotRequired[dict[str, Any]]
    dependencies: NotRequired[dict[str, dict[str, Any]] | list[str]]


class TrainingDefinition(TypedDict):
    """A training command and optional uv project source."""

    command: Required[str]
    project: NotRequired[str]


class TrainableAlgorithmDefinition(AlgorithmDefinition):
    """Contract for an algorithm trained through a training command.

    Training-window and input fields are optional because the pipeline supports
    default windows and input locations. Data prefixes belong to the input spec.

    Attributes:
        training: Training command template and optional uv project source.
        training_command: Deprecated input spelling, normalized to training.command when loaded.
        number_of_training_days: Number of dated training partitions.
        training_lag_days: Gap between the test date and the newest training partition.
        train_data_spec: Optional training input declaration.
        train_data_prefix: Optional legacy training input prefix.
        test_data_spec: Optional evaluation input declaration.
        test_data_prefix: Optional legacy evaluation input prefix.
        source_data: Optional static inputs (uri and data_prefix only); the training command reads their
            directories from source_data_paths.
        train_decoder_parameters: Optional training decoder settings.
        prediction_spec: Optional prediction input and output declaration.
    """

    training: Required[TrainingDefinition]
    training_command: NotRequired[str]
    number_of_training_days: NotRequired[int]
    training_lag_days: NotRequired[int]
    train_data_spec: NotRequired[InputDataSpec]
    train_data_prefix: NotRequired[str]
    test_data_spec: NotRequired[InputDataSpec]
    test_data_prefix: NotRequired[str]
    source_data: NotRequired[dict[str, InputDataSpec]]
    train_decoder_parameters: NotRequired[dict[str, Any]]
    prediction_spec: NotRequired[PredictionDataSpec]


class StateAlgorithmDefinition(AlgorithmDefinition):
    """Contract for an algorithm that generates state from named source inputs.

    Attributes:
        snapshot_generator_factory_classname: Factory used to construct the snapshot generator.
        patch_generator_factory_classname: Optional patch generator.
        generator_runtime: ``"spark"`` runs both generators on the configured Databricks job.
            When omitted, they run in the local JVM.
        parameter_updates: Snapshot/patch publication policy.
        source_data: Source names mapped to their input declarations.
        state_output_filename: Optional relative path to the generated state. When
            omitted, the algorithm's parameter-source directory is the state root.
    """

    snapshot_generator_factory_classname: Required[str]
    patch_generator_factory_classname: NotRequired[str]
    generator_runtime: NotRequired[Literal["spark"]]
    parameter_updates: NotRequired[dict[str, Any]]
    source_data: Required[dict[str, StateSourceDataSpec]]
    state_output_filename: NotRequired[str]


class DependencyStateMetadata(TypedDict):
    """Exact generate-state metadata materialized for one direct dependency.

    Both fields identify the selected direct state dependency; missing reports fail.

    Attributes:
        generate_state_metadata_path: Path to the dependency's metadata JSON file.
        generate_state_metadata: Complete JSON object read from that file.
    """

    generate_state_metadata_path: str
    generate_state_metadata: dict[str, Any]
