import frappe
import requests
from frappe import _


def generate_ncba_stk_push(stk_request, settings):
	"""Initiate an NCBA STK push transaction and update the request doc."""
	access_token = settings.get_stk_access_token()
	if not access_token:
		stk_request.status = "Failed"
		stk_request.error_message = "Failed to retrieve NCBA access token"
		stk_request.save(ignore_permissions=True)
		frappe.db.commit()
		return

	url = f"{settings.stk_base_url}/payments/api/v1/stk-push/initiate"

	headers = {
		"Content-Type": "application/json",
		"Authorization": f"Bearer {access_token}",
	}

	payload = {
		"TelephoneNo": stk_request.phone_number,
		"Amount": str(round(float(stk_request.amount))),
		"PayBillNo": stk_request.paybill_no or settings.stk_paybill_no or settings.paybill_number,
		"AccountNo": stk_request.account_no or settings.stk_account_no or "",
		"Network": "Safaricom",
		"TransactionType": "CustomerPayBillOnline",
	}

	try:
		response = requests.post(url, headers=headers, json=payload, timeout=30)
	except requests.exceptions.RequestException as e:
		stk_request.status = "Failed"
		stk_request.error_message = f"Could not reach NCBA: {e}"
		frappe.log_error(title="NCBA STK Push Failed", message=f"Connection error: {e!r}")
		stk_request.save(ignore_permissions=True)
		frappe.db.commit()
		return

	response_json = _safe_json(response)

	stk_request.transaction_id = response_json.get("TransactionID")
	stk_request.status_code = response_json.get("StatusCode")
	stk_request.status_description = response_json.get("StatusDescription")
	stk_request.reference_id = response_json.get("ReferenceID")

	if response_json.get("TransactionID"):
		stk_request.status = "In Progress"
	else:
		stk_request.status = "Failed"
		stk_request.error_message = response_json.get("StatusDescription") or (
			f"Unexpected response from NCBA (HTTP {response.status_code})"
		)
		frappe.log_error(
			title="NCBA STK Push Failed",
			message=f"Status: {response.status_code}, Headers: {dict(response.headers)}, "
			f"Response: {response.text[:2000] or '<empty body>'}",
		)

	stk_request.save(ignore_permissions=True)
	frappe.db.commit()


PENDING_QUERY_DESCRIPTIONS = (
	"error occurred while processing query",
	"still under processing",
)

STALE_AFTER_MINUTES = 30


def _safe_json(response):
	try:
		data = response.json()
	except ValueError:
		return {}
	return data if isinstance(data, dict) else {}


def _update_stk(stk_request, values):
	stk_request.db_set(values)
	frappe.db.commit()


def query_ncba_stk_status(stk_request):
	"""Query NCBA for the status of an STK push transaction."""
	if stk_request.status == "Completed":
		return

	if not stk_request.transaction_id:
		return

	settings = frappe.get_single("NCBA Paybill Settings")
	try:
		access_token = settings.get_stk_access_token()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "NCBA STK Query Token Error")
		return
	if not access_token:
		frappe.log_error("NCBA STK Query", "Failed to get access token for STK query")
		return

	url = f"{settings.stk_base_url}/payments/api/v1/stk-push/query"

	headers = {
		"Content-Type": "application/json",
		"Authorization": f"Bearer {access_token}",
	}

	payload = {"TransactionID": stk_request.transaction_id}

	try:
		response = requests.post(url, headers=headers, json=payload, timeout=60)
	except requests.exceptions.Timeout:
		# Transient: keep In Progress so the next poll retries
		_update_stk(stk_request, {"query_checked_at": frappe.utils.now()})
		frappe.log_error(
			title="NCBA STK Query Timeout",
			message=f"Timeout querying TransactionID={stk_request.transaction_id}",
		)
		return
	except requests.exceptions.RequestException as e:
		_update_stk(stk_request, {"query_checked_at": frappe.utils.now()})
		frappe.log_error(
			title="NCBA STK Query Connection Error",
			message=f"TransactionID={stk_request.transaction_id} | {e}",
		)
		return

	try:
		result = response.json()
	except ValueError:
		result = None
	if not isinstance(result, dict):
		frappe.log_error(
			title="NCBA STK Query Invalid JSON",
			message=f"TransactionID={stk_request.transaction_id} | HTTP {response.status_code} | "
			f"{response.text[:2000] or '<empty body>'}",
		)
		return

	status = (result.get("status") or "").upper()
	description = result.get("description") or ""

	values = {
		"query_status": status,
		"query_description": description,
		"query_checked_at": frappe.utils.now(),
	}

	pending = status == "FAILED" and any(p in description.lower() for p in PENDING_QUERY_DESCRIPTIONS)

	if status == "SUCCESS":
		values["status"] = "Completed"
	elif status == "FAILED" and not pending:
		if frappe.db.get_value("NCBA STK Request", stk_request.name, "status") == "Completed":
			stk_request.status = "Completed"
			return
		values["status"] = "Failed"
		values["error_message"] = description

	_update_stk(stk_request, values)


def poll_pending_ncba_stk_requests():
	"""Background job: query NCBA for all 'In Progress' STK requests.

	Runs every 2 minutes via scheduler to catch completions that
	the frontend polling may have missed (e.g. browser closed,
	network blip, timeout).
	"""
	settings = frappe.get_single("NCBA Paybill Settings")
	if not settings.stk_enabled:
		return

	# Only check requests created between 30 seconds and 30 minutes ago
	cutoff = frappe.utils.add_to_date(frappe.utils.now(), minutes=-30)
	min_age = frappe.utils.add_to_date(frappe.utils.now(), seconds=-30)

	pending = frappe.get_all(
		"NCBA STK Request",
		filters={
			"status": "In Progress",
			"docstatus": 1,
			"transaction_id": ("is", "set"),
			"creation": ("between", [cutoff, min_age]),
		},
		fields=["name"],
		order_by="creation desc",
		limit_page_length=50,
	)

	for row in pending:
		try:
			stk_request = frappe.get_doc("NCBA STK Request", row.name)
			query_ncba_stk_status(stk_request)
		except Exception:
			frappe.log_error(
				frappe.get_traceback(),
				f"NCBA STK Background Poll Error: {row.name}",
			)

	try:
		expire_stale_ncba_stk_requests()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "NCBA STK Expire Stale Error")


def expire_stale_ncba_stk_requests():
	cutoff = frappe.utils.add_to_date(frappe.utils.now(), minutes=-STALE_AFTER_MINUTES)
	stale = frappe.get_all(
		"NCBA STK Request",
		filters={"status": "In Progress", "docstatus": 1, "creation": ("<", cutoff)},
		fields=["name", "reference_name", "amount"],
		order_by="creation asc",
		limit_page_length=200,
	)

	for row in stale:
		status, message = "Failed", f"No final status from NCBA within {STALE_AFTER_MINUTES} minutes"
		if row.reference_name and _has_matching_ncba_payment(row.reference_name, row.amount):
			already_completed = frappe.db.exists(
				"NCBA STK Request",
				{"reference_name": row.reference_name, "status": "Completed", "docstatus": 1},
			)
			if not already_completed:
				status, message = "Completed", None

		frappe.db.set_value(
			"NCBA STK Request", row.name, {"status": status, "error_message": message}
		)

	if stale:
		frappe.db.commit()


def _has_matching_ncba_payment(reference_name, amount):
	for row in frappe.get_all(
		"NCBA Payment Transaction",
		filters={"narrative": reference_name, "docstatus": 1},
		fields=["amount"],
		limit_page_length=10,
	):
		if round(float(row.amount or 0)) == round(float(amount or 0)):
			return True
	return False
