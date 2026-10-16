"""Whitelisted functions that the run_action tests call. They refuse to run outside tests (and the
default blocklist covers frappe_mcp.*)."""

import frappe

# an alias of a blocked function: its real path (frappe.client.get_count) must still be refused
from frappe.client import get_count

PARENT_DT = "MCP Action Parent"
CATEGORY_DT = "MCP Action Category"


def _only_in_tests():
	if not frappe.flags.in_test:
		frappe.throw("Test fixture", frappe.PermissionError)


@frappe.whitelist()
def make_todo(description, priority=None):
	"""Return an unsaved ToDo, like an ERPNext mapper (make_sales_invoice) does."""
	_only_in_tests()
	doc = frappe.new_doc("ToDo")
	doc.description = description
	if priority:
		doc.priority = priority
	return doc


@frappe.whitelist()
def make_mapped(source_name, target_doc=None):
	"""Mapper signature as used by frappe.model.mapper.make_mapped_doc."""
	_only_in_tests()
	return make_todo(f"_mcp mapped from {source_name}")


@frappe.whitelist()
def make_flagged_parent(category=None, subject="s", child_docstatus=None, docstatus=0):
	"""Return an unsaved parent with the ignore_* flags a mapper may set (ERPNext does)."""
	_only_in_tests()
	doc = frappe.new_doc(PARENT_DT)
	if subject:
		doc.subject = subject
	doc.category = category
	doc.append("items", {"row_value": "a"})
	doc.docstatus = docstatus
	if child_docstatus is not None:
		doc.items[0].docstatus = child_docstatus
	for target in (doc, *doc.items):
		target.flags.ignore_permissions = True
		target.flags.ignore_links = True
		target.flags.ignore_mandatory = True
		target.flags.ignore_validate = True
	return doc


@frappe.whitelist()
def make_blocked_doc():
	"""Return a document of a blocked DocType."""
	_only_in_tests()
	return frappe.new_doc("User")


@frappe.whitelist()
def echo(value=None, message=None):
	_only_in_tests()
	if message:
		frappe.msgprint(f"<b>{message}</b>")
		frappe.msgprint(message)
	return {"value": value}


@frappe.whitelist()
def todo_generator(description):
	"""Yield a document lazily: conversion must still strip it."""
	_only_in_tests()
	return (doc for doc in [make_todo(description)])


@frappe.whitelist()
def fail_after_insert(description):
	_only_in_tests()
	frappe.get_doc({"doctype": "ToDo", "description": description}).insert()
	frappe.throw("Action failed on purpose")


@frappe.whitelist()
def set_ignore_permissions_flag(fail=False):
	"""Leave frappe.flags.ignore_permissions on, as some ERPNext actions do; optionally fail after."""
	_only_in_tests()
	frappe.flags.ignore_permissions = True
	if fail:
		frappe.throw("Action failed on purpose")
	return {"ok": True}


@frappe.whitelist()
def needs_value(value, other=None):
	"""A required argument: calling it without `value` must be refused before it runs."""
	_only_in_tests()
	return {"value": value, "other": other}


@frappe.whitelist()
def big(size):
	"""A result of `size` characters."""
	_only_in_tests()
	return "x" * int(size)
