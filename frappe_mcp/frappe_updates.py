"""Whether this site's Frappe misses published security fixes, told to System Managers only.

The numbers come from Frappe's own advisories (github.com/frappe/frappe/security/advisories): per major
version, the release that has every critical fix and the one that has every critical and high fix.
Raise them when Frappe publishes a new one. A version this table does not know (a develop build, a
newer major) gives no warning.
"""

import re

import frappe
from frappe import _

# checked 2026-12-27
CRITICAL_FIXED = {15: (15, 121, 0), 16: (16, 34, 0)}
HIGH_FIXED = {15: (15, 127, 1), 16: (16, 60, 1)}


def frappe_update(version: str | None = None) -> dict | None:
	"""{severity, installed, update_to, message} when security fixes are missing, else None."""
	installed = str(version or frappe.__version__)
	match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", installed)
	if not match:
		return None
	number = tuple(int(part) for part in match.groups())
	safe = HIGH_FIXED.get(number[0])
	if not safe or number >= safe:
		return None
	update_to = ".".join(map(str, safe))
	if number < CRITICAL_FIXED[number[0]]:
		severity = "critical"
		message = _(
			"This site runs Frappe {0}, which has known critical security holes. Update Frappe to {1} or later as soon as you can."
		)
	else:
		severity = "high"
		message = _("This site runs Frappe {0}, which misses security fixes. Update Frappe to {1} or later.")
	return {
		"severity": severity,
		"installed": installed,
		"update_to": update_to,
		"message": message.format(installed, update_to),
	}
