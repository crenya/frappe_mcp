# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from frappe_mcp.agents import validate_agent


class MCPAgent(Document):
	def validate(self):
		validate_agent(self)
