import frappe

from esoft_hr.utils import import_attendance_weekly


@frappe.whitelist()
def import_attendance():
	frappe.enqueue(method=import_attendance_weekly, queue="long", job_name="import_attendance_weekly")
