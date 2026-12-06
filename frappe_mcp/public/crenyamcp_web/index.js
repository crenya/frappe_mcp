// Placeholder until the real crenyaMCP chat bundle is copied into this folder (see manifest.json).
const config = JSON.parse(document.getElementById("crenyamcp-config").textContent);
const root = document.getElementById("crenyamcp-root");
root.innerHTML = `<div class="crenyamcp-ph"><i></i><p>crenyaMCP chat is being installed</p><small></small></div>`;
const note = root.querySelector("small");
// the desk sends its route and open document; this only proves the channel for now
window.addEventListener("message", (e) => {
	if (e.origin !== location.origin) return;
	if (e.data && e.data.type === "crenyamcp:context") note.textContent = e.data.route ? "/" + e.data.route.join("/") : "";
});
if (config.embed) window.parent.postMessage({ type: "crenyamcp:ready" }, location.origin);
