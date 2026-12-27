// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Settings", {
	refresh(frm) {
		frm.set_intro("");
		const { frappe_update, core_mcp } = frm.doc.__onload || {};
		const notices = [];
		if (frappe_update) notices.push(frappe.utils.escape_html(frappe_update.message));
		if (core_mcp) {
			const link = `<a href="/app/system-settings">${__("System Settings")}</a>`;
			notices.push(
				__(
					"Frappe's own MCP server is also on for this site. It follows each user's permissions, but not this page: hidden personal data, blocked DocTypes, write limits and the request log do not apply to it, and an AI app that signed in here can use it too. To allow only crenyaMCP, turn off Enable MCP in {0} (AI Agents tab).",
					[link]
				)
			);
		}
		if (!notices.length) return;
		// one intro for both: Frappe 16 keeps only the last set_intro
		frm.set_intro(
			notices.map((notice) => `<div>${notice}</div>`).join("<br>"),
			frappe_update ? "red" : "orange"
		);
	},
});
