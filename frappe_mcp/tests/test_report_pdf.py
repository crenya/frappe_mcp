import io
import json
from datetime import date, datetime
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, formatdate, getdate, today

from frappe_mcp import report_pdf
from frappe_mcp.guards import ToolError
from frappe_mcp.tools import available_tools, call_tool

NOBODY = "mcp-reportpdf-nobody@example.com"
LH = "_mcp report pdf letter head"
CUSTOM_REPORT = "_mcp report pdf custom query"
BUILDER_REPORT = "_mcp report pdf builder"


def _gl_party(party_type):
	rows = frappe.db.sql(
		"""select party, count(*) from `tabGL Entry` where party_type = %s and is_cancelled = 0
		group by party order by 2 desc limit 1""",
		party_type,
	)
	return rows[0][0] if rows else None


def _company():
	return (
		frappe.defaults.get_user_default("Company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
		or frappe.get_all("Company", pluck="name", limit=1)[0]
	)


def _records(cls):
	"""The company, parties, letter head and reports these tests print."""
	frappe.set_user("Administrator")
	cls.company = _company()
	cls.customer = _gl_party("Customer")
	cls.supplier = _gl_party("Supplier")
	if not frappe.db.exists("User", NOBODY):
		frappe.get_doc(
			{"doctype": "User", "email": NOBODY, "first_name": "Nobody", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	if not frappe.db.exists("Letter Head", LH):
		frappe.get_doc(
			{
				"doctype": "Letter Head",
				"letter_head_name": LH,
				"source": "HTML",
				"content": "<div>Test Letter Head Co</div>",
				"footer": "<div>test footer</div>",
			}
		).insert(ignore_permissions=True)
	if not frappe.db.exists("Report", CUSTOM_REPORT):
		frappe.get_doc(
			{
				"doctype": "Report",
				"report_name": CUSTOM_REPORT,
				"ref_doctype": "Customer",
				"report_type": "Query Report",
				"is_standard": "No",
				"module": "Selling",
				"query": "select name as `Name:Data:160`, customer_group as `Group:Data:120`, "
				"creation as `Created:Datetime:140` from `tabCustomer` order by name limit 25",
			}
		).insert(ignore_permissions=True)
	if not frappe.db.exists("Report", BUILDER_REPORT):
		frappe.get_doc(
			{
				"doctype": "Report",
				"report_name": BUILDER_REPORT,
				"ref_doctype": "Customer",
				"report_type": "Report Builder",
				"is_standard": "No",
				"module": "Selling",
				"json": json.dumps(
					{
						"columns": [
							["name", "Customer"],
							["customer_group", "Customer"],
							["disabled", "Customer"],
						],
						"filters": [],
						"sort_by": "Customer.name",
						"sort_order": "asc",
					}
				),
			}
		).insert(ignore_permissions=True)


class TestReportPdf(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_records(cls)

	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		if not self.customer:
			self.skipTest("no customer ledger on this site")

	def spec(self, **kw):
		args = {"kind": "statement", "customer": self.customer, "company": self.company, **kw}
		return report_pdf.resolve(**args)

	# ---------------------------------------------------------------- arguments

	def test_argument_validation(self):
		bad = [
			{"kind": "nope"},
			{"kind": "statement", "customer": self.customer, "style": "fancy"},
			{"kind": "statement", "customer": self.customer, "format": "docx"},
			{"kind": "statement", "customer": self.customer, "orientation": "Sideways"},
			{"kind": "statement", "customer": self.customer, "accent": "red"},
			{"kind": "statement"},
			{"kind": "statement", "customer": "No Such Customer"},
			{
				"kind": "statement",
				"customer": self.customer,
				"from_date": "2026-12-31",
				"to_date": "2026-01-01",
			},
			{"kind": "statement", "customer": self.customer, "to_date": "not a date"},
			{"kind": "receivables", "supplier": "X"},
			{"kind": "payables", "customer": self.customer},
			{"kind": "statement", "party_type": "Nonsense", "party": "x"},
			{"kind": "report"},
			{"kind": "report", "report_name": "No Such Report 123"},
			{"kind": "report", "preset": "not_a_preset"},
		]
		for args in bad:
			with self.assertRaises(ToolError, msg=str(args)):
				report_pdf.resolve(company=self.company, **args)

	def test_accent_normalised(self):
		self.assertEqual(self.spec(accent="#ABC").accent, "#aabbcc")
		self.assertEqual(self.spec(accent="0F766E").accent, "#0f766e")

	def test_party_types_come_from_the_site(self):
		name, account = report_pdf._party_type("Shareholder")
		self.assertEqual((name, account), ("Shareholder", "Payable"))
		with self.assertRaises(ToolError):
			report_pdf._party_type("Wizard")

	# ---------------------------------------------------------------- permissions

	def test_user_without_customer_read_is_refused(self):
		frappe.set_user(NOBODY)
		with self.assertRaises((ToolError, frappe.PermissionError)):
			self.spec()

	def test_report_that_is_not_permitted_is_refused(self):
		with patch("frappe.core.doctype.report.report.Report.is_permitted", return_value=False):
			with self.assertRaises(ToolError):
				self.spec()
			with self.assertRaises(ToolError):
				report_pdf.resolve(kind="report", report_name="General Ledger", company=self.company)

	def test_guest_cannot_download(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			report_pdf.download(kind="statement", customer=self.customer)

	def test_no_entries_is_an_error(self):
		if not frappe.db.exists("Customer", "_mcp report pdf empty"):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "_mcp report pdf empty",
					"customer_type": "Company",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
				}
			).insert(ignore_permissions=True)
		spec = report_pdf.resolve(kind="statement", customer="_mcp report pdf empty", company=self.company)
		with self.assertRaises(ToolError) as cm:
			report_pdf.build(spec)
		self.assertIn("no entries", str(cm.exception))
		spec = report_pdf.resolve(kind="receivables", customer="_mcp report pdf empty", company=self.company)
		with self.assertRaises(ToolError):
			report_pdf.build(spec)

	def test_employee_statement_refused_with_salary_postings_without_payroll_access(self):
		spec = frappe._dict(party_type="Employee", party="HR-EMP-1", company=self.company)
		with patch("frappe_mcp.report_pdf.has_payroll_access", return_value=False):
			with patch("frappe.db.exists", return_value=True):
				with self.assertRaises(ToolError):
					report_pdf._guard_payroll_rows(spec)
			with patch("frappe.db.exists", return_value=None):
				report_pdf._guard_payroll_rows(spec)  # no salary postings: nothing to hide
		with patch("frappe_mcp.report_pdf.has_payroll_access", return_value=True):
			with patch("frappe.db.exists", return_value=True):
				report_pdf._guard_payroll_rows(spec)

	# ---------------------------------------------------------------- numbers

	def test_statement_closing_equals_the_ledger(self):
		spec = self.spec(to_date=today())
		data = report_pdf.build_data(spec)
		expected = frappe.db.sql(
			"""select sum(debit) - sum(credit) from `tabGL Entry`
			where party_type = 'Customer' and party = %s and company = %s and is_cancelled = 0
			and posting_date <= %s""",
			(self.customer, self.company, spec.to_date),
		)[0][0]
		self.assertAlmostEqual(data["figures"]["closing"], flt(expected), 2)
		fig = data["figures"]
		self.assertAlmostEqual(fig["opening"] + fig["debit"] - fig["credit"], fig["closing"], 2)

	def test_running_balance_is_cumulative(self):
		parties = [("customer", self.customer)] + ([("supplier", self.supplier)] if self.supplier else [])
		for key, party in parties:
			data = report_pdf.build_data(self.spec(**{"customer": None, key: party}))
			balance = data["figures"]["opening"]
			last = None
			entries = [r for r in data["rows"] if r["kind"] == "row"]
			self.assertTrue(entries)
			for row in entries:
				debit, credit, shown = (row["cells"][i]["raw"] for i in (3, 4, 5))
				balance += flt(debit) - flt(credit)
				self.assertAlmostEqual(shown, balance, 2)
				last = shown
			self.assertAlmostEqual(last, data["figures"]["closing"], 2)
			# a month's subtotal shows that month's debits and credits and the balance at month end
			subs = [i for i, r in enumerate(data["rows"]) if r["kind"] == "sub"]
			for i in subs:
				self.assertAlmostEqual(
					data["rows"][i]["cells"][5]["raw"], data["rows"][i - 1]["cells"][5]["raw"], 2
				)
		html = report_pdf._render(
			"modern.html", report_pdf._context(self.spec(), report_pdf.build_data(self.spec()))
		)
		self.assertNotIn("No Remarks", html)
		self.assertNotIn('class="doc-period"', html)  # the period is printed once, in the party block

	def test_receivables_equal_the_ar_report(self):
		from erpnext.accounts.report.accounts_receivable.accounts_receivable import execute

		spec = report_pdf.resolve(kind="receivables", company=self.company)
		try:
			data = report_pdf.build_data(spec)
		except ToolError:
			self.skipTest("nothing outstanding")
		result = execute(
			frappe._dict(
				company=self.company,
				report_date=spec.to_date,
				ageing_based_on="Due Date",
				calculate_ageing_with="Report Date",
				range1=30,
				range2=60,
				range3=90,
				range4=120,
				party_type="Customer",
			)
		)
		total = sum(flt(r.get("outstanding")) for r in result[1])
		self.assertAlmostEqual(data["figures"]["outstanding"], total, 2)
		self.assertAlmostEqual(
			sum(data["figures"][k] for k in ("not_due", "1_30", "31_60", "61_90", "over_90")), total, 2
		)
		# the last row of the table is the total
		self.assertAlmostEqual(data["rows"][-1]["cells"][-1]["raw"], total, 2)

	def test_xlsx_is_made_from_the_same_rows(self):
		from openpyxl import load_workbook

		spec = self.spec(format="xlsx")
		files, meta, data = report_pdf.build_files(spec, ["xlsx"])
		wb = load_workbook(io.BytesIO(files[0]["fcontent"]))
		ws = wb.worksheets[0]
		self.assertTrue(files[0]["fname"].endswith(".xlsx"))
		self.assertEqual(ws.freeze_panes is not None, True)
		self.assertIsNotNone(ws.auto_filter.ref)
		# find the closing row and compare with the data
		closing = None
		for row in ws.iter_rows(values_only=True):
			if row and row[0] == "Closing balance":
				closing = row
		self.assertIsNotNone(closing)
		self.assertAlmostEqual(closing[-1], data["figures"]["closing"], 2)
		dates = [c.value for row in ws.iter_rows() for c in row if c.number_format == "dd-mmm-yyyy"]
		self.assertTrue(dates)
		self.assertTrue(all(isinstance(d, date | datetime) for d in dates))
		self.assertEqual(meta["format"], "xlsx")

	def test_receivables_xlsx_has_an_ageing_sheet(self):
		from openpyxl import load_workbook

		spec = report_pdf.resolve(kind="receivables", company=self.company, format="xlsx")
		try:
			files, _meta, data = report_pdf.build_files(spec, ["xlsx"])
		except ToolError:
			self.skipTest("nothing outstanding")
		wb = load_workbook(io.BytesIO(files[0]["fcontent"]))
		self.assertEqual(len(wb.worksheets), 2)
		ageing = wb.worksheets[1]
		self.assertAlmostEqual(
			ageing.cell(row=ageing.max_row, column=2).value, data["ageing"]["total_raw"], 2
		)

	# ---------------------------------------------------------------- styles, letter head

	def test_each_style_renders_a_pdf(self):
		for style in report_pdf.STYLES:
			content, meta = report_pdf.build(self.spec(style=style))
			self.assertTrue(content.startswith(b"%PDF"), style)
			self.assertEqual(meta["style"], style)
		content, _meta = report_pdf.build(self.spec(orientation="landscape"))
		self.assertTrue(content.startswith(b"%PDF"))

	def test_letter_head_on_off_and_by_name(self):
		self.assertIsNone(report_pdf._letter_head(self.spec(letter_head=False)))
		named = report_pdf._letter_head(self.spec(letter_head=LH))
		self.assertEqual(named["name"], LH)
		self.assertIn("Test Letter Head Co", named["content"])
		with self.assertRaises(ToolError):
			report_pdf._letter_head(self.spec(letter_head="No Such Letter Head"))
		_content, meta = report_pdf.build(self.spec(letter_head=LH, style="premium"))
		self.assertEqual(meta["letter_head"], LH)
		_content, meta = report_pdf.build(self.spec(letter_head=False))
		self.assertIsNone(meta["letter_head"])
		# true: the company's, else the site's default; an empty default letter head counts as none
		with patch("frappe.db.get_value", return_value="<br>"):
			self.assertFalse(report_pdf._has_content("<br>"))

	def test_letter_head_scripts_are_stripped(self):
		html = report_pdf._clean_html('<div onclick="x()">Hi</div><script>alert(1)</script>')
		self.assertNotIn("script", html)
		self.assertNotIn("onclick", html)

	def test_premium_accent_and_bank_details(self):
		bank = [{"label": "IBAN", "value": "AE123"}]
		with patch("frappe_mcp.report_pdf._bank_details", return_value=bank):
			spec = self.spec(style="premium", accent="#0f766e", letter_head=False)
			data = report_pdf.build_data(spec)
			ctx = report_pdf._context(spec, data)
			self.assertEqual(ctx["accent"], "#0f766e")
			self.assertEqual(ctx["bank"], bank)
			html = report_pdf._render("modern.html", ctx)
			self.assertIn("Authorised signatory", html)
			self.assertIn("AE123", html)
		spec = self.spec(style="professional")
		ctx = report_pdf._context(spec, report_pdf.build_data(spec))
		self.assertIsNone(ctx["bank"])

	def test_arabic_names_get_dir_auto(self):
		spec = self.spec(letter_head=False)
		data = report_pdf.build_data(spec)
		data["party"]["name"] = "شركة النور"
		html = report_pdf._render("modern.html", report_pdf._context(spec, data))
		self.assertIn('dir="auto">شركة', html)

	# ---------------------------------------------------------------- suppliers, other parties

	def test_supplier_statement_matches_the_ledger(self):
		if not self.supplier:
			self.skipTest("no supplier ledger")
		spec = report_pdf.resolve(kind="statement", supplier=self.supplier, company=self.company)
		data = report_pdf.build_data(spec)
		expected = frappe.db.sql(
			"""select sum(debit) - sum(credit) from `tabGL Entry`
			where party_type = 'Supplier' and party = %s and company = %s and is_cancelled = 0
			and posting_date <= %s""",
			(self.supplier, self.company, spec.to_date),
		)[0][0]
		self.assertAlmostEqual(data["figures"]["closing"], flt(expected), 2)
		content, _meta = report_pdf.build(spec)
		self.assertTrue(content.startswith(b"%PDF"))

	# ---------------------------------------------------------------- any report

	def test_custom_query_report_renders_with_no_code_change(self):
		for fmt in ("pdf", "xlsx"):
			spec = report_pdf.resolve(
				kind="report", report_name=CUSTOM_REPORT.upper(), company=self.company, format=fmt
			)
			content, meta = report_pdf.build(spec)
			self.assertEqual(meta["title"], CUSTOM_REPORT)
			self.assertTrue(content.startswith(b"%PDF" if fmt == "pdf" else b"PK"))

	def test_report_builder_report_renders(self):
		spec = report_pdf.resolve(kind="report", report_name=BUILDER_REPORT, company=self.company)
		data = report_pdf.build_data(spec)
		self.assertGreaterEqual(len(data["columns"]), 2)
		self.assertGreater(len(data["rows"]), 0)
		content, _meta = report_pdf.build(spec)
		self.assertTrue(content.startswith(b"%PDF"))

	def test_report_rows_equal_the_report(self):
		from frappe.desk.query_report import run

		spec = report_pdf.resolve(kind="report", report_name=CUSTOM_REPORT, company=self.company)
		data = report_pdf.build_data(spec)
		expected = run(CUSTOM_REPORT, filters="{}", ignore_prepared_report=True)["result"]
		self.assertEqual(len(data["rows"]), len(expected))
		self.assertEqual(
			data["rows"][0]["cells"][0]["v"],
			str(expected[0][0] if isinstance(expected[0], list) else expected[0]["name"]),
		)

	def test_a_wide_report_goes_landscape_and_truncates(self):
		with patch.object(report_pdf, "MAX_ROWS", 5):
			spec = report_pdf.resolve(kind="report", report_name=CUSTOM_REPORT, company=self.company)
			data = report_pdf.build_data(spec)
			self.assertEqual(len(data["rows"]), 5)
			self.assertIn("Showing the first 5", data["truncated"])

	def test_filter_defaults_only_for_declared_filters(self):
		spec = report_pdf.resolve(kind="report", report_name="General Ledger", company=self.company)
		self.assertEqual(spec.filters["company"], self.company)
		self.assertIn("from_date", spec.filters)
		spec = report_pdf.resolve(kind="report", report_name=CUSTOM_REPORT, company=self.company)
		self.assertNotIn("company", spec.filters)  # the query declares no filters
		spec = report_pdf.resolve(
			kind="report", report_name="General Ledger", company=self.company, filters={"company": "Mine"}
		)
		self.assertEqual(spec.filters["company"], "Mine")

	def test_a_report_missing_a_filter_says_so(self):
		spec = report_pdf.resolve(kind="report", report_name=CUSTOM_REPORT, company=self.company)
		with patch(
			"frappe.desk.query_report.run", side_effect=frappe.ValidationError("Customer is mandatory")
		):
			with self.assertRaises(ToolError) as cm:
				report_pdf.build_data(spec)
		self.assertIn("Customer is mandatory", str(cm.exception))

	# ---------------------------------------------------------------- presets, listing

	def test_presets_only_for_reports_that_exist(self):
		listed = report_pdf.available_presets()
		for items in listed.values():
			for p in items:
				self.assertTrue(frappe.db.exists("Report", p["report"]))
		extra = {**report_pdf.PRESETS, "ghost": ("No Such Report 9", "Sales", report_pdf._period)}
		with patch.object(report_pdf, "PRESETS", extra):
			names = [p["preset"] for items in report_pdf.available_presets().values() for p in items]
		self.assertNotIn("ghost", names)

	def test_payroll_preset_needs_payroll_access(self):
		if not frappe.db.exists("Report", "Salary Register"):
			self.skipTest("no payroll")
		with patch("frappe_mcp.report_pdf.has_payroll_access", return_value=False):
			self.assertNotIn("Payroll", report_pdf.available_presets())
			with self.assertRaises(ToolError):
				report_pdf.resolve(kind="report", preset="salary_register", company=self.company)

	def test_list_action_groups_by_app_and_marks_presets(self):
		out = call_tool("report_pdf", {"action": "list"})
		self.assertIn("presets", out)
		flat = [r for mods in out["reports"].values() for rows in mods.values() for r in rows]
		self.assertTrue(any(r["report"] == CUSTOM_REPORT for r in flat))
		if "Sales" in out["presets"]:
			marked = [r for r in flat if r.get("preset")]
			self.assertTrue(marked)

	def test_a_preset_runs(self):
		if "purchase_register" not in [
			p["preset"] for items in report_pdf.available_presets().values() for p in items
		]:
			self.skipTest("no purchase register")
		spec = report_pdf.resolve(kind="report", preset="purchase_register", company=self.company)
		self.assertEqual(spec.report_name, "Purchase Register")
		self.assertIn("from_date", spec.filters)

	# ---------------------------------------------------------------- tool and endpoint

	def test_tool_schema_and_result(self):
		spec = available_tools()["report_pdf"]
		self.assertTrue(spec["annotations"]["readOnlyHint"])
		props = spec["inputSchema"]["properties"]
		self.assertEqual(props["kind"]["enum"], list(report_pdf.KINDS))
		self.assertEqual(props["format"]["enum"], ["pdf", "xlsx"])
		self.assertEqual(spec["inputSchema"]["additionalProperties"], False)
		out = call_tool(
			"report_pdf", {"kind": "statement", "customer": self.customer, "company": self.company}
		)
		self.assertEqual(out["style"], "professional")
		self.assertEqual(out["format"], "pdf")
		self.assertTrue(out["download"].startswith("/api/method/frappe_mcp.report_pdf.download?"))
		self.assertTrue(out["filename"].startswith("Statement - "))

	def test_download_endpoint_returns_the_file(self):
		for fmt, start in (("pdf", b"%PDF"), ("xlsx", b"PK")):
			report_pdf.download(kind="statement", customer=self.customer, company=self.company, format=fmt)
			self.assertTrue(frappe.local.response.filecontent.startswith(start))
			self.assertTrue(frappe.local.response.filename.endswith("." + fmt))
		self.assertEqual(frappe.local.response.type, "download")
		with self.assertRaises(frappe.ValidationError):
			report_pdf.download(kind="statement")


class TestLetterHeadTemplates(FrappeTestCase):
	"""Letter heads written as templates. On a report of customers, so it also runs without any ledger."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_records(cls)

	def setUp(self):
		frappe.set_user("Administrator")

	def spec(self, **kw):
		return report_pdf.resolve(kind="report", report_name=CUSTOM_REPORT, company=self.company, **kw)

	def _jinja_head(self, content, footer=""):
		"""The letter head on the shared test record, for this test only."""
		before = frappe.db.get_value("Letter Head", LH, ["content", "footer"], as_dict=True)
		self.addCleanup(frappe.db.set_value, "Letter Head", LH, dict(before))
		frappe.db.set_value("Letter Head", LH, {"content": content, "footer": footer})
		return self.spec(letter_head=LH)

	def test_letter_head_templates_are_filled_in(self):
		# what ERPNext v16's default letter head does: the company's logo, name and an invoice's own fields
		spec = self._jinja_head(
			"""{% set logo = frappe.db.get_value("Company", doc.company, "company_logo") or "/files/no-logo.png" %}
			<img src="{{ frappe.utils.get_url(logo) }}"><b>{{ doc.company }}</b>
			{% if doc.billing_address %}wrong{% endif %}<i>[{{ doc.doctype }}|{{ doc.name }}|{{ doc.no_such_field }}]</i>""",
			"<div>Footer of {{ doc.company }}</div>",
		)
		head = report_pdf._letter_head(spec)
		self.assertIn(f"<b>{frappe.utils.escape_html(self.company)}</b>", head["content"])
		self.assertIn("<i>[||]</i>", head["content"])
		self.assertNotIn("wrong", head["content"])
		self.assertIn(self.company, head["footer"].replace("&amp;", "&"))
		for part in (head["content"], head["footer"]):
			self.assertNotIn("{{", part)
			self.assertNotIn("{%", part)
		for style in report_pdf.STYLES:
			spec = self.spec(letter_head=LH, style=style)
			content, meta = report_pdf.build(spec)
			self.assertTrue(content.startswith(b"%PDF"), style)
			self.assertEqual(meta["letter_head"], LH)

	def test_letter_head_template_that_fails_does_not_stop_the_report(self):
		spec = self._jinja_head("<div>{{ doc.get_formatted('grand_total') }}</div>")
		self.assertIsNone(report_pdf._letter_head(spec))
		content, meta = report_pdf.build(self.spec(letter_head=LH))
		self.assertTrue(content.startswith(b"%PDF"))
		self.assertIsNone(meta["letter_head"])
		self.assertIn(LH, meta["letter_head_note"])

	def test_letter_head_drops_images_this_site_does_not_have(self):
		own = frappe.utils.get_url("/files/no-such-logo.png")
		html = report_pdf._clean_html(f'<img src="{own}"><img src=""><img src="/files/none.png"><p>Hi</p>')
		self.assertNotIn("<img", html)
		self.assertIn("Hi", html)

	def test_statement_with_a_template_letter_head(self):
		if not self.customer:
			self.skipTest("no customer ledger on this site")
		self._jinja_head("<div>{{ doc.company }}</div>")
		spec = report_pdf.resolve(
			kind="statement", customer=self.customer, company=self.company, style="standard", letter_head=LH
		)
		# ERPNext's own statement would print the braces (v15) or its own document type (v16)
		with patch(
			"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.get_report_pdf"
		) as own:
			content, meta = report_pdf.build(spec)
		own.assert_not_called()
		self.assertTrue(content.startswith(b"%PDF"))
		self.assertEqual(meta["letter_head"], LH)
