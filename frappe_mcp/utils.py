"""Small helpers shared by the tool modules."""

import json

import frappe

# appended to the descriptions of tools that create or post documents, and to the instructions
RETRY_HINT = (
	"If a write call times out or returns no result, search for the document before retrying to "
	"avoid duplicates."
)


def jsonable(value):
	"""Round-trip through frappe.as_json so the result is plain JSON (dates, Decimals, ...)."""
	return json.loads(frappe.as_json(value))


def sql_function(function, field, alias):
	"""A SELECT field for an aggregate, e.g. ("sum", "qty", "total"), in the form this Frappe accepts.

	v16 rejects function strings like "sum(qty) as total" and wants {"SUM": "qty", "as": "total"};
	v15 rejects that dict. `field` is a plain field name, without backticks.
	"""
	if int(frappe.__version__.split(".")[0]) >= 16:
		return {function.upper(): field, "as": alias}
	return f"{function.lower()}({field}) as {alias}"


def schema(properties, required=()):
	"""A closed JSON Schema object for a tool's input."""
	return {
		"$schema": "https://json-schema.org/draft/2020-12/schema",
		"type": "object",
		"properties": properties,
		"required": list(required),
		"additionalProperties": False,
	}


def parse_json_container(value):
	"""The object / array a string argument encodes (Frappe accepts JSON strings for dict and list
	arguments), or None when `value` is not such a string."""
	if not isinstance(value, str):
		return None
	text = value.strip()
	if not text.startswith(("{", "[")):
		return None
	try:
		parsed = json.loads(text)
	except ValueError:
		return None
	return parsed if isinstance(parsed, dict | list) else None
