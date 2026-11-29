"""Placement workflow rules shared by the routes and the reminder job."""
from models import db, Application, CompanyProfile, PlacementDrive, User

# current status -> statuses a company may move it to. Selected, rejected and withdrawn are final.
COMPANY_TRANSITIONS = {
    'applied': {'shortlisted', 'selected', 'rejected'},
    'shortlisted': {'selected', 'rejected'},
}
OPEN_STATUSES = ('applied', 'shortlisted')


def move_application(application, new_status, **fields):
    """Change the status only if nobody else changed it first. Returns False if they did.

    The WHERE clause makes this safe when the same button is pressed twice at once:
    exactly one request updates the row, so side effects happen once.
    """
    changed = (Application.query
               .filter_by(id=application.id, status=application.status)
               .update({'status': new_status, **fields}, synchronize_session=False))
    db.session.expire(application)
    return changed == 1


def company_is_open(company):
    """Approved by the admin, and its account is neither deactivated nor blacklisted."""
    return bool(company and company.approval_status == 'approved' and company.user
                and company.user.is_active and not company.user.is_blacklisted)


def drives_open_to_students():
    """Approved drives of companies that are still allowed to recruit."""
    return (PlacementDrive.query.filter(PlacementDrive.status == 'approved')
            .join(CompanyProfile, CompanyProfile.id == PlacementDrive.company_id)
            .join(User, User.id == CompanyProfile.user_id)
            .filter(CompanyProfile.approval_status == 'approved',
                    User.is_active.is_(True), User.is_blacklisted.is_(False)))
