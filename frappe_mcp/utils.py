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
