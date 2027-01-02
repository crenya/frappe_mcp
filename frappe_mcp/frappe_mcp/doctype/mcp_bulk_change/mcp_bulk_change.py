# Copyright (c) 2027, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class MCPBulkChange(Document):
	"""The records one save_rows call changed, with their values before and after, so undo_rows can undo it."""

	@staticmethod
	def clear_old_logs(days=30):
		"""Interface used by Log Settings (frappe.core.doctype.log_settings.LogType)."""
		table = frappe.qb.DocType("MCP Bulk Change")
		frappe.db.delete(table, filters=(table.creation < (Now() - Interval(days=days))))
