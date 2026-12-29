"""
The description of the web API at /swagger.

It is drawn up from the routes and their schemas, so it cannot fall behind them. The first line
of a function's docstring becomes the summary, the rest the description.
"""
from __future__ import annotations

import re
from inspect import getdoc

from marshmallow import fields, missing, validate

KINDS = {fields.Dict: "object", fields.Integer: "integer", fields.Float: "number", fields.Boolean: "boolean", fields.List: "array"}


def _bodies() -> dict:
    from app import api
    from app.studio import api as studio
    return {
        "api.add_printer": api.AddPrinterSchema, "api.api_print_file": api.PrintRequestSchema,
        "api.api_diagnostics": api.DiagnoseSchema, "api.api_create_job": api.JobCreateSchema,
        "api.api_set_camera": api.CameraSchema, "api.api_delete_file": api.DeleteSchema,
        "api.api_rename_printer": api.RenameSchema, "api.set_notifications": api.NotifySchema,
        "studio.generate_model": studio.GenerateSchema, "studio.reshape": studio.ReshapeSchema,
        "studio.upload_link": studio.LinkSchema, "api.api_set_timelapse": api.CameraSchema,
        "studio.supports": studio.SupportSchema, "studio.slice_model": studio.SliceSchema,
        "studio.send_to_printer": studio.SendSchema, "studio.print_file": studio.PrintSchema,
    }


FORMS = {"studio.generate_model"}  # these take a file along with the fields


def _field(field: fields.Field) -> dict:
    described = {"type": next((name for kind, name in KINDS.items() if isinstance(field, kind)), "string")}
    if described["type"] == "array":
        described["items"] = _field(field.inner)
    if isinstance(field, fields.DateTime):
        described["format"] = "date-time"
    for check in field.validators:
        if isinstance(check, validate.OneOf):
            described["enum"] = list(check.choices)
        elif isinstance(check, validate.Range):
            described |= {"minimum": check.min, "maximum": check.max}
    if field.load_default is not missing:
        described["default"] = field.load_default
    if note := field.metadata.get("description"):
        described["description"] = note
    return described


def _shape(schema) -> dict:
    known = schema().fields
    shape = {"type": "object", "properties": {name: _field(f) for name, f in known.items()}}
    if required := [name for name, f in known.items() if f.required]:
        shape["required"] = required
    return shape


def describe(app) -> dict:
    bodies, paths = _bodies(), {}
    for rule in app.url_map.iter_rules():
        blueprint = rule.endpoint.partition(".")[0]
        if blueprint not in ("api", "studio") or rule.endpoint == "api.swagger_json":
            continue
        summary, _, rest = (getdoc(app.view_functions[rule.endpoint]) or "").partition("\n")
        entry = {
            "tags": ["Studio"] if blueprint == "studio" else ["Printers"] if rule.rule.startswith("/api/printer") else ["Server"],
            "summary": summary or rule.endpoint.partition(".")[2].removeprefix("api_").replace("_", " ").capitalize(),
            "description": rest.strip(),
            "parameters": [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                           for name in sorted(rule.arguments)],
            "responses": {"200": {"description": "Done"}, "401": {"description": "Not signed in"}},
        }
        if schema := bodies.get(rule.endpoint):
            shape, kind = _shape(schema), "application/json"
            if rule.endpoint in FORMS:
                shape["properties"]["image"] = {"type": "string", "format": "binary"}
                kind = "multipart/form-data"
            entry["requestBody"] = {"content": {kind: {"schema": shape}}}
        path = paths.setdefault(re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", rule.rule), {})
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            path[method.lower()] = entry
    return {
        "openapi": "3.0.3",
        "info": {"title": "ChitUI", "version": "2",
                 "description": "Everything the pages can do. Programs send the access key from your account page as "
                                "`Authorization: Bearer <key>`. Replies are `{\"success\": true, \"data\": …}` or "
                                "`{\"success\": false, \"error\": {\"message\": …}}`."},
        "components": {"securitySchemes": {"key": {"type": "http", "scheme": "bearer"}}},
        "security": [{"key": []}],
        "paths": dict(sorted(paths.items())),
    }
