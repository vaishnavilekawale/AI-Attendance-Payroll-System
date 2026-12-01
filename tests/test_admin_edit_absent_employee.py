"""Admin can add attendance for an employee with NO record on a day (completely absent)."""
from datetime import date, datetime, timedelta, time


def _login_admin(client, admin):
    with client.session_transaction() as s:
        s['admin_id'] = admin.id
        s['admin_username'] = admin.username
        s['user_role'] = 'admin'


def test_absent_employee_listed_with_edit_link(client, app_context, make_admin, make_employee):
    admin = make_admin()
    emp = make_employee(employee_id='EMP0100', email='a1@x.com')
    _login_admin(client, admin)
    d = date.today()
    r = client.get(f'/admin/approvals?date_from={d}&date_to={d}')
    assert r.status_code == 200
    assert f'/admin/edit-attendance/new/{emp.id}/{d}' in r.get_data(as_text=True)


def test_add_attendance_for_absent_employee(client, app_context, make_admin, make_employee):
    from database import db
    from models import Attendance, AttendanceActivity
    admin = make_admin()
    emp = make_employee(employee_id='EMP0101', email='a2@x.com')
    past = date.today() - timedelta(days=2)
    _login_admin(client, admin)

    assert client.get(f'/admin/edit-attendance/new/{emp.id}/{past}').status_code == 200
    r = client.post(f'/admin/edit-attendance/new/{emp.id}/{past}',
                    data={'in_time': f'{past}T09:00', 'out_time': f'{past}T18:00',
                          'date_from': str(past), 'date_to': str(past)})
    assert r.status_code == 302

    db.session.expire_all()
    att = Attendance.query.filter_by(employee_id=emp.id, date=past).one()
    assert att.in_time == datetime.combine(past, time(9, 0))
    assert att.out_time == datetime.combine(past, time(18, 0))
    assert att.status in ('present', 'half_day')
    assert att.total_hours > 0
    acts = AttendanceActivity.query.filter_by(employee_id=emp.id, attendance_date=past).all()
    assert {a.action for a in acts} == {'IN', 'OUT'}

    # now it has a record: listed with the normal edit link, no duplicate row
    r = client.get(f'/admin/approvals?date_from={past}&date_to={past}')
    body = r.get_data(as_text=True)
    assert f'/admin/edit-attendance/{att.id}' in body
    assert f'/admin/edit-attendance/new/{emp.id}/{past}' not in body
    # stale "new" link redirects to the real record
    r = client.get(f'/admin/edit-attendance/new/{emp.id}/{past}')
    assert r.status_code == 302 and f'/admin/edit-attendance/{att.id}' in r.headers['Location']


def test_add_requires_in_time(client, app_context, make_admin, make_employee):
    from models import Attendance
    admin = make_admin()
    emp = make_employee(employee_id='EMP0102', email='a3@x.com')
    past = date.today() - timedelta(days=1)
    _login_admin(client, admin)
    r = client.post(f'/admin/edit-attendance/new/{emp.id}/{past}', data={'in_time': '', 'out_time': ''})
    assert r.status_code == 200
    assert Attendance.query.filter_by(employee_id=emp.id, date=past).count() == 0


def test_sunday_not_listed_as_absent_row(client, app_context, make_admin, make_employee):
    from datetime import date, timedelta
    admin = make_admin()
    emp = make_employee(employee_id='EMP0103', email='a4@x.com')
    _login_admin(client, admin)
    today = date.today()
    sunday = today - timedelta(days=(today.weekday() + 1) % 7 or 7)   # most recent past Sunday
    monday = sunday + timedelta(days=1)
    assert sunday.weekday() == 6
    r = client.get(f'/admin/approvals?date_from={sunday}&date_to={monday}')
    body = r.get_data(as_text=True)
    assert f'/admin/edit-attendance/new/{emp.id}/{sunday}' not in body
    assert f'/admin/edit-attendance/new/{emp.id}/{monday}' in body