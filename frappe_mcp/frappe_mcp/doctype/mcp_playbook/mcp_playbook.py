# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class MCPPlaybook(Document):
	def validate(self):
		if not NAME_RE.match(self.playbook_name or ""):
			frappe.throw(
				_("Playbook Name must be lowercase letters, digits and underscores, starting with a letter")
			)
		seen = set()
		for row in self.arguments:
			if not NAME_RE.match(row.argument_name or ""):
				frappe.throw(
					_("Row {0}: argument names must be lowercase letters, digits and underscores").format(
						row.idx
					)
				)
			if row.argument_name in seen:
				frappe.throw(_("Argument {0} is listed twice").format(row.argument_name))
			seen.add(row.argument_name)
