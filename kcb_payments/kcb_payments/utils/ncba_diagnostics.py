"""NCBA STK diagnostics, safe to run on production.

Usage (from the bench directory):

	# 1. Read-only: outbound IP, token endpoint, what NCBA actually returns
	bench --site <site> execute kcb_payments.kcb_payments.utils.ncba_diagnostics.check_connectivity

	# 2. Read-only: summary of stuck / recent NCBA STK requests
	bench --site <site> execute kcb_payments.kcb_payments.utils.ncba_diagnostics.stuck_summary

	# 3. LIVE: sends a real STK prompt (default KES 1) to a test phone.
	#    No NCBA STK Request document is created; nothing in ERPNext changes.
	bench --site <site> execute kcb_payments.kcb_payments.utils.ncba_diagnostics.live_stk_test \
		--kwargs "{'phone': '2547XXXXXXXX', 'amount': 1}"

	# 4. LIVE: query a TransactionID returned by step 3
	bench --site <site> execute kcb_payments.kcb_payments.utils.ncba_diagnostics.query_transaction \
		--kwargs "{'transaction_id': '<id>'}"

None of these write to the database, including the cached token.
"""

import json
import socket
import time
from urllib.parse import urlparse

import frappe
import requests
from frappe.utils.password import get_decrypted_password
from requests.auth import HTTPBasicAuth

SETTINGS = "NCBA Paybill Settings"


def _settings():
	return frappe.get_single(SETTINGS)


def _describe(label, response, started):
	"""Print status, the headers that matter, and the first part of the body."""
	elapsed = round(time.monotonic() - started, 2)
	body = response.text or ""
	print(f"\n--- {label} ---")
	print(f"HTTP {response.status_code} in {elapsed}s, final URL: {response.url}")
	if response.history:
		print("Redirects: " + " -> ".join(f"{r.status_code} {r.headers.get('Location')}" for r in response.history))
	for h in ("Content-Type", "Content-Length", "Server", "Set-Cookie", "Location"):
		if h in response.headers:
			value = response.headers[h]
			print(f"{h}: {value[:200]}")
	print(f"Body length: {len(body)}")
	print("Body (first 800 chars): " + (body[:800].replace("\n", " ") if body else "<EMPTY>"))
	try:
		return response.json()
	except ValueError:
		looks = "HTML page (bot block, WAF or maintenance page)" if "<html" in body.lower() else "empty or not JSON"
		print(f"!! Body is not JSON: {looks}. This is the 'Expecting value: line 1 column 1' error.")
		return None


def _get_token(settings, verbose=True):
	url = f"{settings.stk_base_url}/payments/api/v1/auth/token"
	password = get_decrypted_password(SETTINGS, SETTINGS, "stk_api_password", raise_exception=False)
	if not settings.stk_api_username or not password:
		print("!! stk_api_username / stk_api_password are not set in NCBA Paybill Settings")
		return None
	started = time.monotonic()
	try:
		r = requests.get(url, auth=HTTPBasicAuth(settings.stk_api_username, password), timeout=20)
	except requests.RequestException as e:
		print(f"!! Token request failed at network level: {e!r}")
		return None
	data = _describe("Token  GET " + url, r, started) if verbose else _safe_json(r)
	token = (data or {}).get("access_token")
	if token:
		print(f"Token OK (expires_in={data.get('expires_in')}, token={token[:12]}...)")
	return token


def _safe_json(r):
	try:
		return r.json()
	except ValueError:
		return None


def check_connectivity():
	"""Read-only. Shows outbound IP, DNS and the raw token response."""
	s = _settings()
	print(f"site={frappe.local.site} stk_enabled={s.stk_enabled} base_url={s.stk_base_url}")
	print(f"stk_paybill_no={s.stk_paybill_no} stk_account_no={s.stk_account_no} user={s.stk_api_username}")
	print(f"cached token expiry={s.stk_token_expiry}")

	try:
		ip = requests.get("https://api.ipify.org", timeout=10).text.strip()
		print(f"Outbound public IP of this server: {ip}  <- this IP must be whitelisted by NCBA")
	except requests.RequestException as e:
		print(f"Could not detect outbound IP: {e!r}")

	host = urlparse(s.stk_base_url).hostname
	try:
		print(f"DNS {host} -> {sorted({a[4][0] for a in socket.getaddrinfo(host, 443)})}")
	except OSError as e:
		print(f"!! DNS lookup for {host} failed: {e!r}")

	token = _get_token(s)
	print("\nRESULT: " + ("token endpoint OK" if token else "token endpoint NOT OK (see body above)"))
	return bool(token)


def live_stk_test(phone, amount=1, account_no=None):
	"""LIVE. Sends one real STK prompt. Does not create any document."""
	s = _settings()
	token = _get_token(s, verbose=False)
	if not token:
		print("Cannot get a token; run check_connectivity first.")
		return None

	url = f"{s.stk_base_url}/payments/api/v1/stk-push/initiate"
	payload = {
		"TelephoneNo": str(phone),
		"Amount": str(int(amount)),
		"PayBillNo": s.stk_paybill_no or s.paybill_number,
		"AccountNo": account_no or f"{s.stk_account_no}#DIAG-TEST",
		"Network": "Safaricom",
		"TransactionType": "CustomerPayBillOnline",
	}
	print("Payload: " + json.dumps(payload))
	started = time.monotonic()
	r = requests.post(
		url, json=payload, timeout=30,
		headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
	)
	data = _describe("Initiate POST " + url, r, started)
	tid = (data or {}).get("TransactionID")
	if not tid:
		print("RESULT: initiate did NOT return a TransactionID")
		return None

	print(f"TransactionID={tid}. Approve or cancel the prompt on the phone; querying every 10s for 90s...")
	for _ in range(9):
		time.sleep(10)
		result = query_transaction(tid, _token=token, quiet=True)
		status = (result or {}).get("status")
		print(f"  query -> {result}")
		if status == "SUCCESS":
			break
	return tid


def query_transaction(transaction_id, _token=None, quiet=False):
	"""LIVE, read-only at NCBA. Queries one TransactionID."""
	s = _settings()
	token = _token or _get_token(s, verbose=False)
	if not token:
		return None
	url = f"{s.stk_base_url}/payments/api/v1/stk-push/query"
	started = time.monotonic()
	r = requests.post(
		url, json={"TransactionID": transaction_id}, timeout=60,
		headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
	)
	return _safe_json(r) if quiet else _describe("Query POST " + url, r, started)


def stuck_summary(days=14):
	"""Read-only. Counts of NCBA STK Requests and IPNs, and the stuck ones."""
	since = frappe.utils.add_days(frappe.utils.nowdate(), -int(days))
	rows = frappe.db.sql(
		"""select date(creation) d, status, (transaction_id is null or transaction_id='') no_tid, count(*) n
		from `tabNCBA STK Request` where creation >= %s group by d, status, no_tid order by d""",
		since, as_dict=True,
	)
	print(f"NCBA STK Requests since {since}:")
	for r in rows:
		print(f"  {r.d} {r.status:<12} {'NO TransactionID' if r.no_tid else 'has TransactionID':<18} {r.n}")

	last_tid = frappe.db.sql(
		"""select name, creation from `tabNCBA STK Request`
		where ifnull(transaction_id,'')!='' order by creation desc limit 1""", as_dict=True)
	last_ipn = frappe.db.sql(
		"""select name, trans_id, creation from `tabNCBA Payment Transaction` order by creation desc limit 1""",
		as_dict=True)
	print(f"Last STK accepted by NCBA: {last_tid}")
	print(f"Last NCBA payment notification (IPN) received: {last_ipn}")

	stuck = frappe.db.sql(
		"""select (transaction_id is null or transaction_id='') no_tid, ifnull(query_description,'-') q, count(*) n
		from `tabNCBA STK Request` where status='In Progress' and docstatus=1
		group by no_tid, q""", as_dict=True)
	print("All 'In Progress' requests:")
	for r in stuck:
		print(f"  {'NO TransactionID' if r.no_tid else 'has TransactionID':<18} query='{r.q}' -> {r.n}")
