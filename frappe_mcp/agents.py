"""Scheduled agents (MCP Agent): run a playbook unattended with an AI model on the server.

The model gets the same tools MCP clients get, called in-process as `run_as` through `call_tool`,
so permissions, MCP Settings guards, write safety and audit logging all apply. Agents never post:
submit and cancel are refused for the whole run, and without "May Create Drafts" only read-only
tools are offered. The final report is stored in MCP Agent Run and optionally emailed.

Providers: Anthropic (official SDK) or any OpenAI-compatible Chat Completions endpoint.
"""

import json
import time

import frappe
from frappe import _
from frappe.utils import md_to_html, now_datetime, today, validate_email_address

from frappe_mcp import audit
from frappe_mcp.digests import is_due
from frappe_mcp.guards import ToolError
from frappe_mcp.playbooks import get_available, render
from frappe_mcp.settings import get_settings
from frappe_mcp.tools import available_tools, call_tool

ANTHROPIC = "Anthropic"
OPENAI_COMPATIBLE = "OpenAI-compatible"
DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000
MAX_TOOL_RESULT_CHARS = 60_000
REQUEST_TIMEOUT = 600


class AgentError(Exception):
	pass


# ---------------------------------------------------------------- tools offered to the model


def agent_tools(allow_write):
	"""(name, spec) pairs in a stable order: read-only tools, plus write tools when allowed."""
	tools = available_tools()
	return [
		(name, spec)
		for name, spec in sorted(tools.items())
		if allow_write or spec["annotations"].get("readOnlyHint")
	]


def _input_schema(spec):
	return {k: v for k, v in spec["inputSchema"].items() if k != "$schema"}


def execute(name, arguments, allowed, log):
	"""Run one tool for the model. Returns (text, images, is_error); never raises ToolError."""
	entry = {"tool": name, "arguments": audit.redact(arguments)}
	log.append(entry)
	if name not in allowed:
		entry["error"] = "not offered"
		return _("Tool {0} is not available in this run").format(name), [], True
	if not isinstance(arguments, dict):
		entry["error"] = "bad arguments"
		return _("Tool arguments must be a JSON object"), [], True
	try:
		output = call_tool(name, arguments)
	except ToolError as e:
		entry["error"] = str(e)
		return str(e) or _("Tool error"), [], True
	images = output.pop("_content", None) if isinstance(output, dict) else None
	text = json.dumps(output, default=str, ensure_ascii=False)
	if len(text) > MAX_TOOL_RESULT_CHARS:
		text = text[:MAX_TOOL_RESULT_CHARS] + _(
			"\n[truncated: narrow the request with filters or a lower limit]"
		)
	entry["ok"] = True
	return text, images or [], False


# ---------------------------------------------------------------- providers


class AnthropicModel:
	"""Claude through the official SDK: manual tool loop, adaptive thinking, server-side fallback."""

	def __init__(self, settings, system, tools):
		import anthropic

		self.client = anthropic.Anthropic(
			api_key=settings.get_password("ai_api_key"), timeout=REQUEST_TIMEOUT, max_retries=2
		)
		self.model = settings.ai_model or DEFAULT_MODEL
		self.effort = settings.ai_effort or "high"
		self.system = system
		self.tools = [
			{"name": name, "description": spec["description"], "input_schema": _input_schema(spec)}
			for name, spec in tools
		]
		self.messages = []
		self.input_tokens = self.output_tokens = 0

	def start(self, prompt):
		self.messages.append({"role": "user", "content": prompt})

	def step(self):
		"""One model call. Returns (text, [(id, name, input)], done)."""
		import anthropic

		try:
			response = self.client.beta.messages.create(
				model=self.model,
				max_tokens=MAX_TOKENS,
				system=self.system,
				tools=self.tools,
				messages=self.messages,
				output_config={"effort": self.effort},
				cache_control={"type": "ephemeral"},
				betas=[FALLBACK_BETA],
				fallbacks="default",
			)
		except anthropic.APIStatusError as e:
			raise AgentError(_("Anthropic API error {0}: {1}").format(e.status_code, e.message))
		except anthropic.APIConnectionError:
			raise AgentError(_("Could not reach the Anthropic API"))
		self.input_tokens += response.usage.input_tokens or 0
		self.output_tokens += response.usage.output_tokens or 0
		if response.stop_reason == "refusal":
			details = response.stop_details
			raise AgentError(
				_("The model declined this task ({0})").format(
					getattr(details, "category", None) or "refusal"
				)
			)
		# append the full content (thinking, fallback and tool_use blocks) unchanged
		self.messages.append({"role": "assistant", "content": response.content})
		text = "\n".join(b.text for b in response.content if b.type == "text")
		calls = [(b.id, b.name, b.input) for b in response.content if b.type == "tool_use"]
		if response.stop_reason == "pause_turn":
			return text, [], False
		return text, calls, not calls

	def add_results(self, results):
		blocks = []
		for call_id, text, images, is_error in results:
			content = [{"type": "text", "text": text}]
			content += [
				{
					"type": "image",
					"source": {"type": "base64", "media_type": i["mimeType"], "data": i["data"]},
				}
				for i in images
			]
			blocks.append(
				{"type": "tool_result", "tool_use_id": call_id, "content": content, "is_error": is_error}
			)
		self.messages.append({"role": "user", "content": blocks})


class OpenAICompatibleModel:
	"""Any OpenAI-compatible Chat Completions endpoint (OpenAI, Azure, Groq, Ollama, ...)."""

	def __init__(self, settings, system, tools):
		self.url = (settings.ai_base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
		self.key = settings.get_password("ai_api_key", raise_exception=False)
		self.model = settings.ai_model
		if not self.model or self.model.startswith("claude-"):
			raise AgentError(_("Set the provider's model name in MCP Settings"))
		self.tools = [
			{
				"type": "function",
				"function": {
					"name": name,
					"description": spec["description"],
					"parameters": _input_schema(spec),
				},
			}
			for name, spec in tools
		]
		self.messages = [{"role": "system", "content": system}]
		self.input_tokens = self.output_tokens = 0

	def start(self, prompt):
		self.messages.append({"role": "user", "content": prompt})

	def step(self):
		import requests

		body = {"model": self.model, "messages": self.messages, "tools": self.tools}
		# OpenAI's own API renamed the output cap; most compatible servers still take max_tokens
		body["max_completion_tokens" if "api.openai.com" in self.url else "max_tokens"] = MAX_TOKENS
		headers = {"Content-Type": "application/json"}
		if self.key:
			headers["Authorization"] = f"Bearer {self.key}"
		try:
			res = requests.post(self.url, json=body, headers=headers, timeout=REQUEST_TIMEOUT)
		except requests.RequestException:
			raise AgentError(_("Could not reach {0}").format(self.url))
		if res.status_code >= 400:
			raise AgentError(_("Model API error {0}: {1}").format(res.status_code, res.text[:300]))
		data = res.json()
		usage = data.get("usage") or {}
		self.input_tokens += usage.get("prompt_tokens") or 0
		self.output_tokens += usage.get("completion_tokens") or 0
		message = (data.get("choices") or [{}])[0].get("message") or {}
		calls = []
		for call in message.get("tool_calls") or []:
			fn = call.get("function") or {}
			try:
				args = json.loads(fn.get("arguments") or "{}")
			except ValueError:
				args = None  # reported back to the model as an error
			calls.append((call.get("id"), fn.get("name"), args))
		self.messages.append(
			{"role": "assistant", "content": message.get("content"), "tool_calls": message.get("tool_calls")}
			if calls
			else {"role": "assistant", "content": message.get("content") or ""}
		)
		return message.get("content") or "", calls, not calls

	def add_results(self, results):
		for call_id, text, images, _is_error in results:
			if images:
				text += "\n" + _("[{0} image(s) omitted: tool results cannot carry images here]").format(
					len(images)
				)
			self.messages.append({"role": "tool", "tool_call_id": call_id, "content": text})


def make_model(settings, system, tools):
	provider = settings.ai_provider or ANTHROPIC
	if provider == ANTHROPIC:
		if not settings.get_password("ai_api_key", raise_exception=False):
			raise AgentError(_("Set the Anthropic API key in MCP Settings"))
		return AnthropicModel(settings, system, tools)
	if provider == OPENAI_COMPATIBLE:
		return OpenAICompatibleModel(settings, system, tools)
	raise AgentError(_("Unknown AI provider {0}").format(provider))


# ---------------------------------------------------------------- running an agent


def _arguments(agent):
	try:
		args = json.loads(agent.arguments or "{}")
	except ValueError:
		frappe.throw(_("Arguments must be valid JSON"))
	if not isinstance(args, dict):
		frappe.throw(_("Arguments must be a JSON object"))
	return args


def _recipients(agent):
	return [line.strip() for line in (agent.recipients or "").replace(",", "\n").splitlines() if line.strip()]


def validate_agent(agent):
	args = _arguments(agent)
	playbook = frappe.get_doc("MCP Playbook", agent.playbook)
	declared = {row.argument_name for row in playbook.arguments}
	unknown = set(args) - declared
	if unknown:
		frappe.throw(
			_("Unknown argument(s) for playbook {0}: {1}. Allowed: {2}").format(
				agent.playbook, ", ".join(sorted(unknown)), ", ".join(sorted(declared)) or "-"
			)
		)
	for email in _recipients(agent):
		validate_email_address(email, throw=True)
	if agent.max_steps and agent.max_steps < 0:
		frappe.throw(_("Max Steps cannot be negative"))


def system_prompt(agent, allow_write):
	from frappe_mcp.api import INSTRUCTIONS

	if allow_write:
		access = _(
			"You may create and update draft documents. Submitting and cancelling are blocked in this run: "
			"leave posting to a person and list what needs posting."
		)
	else:
		access = _(
			"You only have read-only tools in this run: do not try to change anything; list proposed changes "
			"in your report instead."
		)
	recipients = ", ".join(_recipients(agent)) or _("the run log")
	return "\n\n".join(
		[
			INSTRUCTIONS,
			_(
				'You are running unattended as the scheduled agent "{0}" for {1} on {2}; today is {3}. '
				"Nobody can answer questions during this run: when something is ambiguous, make the most "
				"reasonable assumption, say so, and continue. You cannot send emails or messages yourself; "
				"your final answer is delivered to {4}, so put any drafts in it."
			).format(agent.title, agent.run_as, frappe.local.site, today(), recipients),
			access,
			_(
				"Finish with a concise report in Markdown: what you found, what you did (with document "
				"names), the drafts, and what needs a person."
			),
		]
	)


def run(agent):
	"""Run one agent now, in the current process, and return the MCP Agent Run name."""
	settings = get_settings()
	run_doc = frappe.get_doc(
		{
			"doctype": "MCP Agent Run",
			"agent": agent.name,
			"status": "Running",
			"run_as": agent.run_as,
			"model": f"{settings.ai_provider or ANTHROPIC}: {settings.ai_model or DEFAULT_MODEL}",
			"started": now_datetime(),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()

	started = time.monotonic()
	log, steps, model, report, status, error = [], 0, None, "", "Success", None
	user = frappe.session.user
	frappe.set_user(agent.run_as)
	frappe.flags.frappe_mcp_agent_run = True
	try:
		from frappe_mcp.api import _check_access, _Denied

		try:
			_check_access(settings, agent.run_as)
		except _Denied as e:
			raise AgentError(e.message)
		allow_write = bool(agent.allow_write)
		tools = agent_tools(allow_write)
		allowed = {name for name, _spec in tools}
		try:
			prompt = render(get_available(agent.playbook), _arguments(agent))
		except ToolError as e:
			raise AgentError(str(e))
		model = make_model(settings, system_prompt(agent, allow_write), tools)
		model.start(prompt)

		max_steps = agent.max_steps or settings.max_agent_steps or 20
		while True:
			if steps >= max_steps:
				status = "Stopped"
				error = _("Stopped after {0} model calls (Max Steps)").format(max_steps)
				break
			steps += 1
			text, calls, done = model.step()
			if text:
				report = text
			if done:
				break
			results = []
			for call_id, name, arguments in calls:
				result = execute(name, arguments, allowed, log)
				results.append((call_id, *result))
			model.add_results(results)
			frappe.db.commit()  # keep each step's drafts and log rows; short transactions
	except AgentError as e:
		status, error = "Error", str(e)
	except Exception:
		frappe.db.rollback()
		status, error = "Error", _("Unexpected error; see Error Log")
		frappe.log_error(title=f"frappe_mcp agent {agent.name} failed")
	finally:
		frappe.flags.frappe_mcp_agent_run = False
		frappe.set_user(user)

	run_doc.reload()
	run_doc.update(
		{
			"status": status,
			"error": error,
			"output": report,
			"steps": steps,
			"tool_call_count": len(log),
			"tool_calls": audit.json_field(log, limit=100_000),
			"input_tokens": getattr(model, "input_tokens", 0),
			"output_tokens": getattr(model, "output_tokens", 0),
			"duration_seconds": round(time.monotonic() - started, 1),
		}
	)
	run_doc.save(ignore_permissions=True)
	message = f"{status}: {error}" if error else status
	frappe.db.set_value(
		"MCP Agent", agent.name, {"last_run": now_datetime(), "last_status": message}, update_modified=False
	)
	audit.insert_log(
		user=agent.run_as,
		method="agent",
		tool=agent.playbook,
		status="Success" if status == "Success" else "Error",
		error=error,
		reference_doctype="MCP Agent Run",
		reference_name=run_doc.name,
	)
	recipients = _recipients(agent)
	if recipients and (report or error):
		body = md_to_html(report) if report else ""
		if error:
			body += f"<p><b>{frappe.utils.escape_html(message)}</b></p>"
		frappe.sendmail(
			recipients=recipients,
			subject=f"{agent.title}: {status} ({today()})",
			message=body,
			reference_doctype="MCP Agent Run",
			reference_name=run_doc.name,
		)
	frappe.db.commit()
	return run_doc.name


def run_agent(name):
	"""Background job entry point."""
	run(frappe.get_doc("MCP Agent", name))


def queue(name):
	frappe.enqueue(
		"frappe_mcp.agents.run_agent",
		queue="long",
		timeout=3600,
		name=name,
		job_id=f"frappe_mcp_agent::{name}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def queue_due_agents():
	"""Daily scheduler job: queue every enabled agent that is due today."""
	for name in frappe.get_all("MCP Agent", filters={"enabled": 1}, pluck="name"):
		if is_due(frappe.get_cached_doc("MCP Agent", name)):
			queue(name)


@frappe.whitelist(methods=["POST"])
def run_now(name):
	frappe.only_for("System Manager")
	frappe.get_doc("MCP Agent", name).check_permission("write")
	queue(name)
	return _("Queued: the report appears under MCP Agent Run when it finishes")
