import logging

from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from config import Config
import os

logger = logging.getLogger(__name__)

db = SQLAlchemy()
migrate = Migrate()

def init_db(app):
    db.init_app(app)
    migrate.init_app(app, db)

    with app.app_context():
        # Diagnostic: log whether the database file already existed
        # BEFORE db.create_all() touches it. This is the single most
        # useful line in the whole app for telling a genuine "my data
        # disappeared" bug apart from a normal fresh install - check
        # logs/app.log after a restart: if this says "already existed"
        # every time and the app still shows an empty setup wizard, that
        # points at something reading from a DIFFERENT file than this one
        # (e.g. two copies of the exe in different folders). If it says
        # "did NOT exist" on every single launch, BASE_DIR itself is not
        # stable across launches - see config.py's temp-folder warning.
        db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
        if db_uri.startswith('sqlite:///'):
            db_file_path = db_uri.replace('sqlite:///', '', 1)
            pre_existing = os.path.exists(db_file_path)
            logger.info(
                "Database file %s %s before this startup (path: %s)",
                db_file_path,
                "ALREADY EXISTED" if pre_existing else "did NOT exist",
                db_file_path,
            )
            if not pre_existing:
                logger.warning(
                    "No existing database file was found at startup - a "
                    "brand new, empty database is about to be created. "
                    "If you expected existing data here, STOP and check "
                    "BASE_DIR in logs/app.log before proceeding - creating "
                    "tables below will not itself destroy anything, but "
                    "using the app from here will start writing into this "
                    "new, empty file."
                )

        db.create_all()
        
        # Add new columns if they don't exist (for existing databases)
        from sqlalchemy import inspect
        inspector = inspect(db.engine)
        
        # logout_approval_requests: admin override flag (keeps 'rejected' history)
        lar_columns = [col['name'] for col in inspector.get_columns('logout_approval_requests')]
        if 'admin_overridden' not in lar_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE logout_approval_requests ADD COLUMN admin_overridden BOOLEAN DEFAULT 0"))
                conn.commit()
        if 'admin_overridden_at' not in lar_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE logout_approval_requests ADD COLUMN admin_overridden_at DATETIME"))
                conn.commit()
        if 'approved_by_admin_id' not in lar_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE logout_approval_requests ADD COLUMN approved_by_admin_id INTEGER"))
                # Old admin decisions had the ADMIN id saved in approved_by (an employee id).
                # A manager can only decide his own requests (approved_by == manager_id),
                # so every other decided row was made by an admin: move it to the new column.
                conn.execute(db.text(
                    "UPDATE logout_approval_requests SET approved_by_admin_id = approved_by, approved_by = NULL "
                    "WHERE approved_by IS NOT NULL AND approved_by != manager_id"))
                conn.commit()

        # attendance_activities: admin-edit bookkeeping columns
        act_columns = [col['name'] for col in inspector.get_columns('attendance_activities')]
        for _col, _ddl in (('original_time', 'TIME'),
                           ('hidden_by_admin', 'BOOLEAN DEFAULT 0'),
                           ('admin_added', 'BOOLEAN DEFAULT 0')):
            if _col not in act_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text(f"ALTER TABLE attendance_activities ADD COLUMN {_col} {_ddl}"))
                    conn.commit()

        # Check and add columns for admins table
        admin_columns = [col['name'] for col in inspector.get_columns('admins')]
        if 'force_password_change' not in admin_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE admins ADD COLUMN force_password_change BOOLEAN DEFAULT FALSE"))
                conn.commit()
        if 'temporary_password_hash' not in admin_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE admins ADD COLUMN temporary_password_hash VARCHAR(255)"))
                conn.commit()
        if 'temporary_password_created_at' not in admin_columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE admins ADD COLUMN temporary_password_created_at DATETIME"))
                conn.commit()
        
        # Check and add columns for employees table
        columns = [col['name'] for col in inspector.get_columns('employees')]
        
        # Check if new columns exist, if not add them
        if 'username' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN username VARCHAR(80)"))
                conn.commit()
        
        if 'password_hash' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN password_hash VARCHAR(255)"))
                conn.commit()
        
        if 'role' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN role VARCHAR(20) DEFAULT 'employee'"))
                conn.commit()
        
        if 'must_change_password' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN must_change_password BOOLEAN DEFAULT 1"))
                conn.commit()
        
        if 'last_login' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN last_login DATETIME"))
                conn.commit()
        
        # Add new payroll-related columns to employees table
        if 'pan_number' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN pan_number VARCHAR(20)"))
                conn.commit()
        
        if 'uan_number' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN uan_number VARCHAR(20)"))
                conn.commit()
        
        if 'pf_number' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN pf_number VARCHAR(20)"))
                conn.commit()
        
        if 'hra' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN hra FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'da' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN da FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'medical_allowance' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN medical_allowance FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'travel_allowance' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN travel_allowance FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'special_allowance' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN special_allowance FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'other_allowances' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN other_allowances FLOAT DEFAULT 0.0"))
                conn.commit()
        
        if 'employee_pf_percentage' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN employee_pf_percentage FLOAT DEFAULT 12.0"))
                conn.commit()
        
        if 'esic_percentage' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN esic_percentage FLOAT DEFAULT 0.75"))
                conn.commit()
        
        if 'tds_percentage' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN tds_percentage FLOAT DEFAULT 0.0"))
                conn.commit()

        if 'employer_pf_percentage' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN employer_pf_percentage FLOAT DEFAULT 12.0"))
                conn.commit()

        if 'bus_charges' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN bus_charges FLOAT DEFAULT 0.0"))
                conn.commit()

        if 'other_deduction' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN other_deduction FLOAT DEFAULT 0.0"))
                conn.commit()

        if 'pt_applicable' not in columns:
            with db.engine.connect() as conn:
                # Existing employees default to True (Professional Tax keeps
                # applying exactly as before this field existed).
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN pt_applicable BOOLEAN DEFAULT 1"))
                conn.commit()

        if 'biometric_consent_given' not in columns:
            with db.engine.connect() as conn:
                # Existing employees default to True (consent already
                # collected in person before this field existed) so that
                # upgrading the app never silently blocks face capture for
                # employees already using it.
                conn.execute(db.text(
                    "ALTER TABLE employees ADD COLUMN biometric_consent_given BOOLEAN DEFAULT 1"
                ))
                conn.commit()

        if 'biometric_consent_timestamp' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN biometric_consent_timestamp DATETIME"))
                conn.commit()

        if 'biometric_consent_version' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN biometric_consent_version VARCHAR(20)"))
                conn.commit()

        if 'biometric_consent_ip_address' not in columns:
            with db.engine.connect() as conn:
                conn.execute(db.text("ALTER TABLE employees ADD COLUMN biometric_consent_ip_address VARCHAR(45)"))
                conn.commit()
        
        # Add new columns to payroll table
        try:
            payroll_columns = [col['name'] for col in inspector.get_columns('payroll')]
            if 'professional_tax' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN professional_tax FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'employee_pf' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN employee_pf FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'esic' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN esic FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'tds' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN tds FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'other_deduction' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN other_deduction FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'total_deductions' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN total_deductions FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'paid_days' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN paid_days FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'lop_days' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN lop_days FLOAT DEFAULT 0.0"))
                    conn.commit()
            if 'paid_leave_days' not in payroll_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE payroll ADD COLUMN paid_leave_days FLOAT DEFAULT 0.0"))
                    conn.commit()
            allowance_columns = {
                'hra': 'hra FLOAT DEFAULT 0.0',
                'da': 'da FLOAT DEFAULT 0.0',
                'medical_allowance': 'medical_allowance FLOAT DEFAULT 0.0',
                'travel_allowance': 'travel_allowance FLOAT DEFAULT 0.0',
                'special_allowance': 'special_allowance FLOAT DEFAULT 0.0',
                'other_allowances': 'other_allowances FLOAT DEFAULT 0.0',
            }
            for col_name, col_def in allowance_columns.items():
                if col_name not in payroll_columns:
                    with db.engine.connect() as conn:
                        conn.execute(db.text(f"ALTER TABLE payroll ADD COLUMN {col_def}"))
                        conn.commit()
            extra_payroll_columns = {
                'lop_deduction': 'lop_deduction FLOAT DEFAULT 0.0',
                'bus_charges': 'bus_charges FLOAT DEFAULT 0.0',
                'employer_pf': 'employer_pf FLOAT DEFAULT 0.0',
                'net_ctc': 'net_ctc FLOAT DEFAULT 0.0',
            }
            for col_name, col_def in extra_payroll_columns.items():
                if col_name not in payroll_columns:
                    with db.engine.connect() as conn:
                        conn.execute(db.text(f"ALTER TABLE payroll ADD COLUMN {col_def}"))
                        conn.commit()
            # Pro-rata reference columns: the employee's original/full
            # monthly basic + allowances at the time payroll was calculated,
            # persisted alongside the already-prorated basic_salary/hra/etc.
            # fields above so the payslip can show "earned" vs "full
            # monthly" for periods with fewer working days than a full
            # month (see compute_payroll_amounts in payroll.py).
            prorata_payroll_columns = {
                'proration_factor': 'proration_factor FLOAT DEFAULT 1.0',
                'full_basic_salary': 'full_basic_salary FLOAT DEFAULT 0.0',
                'full_hra': 'full_hra FLOAT DEFAULT 0.0',
                'full_da': 'full_da FLOAT DEFAULT 0.0',
                'full_medical_allowance': 'full_medical_allowance FLOAT DEFAULT 0.0',
                'full_travel_allowance': 'full_travel_allowance FLOAT DEFAULT 0.0',
                'full_special_allowance': 'full_special_allowance FLOAT DEFAULT 0.0',
                'full_other_allowances': 'full_other_allowances FLOAT DEFAULT 0.0',
            }
            for col_name, col_def in prorata_payroll_columns.items():
                if col_name not in payroll_columns:
                    with db.engine.connect() as conn:
                        conn.execute(db.text(f"ALTER TABLE payroll ADD COLUMN {col_def}"))
                        conn.commit()
        except Exception as e:
            print(f"Note: payroll table may not exist yet: {e}")
        
        # Check and add columns for employee_login table
        try:
            employee_login_columns = [col['name'] for col in inspector.get_columns('employee_login')]
            if 'temporary_password_hash' not in employee_login_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE employee_login ADD COLUMN temporary_password_hash VARCHAR(255)"))
                    conn.commit()
            if 'temporary_password_created_at' not in employee_login_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE employee_login ADD COLUMN temporary_password_created_at DATETIME"))
                    conn.commit()
            if 'previous_login' not in employee_login_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE employee_login ADD COLUMN previous_login DATETIME"))
                    conn.commit()
            if 'password_changed_at' not in employee_login_columns:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE employee_login ADD COLUMN password_changed_at DATETIME"))
                    conn.commit()
        except Exception as e:
            print(f"Note: employee_login table may not exist yet: {e}")
        
        # Bank Payment Advice: per-payroll "already sent to the bank" marker
        try:
            payroll_cols = [col['name'] for col in inspector.get_columns('payroll')]
            if 'bank_advised_at' not in payroll_cols:
                # Type chosen per database: DATETIME on SQLite, TIMESTAMP on
                # PostgreSQL (which has no DATETIME type) / MySQL etc.
                ts_type = db.DateTime().compile(dialect=db.engine.dialect)
                with db.engine.connect() as conn:
                    conn.execute(db.text(f"ALTER TABLE payroll ADD COLUMN bank_advised_at {ts_type}"))
                    conn.commit()
                # Months whose advice was already emailed before this column
                # existed: mark those payrolls as sent so they are not paid twice.
                with db.engine.connect() as conn:
                    conn.execute(db.text(
                        "UPDATE payroll SET bank_advised_at = (SELECT b.sent_at FROM bank_advice b "
                        "WHERE b.month = payroll.month AND b.year = payroll.year AND b.status = 'sent') "
                        "WHERE EXISTS (SELECT 1 FROM bank_advice b WHERE b.month = payroll.month "
                        "AND b.year = payroll.year AND b.status = 'sent')"))
                    conn.commit()
        except Exception as e:
            print(f"Note: could not add payroll.bank_advised_at: {e}")
        # Bank Payment Advice: employee IFSC + payroll_settings bank columns
        try:
            emp_cols = [col['name'] for col in inspector.get_columns('employees')]
            if 'bank_ifsc_code' not in emp_cols:
                with db.engine.connect() as conn:
                    conn.execute(db.text("ALTER TABLE employees ADD COLUMN bank_ifsc_code VARCHAR(20)"))
                    conn.commit()
        except Exception as e:
            print(f"Note: could not add employees.bank_ifsc_code: {e}")
        try:
            ps_cols = [col['name'] for col in inspector.get_columns('payroll_settings')]
            for col_name, col_def in (
                ('bank_advice_enabled', 'BOOLEAN DEFAULT FALSE'),
                ('bank_advice_auto_send', 'BOOLEAN DEFAULT FALSE'),
                ('bank_recipient_name', 'VARCHAR(100)'),
                ('bank_recipient_emails', 'VARCHAR(500)'),
                ('company_bank_name', 'VARCHAR(100)'),
                ('company_bank_account_number', 'VARCHAR(50)'),
                ('company_bank_ifsc_code', 'VARCHAR(20)'),
                ('salary_credit_days_text', "VARCHAR(50) DEFAULT '1 to 2 working days'"),
                ('generation_day_migrated', 'BOOLEAN DEFAULT FALSE'),
            ):
                if col_name not in ps_cols:
                    with db.engine.connect() as conn:
                        conn.execute(db.text(f"ALTER TABLE payroll_settings ADD COLUMN {col_name} {col_def}"))
                        conn.commit()
        except Exception as e:
            print(f"Note: could not add payroll_settings bank columns: {e}")
        # One-time: before this change the saved "Payroll Generation Day" was
        # ignored and payroll always ran on the 1st. Old rows still hold the
        # former default (31) - reset to 1 once so nothing silently moves to
        # month-end. Afterwards the admin's choice is honoured as saved.
        try:
            from models import PayrollSettings
            ps = PayrollSettings.query.first()
            if ps is not None and not ps.generation_day_migrated:
                if ps.payroll_generation_day in (None, 31):
                    ps.payroll_generation_day = 1
                ps.generation_day_migrated = True
                db.session.commit()
        except Exception as e:
            db.session.rollback()
            print(f"Note: could not migrate payroll generation day: {e}")

        # Email (SMTP) settings columns on the settings table
        try:
            settings_columns = [col['name'] for col in inspector.get_columns('settings')]
            for col_name, col_type in (
                ('mail_server', 'VARCHAR(255)'),
                ('mail_port', 'INTEGER'),
                ('mail_use_tls', 'BOOLEAN DEFAULT 1'),
                ('mail_username', 'VARCHAR(255)'),
                ('mail_password_enc', 'TEXT'),
                ('mail_default_sender', 'VARCHAR(255)'),
            ):
                if col_name not in settings_columns:
                    with db.engine.connect() as conn:
                        conn.execute(db.text(f"ALTER TABLE settings ADD COLUMN {col_name} {col_type}"))
                        conn.commit()
        except Exception as e:
            print(f"Note: settings table may not exist yet: {e}")

        # ------------------------------------------------------------------
        # IMPORTANT: this used to unconditionally create a default admin
        # account (username='admin', password='admin123') on every fresh
        # install. That meant every deployment of this software shipped
        # with the exact same, publicly-documented login - a critical
        # vulnerability, and arguably worse than any of the others fixed
        # during the security hardening pass, since it required no
        # guessing at all. First-run admin creation is now handled
        # entirely by the guided setup wizard (blueprints/setup_wizard.py),
        # which only allows account creation while zero admins exist.
        #
        # For installs that already have the legacy seeded account sitting
        # in their database from before this fix: rather than silently
        # leaving a known-password account active, detect it and force a
        # password change on next login instead of trusting it as-is.
        # ------------------------------------------------------------------
        from models import Admin, Employee
        legacy_default_admin = Admin.query.filter_by(username='admin').first()
        if legacy_default_admin and legacy_default_admin.check_password('admin123'):
            legacy_default_admin.force_password_change = True
            db.session.commit()
            print(
                "SECURITY WARNING: found the legacy default admin account "
                "(username='admin') still using its original seeded "
                "password. It has been flagged to require a password "
                "change on next login. Log in as 'admin' and change the "
                "password immediately, or delete this account if you have "
                "already created your own admin via the setup wizard."
            )
        
        # ------------------------------------------------------------------
        # Create EmployeeLogin records for existing employees
        # ------------------------------------------------------------------
        from models import Employee, EmployeeLogin
        # Local import (not at module top) to avoid a circular import:
        # auth_helpers.py itself imports `from database import db`.
        from auth_helpers import generate_secure_temp_password

        employees = Employee.query.all()
        created = 0
        created_credentials = []  # (employee_id_str, temp_password) - printed once below

        for employee in employees:

            login = EmployeeLogin.query.filter_by(employee_id=employee.id).first()

            # Already exists -> DON'T touch password
            if login:
                continue

            # Securely random temporary password - NOT the employee's phone
            # number or employee ID. Both of those are known/guessable well
            # beyond the employee themselves (visible on badges, directories,
            # HR records, etc.), so seeding a login with either one meant
            # anyone who knew an employee's public details could log in as
            # them. force_password_change below still forces them to pick
            # their own password immediately.
            temp_password = generate_secure_temp_password()

            login = EmployeeLogin(
                employee_id=employee.id,
                username=employee.employee_id,
                first_login=True,
                force_password_change=True,
                is_active=True
            )

            login.set_password(temp_password)

            db.session.add(login)
            created += 1
            created_credentials.append((employee.employee_id, temp_password))

        if created:
            db.session.commit()
            print(f"Created {created} EmployeeLogin accounts")
            print(
                "SECURITY NOTE: each account above was created with its own randomly "
                "generated temporary password (force_password_change is set, so they "
                "must choose their own on first login). These are only ever shown here, "
                "once, right now - distribute them to each employee securely and then "
                "discard this output:"
            )
            for employee_id_str, temp_password in created_credentials:
                print(f"    {employee_id_str}: {temp_password}")
        else:
            print("EmployeeLogin accounts already exist.")