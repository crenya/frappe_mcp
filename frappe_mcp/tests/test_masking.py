import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import masking
from frappe_mcp.tests.test_api import _json, _rpc

CUSTOMER = "MCP Mask Al Noor Trading"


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

	def test_names_as_people_type_them(self):
		names = {
			masking._norm(v): (k, v)
			for k, v in (
				("Customer", "Al Noor Trading LLC"),
				("Supplier", "Gulf Steel (Dubai)"),
				("Customer", "മലബാർ ട്രേഡേഴ്സ്"),
				("Customer", "شركة النور للتجارة"),
			)
		}
		noor = masking.code_for("Customer", "Al Noor Trading LLC")
		steel = masking.code_for("Supplier", "Gulf Steel (Dubai)")
		malabar = masking.code_for("Customer", "മലബാർ ട്രേഡേഴ്സ്")
		arabic = masking.code_for("Customer", "شركة النور للتجارة")
		for typed, masked in (
			("al noor trading llc's balance?", f"{noor}'s balance?"),
			("Al Noor Trading LLCന്റെ ബാലൻസ്", f"{noor}ന്റെ ബാലൻസ്"),
			("bills of gulf steel (dubai) today", f"bills of {steel} today"),
			("(Gulf Steel (Dubai))", f"({steel})"),
			("മലബാർ ട്രേഡേഴ്സ് എത്ര തരാനുണ്ട്?", f"{malabar} എത്ര തരാനുണ്ട്?"),
			("كم رصيد شركة النور للتجارة؟", f"كم رصيد {arabic}؟"),
			(f"pay {noor} now", f"pay {noor} now"),
		):
			self.assertEqual(masking.Masker((names, 4)).scrub_text(typed), masked)

	def test_names_as_banks_print_them(self):
		names = {
			"nila electronics": ("Customer", "Nila Electronics"),
			"al-noor trading": ("Supplier", "Al-Noor Trading"),
		}
		code = masking.code_for("Customer", "Nila Electronics")
		noor = masking.code_for("Supplier", "Al-Noor Trading")
		for line, masked in {
			"NEFT/NILA ELECTRONICS/I356": f"NEFT/{code}/I356",
			"IMPS-NILA ELECTRONICS-N35": f"IMPS-{code}-N35",
			"22-12-2026,UPI-AL-NOOR TRADING-x,140.00": f"22-12-2026,UPI-{noor}-x,140.00",
			"VANILA ELECTRONICS/1": "VANILA ELECTRONICS/1",
			f"NEFT/{code}/I356": f"NEFT/{code}/I356",
		}.items():
			self.assertEqual(masking.Masker((names, 3)).scrub_text(line), masked)

	def test_a_short_form_does_not_cut_a_longer_name(self):
		names = {masking._norm("Al Noor Trading LLC"): ("Customer", "Al Noor Trading LLC")}
		m = masking.Masker((names, 4))
		m.seed({masking.code_for("Customer", "Al Noor"): "Al Noor"})
		self.assertEqual(
			m.scrub_text("Paid by Al Noor Trading LLC"),
			f"Paid by {masking.code_for('Customer', 'Al Noor Trading LLC')}",
		)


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


class TestMaskTypedText(TestMaskedEndpoint):
	"""crenya/mask_text: what the user typed, masked before a client gives it to its model."""

	def setUp(self):
		super().setUp()
		masking.clear_directory()
		frappe.cache.delete_value(masking.CACHE_PREFIX + "Administrator")

	def tearDown(self):
		super().tearDown()
		masking.clear_directory()

	def _mask(self, *texts, headers=None):
		headers = {masking.HEADER: "1"} if headers is None else headers
		return _json(_rpc("crenya/mask_text", {"texts": list(texts)}, headers=headers))

	def test_a_name_never_shown_before(self):
		r = self._mask(f"what does {CUSTOMER.lower()} owe?", "")["result"]
		code = masking.code_for("Customer", CUSTOMER)
		self.assertEqual(r["texts"], [f"what does {code} owe?", ""])
		self.assertEqual(r["_meta"][masking.META_KEY], {code: CUSTOMER})
		# the model's search with that code finds the customer
		rows = self._search({masking.HEADER: "1"}, name=code)["structuredContent"]["rows"]
		self.assertEqual(len(rows), 1)

	def test_a_short_form_keeps_the_users_words(self):
		code = masking.code_for("Customer", "mcp mask al noor")
		r = self._mask("balance of mcp mask al noor please")["result"]
		self.assertEqual(r["texts"], [f"balance of {code} please"])
		self.assertEqual(r["_meta"][masking.META_KEY], {code: "mcp mask al noor"})

	def test_the_sites_own_words_stay(self):
		names = {"sales invoice trading": ("Supplier", "Sales Invoice Trading")}
		short = masking._short_forms(names, sorted(names))
		self.assertIsNone(short("sales invoice"))  # a DocType
		self.assertIsNone(short("sales"))  # one word
		names = {"al noor trading": ("Supplier", "Al Noor Trading")}
		self.assertEqual(masking._short_forms(names, sorted(names))("Al Noor"), "Supplier")

	def test_only_parties_the_user_may_read(self):
		allowed = frappe.has_permission

		def no_customers(doctype, *args, **kwargs):
			return False if doctype == "Customer" else allowed(doctype, *args, **kwargs)

		with patch("frappe_mcp.masking.frappe.has_permission", side_effect=no_customers):
			texts, table = masking.mask_texts([f"what does {CUSTOMER} owe?"])
		self.assertEqual(texts, [f"what does {CUSTOMER} owe?"])
		self.assertEqual(table, {})

	def test_a_value_the_user_was_shown_as_a_code(self):
		code = masking.code_for("Person", "Fathima Beevi Kutty")
		masking.remember({code: "Fathima Beevi Kutty"})
		self.assertEqual(self._mask("call Fathima Beevi Kutty")["result"]["texts"], [f"call {code}"])

	def test_not_asked_off_and_bad_input(self):
		self.assertEqual(self._mask(CUSTOMER, headers={})["result"], {"texts": [CUSTOMER], "masked": False})
		frappe.db.set_single_value("MCP Settings", "mask_personal_data", "Off")
		frappe.clear_document_cache("MCP Settings", "MCP Settings")
		self.assertEqual(self._mask(CUSTOMER)["result"]["texts"], [CUSTOMER])
		for bad in ("x", [1], ["a"] * 11, ["a" * 100_001]):
			r = _json(_rpc("crenya/mask_text", {"texts": bad}, headers={masking.HEADER: "1"}))
			self.assertEqual(r["error"]["code"], -32602)
