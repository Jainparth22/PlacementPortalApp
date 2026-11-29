"""Placement workflow rules: status transitions, drive review, blacklisting, eligibility, resumes, ATS fallback."""
import io
import sys
import time
import types

import pytest

from conftest import bearer, login, make_drive, make_user
from models import db, Application, Notification, PlacementDrive, PlacementHistory


@pytest.fixture()
def flow(client, company, student, admin):
    drive = make_drive(company, min_cgpa=6.0)
    co = bearer(login(client, 'hr@acme.com'))
    stu = bearer(login(client, 'stu@example.com'))
    ad = bearer(login(client, 'admin@example.com'))
    return types.SimpleNamespace(client=client, drive=drive, company=company, co=co, stu=stu, ad=ad)


def apply(flow, drive=None, headers=None):
    return flow.client.post(f'/api/v1/student/apply/{(drive or flow.drive).id}', headers=headers or flow.stu, json={})


def application(flow):
    return apply(flow).get_json()['application']['id']


def set_status(flow, app_id, status):
    return flow.client.put(f'/api/v1/company/applications/{app_id}/status', headers=flow.co, json={'status': status})


def schedule(flow, app_id):
    return flow.client.post(f'/api/v1/company/applications/{app_id}/schedule-interview', headers=flow.co, json={})


def status_of(app_id):
    db.session.expire_all()
    return db.session.get(Application, app_id).status


def test_selecting_again_creates_one_history_row_and_one_notice(flow, student):
    app_id = application(flow)
    assert [set_status(flow, app_id, 'selected').status_code for _ in range(3)] == [200, 200, 200]
    assert PlacementHistory.query.count() == 1
    assert Notification.query.filter(Notification.user_id == student.id,
                                     Notification.message.like('%updated to: selected%')).count() == 1


@pytest.mark.parametrize('final, then', [('selected', 'rejected'), ('selected', 'applied'),
                                         ('rejected', 'selected'), ('rejected', 'shortlisted')])
def test_final_statuses_cannot_change(flow, final, then):
    app_id = application(flow)
    set_status(flow, app_id, final)
    assert set_status(flow, app_id, then).status_code == 409
    assert status_of(app_id) == final


def test_withdrawn_applications_are_closed_to_the_company(flow):
    app_id = application(flow)
    flow.client.put(f'/api/v1/student/applications/{app_id}/withdraw', headers=flow.stu)
    assert set_status(flow, app_id, 'selected').status_code == 409
    assert schedule(flow, app_id).status_code == 409
    assert status_of(app_id) == 'withdrawn'


def test_interview_only_while_the_application_is_open(flow):
    app_id = application(flow)
    assert schedule(flow, app_id).status_code == 201 and status_of(app_id) == 'shortlisted'
    set_status(flow, app_id, 'rejected')
    assert schedule(flow, app_id).status_code == 409
    result = flow.client.put(f'/api/v1/company/applications/{app_id}/interview-result', headers=flow.co,
                             json={'result': 'passed'})
    assert result.status_code == 409 and status_of(app_id) == 'rejected'


def test_stale_status_change_is_refused(flow):
    """What a second simultaneous request sees: the row is no longer in the status it read."""
    from workflow import move_application
    app_id = application(flow)
    stale = db.session.get(Application, app_id)
    assert stale.status == 'applied'
    Application.query.filter_by(id=app_id).update({'status': 'rejected'}, synchronize_session=False)
    assert move_application(stale, 'selected') is False


def edit(flow, **changes):
    return flow.client.put(f'/api/v1/company/drives/{flow.drive.id}', headers=flow.co, json=changes)


def test_changing_an_approved_drive_sends_it_back_for_review(flow):
    response = edit(flow, salary='3 LPA')
    assert response.status_code == 200 and response.get_json()['needs_review']
    assert response.get_json()['drive']['status'] == 'pending'
    assert flow.client.get('/api/v1/student/drives', headers=flow.stu).get_json()['total'] == 0
    assert apply(flow).status_code == 400
    flow.client.put(f'/api/v1/admin/drives/{flow.drive.id}/approve', headers=flow.ad, json={})
    assert apply(flow).status_code == 201


def test_saving_the_form_unchanged_keeps_approval_even_after_the_deadline(flow):
    drive = db.session.get(PlacementDrive, flow.drive.id)
    drive.application_deadline = drive.application_deadline.replace(year=2020)
    db.session.commit()
    form = {'drive_name': drive.drive_name, 'job_title': drive.job_title, 'min_cgpa': 6.0,
            'application_deadline': drive.application_deadline.isoformat()[:16],
            'eligibility_branch': drive.eligibility_branch}
    response = edit(flow, **form)
    assert response.status_code == 200 and not response.get_json()['needs_review']


@pytest.mark.parametrize('changes', [{'min_cgpa': 'abc'}, {'min_cgpa': 42}, {'eligible_year': 'soon'},
                                     {'application_deadline': '2001-01-01T00:00'}, {'application_deadline': 'x'}])
def test_bad_edits_are_rejected_without_changing_the_drive(flow, changes):
    assert edit(flow, **changes).status_code == 400
    db.session.expire_all()
    assert db.session.get(PlacementDrive, flow.drive.id).status == 'approved'


def test_a_drive_with_applications_cannot_be_deleted_while_under_review(flow):
    application(flow)
    edit(flow, salary='3 LPA')
    assert flow.client.delete(f'/api/v1/company/drives/{flow.drive.id}', headers=flow.co).status_code == 400
    assert Application.query.count() == 1


@pytest.mark.parametrize('action', ['blacklist', 'reject'])
def test_drives_of_a_barred_company_disappear_and_refuse_applications(flow, action):
    assert flow.client.get('/api/v1/student/drives', headers=flow.stu).get_json()['total'] == 1   # now cached
    flow.client.put(f'/api/v1/admin/companies/{flow.company.id}/{action}', headers=flow.ad, json={})
    assert flow.client.get('/api/v1/student/drives', headers=flow.stu).get_json()['total'] == 0
    assert apply(flow).status_code == 400


def test_no_reminders_for_a_blacklisted_company(flow):
    from tasks import send_daily_reminders
    flow.client.put(f'/api/v1/admin/companies/{flow.company.id}/blacklist', headers=flow.ad, json={})
    drive = db.session.get(PlacementDrive, flow.drive.id)
    from datetime import datetime, timedelta
    drive.application_deadline = datetime.utcnow() + timedelta(days=1)
    db.session.commit()
    assert send_daily_reminders.run()['reminders_sent'] == 0


@pytest.mark.parametrize('profile, drive_rule', [
    ({'graduation_year': None}, {'eligible_year': 2027}),
    ({'department': ''}, {'eligibility_branch': 'Mechanical'}),
])
def test_missing_profile_details_do_not_pass_a_restriction(client, company, admin, profile, drive_rule):
    make_user('student', 'blank@example.com', **profile)
    drive = make_drive(company, **drive_rule)
    headers = bearer(login(client, 'blank@example.com'))
    response = client.post(f'/api/v1/student/apply/{drive.id}', headers=headers, json={})
    assert response.status_code == 400 and 'profile' in response.get_json()['error']


PDF = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF'


def test_resume_is_visible_only_to_the_company_that_received_the_application(flow):
    flow.client.post('/api/v1/students/upload-resume', headers=flow.stu,
                     data={'resume': (io.BytesIO(PDF), 'cv.pdf')}, content_type='multipart/form-data')
    app_id = application(flow)
    url = f'/api/v1/company/applications/{app_id}/resume'

    mine = flow.client.get(url, headers=flow.co)
    assert mine.status_code == 200 and mine.data == PDF and 'attachment' in mine.headers['Content-Disposition']

    make_user('company', 'other@corp.com', company_name='Other')
    assert flow.client.get(url, headers=bearer(login(flow.client, 'other@corp.com'))).status_code == 403
    assert flow.client.get(url, headers=flow.stu).status_code == 403
    assert flow.client.get(url).status_code == 401

    flow.client.put(f'/api/v1/student/applications/{app_id}/withdraw', headers=flow.stu)
    assert flow.client.get(url, headers=flow.co).status_code == 403


def test_applicant_without_a_resume(flow):
    app_id = application(flow)
    assert flow.client.get(f'/api/v1/company/applications/{app_id}/resume', headers=flow.co).status_code == 404


def ats(flow, monkeypatch, client_class):
    monkeypatch.setitem(sys.modules, 'gradio_client', types.SimpleNamespace(Client=client_class))
    return flow.client.post('/api/v1/student/ats-check', headers=flow.stu, json={'drive_id': flow.drive.id})


def test_ats_failure_says_nothing_was_scored_and_leaks_nothing(flow, monkeypatch):
    class Down:
        def __init__(self, *a, **k):
            raise RuntimeError('secret host 10.0.0.5')

    body = ats(flow, monkeypatch, Down).get_json()
    assert body['fallback'] and 'not scored' in body['result']
    assert '10.0.0.5' not in str(body) and 'matches' not in body['result']


def test_ats_gives_up_after_the_time_limit(flow, app, monkeypatch):
    class Slow:
        def __init__(self, *a, **k):
            time.sleep(2)

    monkeypatch.setitem(app.config, 'ATS_TIMEOUT_SECONDS', 0.2)
    started = time.time()
    assert ats(flow, monkeypatch, Slow).get_json()['fallback'] and time.time() - started < 1.5


def test_ats_works_with_the_newer_service_and_sends_only_the_job_text(flow, monkeypatch):
    seen = []

    class Newer:
        def __init__(self, *a, **k):
            pass

        def predict(self, resume, job, api_name):
            if api_name != '/analyze':
                raise ValueError('no such endpoint')
            seen.append(job)
            return ('REPORT', {'scores': {}})

    assert ats(flow, monkeypatch, Newer).get_json()['result'] == 'REPORT'
    assert 'CGPA' not in seen[0] and 'Branch' not in seen[0]
