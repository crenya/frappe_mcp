// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Settings", {
	refresh(frm) {
		frm.set_intro("");
		if (!frm.doc.__onload?.core_mcp) return;
		const link = `<a href="/app/system-settings">${__("System Settings")}</a>`;
		frm.set_intro(
			__(
				"Frappe's own MCP server is also on for this site. It follows each user's permissions, but not this page: hidden personal data, blocked DocTypes, write limits and the request log do not apply to it, and an AI app that signed in here can use it too. To allow only crenyaMCP, turn off Enable MCP in {0} (AI Agents tab).",
				[link]
			),
			"orange"
		);
	},
});
