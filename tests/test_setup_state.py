"""Who gets the first-run wizard, and who gets the login page."""
import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.utils import timezone

from photonix.accounts.models import SETUP_FLAGS, User
from photonix.photos.models import Library, LibraryUser
from .conftest import ApiClient
from .factories import LibraryFactory, UserFactory
from .utils import get_graphql_content

PASSWORD = 'violet-harbour-lantern'
ENVIRONMENT = '{ environment { firstRun form userId libraryId libraryPathId } }'
NO_WIZARD = {'firstRun': False, 'form': None, 'userId': None, 'libraryId': None, 'libraryPathId': None}
NEW_INSTALL = {**NO_WIZARD, 'firstRun': True, 'form': 'has_set_personal_info'}
CREATE_USER = """
    mutation Signup($username: String!, $password: String!) {
        createUser(username: $username, password: $password, password1: $password) { ok userId }
    }
"""


def unfinished_user(**kwargs):
    """An account with the flags the old create_user command left it."""
    return UserFactory(**dict.fromkeys(SETUP_FLAGS, False), **kwargs)


def anonymous():
    return ApiClient(user=AnonymousUser())


def environment(client=None):
    return get_graphql_content((client or anonymous()).post_graphql(ENVIRONMENT))['data']['environment']


def sign_in(username, password=PASSWORD):
    content = get_graphql_content(anonymous().post_graphql("""
        mutation Login($username: String!, $password: String!) {
            tokenAuth(username: $username, password: $password) { token }
        }
    """, {'username': username, 'password': password}))
    return content['data']['tokenAuth']['token']


def flags(user):
    user.refresh_from_db()
    return [getattr(user, flag) for flag in SETUP_FLAGS]


def signup(username='admin'):
    """A browser that has done the first wizard step."""
    client = anonymous()
    get_graphql_content(client.post_graphql(CREATE_USER, {'username': username, 'password': PASSWORD}))
    return client, User.objects.get(username=username)


def create_library(client, user):
    content = get_graphql_content(client.post_graphql("""
        mutation Create($userId: ID) {
            createLibrary(input: {name: "Photos", backendType: "Lo", path: "/data/photos", userId: $userId}) {
                ok libraryId
            }
        }
    """, {'userId': str(user.pk)}))
    return content['data']['createLibrary']['libraryId']


def run_env_admin(monkeypatch, username='admin', password=PASSWORD):
    monkeypatch.setenv('ADMIN_USERNAME', username)
    monkeypatch.setenv('ADMIN_PASSWORD', password)
    call_command('create_admin_from_env')


def run_create_user(monkeypatch, username):
    module = 'photonix.photos.management.commands.create_user'
    monkeypatch.setattr(f'{module}.Command.show_libraries_list', lambda self, user: None)
    call_command('create_user', username=username, password=PASSWORD)
    return User.objects.get(username=username)


def stuck_admin(**kwargs):
    """What older versions of create_admin_from_env left behind."""
    fields = {'username': 'admin', 'is_staff': True, 'has_set_personal_info': True, **kwargs}
    user = User(**fields)
    user.set_password(PASSWORD)
    user.save()
    return user


class TestEnvAdmin:
    def test_fresh_install_goes_to_login_and_signup_is_closed(self, db, monkeypatch):
        assert environment() == NEW_INSTALL
        run_env_admin(monkeypatch)
        assert all(flags(User.objects.get()))
        assert environment() == NO_WIZARD
        assert sign_in('admin')
        response = anonymous().post_graphql(CREATE_USER, {'username': 'stranger', 'password': PASSWORD})
        assert b'first-run setup' in response.content
        assert User.objects.count() == 1

    @pytest.mark.parametrize('password', [PASSWORD, 'short'])
    def test_stuck_admin_is_finished_and_keeps_password(self, db, monkeypatch, password):
        user = stuck_admin()
        before = User.objects.values().get()
        run_env_admin(monkeypatch, password=password)
        assert all(flags(user))
        after = User.objects.values().get()
        assert {key for key in after if after[key] != before[key]} == set(SETUP_FLAGS[1:])

    @pytest.mark.parametrize('fields', [
        {'is_staff': False}, {'is_active': False}, {'has_set_personal_info': False},
        {'last_login': timezone.now()}])
    def test_other_accounts_are_left_alone(self, db, monkeypatch, fields):
        user = stuck_admin(**fields)
        before = flags(user)
        run_env_admin(monkeypatch)
        assert flags(user) == before

    def test_unusable_password_is_left_alone(self, db, monkeypatch):
        user = stuck_admin()
        user.set_unusable_password()
        user.save()
        run_env_admin(monkeypatch)
        assert flags(user) == [True, False, False, False]

    def test_install_with_a_library_is_left_alone(self, db, monkeypatch):
        user = stuck_admin()
        LibraryFactory()
        run_env_admin(monkeypatch)
        assert flags(user) == [True, False, False, False]

    def test_browser_setup_with_the_same_username_is_left_alone(self, db, monkeypatch):
        client, user = signup('admin')
        run_env_admin(monkeypatch)
        assert flags(user) == [True, False, False, False]
        assert environment(client)['form'] == 'has_created_library'


class TestPartWayThrough:
    def test_browser_resumes_and_strangers_learn_nothing(self, db):
        client, user = signup()
        assert environment(client) == {
            **NO_WIZARD, 'firstRun': True, 'form': 'has_created_library', 'userId': str(user.pk)}
        assert environment() == NO_WIZARD
        library_id = create_library(client, user)
        step = environment(client)
        assert step['form'] == 'has_configured_importing' and step['libraryId'] == library_id
        assert environment() == NO_WIZARD

    def test_owner_who_lost_the_session_can_sign_in(self, db):
        _, user = signup()
        assert environment() == NO_WIZARD
        token = sign_in('admin')
        content = get_graphql_content(anonymous().post_graphql(
            ENVIRONMENT, HTTP_AUTHORIZATION=f'JWT {token}'))
        assert content['data']['environment']['userId'] == str(user.pk)

    def test_each_caller_gets_their_own_step(self, db):
        for user in [unfinished_user() for _ in range(10)]:
            assert environment(ApiClient(user=user))['userId'] == str(user.pk)

    def test_operator_account_does_not_close_a_browser_setup(self, db, monkeypatch):
        client, user = signup()
        run_create_user(monkeypatch, 'helper')
        assert environment(client)['userId'] == str(user.pk)
        assert environment() == NO_WIZARD
        library_id = create_library(client, user)
        assert environment(client)['libraryId'] == library_id
        User.objects.filter(pk=user.pk).update(**dict.fromkeys(SETUP_FLAGS, True))
        assert environment(client) == NO_WIZARD


class TestFinished:
    def test_one_finished_account_among_many(self, db):
        for _ in range(30):
            unfinished_user()
        finished = UserFactory()
        assert environment() == NO_WIZARD
        assert environment(ApiClient(user=User.objects.exclude(pk=finished.pk)[0])) == NO_WIZARD

    def test_added_accounts_never_reopen_setup(self, db, monkeypatch):
        run_env_admin(monkeypatch)
        # Ids are random, so a new account sorts before the admin about half the time
        for _ in range(30):
            added = run_create_user(monkeypatch, 'added')
            assert all(flags(added))
            assert environment() == NO_WIZARD
            added.delete()

    def test_account_without_flags_beside_a_finished_one(self, db, monkeypatch):
        run_env_admin(monkeypatch)
        for n in range(30):
            user = unfinished_user(username=f'old{n}')
            assert environment() == NO_WIZARD
            user.delete()

    def test_unfinished_accounts_only_get_the_login_page(self, db):
        stuck_admin()
        unfinished_user()
        assert environment() == NO_WIZARD


class TestDemo:
    def test_open_signup_still_works(self, db, monkeypatch):
        monkeypatch.setenv('DEMO', '1')
        monkeypatch.setattr('photonix.accounts.schema.demo_mode_enabled', lambda: True)
        monkeypatch.setattr('photonix.web.utils.demo_mode_enabled', lambda: True)
        UserFactory(username='demo')
        client, user = signup('visitor')
        assert environment() == NO_WIZARD
        assert environment(client) == NO_WIZARD
        create_library(client, user)
        assert LibraryUser.objects.filter(user=user).exists()
        assert Library.objects.count() == 1
