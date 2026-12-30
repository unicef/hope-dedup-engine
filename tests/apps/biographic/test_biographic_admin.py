import pytest
from constance.test import override_config
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import ERROR, SUCCESS, WARNING, get_messages
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from django.urls import reverse
from testutils.factories.biographic import (
    BiographicFindingFactory,
    BiographicGroupFactory,
    BiographicJobFactory,
    BiographicRecordFactory,
    BiographicSetFactory,
)
from testutils.factories.user import SuperUserFactory

from hope_dedup_engine.apps.api.utils.notification import FAILED_TO_NOTIFY
from hope_dedup_engine.apps.biographic.admin import (
    MARKED_FAILED_ERROR,
    STATE_CHANGED_INDEX_UNCHANGED,
    BiographicFindingAdmin,
    BiographicGroupAdmin,
    BiographicRecordAdmin,
    BiographicSetAdmin,
)
from hope_dedup_engine.apps.biographic.const import REBUILD_INDEX_TASK, UPDATE_STATUS_TASK
from hope_dedup_engine.apps.biographic.exceptions import GroupDeletedError
from hope_dedup_engine.apps.biographic.forms import STATE_CHANGE_WHILE_LOCKED
from hope_dedup_engine.apps.biographic.models import (
    BiographicFinding,
    BiographicGroup,
    BiographicJob,
    BiographicRecord,
    BiographicSet,
)
from hope_dedup_engine.apps.biographic.services import lifecycle
from hope_dedup_engine.apps.biographic.services.lifecycle import LOCK_HELD, NO_RECORDS
from hope_dedup_engine.apps.biographic.services.status import REBUILD_STATUS

pytestmark = pytest.mark.django_db

State = BiographicSet.State


@pytest.fixture
def app(django_app_factory, mocked_responses):
    django_app = django_app_factory(csrf_checks=False)
    django_app.set_user(SuperUserFactory(username="superuser"))
    return django_app


def confirm(app, url: str):
    return app.get(url).forms[1].submit().follow()


def confirm_messages(admin_client, url: str) -> list[tuple[str, int]]:
    """Confirm and return what the admin told the user, as (text, level)."""
    response = admin_client.post(url)
    return [(m.message, m.level) for m in get_messages(response.wsgi_request)]


def button_url(name: str, dataset: BiographicSet) -> str:
    return reverse(f"admin:biographic_biographicset_{name}", args=[dataset.pk])


def test_unlock_processing_releases_the_programs_lock(app):
    dataset = BiographicSetFactory(group=BiographicGroupFactory(processing_locked=True), state=State.DEDUPLICATED)

    confirm(app, button_url("release_processing_lock", dataset))

    dataset.group.refresh_from_db()
    assert dataset.group.processing_locked is False


@pytest.mark.parametrize("state", [State.INDEXING, State.INDEXED, State.DEDUPLICATING])
def test_a_stuck_set_can_be_marked_failed_and_then_retried(app, state):
    dataset = BiographicSetFactory(group=BiographicGroupFactory(processing_locked=True), state=state)

    confirm(app, button_url("mark_failed", dataset))

    dataset.refresh_from_db()
    assert dataset.state == State.FAILED
    assert dataset.error == MARKED_FAILED_ERROR
    assert dataset.group.processing_locked is False
    assert State.INDEXING in BiographicSet.VALID_TRANSITIONS[dataset.state]


def group_button_url(name: str, group) -> str:
    return reverse(f"admin:biographic_biographicgroup_{name}", args=[group.pk])


@pytest.mark.parametrize("state", BiographicSet.PROCESSABLE_STATES)
def test_index_records_indexes_without_searching(app, queued_jobs, state):
    dataset = BiographicSetFactory(state=state)
    BiographicRecordFactory(dataset=dataset)

    confirm(app, button_url("index_records", dataset))

    dataset.refresh_from_db()
    assert dataset.state == State.INDEXING
    (job,) = dataset.jobs.all()
    assert job.mode == BiographicJob.Mode.INDEX
    queued_jobs.assert_called_once_with(job)


def test_index_records_reports_why_it_cannot_start(admin_client, queued_jobs):
    dataset = BiographicSetFactory()

    assert confirm_messages(admin_client, button_url("index_records", dataset)) == [(NO_RECORDS, ERROR)]
    queued_jobs.assert_not_called()


@pytest.mark.parametrize("state", [State.INDEXED, State.DEDUPLICATED])
def test_find_duplicates_searches_an_indexed_set(app, queued_jobs, state):
    dataset = BiographicSetFactory(state=state)

    confirm(app, button_url("find_duplicates", dataset))

    dataset.refresh_from_db()
    assert dataset.state == State.DEDUPLICATING
    (job,) = dataset.jobs.all()
    assert job.mode == BiographicJob.Mode.SEARCH
    queued_jobs.assert_called_once_with(job)


def test_find_duplicates_reports_why_it_cannot_start(admin_client, queued_jobs):
    dataset = BiographicSetFactory(state=State.INDEXED, group__processing_locked=True)

    assert confirm_messages(admin_client, button_url("find_duplicates", dataset)) == [(LOCK_HELD, ERROR)]
    queued_jobs.assert_not_called()


@pytest.mark.parametrize(
    ("button", "states"),
    [
        ("index_records", BiographicSet.PROCESSABLE_STATES),
        ("find_duplicates", lifecycle.SEARCHABLE_STATES),
        ("rebuild_index", REBUILD_STATUS),
    ],
)
def test_set_buttons_show_only_in_the_states_they_work_for(app, button, states):
    url = f"/{button}/"
    for state in State:
        dataset = BiographicSetFactory(group__processing_locked=False, state=state)
        page = app.get(reverse("admin:biographic_biographicset_change", args=[dataset.pk]))
        assert (url in page.text) == (state in states), state


@pytest.mark.parametrize("button", ["index_records", "find_duplicates", "rebuild_index"])
def test_set_buttons_that_run_tasks_are_hidden_in_a_deleted_program(app, button):
    for state in State:
        dataset = BiographicSetFactory(group__deleted=True, state=state)
        page = app.get(reverse("admin:biographic_biographicset_change", args=[dataset.pk]))
        assert f"/{button}/" not in page.text, state


@pytest.mark.parametrize(
    ("button", "state"),
    [("index_records", State.PENDING), ("find_duplicates", State.INDEXED), ("rebuild_index", State.APPROVED)],
)
def test_set_buttons_refuse_a_deleted_program(admin_client, queued_jobs, queued_tasks, button, state):
    dataset = BiographicSetFactory(group__deleted=True, state=state)
    BiographicRecordFactory(dataset=dataset)

    assert confirm_messages(admin_client, button_url(button, dataset)) == [(GroupDeletedError.message, ERROR)]
    queued_jobs.assert_not_called()
    queued_tasks.assert_not_called()


def test_a_set_can_rebuild_its_own_documents(app, queued_tasks):
    dataset = BiographicSetFactory(state=State.APPROVED)

    confirm(app, button_url("rebuild_index", dataset))

    queued_tasks.assert_called_once_with(REBUILD_INDEX_TASK, args=[dataset.group_id, str(dataset.pk)], kwargs={})
    dataset.group.refresh_from_db()
    assert dataset.group.processing_locked


def test_a_group_can_rebuild_its_index(app, queued_tasks):
    group = BiographicGroupFactory()

    confirm(app, group_button_url("rebuild_index", group))

    queued_tasks.assert_called_once_with(REBUILD_INDEX_TASK, args=[group.pk, None], kwargs={})
    group.refresh_from_db()
    assert group.processing_locked


def test_a_deleted_group_hides_and_refuses_a_rebuild(app, admin_client, queued_tasks):
    group = BiographicGroupFactory(deleted=True)

    page = app.get(reverse("admin:biographic_biographicgroup_change", args=[group.pk]))
    assert "/rebuild_index/" not in page.text
    assert confirm_messages(admin_client, group_button_url("rebuild_index", group)) == [
        (GroupDeletedError.message, ERROR)
    ]
    queued_tasks.assert_not_called()


def test_a_locked_group_cannot_start_a_rebuild(admin_client, queued_tasks):
    group = BiographicGroupFactory(processing_locked=True)

    assert confirm_messages(admin_client, group_button_url("rebuild_index", group)) == [(LOCK_HELD, ERROR)]
    queued_tasks.assert_not_called()


def test_group_soft_delete_preserves_its_sets(app):
    group = BiographicGroupFactory()
    dataset = BiographicSetFactory(group=group)

    confirm(app, group_button_url("soft_delete", group))

    group.refresh_from_db()
    assert group.deleted
    assert BiographicSet.objects.filter(pk=dataset.pk).exists()
    page = app.get(reverse("admin:biographic_biographicgroup_change", args=[group.pk]))
    assert "/soft_delete/" not in page.text


def test_group_soft_delete_refuses_a_processing_lock(admin_client):
    group = BiographicGroupFactory(processing_locked=True)

    assert [level for _, level in confirm_messages(admin_client, group_button_url("soft_delete", group))] == [ERROR]
    group.refresh_from_db()
    assert not group.deleted


def test_group_admin_edits_the_programs_thresholds(app):
    group = BiographicGroupFactory(settings={"duplicate_score": 6.0, "max_hits": 100})
    page = app.get(reverse("admin:biographic_biographicgroup_change", args=[group.pk]))
    form = page.forms[1]
    assert form["duplicate_score"].value == "6.0"
    assert "business_area" not in form.fields

    form["duplicate_score"] = "8.5"
    form["max_hits"] = "40"
    form.submit().follow()

    group.refresh_from_db()
    assert group.settings == {"duplicate_score": 8.5, "max_hits": 40}


def test_group_admin_settings_save_preserves_concurrent_rebuild_state(rf: RequestFactory) -> None:
    group: BiographicGroup = BiographicGroupFactory(settings={"duplicate_score": 6.0, "max_hits": 100})
    model_admin = BiographicGroupAdmin(BiographicGroup, AdminSite())
    request = rf.post("/")
    form_class = model_admin.get_form(request, group, change=True)
    form = form_class(data={"duplicate_score": 8.5, "max_hits": 40}, instance=group)
    assert form.is_valid()
    stale_group = model_admin.save_form(request, form, change=True)
    BiographicGroup.objects.filter(pk=group.pk).update(index_rebuild_required=True, processing_locked=True)

    model_admin.save_model(request, stale_group, form, change=True)

    group.refresh_from_db()
    assert group.settings == {"duplicate_score": 8.5, "max_hits": 40}
    assert group.index_rebuild_required
    assert group.processing_locked


def test_deleted_group_settings_are_visible_but_not_editable(app, admin_client):
    group = BiographicGroupFactory(deleted=True, settings={"duplicate_score": 6.0, "max_hits": 40})
    url = reverse("admin:biographic_biographicgroup_change", args=[group.pk])

    page = app.get(url)
    assert "Duplicate score" in page.text
    assert "6.0" in page.text
    assert "Max hits" in page.text
    assert "40" in page.text
    assert 'name="duplicate_score"' not in page.text
    assert 'name="max_hits"' not in page.text

    assert admin_client.post(url, {"duplicate_score": 8.5, "max_hits": 50, "_save": "Save"}).status_code == 403
    group.refresh_from_db()
    assert group.settings == {"duplicate_score": 6.0, "max_hits": 40}


@override_config(DEFAULT_BIOGRAPHIC_MAX_HITS=25)
def test_deleted_group_settings_show_fallback_defaults(app):
    group = BiographicGroupFactory(deleted=True, settings={"duplicate_score": 6.0})
    page = app.get(reverse("admin:biographic_biographicgroup_change", args=[group.pk]))
    assert "Max hits" in page.text
    assert "25" in page.text


def test_admin_save_rejects_a_group_deleted_after_the_form_was_loaded(rf: RequestFactory):
    group = BiographicGroupFactory(settings={"duplicate_score": 6.0, "max_hits": 100})
    model_admin = BiographicGroupAdmin(BiographicGroup, AdminSite())
    request = rf.post("/")
    form = model_admin.get_form(request, group, change=True)(
        data={"duplicate_score": 8.5, "max_hits": 40}, instance=group
    )
    assert form.is_valid()
    stale_group = model_admin.save_form(request, form, change=True)
    BiographicGroup.objects.filter(pk=group.pk).update(deleted=True)

    with pytest.raises(PermissionDenied):
        model_admin.save_model(request, stale_group, form, change=True)

    group.refresh_from_db()
    assert group.settings == {"duplicate_score": 6.0, "max_hits": 100}


@pytest.mark.parametrize(
    ("admin_class", "model"),
    [
        (BiographicGroupAdmin, BiographicGroup),
        (BiographicSetAdmin, BiographicSet),
        (BiographicRecordAdmin, BiographicRecord),
        (BiographicFindingAdmin, BiographicFinding),
    ],
)
def test_biographic_admin_disables_hard_delete(rf: RequestFactory, admin_class, model):
    assert not admin_class(model, AdminSite()).has_delete_permission(rf.get("/"))


def test_set_admin_renders_the_run_log(app):
    dataset = BiographicSetFactory(
        state=State.DEDUPLICATED,
        log=[{"timestamp": "2026-10-13T10:00:00+00:00", "action": "deduplicate", "state": "Deduplicated"}],
    )
    page = app.get(reverse("admin:biographic_biographicset_change", args=[dataset.pk]))
    assert "deduplicate" in page.text


@pytest.mark.parametrize(
    ("dataset_kwargs", "message", "level"),
    [
        ({"notification_url": "https://hope.example.org/cb/", "notify": False}, "Notification sent.", SUCCESS),
        ({"notification_url": None}, "No notification URL configured.", WARNING),
    ],
)
def test_send_notification_button_forces_a_ping(admin_client, mocked_responses, dataset_kwargs, message, level):
    dataset = BiographicSetFactory(state=State.DEDUPLICATED, **dataset_kwargs)
    if dataset.notification_url:
        mocked_responses.add(mocked_responses.GET, dataset.notification_url, status=200)

    response = admin_client.get(button_url("send_notification", dataset))

    (sent,) = get_messages(response.wsgi_request)
    assert (sent.message, sent.level) == (message, level)
    assert len(mocked_responses.calls) == (1 if dataset.notification_url else 0)


def test_send_notification_button_reports_a_failed_ping(admin_client, mocked_responses):
    dataset = BiographicSetFactory(state=State.DEDUPLICATED, notification_url="https://hope.example.org/cb/")
    mocked_responses.add(mocked_responses.GET, dataset.notification_url, status=404)

    response = admin_client.get(button_url("send_notification", dataset))

    (sent,) = get_messages(response.wsgi_request)
    assert sent.level == ERROR
    assert sent.message.startswith(FAILED_TO_NOTIFY.format(error=""))
    assert len(mocked_responses.calls) == 1


def test_send_notification_button_ignores_an_unknown_result(admin_client, mocker):
    """A result that is neither a success, a warning nor an error does not report anything."""
    mocker.patch("hope_dedup_engine.apps.biographic.admin.send_notification", return_value="unexpected")
    dataset = BiographicSetFactory(state=State.DEDUPLICATED)

    response = admin_client.get(button_url("send_notification", dataset))

    assert len(get_messages(response.wsgi_request)) == 0


def test_job_admin_lists_the_jobs(app):
    job = BiographicJobFactory()
    page = app.get(reverse("admin:biographic_biographicjob_changelist"))
    assert str(job.dataset_id) in page.text
    assert app.get(reverse("admin:biographic_biographicjob_change", args=[job.pk])).status_code == 200


def test_job_admin_does_not_offer_to_queue_a_job(app):
    """Queueing skips `start_processing`: no state check, no lock, a decided set re-indexed as pending."""
    job = BiographicJobFactory(dataset__state=State.APPROVED)

    page = app.get(reverse("admin:biographic_biographicjob_change", args=[job.pk]))
    assert "celery_queue" not in page.text
    app.get(reverse("admin:biographic_biographicjob_celery_queue", args=[job.pk]), status=403)


def test_record_admin_renders_the_payload(app):
    record = BiographicRecordFactory(payload={"full_name": "Maria Gonzalez"})
    page = app.get(reverse("admin:biographic_biographicrecord_change", args=[record.pk]))
    assert "Maria Gonzalez" in page.text


def test_record_admin_searches_by_name(app):
    BiographicRecordFactory(payload={"full_name": "Maria Gonzalez"}, full_name="Maria Gonzalez")
    BiographicRecordFactory(payload={"full_name": "Ahmad Shah"}, full_name="Ahmad Shah")
    page = app.get(reverse("admin:biographic_biographicrecord_changelist"), {"q": "Gonzalez"})
    assert "Maria Gonzalez" in page.text
    assert "Ahmad Shah" not in page.text


@pytest.fixture
def two_programs():
    """Two programs with two sets each, one record and one finding per set."""
    sets = {}
    for program in ("alpha", "beta"):
        group = BiographicGroupFactory(program_code=program)
        for n in (1, 2):
            dataset = BiographicSetFactory(group=group)
            record = BiographicRecordFactory(dataset=dataset, reference_pk=f"{program}-{n}")
            BiographicFindingFactory(record=record, matched_reference_pk=f"{program}-match-{n}")
            sets[f"{program}-{n}"] = dataset
    return sets


def listed(page, two_programs) -> set[str]:
    """Which records are on the page. Both changelists show the record's reference_pk."""
    return {key for key in two_programs if f">{key}<" in page.text}


@pytest.mark.parametrize("model", ["biographicrecord", "biographicfinding"])
def test_records_and_findings_filter_by_group_and_set(app, two_programs, model):
    url = reverse(f"admin:biographic_{model}_changelist")
    alpha_1 = two_programs["alpha-1"]

    by_group = app.get(url, {"dataset__group__exact": alpha_1.group_id})
    by_set = app.get(url, {"dataset__group__exact": alpha_1.group_id, "dataset__exact": alpha_1.pk})

    assert listed(by_group, two_programs) == {"alpha-1", "alpha-2"}
    assert listed(by_set, two_programs) == {"alpha-1"}


def test_sets_filter_by_group(app, two_programs):
    alpha = two_programs["alpha-1"].group
    page = app.get(reverse("admin:biographic_biographicset_changelist"), {"group__exact": alpha.pk})
    shown = {key for key, dataset in two_programs.items() if f"/biographicset/{dataset.pk}/change/" in page.text}
    assert shown == {"alpha-1", "alpha-2"}


@pytest.mark.parametrize("term", ["Amina", "Yusuf", "Amina Yusuf"])
def test_record_and_finding_admins_search_given_family_and_full_name(app, term):
    record = BiographicRecordFactory(
        reference_pk="cw-amina",
        payload={"given_name": "Amina", "family_name": "Yusuf"},
        full_name="Amina Yusuf" if " " in term else "",
    )
    BiographicFindingFactory(record=record, matched_reference_pk="old-amina")
    other = BiographicRecordFactory(reference_pk="cw-other", payload={"given_name": "Omar", "family_name": "Shah"})
    BiographicFindingFactory(record=other, matched_reference_pk="old-other")

    records = app.get(reverse("admin:biographic_biographicrecord_changelist"), {"q": term})
    findings = app.get(reverse("admin:biographic_biographicfinding_changelist"), {"q": term})

    assert "cw-amina" in records.text
    assert "cw-other" not in records.text
    assert "old-amina" in findings.text
    assert "old-other" not in findings.text


def test_finding_admin_searches_the_matched_full_name(app):
    for matched_pk, matched_name in (("old-maria", "Maria Gonzalez"), ("old-ahmad", "Ahmad Shah")):
        BiographicFindingFactory(
            record__payload={"given_name": "Omar", "family_name": "Khan"},
            matched_reference_pk=matched_pk,
            matched_full_name=matched_name,
        )
    page = app.get(reverse("admin:biographic_biographicfinding_changelist"), {"q": "Gonzalez"})
    assert "old-maria" in page.text
    assert "old-ahmad" not in page.text


def test_group_admin_lists_its_sets(app, two_programs):
    alpha = two_programs["alpha-1"].group
    page = app.get(reverse("admin:biographic_biographicgroup_change", args=[alpha.pk]))
    for key, dataset in two_programs.items():
        link = reverse("admin:biographic_biographicset_change", args=[dataset.pk])
        assert (link in page.text) == key.startswith("alpha")


@pytest.mark.parametrize("target", ["records", "findings"])
def test_group_buttons_open_the_groups_records_and_findings(app, two_programs, target):
    alpha = two_programs["alpha-1"].group
    page = app.get(reverse(f"admin:biographic_biographicgroup_{target}", args=[alpha.pk])).follow()
    assert f"dataset__group__exact={alpha.pk}" in page.request.url
    assert listed(page, two_programs) == {"alpha-1", "alpha-2"}


@pytest.mark.parametrize("target", ["records", "findings"])
def test_set_buttons_open_the_sets_records_and_findings(app, two_programs, target):
    dataset = two_programs["alpha-1"]
    page = app.get(button_url(target, dataset)).follow()
    assert f"dataset__exact={dataset.pk}" in page.request.url
    assert listed(page, two_programs) == {"alpha-1"}


def change_url(dataset: BiographicSet) -> str:
    return reverse("admin:biographic_biographicset_change", args=[dataset.pk])


def submit_state(app, dataset: BiographicSet, state: str):
    form = app.get(change_url(dataset)).forms["biographicset_form"]
    form["state"] = state
    return form.submit()


@pytest.fixture
def program_kwargs() -> dict:
    """Overridden by `parametrize` to lock or delete the program."""
    return {}


@pytest.fixture
def program(program_kwargs) -> BiographicGroup:
    return BiographicGroupFactory(**program_kwargs)


@pytest.fixture
def dataset_state() -> str:
    """Overridden by `parametrize` for the state the set starts in."""
    return State.APPROVED


@pytest.fixture
def dataset(program, dataset_state) -> BiographicSet:
    return BiographicSetFactory(group=program, state=dataset_state, error="old error")


@pytest.fixture
def active_dataset(program) -> BiographicSet:
    return BiographicSetFactory(group=program, state=State.DEDUPLICATED)


@pytest.mark.parametrize(
    ("dataset_state", "target"),
    [
        (State.APPROVED, State.REJECTED),
        (State.DEDUPLICATED, State.APPROVED),
        (State.FAILED, State.CANCELED),
    ],
)
def test_admin_state_change_to_a_decision_reaches_the_index(app, queued_tasks, dataset, dataset_state, target):
    submit_state(app, dataset, target).follow()

    dataset.refresh_from_db()
    assert (dataset.state, dataset.error, dataset.search_sync_pending) == (target, None, True)
    assert dataset.log[-1] | {"timestamp": None} == {
        "timestamp": None,
        "action": "admin state change",
        "state": State(target).label,
        "from": State(dataset_state).label,
        "by": "superuser",
    }
    queued_tasks.assert_called_once_with(UPDATE_STATUS_TASK, args=[str(dataset.pk)], kwargs={})


def test_admin_state_change_to_another_state_warns_the_index_is_unchanged(admin_client, queued_tasks, dataset):
    response = admin_client.post(change_url(dataset), {"state": State.DEDUPLICATED})

    dataset.refresh_from_db()
    assert (dataset.state, dataset.search_sync_pending) == (State.DEDUPLICATED, False)
    told = [(m.message, m.level) for m in get_messages(response.wsgi_request)]
    assert (STATE_CHANGED_INDEX_UNCHANGED, WARNING) in told
    queued_tasks.assert_not_called()


@pytest.mark.parametrize("dataset_state", [State.REJECTED])
def test_admin_state_change_refuses_a_second_active_set(app, active_dataset, dataset):
    page = submit_state(app, dataset, State.DEDUPLICATED)

    assert page.status_code == 200
    assert str(active_dataset.pk) in page.text
    dataset.refresh_from_db()
    assert dataset.state == State.REJECTED


@pytest.mark.parametrize(("program_kwargs", "dataset_state"), [({"processing_locked": True}, State.FAILED)])
def test_admin_state_change_refuses_while_a_task_runs(app, dataset):
    page = submit_state(app, dataset, State.CANCELED)

    assert STATE_CHANGE_WHILE_LOCKED in page.text
    dataset.refresh_from_db()
    assert dataset.state == State.FAILED


def test_admin_save_without_a_state_change_writes_nothing(app, queued_tasks, dataset):
    submit_state(app, dataset, dataset.state).follow()

    dataset.refresh_from_db()
    assert dataset.log == []
    queued_tasks.assert_not_called()


@pytest.mark.parametrize("program_kwargs", [{"deleted": True}])
def test_a_deleted_programs_set_state_is_not_editable(app, dataset):
    form = app.get(change_url(dataset)).forms["biographicset_form"]

    assert "state" not in form.fields
