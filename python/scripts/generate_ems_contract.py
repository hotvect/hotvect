#!/usr/bin/env python3
# flake8: noqa
"""Generate Hotvect client bindings and reference from the bundled EMS OpenAPI contract."""

from __future__ import annotations

import argparse
import json
import keyword
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from export_ems_openapi_docs import build_reference

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
JAVA_OUTPUT_DIRECTORY = (
    REPOSITORY_ROOT / "hotvect-online-util/src/main/java/com/hotvect/onlineutils/experimentmanagement/generated"
)
PYTHON_PACKAGE_DIRECTORY = REPOSITORY_ROOT / "python/hotvect/experiment_management"
PYTHON_MODELS_PATH = PYTHON_PACKAGE_DIRECTORY / "models.py"
PYTHON_OPERATIONS_PATH = PYTHON_PACKAGE_DIRECTORY / "_generated_operations.py"
DOCS_OUTPUT_DIRECTORY = REPOSITORY_ROOT / "python/hotvect/mcp/bundled_docs/docs/reference/ems-server-api"
CONTRACT_PATH = DOCS_OUTPUT_DIRECTORY / "openapi.yaml"
DOCS_REFERENCE_PATH = DOCS_OUTPUT_DIRECTORY / "index.md"

HTTP_METHODS = ("get", "put", "post", "patch", "delete")
JAVA_SERVING_OPERATIONS = {
    "getDefaultVariantAndActiveExperiments": "GetDefaultVariantAndActiveExperimentsOperation",
    "getOne": "GetAlgorithmOperation",
    "getLatestAlgorithmParameter": "GetLatestAlgorithmParameterOperation",
    "getLatestSnapshot": "GetLatestSnapshotOperation",
    "getParameterRevisions": "GetParameterRevisionsOperation",
    "getOne_3": "GetAlgorithmParameterOperation",
}
JAVA_KEYWORDS = {
    "abstract",
    "assert",
    "boolean",
    "break",
    "byte",
    "case",
    "catch",
    "char",
    "class",
    "const",
    "continue",
    "default",
    "do",
    "double",
    "else",
    "enum",
    "extends",
    "final",
    "finally",
    "float",
    "for",
    "goto",
    "if",
    "implements",
    "import",
    "instanceof",
    "int",
    "interface",
    "long",
    "native",
    "new",
    "package",
    "private",
    "protected",
    "public",
    "return",
    "short",
    "static",
    "strictfp",
    "super",
    "switch",
    "synchronized",
    "this",
    "throw",
    "throws",
    "transient",
    "try",
    "void",
    "volatile",
    "while",
}


def _as_mapping(value: Any, description: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"Expected {description} to be an object")
    return value


def _reference_name(reference: str) -> str:
    return reference.rsplit("/", maxsplit=1)[-1]


def _words(value: str) -> list[str]:
    return re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", value.replace("-", "_").replace("_", " "))


def _snake_case(value: str) -> str:
    result = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value).replace("-", "_").lower()
    result = re.sub(r"_+", "_", result).strip("_")
    if not result:
        raise ValueError(f"Cannot make an identifier from {value!r}")
    if keyword.iskeyword(result):
        return f"{result}_"
    return result


def _java_identifier(value: str) -> str:
    words = _words(value)
    if not words:
        raise ValueError(f"Cannot make a Java identifier from {value!r}")
    result = words[0].lower() + "".join(word.capitalize() for word in words[1:])
    if result in JAVA_KEYWORDS:
        return f"{result}Value"
    return result


def _load_specification(source: bytes) -> Mapping[str, Any]:
    specification = yaml.safe_load(source)
    specification = _as_mapping(specification, "OpenAPI document")
    if not {"openapi", "info", "paths", "components"}.issubset(specification):
        raise ValueError("Bundled EMS source is not a complete OpenAPI document")
    components = _as_mapping(specification["components"], "OpenAPI components")
    schemas = _as_mapping(components.get("schemas"), "OpenAPI component schemas")
    for name, algorithm_reference, algorithm_required in (
        ("Variant", "#/components/schemas/Algorithm", True),
        ("VariantBasicDetails", "#/components/schemas/Algorithm", False),
        ("SlotActiveInfoVariantResponse", "#/components/schemas/SlotActiveInfoAlgorithmResponse", True),
    ):
        schema = _as_mapping(schemas.get(name), f"{name} schema")
        properties = _as_mapping(schema.get("properties"), f"{name} properties")
        algorithm = _as_mapping(properties.get("algorithm"), f"{name}.algorithm")
        if algorithm != {"$ref": algorithm_reference}:
            raise ValueError(f"{name}.algorithm must use {algorithm_reference}")
        if "algorithms" in properties:
            raise ValueError(f"{name}.algorithms is unsupported by the pinned EMS contract")
        if ("algorithm" in schema.get("required", [])) != algorithm_required:
            requirement = "required" if algorithm_required else "optional"
            raise ValueError(f"{name}.algorithm must be {requirement}")
    for name in ("SlotInput", "ExperimentVariantInput", "VariantUpdateAlgorithmInput"):
        schema = _as_mapping(schemas.get(name), f"{name} schema")
        properties = _as_mapping(schema.get("properties"), f"{name} properties")
        if "algorithms" in properties:
            raise ValueError(f"{name}.algorithms is unsupported by the pinned EMS contract")
        for property_name in ("algorithm_name", "algorithm_version"):
            if _as_mapping(properties.get(property_name), f"{name}.{property_name}") != {
                "type": "string",
                "minLength": 1,
            }:
                raise ValueError(f"{name}.{property_name} must be a required non-blank string")
            if property_name not in schema.get("required", []):
                raise ValueError(f"{name}.{property_name} must be required")
    slot_schema = _as_mapping(schemas.get("Slot"), "Slot schema")
    slot_properties = _as_mapping(slot_schema.get("properties"), "Slot properties")
    salts = _as_mapping(slot_properties.get("salts"), "Slot.salts")
    if salts != {"type": "array", "items": {"type": "string"}}:
        raise ValueError("Slot.salts must contain string salt IDs")
    return specification


def _component_schemas(specification: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    components = _as_mapping(specification["components"], "OpenAPI components")
    raw_schemas = _as_mapping(components["schemas"], "OpenAPI schemas")
    return {name: _as_mapping(schema, f"schema {name}") for name, schema in raw_schemas.items()}


def _referenced_schemas(value: Any) -> set[str]:
    if isinstance(value, Mapping):
        references = {_reference_name(str(value["$ref"]))} if "$ref" in value else set()
        for nested in value.values():
            references.update(_referenced_schemas(nested))
        return references
    if isinstance(value, list):
        references: set[str] = set()
        for nested in value:
            references.update(_referenced_schemas(nested))
        return references
    return set()


def _schema_closure(
    schemas: Mapping[str, Mapping[str, Any]],
    roots: set[str],
) -> Mapping[str, Mapping[str, Any]]:
    selected: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        schema = schemas.get(name)
        if schema is None:
            raise ValueError(f"Schema closure references unknown model: {name}")
        selected.add(name)
        pending.extend(_referenced_schemas(schema).difference(selected))
    return {name: schema for name, schema in schemas.items() if name in selected}


def _find_operation(
    specification: Mapping[str, Any],
    operation_id: str,
) -> tuple[str, str, Mapping[str, Any], Mapping[str, Any]]:
    found: list[tuple[str, str, Mapping[str, Any], Mapping[str, Any]]] = []
    for path, raw_path_item in _as_mapping(specification["paths"], "OpenAPI paths").items():
        path_item = _as_mapping(raw_path_item, f"path {path}")
        for method in HTTP_METHODS:
            raw_operation = path_item.get(method)
            if raw_operation is None:
                continue
            operation = _as_mapping(raw_operation, f"{method} {path}")
            if operation.get("operationId") == operation_id:
                found.append((str(path), method, path_item, operation))
    if len(found) != 1:
        raise ValueError(f"Expected exactly one EMS operation {operation_id}, found {len(found)}")
    return found[0]


def _properties(schema: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    properties = _as_mapping(schema.get("properties", {}), "schema properties")
    return [(name, _nullable_schema(_as_mapping(value, f"property {name}"))) for name, value in properties.items()]


def _nullable_schema(schema: Mapping[str, Any]) -> Mapping[str, Any]:
    """Normalize OpenAPI 3.1's two nullable-property representations."""
    if "anyOf" in schema:
        alternatives = schema["anyOf"]
        values = [value for value in alternatives if value != {"type": "null"}]
        if len(alternatives) != 2 or len(values) != 1:
            raise ValueError("Only a single schema plus null is supported for anyOf")
        return {**values[0], "nullable": True}
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        values = [value for value in schema_type if value != "null"]
        if len(schema_type) != 2 or len(values) != 1:
            raise ValueError("Only a single type plus null is supported for type unions")
        return {**schema, "type": values[0], "nullable": True}
    return schema


def _python_literal(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else repr(value)


def _python_type(schema: Mapping[str, Any]) -> str:
    if "anyOf" in schema:
        return " | ".join(_python_type(_as_mapping(option, "anyOf option")) for option in schema["anyOf"])
    if "$ref" in schema:
        return _reference_name(str(schema["$ref"]))
    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise ValueError("OpenAPI enum must contain at least one value")
        return f"Literal[{', '.join(_python_literal(value) for value in values)}]"
    schema_type = schema.get("type")
    if schema_type == "null":
        return "None"
    if schema_type == "array":
        return f"list[{_python_type(_as_mapping(schema.get('items'), 'array items'))}]"
    if schema_type == "object":
        return "dict[str, Any]"
    if schema_type == "string":
        return "datetime" if schema.get("format") == "date-time" else "str"
    if schema_type == "integer":
        return "int"
    if schema_type == "number":
        return "float"
    if schema_type == "boolean":
        return "bool"
    if schema_type is None:
        return "Any"
    raise ValueError(f"Unsupported OpenAPI schema type for Python generation: {schema_type!r}")


def _java_type(schema: Mapping[str, Any]) -> str:
    if "$ref" in schema:
        return _reference_name(str(schema["$ref"]))
    schema_type = schema.get("type")
    if schema_type == "array":
        return f"List<{_java_type(_as_mapping(schema.get('items'), 'array items'))}>"
    if schema_type == "object":
        return "Map<String, Object>"
    if schema_type == "string":
        return "Instant" if schema.get("format") == "date-time" else "String"
    if schema_type == "integer":
        return "Integer"
    if schema_type == "number":
        return "Double"
    if schema_type == "boolean":
        return "Boolean"
    if schema_type is None:
        return "Object"
    raise ValueError(f"Unsupported OpenAPI schema type for Java generation: {schema_type!r}")


def _java_imports(schema: Mapping[str, Any]) -> list[str]:
    types = [_java_type(property_schema) for _, property_schema in _properties(schema)]
    imports = {"com.fasterxml.jackson.annotation.JsonIgnoreProperties", "com.fasterxml.jackson.annotation.JsonProperty"}
    if any("Instant" in value for value in types):
        imports.add("java.time.Instant")
    if any("List<" in value for value in types):
        imports.add("java.util.List")
    if any("Map<" in value for value in types):
        imports.add("java.util.Map")
    if types:
        imports.add("java.util.Objects")
    return sorted(imports)


def _java_validation(
    property_name: str,
    property_schema: Mapping[str, Any],
    *,
    required: bool,
) -> list[str]:
    required = required and not property_schema.get("nullable", False)
    identifier = _java_identifier(property_name)
    schema_type = property_schema.get("type")
    if schema_type == "array":
        result: list[str] = []
        if required:
            result.append(
                f'        {identifier} = List.copyOf(Objects.requireNonNull({identifier}, "{identifier} must not be null"));'
            )
        else:
            result.extend(
                [
                    f"        if ({identifier} != null) {{",
                    f"            {identifier} = List.copyOf({identifier});",
                    "        }",
                ]
            )
        minimum = property_schema.get("minItems")
        if minimum is not None:
            null_check = "" if required else f"{identifier} == null || "
            result.extend(
                [
                    f"        if ({null_check}{identifier}.size() < {minimum}) {{",
                    f'            throw new IllegalArgumentException("{identifier} must contain at least {minimum} item(s)");',
                    "        }",
                ]
            )
        return result
    if schema_type == "object":
        if required:
            return [
                f'        {identifier} = Map.copyOf(Objects.requireNonNull({identifier}, "{identifier} must not be null"));'
            ]
        return [
            f"        if ({identifier} != null) {{",
            f"            {identifier} = Map.copyOf({identifier});",
            "        }",
        ]
    if required:
        return [f'        {identifier} = Objects.requireNonNull({identifier}, "{identifier} must not be null");']
    return []


def _generated_header(comment: str) -> str:
    return (
        f"{comment} Generated by python/scripts/generate_ems_contract.py.\n"
        f"{comment} Source: {CONTRACT_PATH.relative_to(REPOSITORY_ROOT).as_posix()}\n"
        "\n"
    )


def _render_java_model(name: str, schema: Mapping[str, Any]) -> str:
    properties = _properties(schema)
    required = set(schema.get("required", []))
    lines = [_generated_header("//"), "package com.hotvect.onlineutils.experimentmanagement.generated;", ""]
    lines.extend(f"import {item};" for item in _java_imports(schema))
    lines.append("")
    lines.append("/** Wire model generated from the pinned EMS contract. */")
    lines.append("@JsonIgnoreProperties(ignoreUnknown = true)")
    lines.append(f"public record {name}(")
    for index, (property_name, property_schema) in enumerate(properties):
        comma = "," if index < len(properties) - 1 else ""
        required_argument = ", required = true" if property_name in required else ""
        lines.append(
            f'        @JsonProperty(value = "{property_name}"{required_argument}) '
            f"{_java_type(property_schema)} {_java_identifier(property_name)}{comma}"
        )
    lines.append(") {")
    validations = [
        line
        for property_name, property_schema in properties
        for line in _java_validation(
            property_name,
            property_schema,
            required=property_name in required,
        )
    ]
    if validations:
        lines.append(f"    public {name} {{")
        lines.extend(validations)
        lines.append("    }")
    lines.extend(["}", ""])
    return "\n".join(lines)


def _render_java_serving_operation(
    specification: Mapping[str, Any], operation_id: str, class_name: str
) -> tuple[str, set[str]]:
    path, method, path_item, operation = _find_operation(specification, operation_id)
    parameters = _operation_parameters(path_item, operation)
    for parameter in parameters:
        parameter_schema = _as_mapping(parameter.get("schema"), "serving operation path parameter")
        if (
            parameter.get("in") not in {"path", "query"}
            or parameter.get("required") is not True
            or parameter_schema.get("type") != "string"
        ):
            raise ValueError(f"{operation_id} must require string path parameters")
        if parameter.get("in") == "path" and (
            not path.startswith("/") or path.count("{" + parameter["name"] + "}") != 1
        ):
            raise ValueError(f"{operation_id} must contain exactly one placeholder per parameter")
    response_schema = _response_schema(operation)
    response_models = _referenced_model_names(response_schema)
    if len(response_models) != 1:
        raise ValueError(f"{operation_id} must return one generated response model")
    response_type = _java_type(_as_mapping(response_schema, "serving operation response"))
    relative_path = path.removeprefix("/").replace('"', '\\"')
    lines = [
        _generated_header("//").rstrip(),
        "package com.hotvect.onlineutils.experimentmanagement.generated;",
        "",
        "import java.net.URI;",
        "import java.net.URLEncoder;",
        "import java.nio.charset.StandardCharsets;",
        "import java.util.Objects;",
        "",
        "/** Generated contract for the EMS serving-state read operation. */",
        f"public final class {class_name} {{",
        f'    public static final String HTTP_METHOD = "{method.upper()}";',
        f"    public static final Class<{response_type}> RESPONSE_TYPE = {response_type}.class;",
        f'    private static final String PATH_TEMPLATE = "{relative_path}";',
        "",
        f"    private {class_name}() {{",
        "    }",
        "",
        "    /** Resolves the exact operation URI. */",
        "    public static URI resolve(URI baseUri, " + ", ".join("String " + p["name"] for p in parameters) + ") {",
        "        String path = PATH_TEMPLATE;",
        *[
            f'        path = path.replace("{{{p["name"]}}}", URLEncoder.encode(Objects.requireNonNull({p["name"]}), StandardCharsets.UTF_8).replace("+", "%20"));'
            for p in parameters
            if p["in"] == "path"
        ],
        *[
            f'        path += "{separator}{p["name"]}=" + URLEncoder.encode(Objects.requireNonNull({p["name"]}), StandardCharsets.UTF_8);'
            for separator, p in zip(["?"] + ["&"] * len(parameters), [p for p in parameters if p["in"] == "query"])
        ],
        '        String normalizedBase = Objects.requireNonNull(baseUri, "baseUri must not be null").toString();',
        '        if (!normalizedBase.endsWith("/")) {',
        '            normalizedBase += "/";',
        "        }",
        "        return URI.create(normalizedBase + path);",
        "    }",
        "}",
        "",
    ]
    return "\n".join(lines), response_models


def _python_field(
    property_name: str,
    property_schema: Mapping[str, Any],
    *,
    required: bool,
) -> str:
    identifier = _snake_case(property_name)
    type_name = _python_type(property_schema)
    if property_schema.get("nullable"):
        type_name += " | None"
    constraints: list[str] = []
    schema_type = property_schema.get("type")
    if schema_type in {"array", "string"}:
        if "minItems" in property_schema:
            constraints.append(f"min_length={property_schema['minItems']}")
        if "maxItems" in property_schema:
            constraints.append(f"max_length={property_schema['maxItems']}")
        if "minLength" in property_schema:
            constraints.append(f"min_length={property_schema['minLength']}")
        if "maxLength" in property_schema:
            constraints.append(f"max_length={property_schema['maxLength']}")
    if "pattern" in property_schema:
        constraints.append(f"pattern={json.dumps(property_schema['pattern'])}")
    for openapi_name, pydantic_name in (
        ("minimum", "ge"),
        ("maximum", "le"),
        ("exclusiveMinimum", "gt"),
        ("exclusiveMaximum", "lt"),
    ):
        if openapi_name in property_schema:
            constraints.append(f"{pydantic_name}={property_schema[openapi_name]}")
    if schema_type == "array" and property_schema.get("uniqueItems") is True:
        type_name = f"Annotated[{type_name}, AfterValidator(_validate_unique_items)]"
    alias = [] if identifier == property_name else [f'alias="{property_name}"']
    arguments = [*alias, *constraints]
    if required:
        if arguments:
            return f"    {identifier}: {type_name} = Field({', '.join(arguments)})"
        return f"    {identifier}: {type_name}"
    optional_type = type_name if property_schema.get("nullable") else f"{type_name} | None"
    if arguments:
        return f"    {identifier}: {optional_type} = Field(default=None, {', '.join(arguments)})"
    return f"    {identifier}: {optional_type} = None"


def _python_property_schema(
    model_name: str,
    property_name: str,
    property_schema: Mapping[str, Any],
) -> Mapping[str, Any]:
    if model_name == "AlgorithmsWithVariantsDTO" and property_name == "latestAlgorithmParameter":
        return {"type": "object"}
    return property_schema


def _uses_unique_item_validator(schemas: Mapping[str, Mapping[str, Any]]) -> bool:
    return any(
        property_schema.get("type") == "array" and property_schema.get("uniqueItems") is True
        for schema in schemas.values()
        for _, property_schema in _properties(schema)
    )


def _render_python_models(specification: Mapping[str, Any]) -> str:
    schemas = _component_schemas(specification)
    request_roots: set[str] = set()
    response_roots: set[str] = set()
    for raw_path_item in _as_mapping(specification["paths"], "OpenAPI paths").values():
        path_item = _as_mapping(raw_path_item, "path item")
        for method in HTTP_METHODS:
            if method in path_item:
                operation = _as_mapping(path_item[method], "operation")
                request_roots.update(_referenced_schemas(_request_schema(operation)))
                response_roots.update(_referenced_schemas(operation.get("responses", {})))
    request_only_models = set(_schema_closure(schemas, request_roots)).difference(
        _schema_closure(schemas, response_roots)
    )
    uses_unique_item_validator = _uses_unique_item_validator(schemas)
    lines = [
        _generated_header("#").rstrip(),
        "from __future__ import annotations",
        "",
        "from datetime import datetime",
        "from typing import " + ("Annotated, " if uses_unique_item_validator else "") + "Any, Literal",
        "",
        "from pydantic import "
        + ("AfterValidator, " if uses_unique_item_validator else "")
        + "BaseModel, ConfigDict, Field",
        "",
        "",
    ]
    if uses_unique_item_validator:
        lines.extend(
            [
                "def _validate_unique_items(items: list[Any]) -> list[Any]:",
                "    for index, item in enumerate(items):",
                "        if item in items[:index]:",
                '            raise ValueError("items must be unique")',
                "    return items",
                "",
                "",
            ]
        )
    lines.extend(
        [
            "class EmsModel(BaseModel):",
            '    """EMS wire model that validates known fields and ignores additional response fields."""',
            "",
            '    model_config = ConfigDict(extra="ignore", populate_by_name=True)',
            "",
        ]
    )
    for index, (name, schema) in enumerate(schemas.items()):
        if schema.get("type") != "object":
            raise ValueError(f"Only object schemas are supported by the EMS model generator: {name}")
        required = set(schema.get("required", []))
        # The latest response adds fields to the existing parameter model.
        base = "AlgorithmParameter" if name == "LatestAlgorithmParameter" else "EmsModel"
        lines.extend(([""] if index == 0 else ["", ""]) + [f"class {name}({base}):"])
        if name in request_only_models:
            lines.extend(['    model_config = ConfigDict(extra="forbid")', ""])
        properties = _properties(schema)
        if not properties:
            lines.append("    pass")
        else:
            lines.extend(
                _python_field(
                    property_name,
                    _python_property_schema(name, property_name, property_schema),
                    required=property_name in required,
                )
                for property_name, property_schema in properties
            )
    lines.extend(["", ""])
    for name in schemas:
        lines.append(f"{name}.model_rebuild()")
    exported = ["EmsModel", *schemas.keys()]
    lines.extend(["", "__all__ = ["])
    lines.extend(f'    "{name}",' for name in exported)
    lines.extend(["]", ""])
    return "\n".join(lines)


def _response_schema(operation: Mapping[str, Any]) -> Mapping[str, Any] | None:
    responses = _as_mapping(operation.get("responses", {}), "operation responses")
    for status in ("200", "201", "202"):
        response = responses.get(status)
        if response is None:
            continue
        content = _as_mapping(_as_mapping(response, f"response {status}").get("content", {}), "response content")
        media_type = content.get("application/json")
        if media_type is None:
            return None
        schema = _as_mapping(_as_mapping(media_type, "application/json").get("schema"), "response schema")
        return schema
    return None


def _allows_empty_response(operation: Mapping[str, Any]) -> bool:
    responses = _as_mapping(operation.get("responses", {}), "operation responses")
    return "204" in responses


def _request_schema(operation: Mapping[str, Any]) -> Mapping[str, Any] | None:
    request_body = operation.get("requestBody")
    if request_body is None:
        return None
    content = _as_mapping(_as_mapping(request_body, "request body").get("content", {}), "request content")
    media_type = content.get("application/json")
    if media_type is None:
        raise ValueError("Only application/json EMS request bodies are supported")
    return _as_mapping(_as_mapping(media_type, "application/json").get("schema"), "request schema")


def _referenced_model_names(schema: Mapping[str, Any] | None) -> set[str]:
    if schema is None:
        return set()
    if "$ref" in schema:
        return {_reference_name(str(schema["$ref"]))}
    if schema.get("type") == "array":
        return _referenced_model_names(_as_mapping(schema.get("items"), "array items"))
    return set()


def _operation_model_names(specification: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for raw_path_item in _as_mapping(specification["paths"], "OpenAPI paths").values():
        path_item = _as_mapping(raw_path_item, "path item")
        for method in HTTP_METHODS:
            raw_operation = path_item.get(method)
            if raw_operation is None:
                continue
            operation = _as_mapping(raw_operation, "operation")
            names.update(_referenced_model_names(_request_schema(operation)))
            names.update(_referenced_model_names(_response_schema(operation)))
    return names


def _operation_parameters(path_item: Mapping[str, Any], operation: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    values = [*path_item.get("parameters", []), *operation.get("parameters", [])]
    return [_as_mapping(value, "operation parameter") for value in values]


def _python_parameter(
    parameter: Mapping[str, Any],
    *,
    optional: bool,
) -> str:
    name = _snake_case(str(parameter["name"]))
    schema = _as_mapping(parameter.get("schema"), "parameter schema")
    type_name = _python_type(schema)
    return f"{name}: {type_name} | None = None" if optional else f"{name}: {type_name}"


def _query_value(parameter: Mapping[str, Any]) -> str:
    name = _snake_case(str(parameter["name"]))
    schema = _as_mapping(parameter.get("schema"), "parameter schema")
    if schema.get("format") == "date-time":
        return f"{name}.isoformat() if {name} is not None else None"
    return name


def _render_python_operations(specification: Mapping[str, Any]) -> str:
    schemas = _component_schemas(specification)
    model_names = _operation_model_names(specification)
    unknown_models = model_names.difference(schemas)
    if unknown_models:
        raise ValueError(f"Operations reference unknown models: {', '.join(sorted(unknown_models))}")
    lines = [
        _generated_header("#").rstrip(),
        "from __future__ import annotations",
        "",
        "from collections.abc import Callable",
        "from datetime import datetime",
        "from typing import Any",
        "from urllib.parse import quote",
        "",
        "from pydantic import BaseModel, TypeAdapter",
        "",
        "from .models import (",
        *[f"    {name}," for name in sorted(model_names, key=str.casefold)],
        ")",
        "",
        "",
        "class _GeneratedEmsOperations:",
        '    """Internal generated operations delegated to by ExperimentManagementClient."""',
        "",
        "    def __init__(self, send_request: Callable[..., Any]):",
        "        self._send_request = send_request",
        "",
        "    def _request(",
        "        self,",
        "        method: str,",
        "        endpoint: str,",
        "        *,",
        "        body: BaseModel | None = None,",
        "        params: dict[str, Any] | None = None,",
        "    ) -> Any:",
        '        payload = body.model_dump(mode="json", by_alias=True, exclude_none=True) if body is not None else None',
        "        response = self._send_request(method=method, endpoint=endpoint, params=params, body=payload)",
        "        response.raise_for_status()",
        "        return response.json() if response.text else None",
    ]

    for path, raw_path_item in _as_mapping(specification["paths"], "OpenAPI paths").items():
        path_item = _as_mapping(raw_path_item, f"path {path}")
        for method in HTTP_METHODS:
            raw_operation = path_item.get(method)
            if raw_operation is None:
                continue
            operation = _as_mapping(raw_operation, f"{method} {path}")
            operation_id = operation.get("operationId")
            if not isinstance(operation_id, str) or not operation_id:
                raise ValueError(f"{method.upper()} {path} has no operationId")
            parameters = _operation_parameters(path_item, operation)
            unsupported_parameters = [
                parameter for parameter in parameters if parameter.get("in") not in {"path", "query"}
            ]
            if unsupported_parameters:
                raise ValueError(f"{method.upper()} {path} contains unsupported parameter locations")
            request_schema = _request_schema(operation)
            response_schema = _response_schema(operation)
            required_parameters = [parameter for parameter in parameters if parameter.get("required")]
            optional_parameters = [parameter for parameter in parameters if not parameter.get("required")]
            signature = [_python_parameter(parameter, optional=False) for parameter in required_parameters]
            if request_schema is not None:
                signature.append(f"body: {_python_type(request_schema)}")
            if optional_parameters:
                signature.append("*")
                signature.extend(_python_parameter(parameter, optional=True) for parameter in optional_parameters)
            lines.extend(
                [
                    "",
                    f"    def operation_{_snake_case(operation_id)}(",
                    "        self,",
                    *[f"        {item}," for item in signature],
                    "    ) -> Any:",
                ]
            )
            endpoint = str(path)
            for parameter in parameters:
                parameter_name = str(parameter["name"])
                endpoint = endpoint.replace(
                    "{" + parameter_name + "}",
                    "{quote(str(" + _snake_case(parameter_name) + "), safe='')}",
                )
            query_parameters = [parameter for parameter in parameters if parameter.get("in") == "query"]
            if query_parameters:
                lines.extend(
                    [
                        "        params = {",
                        *[
                            f'            "{parameter["name"]}": {_query_value(parameter)},'
                            for parameter in query_parameters
                        ],
                        "        }",
                        "        params = {key: value for key, value in params.items() if value is not None}",
                    ]
                )
            endpoint_argument = f'f"{endpoint}"' if "{" in endpoint else f'"{endpoint}"'
            request_arguments = [f'            "{method.upper()}",', f"            {endpoint_argument},"]
            if request_schema is not None:
                request_arguments.append("            body=body,")
            if query_parameters:
                request_arguments.append("            params=params,")
            if response_schema is None:
                lines.extend(
                    [
                        "        self._request(",
                        *request_arguments,
                        "        )",
                        "        return None",
                    ]
                )
            else:
                lines.extend(
                    [
                        "        payload = self._request(",
                        *request_arguments,
                        "        )",
                    ]
                )
                if _allows_empty_response(operation):
                    lines.extend(
                        [
                            "        if payload is None:",
                            "            return None",
                        ]
                    )
                lines.append(f"        return TypeAdapter({_python_type(response_schema)}).validate_python(payload)")

    lines.append("")
    return "\n".join(lines)


def _render_outputs(specification: Mapping[str, Any]) -> dict[Path, bytes]:
    schemas = _component_schemas(specification)
    java_operations = {
        class_name: _render_java_serving_operation(specification, operation_id, class_name)
        for operation_id, class_name in JAVA_SERVING_OPERATIONS.items()
    }
    java_response_models = set().union(*(models for _, models in java_operations.values()))
    java_schemas = _schema_closure(schemas, java_response_models)
    outputs: dict[Path, bytes] = {
        DOCS_REFERENCE_PATH: build_reference(specification).encode("utf-8"),
        PYTHON_MODELS_PATH: _render_python_models(specification).encode("utf-8"),
        PYTHON_OPERATIONS_PATH: _render_python_operations(specification).encode("utf-8"),
    }
    outputs.update(
        {
            JAVA_OUTPUT_DIRECTORY / f"{name}.java": content.encode("utf-8")
            for name, (content, _) in java_operations.items()
        }
    )
    outputs.update(
        {
            JAVA_OUTPUT_DIRECTORY / f"{name}.java": _render_java_model(name, schema).encode("utf-8")
            for name, schema in java_schemas.items()
        }
    )
    return outputs


def _check_outputs(outputs: Mapping[Path, bytes]) -> list[Path]:
    stale = [path for path, content in outputs.items() if not path.is_file() or path.read_bytes() != content]
    expected_java = {path for path in outputs if path.parent == JAVA_OUTPUT_DIRECTORY}
    if JAVA_OUTPUT_DIRECTORY.exists():
        stale.extend(path for path in JAVA_OUTPUT_DIRECTORY.glob("*.java") if path not in expected_java)
    return sorted(set(stale))


def _write_outputs(outputs: Mapping[Path, bytes]) -> None:
    expected_java = {path for path in outputs if path.parent == JAVA_OUTPUT_DIRECTORY}
    if JAVA_OUTPUT_DIRECTORY.exists():
        for path in JAVA_OUTPUT_DIRECTORY.glob("*.java"):
            if path not in expected_java:
                path.unlink()
    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or path.read_bytes() != content:
            path.write_bytes(content)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--generate",
        action="store_true",
        help="Rewrite generated outputs from the vendored contract without network access.",
    )
    modes.add_argument(
        "--check",
        action="store_true",
        help="Fail when generated outputs are stale relative to the vendored contract (default).",
    )
    arguments = parser.parse_args()
    specification = _load_specification(CONTRACT_PATH.read_bytes())
    outputs = _render_outputs(specification)
    if arguments.generate:
        _write_outputs(outputs)
        print("Generated EMS bindings and reference from the bundled OpenAPI contract")
        return 0

    stale = _check_outputs(outputs)
    if stale:
        print("Stale generated EMS contract outputs:", file=sys.stderr)
        for path in stale:
            print(f"  {path.relative_to(REPOSITORY_ROOT)}", file=sys.stderr)
        print(
            "Run python/scripts/generate_ems_contract.py --generate after reviewing the bundled OpenAPI contract.",
            file=sys.stderr,
        )
        return 1
    print("Verified generated EMS bindings and reference against the bundled OpenAPI contract")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
