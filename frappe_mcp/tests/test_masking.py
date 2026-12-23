import json

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import masking
from frappe_mcp.tests.test_api import _json, _rpc

CUSTOMER = "_MCP Mask Al Noor Trading"


class TestMasker(FrappeTestCase):
	def test_fields_and_repeats_are_masked(self):
		m = masking.Masker()
		out = m.mask(
			{
				"rows": [
					{
						"customer": "Al Noor Trading LLC",
						"title": "Al Noor Trading LLC",
						"contact_email": "ali@alnoor.ae",
						"remarks": "Call Al Noor Trading LLC on GSTIN 27AAPFU0939F1ZV, cc sam@x.com",
						"grand_total": 500,
						"account": "Cash - EAS",
					},
					{"party_type": "Supplier", "party": "Cash", "remarks": "Cash in hand"},
				]
			}
		)
		row, cash = out["rows"]
		code = m.by_value["Al Noor Trading LLC"]
		self.assertTrue(code.startswith("Customer~"))
		self.assertEqual(row["customer"], code)
		self.assertEqual(row["title"], code)  # repeated in another field
		self.assertTrue(row["contact_email"].startswith("Email~"))
		self.assertNotIn("Al Noor", row["remarks"])
		self.assertNotIn("27AAPFU0939F1ZV", row["remarks"])
		self.assertNotIn("sam@x.com", row["remarks"])
		self.assertEqual(row["grand_total"], 500)
		self.assertEqual(row["account"], "Cash - EAS")  # a short party name is not hunted in other text
		self.assertTrue(cash["party"].startswith("Supplier~"))  # party_type says what the party is
		self.assertEqual(cash["remarks"], "Cash in hand")
		self.assertEqual(m.table[code], "Al Noor Trading LLC")

	def test_codes_are_stable_and_keyed(self):
		a = masking.code_for("Customer", "Al Noor")
		self.assertEqual(a, masking.code_for("Customer", "Al Noor"))
		self.assertNotEqual(a, masking.code_for("Supplier", "Al Noor"))
		self.assertRegex(a, masking.CODE_RE)

	def test_unmask_only_known_codes(self):
		m = masking.Masker()
		m.mask({"customer": "Zed Holdings"})
		masking.remember(m.table)
		code = m.by_value["Zed Holdings"]
		found = {}
		self.assertEqual(
			masking.unmask(
				{"filters": [["customer", "=", code]], "q": f"bills of {code} and Customer~ZZZZZZ"}, found
			),
			{
				"filters": [["customer", "=", "Zed Holdings"]],
				"q": "bills of Zed Holdings and Customer~ZZZZZZ",
			},
		)
		self.assertEqual(found, {code: "Zed Holdings"})

	def test_party_names_in_any_text(self):
		names = {
			masking._norm(v): (k, v)
			for k, v in (
				("Customer", "Al Noor Trading LLC"),
				("Employee", "Priya Menon"),
				("Customer", "Al Noor"),
			)
		}
		m = masking.Masker((names, 4))
		out = m.mask(
			{
				"remarks": "Collected from al noor trading llc. Approved by Priya Menon, see Al Noor Branch",
				"note": "Al Noor~X is not a code; Priya Menonx is not her",
				"count": 3,
			}
		)
		long_code = masking.code_for("Customer", "Al Noor Trading LLC")
		self.assertEqual(
			out["remarks"],
			f"Collected from {long_code}. Approved by {masking.code_for('Employee', 'Priya Menon')}, "
			f"see {masking.code_for('Customer', 'Al Noor')} Branch",
		)
		self.assertEqual(out["note"], "Al Noor~X is not a code; Priya Menonx is not her")
		self.assertEqual(m.table[long_code], "Al Noor Trading LLC")  # the real spelling, for the user

	def test_directory_reads_the_sites_parties(self):
		masking.clear_directory()
		names, longest = masking.directory()
		any_customer = frappe.db.get_value("Customer", {}, "customer_name")
		if any_customer and masking._distinctive(any_customer):
			self.assertIn(masking._norm(any_customer), names)
		self.assertGreaterEqual(longest, 1)
		self.assertTrue(all(masking._distinctive(v) for _, v in names.values()))


class TestMaskedEndpoint(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		if not frappe.db.exists("Customer", CUSTOMER):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": CUSTOMER,
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				}
			).insert(ignore_permissions=True)
		self.settings = frappe.get_single("MCP Settings")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("MCP Settings", "mask_personal_data", "When the client asks")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		frappe.db.rollback()

	def _search(self, headers=None, name=CUSTOMER):
		return _json(
			_rpc(
				"tools/call",
				{
					"name": "search_documents",
					"arguments": {
						"doctype": "Customer",
						"fields": ["name", "customer_name"],
						"filters": {"customer_name": name},
					},
				},
				headers=headers,
			)
		)["result"]

	def test_only_when_the_client_asks(self):
		plain = self._search()
		self.assertIn(CUSTOMER, json.dumps(plain))
		self.assertNotIn("_meta", plain)
		masked = self._search({masking.HEADER: "1"})
		text = masked["content"][0]["text"]
		self.assertNotIn(CUSTOMER, text)
		self.assertNotIn(CUSTOMER, json.dumps(masked["structuredContent"]))
		table = masked["_meta"][masking.META_KEY]
		code = next(c for c, v in table.items() if v == CUSTOMER)
		self.assertIn(code, text)
		# the model searches with the code: the tool gets the real name, the answer keeps the code
		again = self._search({masking.HEADER: "1"}, name=code)
		self.assertIn(code, again["content"][0]["text"])
		self.assertEqual(len(again["structuredContent"]["rows"]), 1)

	def test_off_and_always(self):
		frappe.db.set_single_value("MCP Settings", "mask_personal_data", "Off")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.assertIn(CUSTOMER, json.dumps(self._search({masking.HEADER: "1"})))
		frappe.db.set_single_value("MCP Settings", "mask_personal_data", "Always")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.assertNotIn(CUSTOMER, self._search()["content"][0]["text"])

	def test_errors_are_masked_too(self):
		r = self._search({masking.HEADER: "1"})
		code = next(iter(r["_meta"][masking.META_KEY]))
		err = _json(
			_rpc(
				"tools/call",
				{"name": "get_document", "arguments": {"doctype": "Customer", "name": code + " missing"}},
				headers={masking.HEADER: "1"},
			)
		)["result"]
		self.assertTrue(err["isError"])
		self.assertNotIn(CUSTOMER, err["content"][0]["text"])
