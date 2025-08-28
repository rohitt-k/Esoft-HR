import html
import os
from datetime import datetime, timedelta

import frappe
import requests
from frappe.utils import add_days, date_diff, get_date_str, now_datetime, nowdate


def sync_attendance_from_api():
	try:
		settings = frappe.get_cached_doc("Esoft HR Settings")
		frequency = settings.sync_frequency_days
		last_run = settings.last_successful_run

	except frappe.DoesNotExistError:
		frappe.log_error("Please configure 'Esoft HR Settings'", "Attendance Sync Failed")
		return

	if last_run:
		days_since_last_run = date_diff(nowdate(), get_date_str(last_run))
		if days_since_last_run < frequency:
			return

	frappe.enqueue(method=import_attendance_weekly, queue="long", job_name="import_attendance_weekly")


def get_api_config():
	site_config = frappe.get_site_config() or {}
	return {
		"url": site_config.get("attendance_api_url") or os.environ.get("ATTENDANCE_API_URL"),
		"token": site_config.get("attendance_api_token") or os.environ.get("ATTENDANCE_API_TOKEN"),
		"auto_submit_leave": site_config.get("attendance_auto_submit_leave", False),
	}


def _parse_iso_datetime_to_date(date_str):
	"""Parse ISO datetime like '2025-07-04T00:00:00' (with or without Z) -> date object.
	Returns None on failure.
	"""
	if not date_str:
		return None
	try:
		s = date_str.strip()
		if s.endswith("Z"):
			s = s[:-1]
		dt = datetime.fromisoformat(s)
		return dt.date()
	except Exception:
		for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
			try:
				return datetime.strptime(date_str, fmt).date()
			except Exception:
				pass
	frappe.log_error(f"Unable to parse date: {date_str}", "Attendance Import - parse failure")
	return None


def fetch_attendance_data():
	cfg = get_api_config()
	url = cfg.get("url") + "/api/ERPNextAttandance/GetAttendanceListforERPNext"
	token = cfg.get("token")
	lookback_period_days = frappe.get_single_value("Esoft HR Settings", "lookback_period_days") or 35

	if not url:
		frappe.log_error("attendance_api_url not configured", "Attendance Import")
		return []

	headers = {}
	if token:
		headers["Authorization"] = f"Bearer {token}"

	try:
		resp = requests.get(url, headers=headers, timeout=300, params={"days": lookback_period_days})
		resp.raise_for_status()
		data = resp.json()
		if not isinstance(data, list):
			frappe.log_error(f"Attendance API returned non-list payload: {type(data)}", "Attendance Import")
			return []
		return data

	except Exception:
		frappe.log_error(f"Error fetching attendance API: {frappe.get_traceback()}", "Attendance Import")
		return []


def _map_status_to_attendance(status_raw):
	"""Normalize external attendanceStatus to ERPNext Attendance.status"""
	if not status_raw:
		return "Absent"
	s = str(status_raw).strip().lower()
	if s in ("present", "p", "presented", "in"):
		return "Present"
	if s in ("absent", "a", "not present"):
		return "Absent"
	if "leave" in s:
		return "On Leave"
	if "half" in s:
		return "Half Day"
	if "home" in s:
		return "Work From Home"

	return "Absent"


# def create_employee_if_not_exists(emp_code, employee_name, company=None):
#     filters = [
#         {"employee_number": emp_code},
#         {"employee_name": employee_name},
#         {"name": emp_code}
#     ]
#     for filt in filters:
#         employee = frappe.db.get_value("Employee", filt, "name")
#         if employee:
#             return employee

#     if not company:
#         company = frappe.defaults.get_global_default("company")
#     if not company:
#         raise ValueError("Company not provided and no default set")

#     # Parse name for first/last (simple split; improve if needed)
#     name_parts = employee_name.split(" ", 1)
#     first_name = name_parts[0]
#     last_name = name_parts[1] if len(name_parts) > 1 else ""

#     # Dummy defaults (change these to your org's defaults)
#     gender = "Prefer not to say"  # Or "Male"/"Female"; must match Gender doctype
#     date_of_birth = datetime.now().date() - timedelta(days=365 * 30)  # e.g., 30 years ago
#     date_of_joining = datetime.now().date() - timedelta(days=365 * 1)

#     emp_doc = frappe.get_doc({
#         "doctype": "Employee",
#         "employee_number": emp_code,
#         "employee_name": employee_name,
#         "first_name": first_name,
#         "last_name": last_name,
#         "company": company,
#         "status": "Active",
#         "gender": gender,
#         "date_of_birth": date_of_birth,
#         "date_of_joining": date_of_joining,
#     })
#     emp_doc.insert(ignore_permissions=True)
#     return emp_doc.name


def validate_employee(emp_code, employee_name):
	filters = [
		{"employee_number": emp_code},
		{"employee_name": employee_name},
	]
	employee = None
	for filt in filters:
		employee = frappe.db.get_value("Employee", filt, "name", cache=True)
		if employee:
			break

	return employee


def update_attendance_record(imported_ids):
	if not imported_ids:
		frappe.log_error("No imported IDs to update", "Attendance Update")
		return

	cfg = get_api_config()
	url = cfg.get("url") + "/api/ERPNextAttandance/UpdateERPNextStatus/UpdateERPNextStatus"
	token = cfg.get("token")

	headers = {"Content-Type": "application/json"}

	if token:
		headers["Authorization"] = f"Bearer {token}"

	try:
		resp = requests.post(url, headers=headers, json=imported_ids)
		resp.raise_for_status()

	except Exception:
		frappe.log_error(
			f"Error updating attendance records: {frappe.get_traceback()}",
			"Attendance Update Error on Server",
		)


def process_attendance_record(record, cfg):
	try:
		emp_code = record.get("employeeCode")
		if not emp_code:
			return "failed", "missing employeeCode"

		attendance_date = _parse_iso_datetime_to_date(record.get("date"))
		if not attendance_date:
			return "failed", "bad date"

		employee = validate_employee(emp_code, record.get("employeeName"))

		# testing purposes only
		# if not employee:
		#     employee = create_employee_if_not_exists(
		#         emp_code, record.get("employeeName"), company=record.get("company")
		#     )
		if not employee:
			return "failed", f"employee not found for {emp_code}"

		company = record.get("company")
		attendance_status = record.get("attendanceStatus")
		leave_type = record.get("leaveType")

		if frappe.db.exists(
			"Attendance", {"employee": employee, "attendance_date": attendance_date, "docstatus": 1}
		):
			return "skipped", "attendance exists"

		s = str(attendance_status).strip().lower()
		if s in ("on leave", "leave", "on_leave", "onleave"):
			if frappe.db.exists(
				"Leave Application",
				{
					"employee": employee,
					"from_date": attendance_date,
					"to_date": attendance_date,
					"leave_type": leave_type,
				},
			):
				return "skipped", "leave exists"

			la = frappe.get_doc(
				{
					"doctype": "Leave Application",
					"employee": employee,
					"leave_type": leave_type or "Privilege",
					"from_date": attendance_date,
					"to_date": attendance_date,
					"company": company,
					"status": "Approved",
					"description": f"Imported leave from external system on {now_datetime().isoformat()}",
				}
			)
			la.insert(ignore_permissions=True)
			if cfg.get("auto_submit_leave"):
				la.submit()

			# Testing purposes only
			# att_doc = frappe.get_doc({
			#     "doctype": "Attendance",
			#     "employee": employee,
			#     "attendance_date": attendance_date,
			#     "status": "On Leave",
			#     "leave_type": leave_type,
			#     "company": company,
			#     "leave_application": la.name,
			#     "remarks": f"Imported from external system on {now_datetime().isoformat()}"
			# })
			# att_doc.insert(ignore_permissions=True)
			# att_doc.submit()
			return "imported", "leave created"
		elif s in ("half day", "half_day", "halfday", "hd", "half leave"):
			if frappe.db.exists(
				"Leave Application",
				{
					"employee": employee,
					"from_date": attendance_date,
					"to_date": attendance_date,
					"leave_type": leave_type,
					"half_day": 1,
				},
			):
				return "skipped", "leave exists"

			la = frappe.get_doc(
				{
					"doctype": "Leave Application",
					"employee": employee,
					"leave_type": leave_type or "Privilege Leave",
					"from_date": attendance_date,
					"to_date": attendance_date,
					"half_day": 1,
					"half_day_date": attendance_date,
					"company": company,
					"status": "Approved",
					"description": f"Imported half day leave from external system on {now_datetime().isoformat()}",
				}
			)
			la.insert(ignore_permissions=True)
			if cfg.get("auto_submit_leave"):
				la.submit()

			return "imported", "half day leave created"

		att_status = _map_status_to_attendance(attendance_status)
		if att_status == "Absent":
			return "skipped", "status is Absent"

		att_doc = frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": employee,
				"attendance_date": attendance_date,
				"status": att_status,
				"company": company,
				"remarks": f"Imported from external system on {now_datetime().isoformat()}",
			}
		)
		att_doc.insert(ignore_permissions=True)
		att_doc.submit()
		return "imported", "attendance created"

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Attendance Import - process record")
		return "failed", str(e)


def import_attendance_weekly():
	cfg = get_api_config()
	records = fetch_attendance_data()

	summary = generate_summary(cfg, records)

	settings = frappe.get_single("Esoft HR Settings")
	settings.last_successful_run = now_datetime()
	settings.save(ignore_permissions=True)

	recipient_rows = settings.get("import_status_notification_recipients") or ""

	send_mail(recipient_rows, summary)
	update_attendance_record(summary.get("imported_ids"))

	frappe.db.commit()
	return summary


def generate_summary(cfg, records):
	summary = {
		"imported": 0,
		"imported_ids": [],
		"skipped": 0,
		"skipped_ids": [],
		"failed": 0,
		"failed_ids": [],
		"failures": [],
	}
	for rec in records:
		status, msg = process_attendance_record(rec, cfg)
		rec_id = str(rec.get("id"))

		if status == "imported":
			summary["imported"] += 1
			summary["imported_ids"].append(rec_id)
		elif status == "skipped":
			summary["skipped"] += 1
			summary["skipped_ids"].append(rec_id)
		else:
			summary["failed"] += 1
			summary["failed_ids"].append(rec_id)
			summary["failures"].append({"record": rec, "error": msg})

	summary["imported_ids"] = ", ".join(summary["imported_ids"]) if summary["imported_ids"] else ""
	summary["skipped_ids"] = ", ".join(summary["skipped_ids"]) if summary["skipped_ids"] else ""
	summary["failed_ids"] = ", ".join(summary["failed_ids"]) if summary["failed_ids"] else ""
	return summary


def send_mail(recipient_rows, summary):
	if recipient_rows:
		employee_ids = [row.employee for row in recipient_rows]

		recipient_emails = frappe.get_all(
			"Employee", filters={"name": ["in", employee_ids]}, pluck="company_email"
		)

		recipient_emails = [email for email in recipient_emails if email]

		html_message = html_template(summary)

		if recipient_emails:
			frappe.sendmail(
				recipients=recipient_emails,
				subject=f"Attendance Import Report - {nowdate()}",
				message=html_message,
			)


def html_template(summary):
	html_message = f"""
                <html>
                <head>
                <style>
                    body {{ font-size: 14px; color: #333; }}
                    .container {{ padding: 20px; }}
                    .summary-box {{ background-color: #f9f9f9; border: 1px solid #eee; padding: 15px; margin-bottom: 20px; border-radius: 5px; }}
                    table {{ border-collapse: collapse; width: 100%; font-size: 12px; }}
                    th, td {{ border: 1px solid #ddd; text-align: left; padding: 8px; }}
                    th {{ background-color: #f2f2f2; font-weight: bold; }}
                    tr:nth-child(even) {{ background-color: #f9f9f9; }}
                </style>
                </head>
                <body>
                <div class="container">
                    <h3>Attendance Import Summary for {nowdate()}</h3>
                    <div class="summary-box">
                        <b>Failed Records:</b> {summary.get('failed', 0)}<br>
                    </div>
            """

	if summary.get("failures"):
		html_message += """
            <h4>Failed Records Details:</h4>
            <table>
                <thead>
                    <tr>
                        <th>Ext. ID</th>
                        <th>Employee Code</th>
                        <th>Employee Name</th>
                        <th>Date</th>
                        <th>Error Reason</th>
                    </tr>
                </thead>
                <tbody>
        """

		for failure in summary["failures"]:
			rec = failure.get("record", {})
			error_reason = html.escape(str(failure.get("error", "Unknown Error")))
			employee_name = html.escape(str(rec.get("employeeName", "N/A")))

			html_message += f"""
                    <tr>
                        <td>{rec.get('id', 'N/A')}</td>
                        <td>{rec.get('employeeCode', 'N/A')}</td>
                        <td>{employee_name}</td>
                        <td>{rec.get('date', '').split('T')[0]}</td>
                        <td>{error_reason}</td>
                    </tr>
            """
		html_message += """
                </tbody>
            </table>
        """
	else:
		html_message += "<p><b>Great news!</b> There were no failed records during the import.</p>"

	html_message += "</div></body></html>"

	return html_message
