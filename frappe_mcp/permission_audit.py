"""Installed apps' has_permission hooks that would refuse everyone on this Frappe.

Frappe 16.6x reads a has_permission hook's falsy answer as a refusal (`if not
controller_permission`), where 15 skipped None. A hook written for 15 that answers None for "let
the roles decide" then blocks every user but Administrator from opening the DocType's records,
while their lists still load. This reads each hook's own code (nothing is run) and names those that
can answer None, so a site check can warn before anyone hits it.
"""

import ast
import inspect
import textwrap

import frappe

from frappe_mcp.guards import _hook_none_refuses

CACHE_KEY = "frappe_mcp:permission_hook_issues"


def hook_issues() -> list[dict]:
	"""Hooks that can answer None where None is a refusal: [{doctype, method, app, line}]. Empty on
	Frappe 15, where None is skipped. Cached for an hour (hooks change only with a deploy)."""
	if not _hook_none_refuses():
		return []
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached is not None:
		return cached
	issues = []
	for doctype, methods in (frappe.get_hooks("has_permission") or {}).items():
		for method in methods:
			line = _none_line(method)
			if line is not None:
				issues.append(
					{"doctype": doctype, "method": method, "app": method.split(".")[0], "line": line}
				)
	frappe.cache.set_value(CACHE_KEY, issues, expires_in_sec=3600)
	return issues


def _none_line(method: str) -> int | None:
	"""The line where the hook can answer None (a `return None`, a bare `return`, or reaching the end
	of the function), or None when every path returns a value or the code can't be read."""
	try:
		func = inspect.unwrap(frappe.get_attr(method))
		source = textwrap.dedent(inspect.getsource(func))
		start = inspect.getsourcelines(func)[1]
		node = ast.parse(source).body[0]
	except Exception:
		return None
	if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
		return None
	for stmt in _own_nodes(node):
		if isinstance(stmt, ast.Return) and (
			stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
		):
			return start + stmt.lineno - 1
	if not _always_ends(node.body):
		return start + node.body[-1].end_lineno - 1
	return None


def _own_nodes(func):
	"""Nodes of `func`, not of functions or lambdas defined inside it."""
	stack = list(func.body)
	while stack:
		node = stack.pop()
		yield node
		for child in ast.iter_child_nodes(node):
			if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
				stack.append(child)


def _always_ends(body) -> bool:
	"""Whether every path through `body` ends in a return or a raise."""
	if not body:
		return False
	last = body[-1]
	if isinstance(last, ast.Return | ast.Raise):
		return True
	if isinstance(last, ast.If):
		return _always_ends(last.body) and _always_ends(last.orelse)
	if isinstance(last, ast.Try):
		return (_always_ends(last.body) or _always_ends(last.orelse)) and all(
			_always_ends(h.body) for h in last.handlers
		)
	if isinstance(last, ast.With | ast.AsyncWith):
		return _always_ends(last.body)
	return False
