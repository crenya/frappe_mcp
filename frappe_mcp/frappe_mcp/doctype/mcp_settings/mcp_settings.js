// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("MCP Settings", {
	refresh(frm) {
		frm.set_intro("");
		const { frappe_update, core_mcp, no_access } = frm.doc.__onload || {};
		const notices = [];
		if (frappe_update) notices.push(frappe.utils.escape_html(frappe_update.message));
		if (core_mcp) {
			const link = `<a href="/app/system-settings">${__("System Settings")}</a>`;
			notices.push(
				__(
					"Frappe's own MCP server is also on for this site. It follows each user's permissions, but not this page: hidden personal data, blocked DocTypes, write limits and the request log do not apply to it, and an AI app that signed in here can use it too. To allow only crenyaMCP, turn off Enable MCP in {0} (AI Agents tab).",
					[link]
				) +
					`<div class="mt-2"><button type="button" class="btn btn-xs btn-default" data-mcp-core-off>${__(
						"Turn off Frappe's MCP server"
					)}</button></div>`
			);
		}
		if (no_access) notices.push(no_access_notice(no_access));
		if (!notices.length) return;
		// one intro for both: Frappe 16 keeps only the last set_intro
		frm.set_intro(
			notices.map((notice) => `<div>${notice}</div>`).join("<br>"),
			frappe_update ? "red" : "orange"
		);
		// the notice's own buttons; the intro is redrawn with every refresh
		const $intro = $(frm.layout.wrapper).find(".form-message-container, .form-message");
		$intro.find("[data-mcp-core-off]").on("click", () => turn_off_core_mcp(frm));
		$intro.find("[data-mcp-show]").on("click", () => show_users_without_access(no_access));
		$intro.find("[data-mcp-add]").on("click", () => add_allowed_roles(frm, no_access.add_roles));
	},
});

function turn_off_core_mcp(frm) {
	frappe.confirm(
		__(
			"AI apps connected straight to Frappe's MCP server will stop working. crenyaMCP and everything connected to it keep working. Turn it off?"
		),
		() =>
			frappe.xcall("frappe_mcp.frappe_mcp.doctype.mcp_settings.mcp_settings.turn_off_core_mcp").then(() => {
				frappe.show_alert({ message: __("Frappe's MCP server is off"), indicator: "green" });
				frm.reload_doc();
			})
	);
}

const bold_list = (names) => names.map((n) => `<b>${frappe.utils.escape_html(n)}</b>`).join(", ");

function no_access_notice({ count, total, users, add_roles }) {
	const names = users.slice(0, 3).map((u) => u.full_name || u.user);
	const who = bold_list(names) + (count > names.length ? " " + __("and {0} more", [count - names.length]) : "");
	const fix = add_roles.length
		? " " + __("Add to Allowed Roles: {0}.", [bold_list(add_roles)])
		: " " + __("They have no role yet; give them one in User.");
	const button = (action, label) =>
		`<button type="button" class="btn btn-xs btn-default" ${action}>${label}</button>`;
	return (
		__("{0} of {1} desk users cannot use the assistant, because none of their roles is in Allowed Roles: {2}.", [count, total, who]) +
		fix +
		`<div class="mt-2">${button("data-mcp-show", __("Show all"))} ${
			add_roles.length ? button("data-mcp-add", __("Add these roles")) : ""
		}</div>`
	);
}

function show_users_without_access({ count, users }) {
	const esc = frappe.utils.escape_html;
	const rows = users.map(
		(u) =>
			`<tr><td>${esc(u.full_name || "")}</td><td>${esc(u.user)}</td><td>${esc(u.roles.join(", ")) || "-"}</td></tr>`
	);
	const more = count > users.length ? `<p>${__("and {0} more", [count - users.length])}</p>` : "";
	frappe.msgprint({
		title: __("Users who cannot use the assistant"),
		message: `<table class="table table-bordered"><thead><tr><th>${__("Name")}</th><th>${__("User")}</th><th>${__(
			"Roles"
		)}</th></tr></thead><tbody>${rows.join("")}</tbody></table>${more}`,
		wide: true,
	});
}

function add_allowed_roles(frm, roles) {
	const have = (frm.doc.allowed_roles || []).map((r) => r.role);
	roles.filter((r) => !have.includes(r)).forEach((role) => frm.add_child("allowed_roles", { role }));
	frm.refresh_field("allowed_roles");
	frm.dirty();
	frm.scroll_to_field("allowed_roles");
	frappe.show_alert({ message: __("Roles added. Check the list, then press Save."), indicator: "blue" });
}
