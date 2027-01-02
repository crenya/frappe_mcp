import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp.access_check import _fewest_roles, users_without_access

ROLE_IN, ROLE_A, ROLE_B = "_MCP Access In", "_MCP Access Stock User", "_MCP Access Stock Manager"
USERS = {"mcp_acc_in": [ROLE_IN], "mcp_acc_a": [ROLE_A, ROLE_B], "mcp_acc_b": [ROLE_A], "mcp_acc_none": []}


class TestAccessCheck(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for role in (ROLE_IN, ROLE_A, ROLE_B):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
		for name, roles in USERS.items():
			email = f"{name}@example.com"
			if not frappe.db.exists("User", email):
				frappe.get_doc(
					{"doctype": "User", "email": email, "first_name": name, "send_welcome_email": 0}
				).insert()
			frappe.db.set_value("User", email, {"enabled": 1, "user_type": "System User"})
			frappe.get_doc("User", email).add_roles(*roles)
			frappe.db.set_value("User", email, "user_type", "System User")

	def _settings(self, *roles):
		return frappe._dict(allowed_roles=[frappe._dict(role=r) for r in roles])

	def _names(self, out):
		return {u["user"].split("@")[0] for u in out["users"] if u["user"].startswith("mcp_acc_")}

	def test_names_who_is_left_out_and_the_roles_to_add(self):
		out = users_without_access(self._settings(ROLE_IN))
		self.assertEqual(self._names(out), {"mcp_acc_a", "mcp_acc_b", "mcp_acc_none"})
		self.assertIn(ROLE_A, out["add_roles"])
		self.assertNotIn(ROLE_B, out["add_roles"])
		out = users_without_access(self._settings(ROLE_IN, ROLE_A))
		self.assertEqual(self._names(out), {"mcp_acc_none"})

	def test_disabled_users_do_not_count(self):
		frappe.db.set_value("User", "mcp_acc_b@example.com", "enabled", 0)
		self.addCleanup(frappe.db.set_value, "User", "mcp_acc_b@example.com", "enabled", 1)
		self.assertNotIn("mcp_acc_b", self._names(users_without_access(self._settings(ROLE_IN))))

	def test_silent_when_everyone_gets_in(self):
		self.assertIsNone(users_without_access(self._settings()))
		for role in ("All", "Desk User"):
			self.assertIsNone(users_without_access(self._settings(role)))

	def test_agrees_with_the_connector(self):
		from frappe_mcp.api import _check_access, _Denied

		settings = self._settings(ROLE_IN)
		settings.enabled = 1
		for name in USERS:
			email = f"{name}@example.com"
			try:
				_check_access(settings, email)
				refused = False
			except _Denied:
				refused = True
			self.assertEqual(refused, name in self._names(users_without_access(settings)), name)

	def test_fewest_roles(self):
		sets = [{"Stock User", "Delivery User"}] * 2 + [{"Stock User", "Manufacturing User"}] * 4
		sets += [{"Purchase User", "Stock User"}, {"HR Manager", "HR User", "Leave Approver"}, set()]
		self.assertEqual(_fewest_roles(sets), ["Stock User", "HR User"])

	def test_settings_page_gets_it_for_system_managers_only(self):
		doc = frappe.get_doc("MCP Settings")
		doc.enabled = 1
		doc.set("allowed_roles", [{"role": ROLE_IN}])
		doc.onload()
		self.assertGreaterEqual(doc.get_onload().no_access["count"], 3)
		frappe.set_user("mcp_acc_a@example.com")
		other = frappe.get_doc("MCP Settings")
		other.onload()
		frappe.set_user("Administrator")
		self.assertNotIn("no_access", other.get("__onload") or {})
