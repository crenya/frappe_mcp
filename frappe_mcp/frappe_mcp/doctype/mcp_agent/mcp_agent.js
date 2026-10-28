// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Agent", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Run Now"), () =>
			frappe
				.call({ method: "frappe_mcp.agents.run_now", args: { name: frm.doc.name } })
				.then((r) => frappe.show_alert({ message: r.message, indicator: "blue" }))
		);
	},
});
