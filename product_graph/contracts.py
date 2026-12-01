"""Translate OpenAPI operation schemas into portable JSON Schema contracts."""

from urllib.parse import unquote

from jsonschema import Draft202012Validator


DIALECT = "https://json-schema.org/draft/2020-12/schema"
LOCATIONS = {"path", "query", "header", "cookie"}
SCHEMA_FIELDS = {
    "type", "title", "description", "format", "default", "enum", "const",
    "required", "additionalProperties", "properties", "items", "allOf", "anyOf",
    "oneOf", "not", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "minLength", "maxLength", "pattern", "minItems", "maxItems",
    "uniqueItems", "minProperties", "maxProperties", "readOnly", "writeOnly",
}
SCHEMA_MAPS = {"properties", "patternProperties", "dependentSchemas", "$defs"}
SWAGGER_PARAMETER_FIELDS = SCHEMA_FIELDS - {"required"}
SCHEMA_LISTS = {"allOf", "anyOf", "oneOf", "prefixItems"}
SCHEMA_VALUES = {
    "items", "not", "additionalProperties", "contains", "if", "then", "else",
    "propertyNames", "unevaluatedItems", "unevaluatedProperties",
}


class UnsupportedContract(ValueError):
    pass


def local_target(document, ref):
    if not isinstance(ref, str) or not ref.startswith("#/"):
        raise UnsupportedContract("Contract uses a reference outside the OpenAPI document")
    target = document
    for segment in unquote(ref[2:]).split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        try:
            target = target[int(key)] if isinstance(target, list) else target[key]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise UnsupportedContract(f"Unresolved OpenAPI reference {ref}") from exc
    return target


def dereference(document, record):
    refs = set()
    while "$ref" in record:
        ref = record["$ref"]
        if ref in refs:
            raise UnsupportedContract("Circular OpenAPI reference outside a schema")
        refs.add(ref)
        record = local_target(document, ref)
    return record


class ContractSchema:
    def __init__(self, document):
        self.document = document
        self.modern = document.get("openapi", "").startswith("3.1.")
        if self.modern and document.get("jsonSchemaDialect") not in (
            None, DIALECT, "https://spec.openapis.org/oas/3.1/dialect/base",
        ):
            raise UnsupportedContract("OpenAPI document declares a custom schema dialect")
        self.definitions = {}
        self.names = {}
        self.namespace = "openapi_references"

    def convert(self, schema):
        if isinstance(schema, bool) and self.modern:
            return schema
        if not isinstance(schema, dict):
            raise UnsupportedContract("Expected an OpenAPI schema object")
        if {"$id", "$anchor", "$dynamicAnchor", "$dynamicRef", "$schema"} & schema.keys():
            raise UnsupportedContract("Schema declares its own reference scope or dialect")
        result = {}
        for key, value in schema.items():
            if key == "$ref":
                if value not in self.names:
                    target = local_target(self.document, value)
                    name = self.names[value] = f"schema_{len(self.names)}"
                    self.definitions[name] = self.convert(target)
                result[key] = f"#/$defs/{self.namespace}/$defs/{self.names[value]}"
                if not self.modern:
                    return {key: result[key]}
            elif key in SCHEMA_MAPS and (self.modern or key in SCHEMA_FIELDS):
                result[key] = {name: self.convert(child) for name, child in value.items()}
            elif key in SCHEMA_LISTS and (self.modern or key in SCHEMA_FIELDS):
                result[key] = [self.convert(child) for child in value]
            elif key in SCHEMA_VALUES and (self.modern or key in SCHEMA_FIELDS):
                result[key] = value if isinstance(value, bool) else self.convert(value)
            elif self.modern or key in SCHEMA_FIELDS:
                result[key] = value
        if not self.modern:
            if self.document.get("swagger") == "2.0" and result.get("type") == "file":
                result.update(type="string", format="binary")
            if schema.get("nullable") is True and "type" in result:
                result["type"] = [result["type"], "null"]
            for bound in ("Minimum", "Maximum"):
                if result.get(f"exclusive{bound}") is True and bound.lower() in result:
                    result[f"exclusive{bound}"] = result.pop(bound.lower())
                elif isinstance(result.get(f"exclusive{bound}"), bool):
                    result.pop(f"exclusive{bound}")
        return result

    def build(self, schema):
        if isinstance(schema, dict):
            existing = schema.get("$defs", {})
            while self.namespace in existing:
                self.namespace += "_"
        converted = self.convert(schema)
        if isinstance(converted, bool):
            return converted
        result = {"$schema": DIALECT, **converted}
        if self.definitions:
            result.setdefault("$defs", {})[self.namespace] = {"$defs": self.definitions}
        Draft202012Validator.check_schema(result)
        return result


def object_schema(fields, required):
    schema = {"type": "object", "properties": fields, "additionalProperties": False}
    if required:
        schema["required"] = sorted(required)
    return schema


def operation_contract(document, path_item, operation):
    swagger = document.get("swagger") == "2.0"
    security = operation.get("security", document.get("security", []))
    declared_schemes = (document.get("securityDefinitions", {}) if swagger else
                        document.get("components", {}).get("securitySchemes", {}))
    schemes = {}
    for name in sorted({name for requirement in security for name in requirement}):
        if name not in declared_schemes:
            raise UnsupportedContract(f"Undefined OpenAPI security scheme {name}")
        schemes[name] = dereference(document, declared_schemes[name])
    credential_fields = {
        (scheme["in"], scheme["name"].lower() if scheme["in"] == "header" else scheme["name"])
        for scheme in schemes.values() if scheme.get("type") == "apiKey"
    }

    parameters = {}
    for raw in [*path_item.get("parameters", []), *operation.get("parameters", [])]:
        parameter = dereference(document, raw)
        parameters[parameter["in"], parameter["name"]] = parameter

    fields = {}
    required = set()
    serialization = {}
    for location in sorted(LOCATIONS):
        group = {}
        mandatory = set()
        for (where, name), parameter in parameters.items():
            if where != location:
                continue
            if (location, name.lower() if location == "header" else name) in credential_fields:
                continue
            if location == "header" and name.lower() in {"accept", "authorization", "content-type"}:
                continue
            content = parameter.get("content", {})
            schema = parameter.get("schema")
            if content:
                media, definition = next(iter(content.items()))
                schema = definition.get("schema", {})
                encoding = {"media_type": media}
            elif swagger:
                schema = {key: value for key, value in parameter.items() if key in SWAGGER_PARAMETER_FIELDS}
                encoding = {"collectionFormat": parameter.get("collectionFormat", "csv")}
            else:
                style = parameter.get("style", "form" if location in {"query", "cookie"} else "simple")
                encoding = {"style": style, "explode": parameter.get("explode", style == "form"),
                            "allowReserved": parameter.get("allowReserved", False)}
            group[name] = schema if schema is not None else {}
            serialization.setdefault(location, {})[name] = encoding
            if location == "path" or parameter.get("required"):
                mandatory.add(name)
        if group:
            fields[location] = object_schema(group, mandatory)
        if mandatory:
            required.add(location)

    body = dereference(document, operation.get("requestBody", {}))
    alternatives = body.get("content", {})
    if swagger:
        body = next((parameter for (where, _), parameter in parameters.items() if where == "body"), {})
        form = {name: parameter for (where, name), parameter in parameters.items() if where == "formData"}
        consumes = operation.get("consumes", document.get("consumes", ["application/json"]))
        if body:
            alternatives = {media: {"schema": body["schema"]} for media in consumes}
        elif form:
            body = {"required": any(parameter.get("required") for parameter in form.values())}
            schema = object_schema({
                name: ({"type": "string", "format": "binary"} if parameter.get("type") == "file" else
                       {key: value for key, value in parameter.items() if key in SWAGGER_PARAMETER_FIELDS})
                for name, parameter in form.items()
            }, [name for name, parameter in form.items() if parameter.get("required")])
            alternatives = {media: {"schema": schema} for media in consumes}
    for media, definition in alternatives.items():
        if "encoding" in definition:
            serialization.setdefault("body", {})[media] = definition["encoding"]
    if alternatives:
        fields["body"] = {"oneOf": [
            object_schema({"media_type": {"enum": [media]}, "value": definition.get("schema", {})},
                          {"media_type", "value"})
            for media, definition in sorted(alternatives.items())
        ]}
        if body.get("required"):
            required.add("body")

    responses = {}
    for status, raw in operation.get("responses", {}).items():
        response = dereference(document, raw)
        content = response.get("content", {})
        if swagger and "schema" in response:
            produces = operation.get("produces", document.get("produces", ["application/json"]))
            content = {media: {"schema": response["schema"]} for media in produces}
        responses[str(status)] = {
            "description": response.get("description"),
            "content": {media: ContractSchema(document).build(definition.get("schema", {}))
                        for media, definition in content.items()},
        }

    return {
        "input_schema": ContractSchema(document).build(object_schema(fields, required)),
        "responses": responses,
        "serialization": serialization,
        "security": security,
        "security_schemes": schemes,
    }
