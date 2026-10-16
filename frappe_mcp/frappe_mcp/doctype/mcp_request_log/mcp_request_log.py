# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class MCPRequestLog(Document):
	@staticmethod
	def clear_old_logs(days=30):
		"""Interface used by Log Settings (frappe.core.doctype.log_settings.LogType)."""
		table = frappe.qb.DocType("MCP Request Log")
		frappe.db.delete(table, filters=(table.modified < (Now() - Interval(days=days))))
