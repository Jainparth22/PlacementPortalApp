import logging
from flask import Blueprint, request, jsonify
from sqlalchemy import func
from werkzeug.security import generate_password_hash
from models import db, User, CompanyProfile, PlacementDrive, Application, Interview
from events import notify
from auth import role_required
from cache import cache_get_or_set, make_key, invalidate
from pagination import paginated_response
from idempotency import idempotent
from storage import get_storage
from workflow import COMPANY_TRANSITIONS, OPEN_STATUSES, move_application
from datetime import datetime
from validators import validate_email, validate_password, validate_phone, validate_url, validate_cgpa, validate_year, validate_name, clean_text

company_bp = Blueprint('company', __name__)
log = logging.getLogger(__name__)


def company_cache_ns(company_id):
    return f'cdash{company_id}'


# register company
@company_bp.route('/api/companies/register', methods=['POST'])
def register_company():
    data = request.json
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    email = data.get('email', '').strip()
    password = data.get('password', '').strip()
    company_name = clean_text(data.get('company_name', ''), 150)

    if not all([email, password, company_name]):
        return jsonify({'error': 'Email, password, and company name are required'}), 400

    # validate inputs
    if not validate_email(email):
        return jsonify({'error': 'Please enter a valid email address'}), 400
    ok, err = validate_password(password)
    if not ok:
        return jsonify({'error': err}), 400
    ok, err = validate_name(company_name, 'Company name')
    if not ok:
        return jsonify({'error': err}), 400
    ok, err = validate_phone(data.get('hr_phone', ''))
    if not ok:
        return jsonify({'error': err}), 400
    ok, err = validate_url(data.get('website', ''))
    if not ok:
        return jsonify({'error': err}), 400
    if data.get('hr_email') and not validate_email(data['hr_email']):
        return jsonify({'error': 'HR email is not valid'}), 400

    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'Email already registered'}), 409

    user = User(
        email=email,
        password_hash=generate_password_hash(password),
        role='company',
    )
    db.session.add(user)
    db.session.flush()

    company = CompanyProfile(
        user_id=user.id,
        company_name=company_name,
        hr_name=clean_text(data.get('hr_name', ''), 100),
        hr_email=data.get('hr_email', email),
        hr_phone=data.get('hr_phone', ''),
        website=data.get('website', ''),
        description=clean_text(data.get('description', '')),
        industry=clean_text(data.get('industry', ''), 100),
        company_size=clean_text(data.get('company_size', ''), 50),
        approval_status='pending',
    )
    db.session.add(company)

    # Notify admin
    admin = User.query.filter_by(role='admin').first()
    if admin:
        notify(admin.id, f'New company "{company_name}" registered and awaiting approval.')

    db.session.commit()
    invalidate('stats')
    return jsonify({'message': 'Company registered successfully. Awaiting admin approval.', 'company': company.to_dict()}), 201


# company profile
@company_bp.route('/api/companies/profile', methods=['GET'])
@role_required('company')
def get_company_profile(user):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    if not company:
        return jsonify({'error': 'Company profile not found'}), 404
    return jsonify(company.to_dict()), 200


@company_bp.route('/api/companies/profile', methods=['PUT'])
@role_required('company')
def update_company_profile(user):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    if not company:
        return jsonify({'error': 'Company profile not found'}), 404

    data = request.json
    if data.get('company_name'):
        ok, err = validate_name(data['company_name'], 'Company name')
        if not ok:
            return jsonify({'error': err}), 400
        company.company_name = clean_text(data['company_name'], 150)
    if data.get('hr_name'):
        company.hr_name = clean_text(data['hr_name'], 100)
    if data.get('hr_email'):
        if not validate_email(data['hr_email']):
            return jsonify({'error': 'HR email is not valid'}), 400
        company.hr_email = data['hr_email']
    if data.get('hr_phone'):
        ok, err = validate_phone(data['hr_phone'])
        if not ok:
            return jsonify({'error': err}), 400
        company.hr_phone = data['hr_phone']
    if data.get('website'):
        ok, err = validate_url(data['website'])
        if not ok:
            return jsonify({'error': err}), 400
        company.website = data['website']
    if data.get('description'):
        company.description = clean_text(data['description'])
    if data.get('industry'):
        company.industry = clean_text(data['industry'], 100)
    if data.get('company_size'):
        company.company_size = clean_text(data['company_size'], 50)

    db.session.commit()
    invalidate('drives')   # cached drive cards embed the company name
    return jsonify({'message': 'Profile updated', 'company': company.to_dict()}), 200


# company dashboard
@company_bp.route('/api/company/dashboard', methods=['GET'])
@role_required('company')
def company_dashboard(user):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    if not company:
        return jsonify({'error': 'Company not found'}), 404

    def build():
        rows = (db.session.query(PlacementDrive.id, PlacementDrive.drive_name, PlacementDrive.status, func.count(Application.id))
                .outerjoin(Application, Application.drive_id == PlacementDrive.id)
                .filter(PlacementDrive.company_id == company.id)
                .group_by(PlacementDrive.id, PlacementDrive.drive_name, PlacementDrive.status)
                .order_by(PlacementDrive.id).all())
        return {
            'total_drives': len(rows),
            'total_applicants': sum(r[3] for r in rows),
            'drives_summary': [{'id': r[0], 'drive_name': r[1], 'status': r[2], 'applicants': r[3]} for r in rows],
        }

    # one grouped query instead of 1 + N counts; cached per company and busted via company_cache_ns()
    data = cache_get_or_set(make_key(company_cache_ns(company.id), 'dashboard'), build, ttl=120)
    return jsonify({'company': company.to_dict(), **data}), 200


# placement drives — paginated
@company_bp.route('/api/company/drives', methods=['GET'])
@role_required('company')
def list_company_drives(user):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    if not company:
        return jsonify({'error': 'Company not found'}), 404
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 6, type=int)
    query = PlacementDrive.query.filter_by(company_id=company.id).order_by(PlacementDrive.id.desc())
    return jsonify(paginated_response(query, page, per_page)), 200


@company_bp.route('/api/company/drives', methods=['POST'])
@role_required('company')
@idempotent
def create_drive(user):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    if not company:
        return jsonify({'error': 'Company not found'}), 404
    if company.approval_status != 'approved':
        return jsonify({'error': 'Company must be approved by admin before creating drives'}), 403

    data = request.json
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    drive_name = clean_text(data.get('drive_name', ''), 200)
    job_title = clean_text(data.get('job_title', ''), 150)
    if not drive_name or not job_title:
        return jsonify({'error': 'Drive name and job title are required'}), 400

    # validate drive fields
    if data.get('min_cgpa'):
        ok, err = validate_cgpa(data['min_cgpa'])
        if not ok:
            return jsonify({'error': err}), 400
    if data.get('eligible_year'):
        ok, err = validate_year(data['eligible_year'])
        if not ok:
            return jsonify({'error': err}), 400

    deadline = None
    if data.get('application_deadline'):
        try:
            deadline = datetime.fromisoformat(data['application_deadline'])
            if deadline < datetime.utcnow():
                return jsonify({'error': 'Deadline must be in the future'}), 400
        except ValueError:
            return jsonify({'error': 'Invalid deadline format'}), 400

    drive = PlacementDrive(
        company_id=company.id,
        drive_name=drive_name,
        job_title=job_title,
        job_description=clean_text(data.get('job_description', '')),
        eligibility_branch=clean_text(data.get('eligibility_branch', ''), 200),
        min_cgpa=float(data.get('min_cgpa', 0)),
        eligible_year=int(data.get('eligible_year', 0)) if data.get('eligible_year') else None,
        application_deadline=deadline,
        location=clean_text(data.get('location', ''), 100),
        salary=clean_text(data.get('salary', ''), 100),
        job_type=clean_text(data.get('job_type', 'Full-time'), 50),
        status='pending',
    )
    db.session.add(drive)

    # Notify admin
    admin = User.query.filter_by(role='admin').first()
    if admin:
        notify(admin.id, f'New placement drive "{drive_name}" by {company.company_name} awaiting approval.')

    db.session.commit()
    invalidate('stats', company_cache_ns(company.id))
    return jsonify({'message': 'Drive created. Awaiting admin approval.', 'drive': drive.to_dict()}), 201


@company_bp.route('/api/company/drives/<int:id>', methods=['PUT'])
@role_required('company')
def update_drive(user, id):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get_or_404(id)
    if drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403
    if drive.status in ('closed', 'rejected'):
        return jsonify({'error': 'Cannot edit a closed or rejected drive'}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'No data provided'}), 400
    changes, error = _drive_changes(drive, data)
    if error:
        return jsonify({'error': error}), 400

    for field, value in changes.items():
        setattr(drive, field, value)

    # What the admin approved is no longer what is shown, so it has to be approved again.
    needs_review = bool(changes) and drive.status == 'approved'
    if needs_review:
        drive.status = 'pending'
        admin = User.query.filter_by(role='admin').first()
        if admin:
            notify(admin.id, f'Drive "{drive.drive_name}" by {company.company_name} was changed and needs approval again.')

    db.session.commit()
    invalidate('stats', 'drives', company_cache_ns(company.id))
    message = ('Changes saved. The drive is hidden from students until an admin approves it again.'
               if needs_review else 'Drive updated')
    return jsonify({'message': message, 'needs_review': needs_review, 'drive': drive.to_dict()}), 200


def _drive_changes(drive, data):
    """(fields whose value really differs, error message). The edit form resends unchanged fields."""
    changes = {}
    texts = {'drive_name': 200, 'job_title': 150, 'job_description': None, 'eligibility_branch': 200,
             'location': 100, 'salary': 100, 'job_type': 50}
    for field, limit in texts.items():
        if data.get(field):
            value = clean_text(data[field], limit) if limit else clean_text(data[field])
            old = getattr(drive, field) or ''
            if value and value != (clean_text(old, limit) if limit else clean_text(old)):
                changes[field] = value

    if data.get('min_cgpa') not in (None, ''):
        ok, err = validate_cgpa(data['min_cgpa'])
        if not ok:
            return None, err
        if float(data['min_cgpa']) != float(drive.min_cgpa or 0):
            changes['min_cgpa'] = float(data['min_cgpa'])

    if data.get('eligible_year'):
        ok, err = validate_year(data['eligible_year'])
        if not ok:
            return None, err
        if int(data['eligible_year']) != drive.eligible_year:
            changes['eligible_year'] = int(data['eligible_year'])

    if data.get('application_deadline'):
        try:
            deadline = datetime.fromisoformat(data['application_deadline']).replace(tzinfo=None)
        except (TypeError, ValueError):
            return None, 'Invalid deadline format'
        old = drive.application_deadline
        # the form works to the minute
        if not old or deadline.replace(second=0, microsecond=0) != old.replace(second=0, microsecond=0):
            if deadline < datetime.utcnow():
                return None, 'Deadline must be in the future'
            changes['application_deadline'] = deadline

    return changes, None


@company_bp.route('/api/company/drives/<int:id>', methods=['DELETE'])
@role_required('company')
def delete_drive(user, id):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get_or_404(id)
    if drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403
    if drive.applications.count() > 0:   # whatever its status: deleting would erase students' applications
        return jsonify({'error': 'Cannot delete drive with existing applications'}), 400

    db.session.delete(drive)
    db.session.commit()
    invalidate('stats', 'drives', company_cache_ns(company.id))
    return jsonify({'message': 'Drive deleted'}), 200


# application management — paginated
@company_bp.route('/api/company/drives/<int:id>/applications', methods=['GET'])
@role_required('company')
def drive_applications(user, id):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get_or_404(id)
    if drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 6, type=int)
    query = Application.query.filter_by(drive_id=id).order_by(Application.application_date.desc())
    return jsonify(paginated_response(query, page, per_page)), 200


@company_bp.route('/api/company/applications/<int:id>/status', methods=['PUT'])
@role_required('company')
def update_application_status(user, id):
    app = Application.query.get_or_404(id)
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get(app.drive_id)

    if not drive or drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json(silent=True) or {}
    new_status = str(data.get('status', '')).strip()
    if new_status not in ('applied', 'shortlisted', 'selected', 'rejected'):
        return jsonify({'error': 'Invalid status'}), 400
    remarks = clean_text(data.get('remarks', app.remarks))

    if new_status == app.status:   # pressing the same button again changes nothing
        app.remarks = remarks
        db.session.commit()
        return jsonify({'message': 'Application status unchanged', 'application': app.to_dict()}), 200

    current = app.status
    if new_status not in COMPANY_TRANSITIONS.get(current, ()):
        return jsonify({'error': f'An application that is {current} cannot be changed to {new_status}.'}), 409
    if not move_application(app, new_status, remarks=remarks):
        db.session.rollback()
        return jsonify({'error': 'This application was just changed. Reload and try again.'}), 409

    # Runs once: only the request that moved the row reaches this point.
    if new_status == 'selected':
        from models import PlacementHistory
        db.session.add(PlacementHistory(
            student_id=app.student_id,
            company_name=drive.company.company_name,
            job_title=drive.job_title,
            selection_date=datetime.utcnow(),
            salary=drive.salary,
            status='selected',
        ))

    notify(app.student.user_id, f'Your application for "{drive.drive_name}" has been updated to: {new_status}.')
    db.session.commit()
    invalidate('stats', company_cache_ns(company.id))
    return jsonify({'message': 'Application status updated', 'application': app.to_dict()}), 200


# schedule interview
@company_bp.route('/api/company/applications/<int:id>/schedule-interview', methods=['POST'])
@role_required('company')
@idempotent
def schedule_interview(user, id):
    app = Application.query.get_or_404(id)
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get(app.drive_id)

    if not drive or drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403

    if app.status not in OPEN_STATUSES:
        return jsonify({'error': f'Cannot schedule an interview for an application that is {app.status}.'}), 409

    data = request.get_json(silent=True) or {}
    interview_date = None
    if data.get('interview_date'):
        try:
            interview_date = datetime.fromisoformat(data['interview_date'])
        except ValueError:
            return jsonify({'error': 'Invalid date format'}), 400

    interview = Interview(
        application_id=app.id,
        interview_date=interview_date,
        mode=data.get('mode', 'Online'),
        venue=clean_text(data.get('venue', ''), 200),
        result='pending',
    )
    if not move_application(app, 'shortlisted', interview_type=data.get('mode', 'Online')):
        db.session.rollback()
        return jsonify({'error': 'This application was just changed. Reload and try again.'}), 409
    db.session.add(interview)

    notify(app.student.user_id, f'Interview scheduled for "{drive.drive_name}" on {interview_date.strftime("%Y-%m-%d %H:%M") if interview_date else "TBD"}. Mode: {data.get("mode", "Online")}.')
    db.session.commit()
    return jsonify({'message': 'Interview scheduled', 'interview': interview.to_dict()}), 201


# update interview result
@company_bp.route('/api/company/applications/<int:id>/interview-result', methods=['PUT'])
@role_required('company')
def update_interview_result(user, id):
    app = Application.query.get_or_404(id)
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get(app.drive_id)

    if not drive or drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403

    if app.status != 'shortlisted':
        return jsonify({'error': f'Cannot record an interview result for an application that is {app.status}.'}), 409

    # Get the most recent interview for this application
    interview = Interview.query.filter_by(application_id=app.id).order_by(Interview.id.desc()).first()
    if not interview:
        return jsonify({'error': 'No interview found for this application'}), 404

    data = request.get_json(silent=True)
    if not data or data.get('result') not in ('passed', 'failed'):
        return jsonify({'error': 'Result must be "passed" or "failed"'}), 400

    interview.result = data['result']

    # Notify student
    notify(app.student.user_id, f'Your interview for "{drive.drive_name}" result: {data["result"].upper()}.')
    db.session.commit()
    return jsonify({'message': 'Interview result updated', 'interview': interview.to_dict()}), 200


# resume of an applicant to one of this company's drives
@company_bp.route('/api/company/applications/<int:id>/resume', methods=['GET'])
@role_required('company')
def applicant_resume(user, id):
    app = Application.query.get_or_404(id)
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get(app.drive_id)

    if not company or not drive or drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403
    if company.approval_status != 'approved':
        return jsonify({'error': 'Company is not approved'}), 403
    if app.status == 'withdrawn':
        return jsonify({'error': 'The student withdrew this application'}), 403
    if not app.student or not app.student.resume_path:
        return jsonify({'error': 'This student has not uploaded a resume'}), 404

    log.info('resume_viewed', extra={'event': 'resume_viewed', 'company_id': company.id, 'application_id': app.id})
    try:
        return get_storage().send(app.student.resume_path, f'resume_application_{app.id}.pdf', 'application/pdf')
    except (FileNotFoundError, ValueError):
        return jsonify({'error': 'Resume file not found'}), 404


# drive interviews — paginated (manual list pagination)
@company_bp.route('/api/company/drives/<int:id>/interviews', methods=['GET'])
@role_required('company')
def drive_interviews(user, id):
    company = CompanyProfile.query.filter_by(user_id=user.id).first()
    drive = PlacementDrive.query.get_or_404(id)
    if drive.company_id != company.id:
        return jsonify({'error': 'Unauthorized'}), 403
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 6, type=int)
    apps = Application.query.filter_by(drive_id=id).all()
    result = []
    for app in apps:
        for interview in app.interviews.all():
            result.append({
                **interview.to_dict(),
                'student_name': app.student.full_name if app.student else None,
                'student_email': app.student.user.email if app.student and app.student.user else None,
                'drive_name': drive.drive_name,
            })
    # manual pagination on list
    total = len(result)
    start = (page - 1) * per_page
    end = start + per_page
    paged = result[start:end]
    return jsonify({
        'items': paged,
        'total': total,
        'pages': (total + per_page - 1) // per_page if total else 1,
        'page': page,
        'per_page': per_page,
        'has_next': end < total,
        'has_prev': start > 0
    }), 200

