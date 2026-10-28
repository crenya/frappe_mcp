import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from frappe_mcp import agents, safety
from frappe_mcp.tests.test_playbooks import PB, _playbook

AGENT = "_mcp test agent"


class ScriptedModel:
	"""Stands in for a provider: returns the scripted steps and records the tool results."""

	def __init__(self, steps):
		self.steps = list(steps)
		self.results = []
		self.prompt = None
		self.input_tokens, self.output_tokens = 10, 5

	def start(self, prompt):
		self.prompt = prompt

	def step(self):
		text, calls = self.steps.pop(0) if self.steps else ("again", [("x", "list_playbooks", {})])
		return text, calls, not calls

	def add_results(self, results):
		self.results.extend(results)


def _settings(**values):
	doc = frappe.get_doc("MCP Settings")
	doc.update(values)
	doc.save(ignore_permissions=True)
	frappe.clear_document_cache("MCP Settings", "MCP Settings")


def _agent(**kw):
	if frappe.db.exists("MCP Agent", AGENT):
		frappe.delete_doc("MCP Agent", AGENT, force=True)
	return frappe.get_doc(
		{
			"doctype": "MCP Agent",
			"title": AGENT,
			"playbook": PB,
			"arguments": json.dumps({"customer": "ACME"}),
			"run_as": "Administrator",
			"frequency": "Daily",
			"recipients": "ops@example.com",
			**kw,
		}
	).insert()


class TestAgents(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.clear_document_cache, "MCP Settings", "MCP Settings")
		_settings(enabled=1, allow_write=1, write_mode="Full", max_agent_steps=20)
		_playbook(PB)
		# agents commit after each step; keep the test transaction intact
		patcher = patch.object(frappe.db, "commit")
		patcher.start()
		self.addCleanup(patcher.stop)

	def _run(self, agent, model):
		with patch.object(agents, "make_model", lambda *a: model), patch.object(frappe, "sendmail") as mail:
			name = agents.run(agent)
		return frappe.get_doc("MCP Agent Run", name), mail

	def test_validation(self):
		for kw, message in (
			({"arguments": "{bad"}, "valid JSON"),
			({"arguments": '{"nope": "x"}'}, "Unknown argument"),
			({"recipients": "not-an-email"}, "not a valid"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, message, msg=kw):
				_agent(**kw)

	def test_read_only_run(self):
		model = ScriptedModel(
			[
				(
					"Looking",
					[
						("1", "count_documents", {"doctype": "ToDo"}),
						("2", "create_document", {"doctype": "ToDo", "values": {}}),
					],
				),
				("## Report\nAll good", []),
			]
		)
		run, mail = self._run(_agent(), model)
		self.assertEqual(run.status, "Success")
		self.assertEqual(run.output, "## Report\nAll good")
		self.assertEqual((run.steps, run.tool_call_count, run.input_tokens), (2, 2, 10))
		self.assertIn("Customer ACME", model.prompt)
		count, create = model.results
		self.assertFalse(count[3])
		self.assertIn('"count"', count[1])
		self.assertTrue(create[3])
		self.assertIn("not available", create[1])  # write tools are not offered read-only
		self.assertEqual(mail.call_args.kwargs["recipients"], ["ops@example.com"])
		self.assertIn("All good", mail.call_args.kwargs["message"])
		self.assertEqual(frappe.session.user, "Administrator")
		self.assertFalse(frappe.flags.frappe_mcp_agent_run)
		self.assertTrue(frappe.db.get_value("MCP Agent", AGENT, "last_status").startswith("Success"))

	def test_write_agent_creates_drafts_and_is_tagged(self):
		model = ScriptedModel(
			[
				(
					"Creating",
					[
						(
							"1",
							"create_document",
							{"doctype": "ToDo", "values": {"description": "_mcp by agent"}},
						)
					],
				),
				("Done", []),
			]
		)
		run, _mail = self._run(_agent(allow_write=1), model)
		self.assertEqual(run.status, "Success")
		self.assertFalse(model.results[0][3], model.results[0][1])
		name = json.loads(model.results[0][1])["name"]
		self.assertIn(safety.MCP_TAG, frappe.db.get_value("ToDo", name, "_user_tags"))

	def test_agents_never_post(self):
		self.assertNotIn("submit_document", {n for n, _s in agents.agent_tools(False)})
		self.assertIn("submit_document", {n for n, _s in agents.agent_tools(True)})
		frappe.flags.frappe_mcp_agent_run = True
		try:
			with safety.tool_call(), self.assertRaisesRegex(frappe.PermissionError, "drafts only"):
				safety.before_submit(frappe._dict(doctype="Journal Entry", name="JV-1"))
		finally:
			frappe.flags.frappe_mcp_agent_run = False

	def test_step_limit(self):
		run, _mail = self._run(_agent(max_steps=3), ScriptedModel([]))
		self.assertEqual((run.status, run.steps), ("Stopped", 3))
		self.assertIn("Max Steps", run.error)

	def test_access_denied_and_model_errors(self):
		_settings(enabled=0)
		run, mail = self._run(_agent(), ScriptedModel([("x", [])]))
		self.assertEqual(run.status, "Error")
		self.assertIn("disabled", run.error)
		self.assertIn("disabled", mail.call_args.kwargs["message"])
		_settings(enabled=1)

		class Failing(ScriptedModel):
			def step(self):
				raise agents.AgentError("Anthropic API error 401: invalid x-api-key")

		run, _mail = self._run(_agent(), Failing([]))
		self.assertEqual((run.status, run.error), ("Error", "Anthropic API error 401: invalid x-api-key"))

	def test_missing_key_and_unknown_provider(self):
		_settings(ai_provider="Anthropic", ai_api_key="")
		with self.assertRaisesRegex(agents.AgentError, "API key"):
			agents.make_model(frappe.get_doc("MCP Settings"), "sys", [])

	def test_scheduler(self):
		self.assertIn("frappe_mcp.agents.queue_due_agents", frappe.get_hooks("scheduler_events")["daily"])
		_agent()
		with patch.object(agents, "queue") as queue:
			agents.queue_due_agents()
		queue.assert_any_call(AGENT)


class TestAnthropicModel(FrappeTestCase):
	def test_request_and_tool_results(self):
		settings = frappe._dict(ai_model="", ai_effort="", get_password=lambda *a, **k: "sk-test")
		tools = [
			(
				"count_documents",
				{"description": "Count", "inputSchema": {"$schema": "x", "type": "object", "properties": {}}},
			)
		]
		response = SimpleNamespace(
			usage=SimpleNamespace(input_tokens=7, output_tokens=3),
			stop_reason="tool_use",
			stop_details=None,
			content=[
				SimpleNamespace(type="text", text="Checking"),
				SimpleNamespace(
					type="tool_use", id="tu_1", name="count_documents", input={"doctype": "ToDo"}
				),
			],
		)
		client = MagicMock()
		client.beta.messages.create.return_value = response
		with patch("anthropic.Anthropic", return_value=client):
			model = agents.AnthropicModel(settings, "system text", tools)
		model.start("do it")
		text, calls, done = model.step()
		self.assertEqual(
			(text, calls, done), ("Checking", [("tu_1", "count_documents", {"doctype": "ToDo"})], False)
		)
		kwargs = client.beta.messages.create.call_args.kwargs
		self.assertEqual(kwargs["model"], "claude-opus-5-5")
		self.assertEqual(kwargs["output_config"], {"effort": "high"})
		self.assertEqual((kwargs["betas"], kwargs["fallbacks"]), ([agents.FALLBACK_BETA], "default"))
		self.assertNotIn("$schema", kwargs["tools"][0]["input_schema"])
		self.assertEqual(model.messages[-1]["content"], response.content)

		model.add_results(
			[("tu_1", "{}", [{"type": "image", "data": "AAA", "mimeType": "image/png"}], False)]
		)
		block = model.messages[-1]["content"][0]
		self.assertEqual((block["type"], block["tool_use_id"]), ("tool_result", "tu_1"))
		self.assertEqual(block["content"][1]["source"]["media_type"], "image/png")

		client.beta.messages.create.return_value = SimpleNamespace(
			usage=response.usage,
			stop_reason="refusal",
			stop_details=SimpleNamespace(category="cyber"),
			content=[],
		)
		with self.assertRaisesRegex(agents.AgentError, "declined.*cyber"):
			model.step()


class TestOpenAICompatibleModel(FrappeTestCase):
	def test_request_and_tool_calls(self):
		settings = frappe._dict(
			ai_base_url="http://localhost:11434/v1/", ai_model="llama3", get_password=lambda *a, **k: None
		)
		tools = [
			("count_documents", {"description": "Count", "inputSchema": {"$schema": "x", "type": "object"}})
		]
		model = agents.OpenAICompatibleModel(settings, "system text", tools)
		model.start("do it")
		reply = MagicMock(status_code=200)
		reply.json.return_value = {
			"usage": {"prompt_tokens": 4, "completion_tokens": 2},
			"choices": [
				{
					"message": {
						"content": None,
						"tool_calls": [
							{
								"id": "c1",
								"type": "function",
								"function": {"name": "count_documents", "arguments": '{"doctype": "ToDo"}'},
							},
							{
								"id": "c2",
								"type": "function",
								"function": {"name": "count_documents", "arguments": "{bad"},
							},
						],
					}
				}
			],
		}
		with patch("requests.post", return_value=reply) as post:
			_text, calls, done = model.step()
		self.assertEqual(
			calls, [("c1", "count_documents", {"doctype": "ToDo"}), ("c2", "count_documents", None)]
		)
		self.assertFalse(done)
		url, body = post.call_args.args[0], post.call_args.kwargs["json"]
		self.assertEqual(url, "http://localhost:11434/v1/chat/completions")
		self.assertEqual((body["model"], body["max_tokens"]), ("llama3", agents.MAX_TOKENS))
		self.assertNotIn("Authorization", post.call_args.kwargs["headers"])
		self.assertNotIn("$schema", body["tools"][0]["function"]["parameters"])

		log = []
		self.assertTrue(agents.execute("count_documents", None, {"count_documents"}, log)[2])
		model.add_results([("c1", "{}", [{"data": "x"}], False)])
		self.assertEqual(model.messages[-1]["role"], "tool")
		self.assertIn("omitted", model.messages[-1]["content"])

		with self.assertRaisesRegex(agents.AgentError, "model name"):
			agents.OpenAICompatibleModel(frappe._dict(settings, ai_model="claude-opus-5-5"), "s", [])
