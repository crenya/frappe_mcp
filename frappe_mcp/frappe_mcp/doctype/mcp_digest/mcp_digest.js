// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Digest", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Send Now"), () =>
			frappe
				.call({
					method: "frappe_mcp.digests.send_now",
					args: { name: frm.doc.name },
					freeze: true,
				})
				.then((r) => {
					frappe.show_alert({ message: r.message, indicator: "green" });
					frm.reload_doc();
				})
		);
	},
});
