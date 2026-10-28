// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Agent", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Copy Prompt"), () =>
			frappe.utils.copy_to_clipboard(frm.doc.client_prompt || "")
		);
	},
});
