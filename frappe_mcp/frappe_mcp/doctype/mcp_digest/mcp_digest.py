# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from frappe_mcp.digests import validate_digest


class MCPDigest(Document):
	def validate(self):
		validate_digest(self)
