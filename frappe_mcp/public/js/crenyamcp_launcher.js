// crenyaMCP chat in the ERPNext desk (Frappe v15 and v16): a button, Cmd/Ctrl+I, and a right-side
// panel holding /crenyamcp?embed=1 in an iframe (same origin, so the desk session cookie works and
// the chat's CSS never meets the desk's). Added to desk pages by frappe_mcp.desk_chat.add_to_page.
// Plain script, no dependency on Flow. #crenyamcp-open in the URL opens the panel (for testing).
(function () {
	"use strict";
	if (window.top !== window || window.crenyamcp) return;

	var PAGE = "/crenyamcp";
	// MCP Settings > Keep Flow in the desk too: both buttons, and Cmd/Ctrl+I stays Flow's
	var KEEP_FLOW = !!(document.currentScript && document.currentScript.hasAttribute("data-keep-flow"));
	var STORE_KEY = "crenyamcp_launcher";
	var DEFAULT_WIDTH = 420;
	var MIN_WIDTH = 360;
	var MAX_WIDTH = 720;
	// the page beside a docked panel keeps this much room; narrower windows get the panel over it
	var MIN_PAGE_WIDTH = 880;
	var PHONE_WIDTH = 640;
	var SLIDE_MS = 200;
	var LABEL = "crenya";
	var MARK =
		'<svg class="crenyamcp-mark" viewBox="0 0 256 256" width="16" height="16" aria-hidden="true">' +
		'<path d="M16.6 116.3A112 112 0 0 1 116.3 16.6L121.1 62.4A66 66 0 0 0 62.4 121.1Z" fill="#513AAF" stroke="#513AAF" stroke-width="10" stroke-linejoin="round"/>' +
		'<path d="M139.7 16.6A112 112 0 0 1 239.6 118.2L193.7 122.2A66 66 0 0 0 134.9 62.4Z" fill="#0291DD" stroke="#0291DD" stroke-width="10" stroke-linejoin="round"/>' +
		'<path d="M231.8 170.0A112 112 0 0 1 139.7 239.4L134.9 193.6A66 66 0 0 0 189.2 152.7Z" fill="#03A859" stroke="#03A859" stroke-width="10" stroke-linejoin="round"/>' +
		'<path d="M116.3 239.4A112 112 0 0 1 16.6 139.7L62.4 134.9A66 66 0 0 0 121.1 193.6Z" fill="#FB942D" stroke="#FB942D" stroke-width="10" stroke-linejoin="round"/></svg>';

	var state = load_state();
	var host, panel, frame, edge;
	var buttons = [];
	var floating = null;
	var loaded = false;

	// ---- page styles: Flow's controls hidden, our button's look, the room beside a docked panel
	var page_css = document.createElement("style");
	page_css.textContent =
		// Frappe v16's Flow: its rail icon, sidebar row and launcher element show only when Flow is kept
		(KEEP_FLOW ? "" : '.dock-utilities [aria-label="Flow"], .sidebar-flow, flow-launcher { display: none !important; }') +
		"@media screen { html[data-crenyamcp-docked] { margin-right: var(--crenyamcp-width); } }" +
		"@media (prefers-reduced-motion: no-preference) { html[data-crenyamcp-sliding] { transition: margin-right " +
		SLIDE_MS +
		"ms cubic-bezier(0.2, 0, 0, 1); } }" +
		".crenyamcp-toggle .crenyamcp-mark { display: block; }" +
		"li.crenyamcp-nav { display: flex; align-items: center; }" +
		"li.crenyamcp-nav .crenyamcp-toggle { display: flex; align-items: center; padding: 8px 10px; cursor: pointer; }" +
		"li.crenyamcp-nav .crenyamcp-toggle[aria-pressed='true'] { box-shadow: inset 0 -2px 0 #513AAF; }" +
		".dock-item.crenyamcp-toggle[aria-pressed='true'] { box-shadow: inset 2px 0 0 #513AAF; }" +
		".crenyamcp-floating { position: fixed; right: 16px; bottom: 16px; z-index: 1034; width: 44px; height: 44px; border-radius: 50%; " +
		"border: 1px solid rgba(128,128,128,.3); background: var(--card-bg, var(--surface-base, #fff)); box-shadow: 0 4px 14px rgba(0,0,0,.18); " +
		"display: flex; align-items: center; justify-content: center; cursor: pointer; padding: 0; }" +
		".crenyamcp-floating[aria-pressed='true'] { box-shadow: 0 0 0 2px #513AAF, 0 4px 14px rgba(0,0,0,.18); }" +
		"@media print { .crenyamcp-floating, crenyamcp-launcher { display: none !important; } }";
	document.head.appendChild(page_css);

	// ---- the panel, in a shadow root so the desk's CSS cannot reach it
	var PANEL_CSS =
		":host { all: initial; }" +
		".panel { position: fixed; top: 0; right: 0; bottom: 0; width: var(--w, 420px); z-index: 1035; box-sizing: border-box; display: flex; flex-direction: column;" +
		" background: var(--card-bg, var(--surface-base, #fff)); color: var(--text-color, var(--ink-gray-9, #171717));" +
		" border-left: 1px solid var(--border-color, rgba(128,128,128,.25)); font: 13px/1.4 -apple-system, BlinkMacSystemFont, 'Segoe UI', Inter, sans-serif; }" +
		":host([data-theme='dark']) .panel { background: var(--card-bg, var(--surface-base, #171717)); color: var(--text-color, #f4f4f4); }" +
		".panel[inert] { visibility: hidden; transform: translateX(100%); }" +
		"@media (prefers-reduced-motion: no-preference) { :host([data-sliding]) .panel { transition: transform " +
		SLIDE_MS +
		"ms cubic-bezier(0.2, 0, 0, 1); }" +
		" :host([data-sliding]) .panel[inert] { transition: transform " +
		SLIDE_MS +
		"ms cubic-bezier(0.2, 0, 0, 1), visibility 0s " +
		SLIDE_MS +
		"ms; } }" +
		".head { display: flex; align-items: center; gap: 8px; height: 44px; padding: 0 8px 0 14px; flex: none; border-bottom: 1px solid var(--border-color, rgba(128,128,128,.25)); }" +
		".head svg.crenyamcp-mark { flex: none; }" +
		".title { flex: 1; font-weight: 600; letter-spacing: .01em; }" +
		".act { all: unset; box-sizing: border-box; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center; border-radius: 6px; cursor: pointer; color: inherit; opacity: .7; }" +
		".act:hover, .act:focus-visible { opacity: 1; background: rgba(128,128,128,.16); }" +
		".act:focus-visible { outline: 2px solid #513AAF; outline-offset: -2px; }" +
		".act svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }" +
		"iframe { flex: 1; min-height: 0; width: 100%; border: 0; background: transparent; color-scheme: normal; }" +
		".shield { position: absolute; inset: 0; display: none; }" +
		".busy .shield { display: block; }" +
		".edge { position: absolute; top: 0; bottom: 0; left: -4px; width: 8px; cursor: ew-resize; touch-action: none; }" +
		".edge:hover, .busy .edge { background: linear-gradient(90deg, transparent 3px, #513AAF 3px, #513AAF 5px, transparent 5px); }" +
		"@media print { :host { display: none; } }" +
		"@media (max-width: " +
		(PHONE_WIDTH - 1) +
		"px) { .panel { width: auto; left: 0; border-left: 0; } .edge { display: none; } }";

	function build() {
		host = document.createElement("crenyamcp-launcher");
		var root = host.attachShadow({ mode: "open" });
		root.innerHTML =
			"<style>" +
			PANEL_CSS +
			"</style>" +
			'<div class="panel" role="dialog" aria-label="' +
			LABEL +
			'" inert>' +
			'<div class="head">' +
			MARK +
			'<div class="title">' + LABEL + "</div>" +
			'<a class="act full" href="' +
			PAGE +
			'" target="_blank" rel="noopener" title="Open full page" aria-label="Open full page">' +
			'<svg viewBox="0 0 16 16"><path d="M9 2.5h4.5V7M13.5 2.5 7 9M12 10v3a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h3"/></svg></a>' +
			'<button class="act close" title="' + (KEEP_FLOW ? "Close" : "Close (Ctrl/Cmd+I)") + '" aria-label="Close">' +
			'<svg viewBox="0 0 16 16"><path d="m3.5 3.5 9 9m0-9-9 9"/></svg></button>' +
			"</div>" +
			'<div class="shield"></div><div class="edge"></div>' +
			"</div>";
		panel = root.querySelector(".panel");
		edge = root.querySelector(".edge");
		root.querySelector(".close").addEventListener("click", close);
		edge.addEventListener("pointerdown", start_resize);
		document.body.appendChild(host);
		sync_theme();
	}

	function theme() {
		var t = document.documentElement.getAttribute("data-theme");
		if (t === "light" || t === "dark") return t;
		return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
	}

	function sync_theme() {
		if (host) host.setAttribute("data-theme", theme());
		post({ type: "crenyamcp:theme", theme: theme() });
	}

	// ---- layout
	function max_width() {
		return Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, window.innerWidth - 40));
	}

	function width() {
		return clamp(state.width || DEFAULT_WIDTH, MIN_WIDTH, max_width());
	}

	function clamp(v, lo, hi) {
		return Math.min(Math.max(v, lo), hi);
	}

	function place() {
		if (!panel) return;
		var w = width();
		panel.style.setProperty("--w", w + "px");
		var docked = !!state.open && window.innerWidth >= PHONE_WIDTH && window.innerWidth - w >= MIN_PAGE_WIDTH;
		var html = document.documentElement;
		html.style.setProperty("--crenyamcp-width", docked ? w + "px" : "");
		html.toggleAttribute("data-crenyamcp-docked", docked);
	}

	function slide() {
		var html = document.documentElement;
		html.toggleAttribute("data-crenyamcp-sliding", true);
		host.toggleAttribute("data-sliding", true);
		clearTimeout(slide.timer);
		slide.timer = setTimeout(function () {
			html.removeAttribute("data-crenyamcp-sliding");
			host.removeAttribute("data-sliding");
		}, SLIDE_MS + 50);
	}

	function start_resize(event) {
		if (event.button !== 0) return;
		event.preventDefault();
		var start_x = event.clientX;
		var start_w = width();
		edge.setPointerCapture(event.pointerId);
		panel.classList.add("busy");
		function move(e) {
			state.width = clamp(start_w + (start_x - e.clientX), MIN_WIDTH, max_width());
			place();
		}
		function end() {
			edge.removeEventListener("pointermove", move);
			edge.removeEventListener("lostpointercapture", end);
			panel.classList.remove("busy");
			save();
		}
		edge.addEventListener("pointermove", move);
		edge.addEventListener("lostpointercapture", end);
	}

	// ---- open and close
	function make_frame() {
		frame = document.createElement("iframe");
		frame.title = LABEL;
		frame.setAttribute("allow", "clipboard-read; clipboard-write; microphone");
		frame.addEventListener("load", function () {
			loaded = true;
			send_context();
		});
		frame.src = PAGE + "?embed=1&theme=" + theme();
		panel.insertBefore(frame, panel.querySelector(".shield"));
	}

	function open(opts) {
		opts = opts || {};
		if (!host) build();
		if (flow_open()) window.flow.toggle(); // one panel at a time
		if (opts.slide !== false) slide();
		state.open = true;
		if (!frame) make_frame();
		panel.inert = false;
		place();
		save();
		set_pressed(true);
		if (opts.focus !== false && frame.contentWindow) {
			try {
				frame.contentWindow.focus();
			} catch (e) {
				/* cross-origin frame (never expected): nothing to focus */
			}
		}
		send_context();
	}

	function close() {
		if (!host) return;
		var had_focus = host.matches(":focus-within") || (host.shadowRoot && host.shadowRoot.activeElement);
		slide();
		state.open = false;
		panel.inert = true;
		place();
		save();
		set_pressed(false);
		if (had_focus && document.activeElement) document.activeElement.blur();
	}

	function toggle() {
		if (state.open) close();
		else open();
	}

	function set_pressed(on) {
		buttons.concat(floating ? [floating] : []).forEach(function (b) {
			b.setAttribute("aria-pressed", on ? "true" : "false");
		});
	}

	// ---- desk context, posted to the chat on open and on every route change
	function get_route() {
		try {
			var route = window.frappe && frappe.get_route && frappe.get_route();
			if (Array.isArray(route)) return route.map(String);
		} catch (e) {
			/* desk not ready */
		}
		return [];
	}

	function context() {
		var route = get_route();
		var doctype = null;
		var name = null;
		var view = route[0] ? String(route[0]).toLowerCase() : null;
		if (route[0] === "Form" && route[1]) {
			doctype = route[1];
			name = route[2] || null;
		} else if (route[1] && (route[0] === "List" || route[0] === "Report" || route[0] === "Tree")) {
			doctype = route[1];
		}
		var frm = window.cur_frm;
		if (!name && frm && frm.doctype && frm.docname && route[0] === "Form") {
			doctype = frm.doctype;
			name = frm.docname;
		}
		return {
			type: "crenyamcp:context",
			version: 1,
			route: route,
			path: location.pathname + location.search,
			view: view,
			doctype: doctype,
			name: name,
			theme: theme(),
		};
	}

	function post(message) {
		if (frame && loaded && frame.contentWindow) frame.contentWindow.postMessage(message, location.origin);
	}

	function send_context() {
		if (state.open) post(context());
	}

	window.addEventListener("message", function (event) {
		// only the chat frame, from this site's own origin
		if (event.origin !== location.origin || !frame || event.source !== frame.contentWindow) return;
		var data = event.data;
		if (!data || typeof data !== "object") return;
		if (data.type === "crenyamcp:ready") {
			loaded = true;
			post({ type: "crenyamcp:theme", theme: theme() });
			send_context();
		} else if (data.type === "crenyamcp:toggle" || data.type === "crenyamcp:close") {
			// the key press happened inside the frame, where the page cannot see it
			if (data.type === "crenyamcp:close") close();
			else toggle();
		} else if (data.type === "crenyamcp:navigate") {
			navigate(data);
		}
	});

	// "/app/sales-invoice?docstatus=1&posting_date=2026-12-07" -> ["sales-invoice", {docstatus: "1", ...}]:
	// the route's parts, then its filters as an object. Given as one string, the desk escapes the "?"
	// and looks for a page called "sales-invoice?docstatus=..." (v15, and v16 for a one-part route)
	function route_args(path) {
		var at = path.indexOf("?");
		var hash = path.indexOf("#");
		var end = hash >= 0 ? hash : path.length;
		var route = path.slice(0, at >= 0 ? at : end).replace(/^\/(app|desk)\/?/, "");
		var parts = route.split("/").filter(Boolean).map(function (p) {
			try {
				return decodeURIComponent(p);
			} catch (e) {
				return p;
			}
		});
		if (at >= 0) {
			var options = {};
			new URLSearchParams(path.slice(at + 1, end)).forEach(function (v, k) {
				options[k] = v;
			});
			if (Object.keys(options).length) parts.push(options);
		}
		return parts;
	}

	// the chat asks the desk to open a document or a page of this site
	function navigate(data) {
		try {
			if (Array.isArray(data.route) && window.frappe && frappe.set_route) {
				frappe.set_route.apply(frappe, data.route.map(String));
			} else if (typeof data.path === "string" && /^\/(app|desk)(\/|$)/.test(data.path)) {
				if (window.frappe && frappe.set_route) frappe.set_route.apply(frappe, route_args(data.path));
				else location.assign(data.path);
			}
		} catch (e) {
			console.error("crenyaMCP could not navigate", e);
		}
	}

	function watch_routes() {
		var tries = 0;
		(function attach() {
			if (window.frappe && frappe.router && frappe.router.on) {
				frappe.router.on("change", function () {
					setTimeout(send_context, 0);
				});
			} else if (tries++ < 100) {
				return setTimeout(attach, 200);
			}
		})();
		if (window.jQuery) window.jQuery(document).on("page-change", function () {
			setTimeout(send_context, 0);
		});
	}

	// ---- Cmd/Ctrl+I, by the letter typed or by the key's place on layouts without Latin letters
	function is_toggle_key(e) {
		if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return false;
		return /^[!-~]$/.test(e.key) ? e.key.toLowerCase() === "i" : e.code === "KeyI";
	}

	window.addEventListener(
		"keydown",
		function (e) {
			if (!is_toggle_key(e) || flow_panel()) return;
			var target = e.composedPath ? e.composedPath()[0] : e.target;
			// rich text keeps Cmd/Ctrl+I for italics
			if (target && target.isContentEditable) return;
			e.preventDefault();
			e.stopImmediatePropagation();
			toggle();
		},
		true
	);

	// ---- the button: v16 rail (and expanded sidebar), v15 navbar, else floating
	function make_button(cls, extra) {
		var b = document.createElement("button");
		b.type = "button";
		b.className = "crenyamcp-toggle " + cls;
		b.setAttribute("aria-label", LABEL);
		b.setAttribute("aria-pressed", state.open ? "true" : "false");
		b.title = KEEP_FLOW ? LABEL : LABEL + " (Ctrl/Cmd+I)";
		b.addEventListener("click", function (e) {
			e.preventDefault();
			toggle();
		});
		b.innerHTML = extra;
		return b;
	}

	function track(el) {
		buttons.push(el);
		return el;
	}

	function mounted(selector) {
		return document.querySelector(selector);
	}

	function mount_buttons() {
		buttons = buttons.filter(function (b) {
			return b.isConnected;
		});
		var found = false;

		// Frappe v16 rail (".dock-utilities", items are button.dock-item) after search and notifications
		var utilities = document.querySelector(".dock-utilities");
		if (utilities) {
			found = true;
			if (!utilities.querySelector(".crenyamcp-toggle")) {
				var item = make_button("dock-item", '<span class="dock-item-icon">' + MARK + "</span>");
				var flow = utilities.querySelector('[aria-label="Flow"]');
				if (flow) flow.after(track(item));
				else utilities.appendChild(track(item));
			}
		}

		// v16 expanded sidebar: a row in the band under the header, made from the notifications row
		var band = document.querySelector(".standard-items-band");
		if (band) {
			found = true;
			if (!band.querySelector(".crenyamcp-toggle")) {
				var ref = band.querySelector(".sidebar-flow") || band.querySelector(".sidebar-notification");
				if (ref) {
					var row = ref.cloneNode(true);
					row.classList.remove("sidebar-flow", "sidebar-notification", "hidden");
					row.classList.add("crenyamcp-toggle");
					row.removeAttribute("id");
					row.setAttribute("aria-label", LABEL);
					row.setAttribute("aria-pressed", state.open ? "true" : "false");
					var icon = row.querySelector(".sidebar-item-icon, .item-icon, svg, use");
					var holder = icon && (icon.closest(".sidebar-item-icon, .item-icon") || icon.closest("svg") || icon);
					if (holder) holder.outerHTML = '<span class="sidebar-item-icon">' + MARK + "</span>";
					var label = row.querySelector(".sidebar-item-label, .item-label, .label");
					if (label) label.textContent = LABEL;
					Array.prototype.forEach.call(row.querySelectorAll(".notification-count, .es-badge, .keyboard-shortcut, kbd"), function (n) {
						n.remove();
					});
					row.addEventListener("click", function (e) {
						e.preventDefault();
						toggle();
					});
					ref.after(track(row));
				}
			}
		}

		// Frappe v15 navbar, before the notifications bell
		var bell = document.querySelector(".navbar .navbar-nav .dropdown-notifications");
		var nav = bell ? bell.parentElement : document.querySelector(".navbar .navbar-nav");
		if (!utilities && !band && nav) {
			found = true;
			if (!nav.querySelector(".crenyamcp-toggle")) {
				var li = document.createElement("li");
				li.className = "nav-item crenyamcp-nav";
				var btn = make_button("btn-reset nav-link text-muted", MARK);
				li.appendChild(btn);
				track(btn);
				if (bell) nav.insertBefore(li, bell);
				else nav.insertBefore(li, nav.firstChild);
			}
		}

		// neither: a floating button, shown once the desk has had time to draw its chrome
		if (found) {
			if (floating) {
				floating.remove();
				floating = null;
			}
		} else if (!floating && mount_buttons.late) {
			floating = make_button("crenyamcp-floating", MARK);
			document.body.appendChild(floating);
		}
	}

	function watch_chrome() {
		var queued = false;
		function run() {
			queued = false;
			mount_buttons();
			neutralize_flow();
		}
		new MutationObserver(function () {
			if (!queued) {
				queued = true;
				requestAnimationFrame(run);
			}
		}).observe(document.body, { childList: true, subtree: true });
		setTimeout(function () {
			mount_buttons.late = true;
			mount_buttons();
		}, 4000);
		run();
	}

	// ---- Flow (v16): the server drops its script; this covers a launcher that still got in and the
	// rail's own Flow button, so neither can open a second panel or take Cmd/Ctrl+I
	function neutralize_flow() {
		if (KEEP_FLOW) return watch_flow();
		var launcher = document.querySelector("flow-launcher");
		if (launcher) launcher.remove();
		if (window.frappe && frappe.flow) {
			frappe.flow.can_offer = function () {
				return false;
			};
			frappe.flow.is_enabled = function () {
				return false;
			};
		}
	}

	// Flow's own panel when it is kept and on this page, else null
	function flow_panel() {
		var launcher = KEEP_FLOW && document.querySelector("flow-launcher");
		return (launcher && launcher.shadowRoot && launcher.shadowRoot.querySelector(".panel")) || null;
	}

	function flow_open() {
		var flow = flow_panel();
		return !!(flow && !flow.inert && window.flow && window.flow.toggle);
	}

	// ours closes when Flow's opens: both dock on the right
	function watch_flow() {
		var flow = flow_panel();
		if (!flow || watch_flow.panel === flow) return;
		watch_flow.panel = flow;
		new MutationObserver(function () {
			if (state.open && flow_open()) close();
		}).observe(flow, { attributes: true, attributeFilter: ["inert"] });
	}

	function save() {
		try {
			localStorage.setItem(STORE_KEY, JSON.stringify({ open: !!state.open, width: state.width || null }));
		} catch (e) {
			/* blocked storage only forgets the layout */
		}
	}

	function load_state() {
		try {
			return JSON.parse(localStorage.getItem(STORE_KEY)) || {};
		} catch (e) {
			return {};
		}
	}

	function init() {
		neutralize_flow();
		watch_chrome();
		watch_routes();
		new MutationObserver(sync_theme).observe(document.documentElement, {
			attributes: true,
			attributeFilter: ["data-theme"],
		});
		window.addEventListener("resize", place);
		window.addEventListener("pagehide", save);
		// when Flow's own button or shortcut handler is still around, it reaches our panel
		if (!KEEP_FLOW) window.flow = { toggle: toggle, open: open };
		if (state.open || /(^|[#&])crenyamcp-open\b/.test(location.hash)) open({ focus: false, slide: false });
	}

	window.crenyamcp = { toggle: toggle, open: open, close: close };
	if (document.body) init();
	else document.addEventListener("DOMContentLoaded", init);
})();
