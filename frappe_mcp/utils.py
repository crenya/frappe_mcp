"""Small helpers shared by the tool modules."""

import json

import frappe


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
