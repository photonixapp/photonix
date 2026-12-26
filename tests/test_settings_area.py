"""Tests for the settings-area backend: consolidated library updates, library
creation outside onboarding, membership management, invitations, profile /
avatar / admin-user mutations and their authorization rules."""
import base64
import json
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth import SESSION_KEY, authenticate
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.db import IntegrityError
from django.db.models import QuerySet
from django.utils import timezone
from graphql_jwt.refresh_token.utils import get_refresh_token_model
from PIL import Image
import pytest

from photonix.accounts.models import User
from photonix.photos.models import Library, LibraryInvitation, LibraryPath, LibraryUser
from .conftest import ApiClient
from .factories import LibraryUserFactory, UserFactory
from .utils import get_graphql_content


def get_graphql_errors(response):
    content = json.loads(response.content.decode('utf8'))
    assert 'errors' in content, 'Expected the request to be denied but it succeeded'
    return content


def png_base64(color=(200, 50, 50), size=(64, 48)):
    buffer = BytesIO()
    Image.new('RGB', size, color).save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode('ascii')


@pytest.fixture
def owner_membership(db):
    membership = LibraryUserFactory(owner=True)
    LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='Lo', path='/data/photos/')
    return membership


@pytest.fixture
def owner_client(owner_membership):
    return ApiClient(user=owner_membership.user)


@pytest.fixture
def member_membership(owner_membership):
    user = UserFactory()
    return LibraryUser.objects.create(
        library=owner_membership.library, user=user, owner=False)


@pytest.fixture
def member_client(member_membership):
    return ApiClient(user=member_membership.user)


@pytest.fixture
def anonymous_client(db):
    return ApiClient(user=AnonymousUser())


UPDATE_LIBRARY = """
    mutation UpdateLibrary($input: UpdateLibraryInput!) {
        updateLibrary(input: $input) {
            ok
            librarySetting {
                sourceFolder
                watchPhotos
                importPath
                deleteAfterImport
                library { name classificationColorEnabled classificationFaceEnabled }
            }
        }
    }
"""


class TestUpdateLibrary:
    def test_partial_update(self, owner_membership, owner_client):
        library = owner_membership.library
        response = owner_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(library.id),
            'name': 'Renamed Library',
            'classificationColorEnabled': False,
            'watchPhotos': True,
        }})
        content = get_graphql_content(response)
        setting = content['data']['updateLibrary']['librarySetting']
        assert content['data']['updateLibrary']['ok'] is True
        assert setting['library']['name'] == 'Renamed Library'
        assert setting['library']['classificationColorEnabled'] is False
        # Untouched fields keep their values (factory sets all toggles True)
        assert setting['library']['classificationFaceEnabled'] is True
        assert setting['watchPhotos'] is True
        library.refresh_from_db()
        assert library.name == 'Renamed Library'
        assert library.classification_color_enabled is False
        assert library.classification_face_enabled is True
        assert library.paths.get(type='St').watch_for_changes is True

    def test_import_path_lifecycle(self, owner_membership):
        # Only site admins may change folders
        owner_membership.user.is_staff = True
        owner_membership.user.save()
        owner_client = ApiClient(user=owner_membership.user)
        library = owner_membership.library
        # Create
        response = owner_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(library.id),
            'importPath': '/data/import/',
            'deleteAfterImport': True,
        }})
        setting = get_graphql_content(response)['data']['updateLibrary']['librarySetting']
        assert setting['importPath'] == '/data/import/'
        assert setting['deleteAfterImport'] is True
        import_path = library.paths.get(type='Im')
        assert import_path.backend_type == 'Lo'
        assert import_path.delete_after_import is True
        # Update in place
        response = owner_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(library.id),
            'importPath': '/data/import2/',
            'deleteAfterImport': False,
        }})
        setting = get_graphql_content(response)['data']['updateLibrary']['librarySetting']
        assert setting['importPath'] == '/data/import2/'
        assert library.paths.filter(type='Im').count() == 1
        # Empty string removes
        response = owner_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(library.id),
            'importPath': '',
        }})
        setting = get_graphql_content(response)['data']['updateLibrary']['librarySetting']
        assert setting['importPath'] is None
        assert library.paths.filter(type='Im').count() == 0

    def test_requires_owner(self, owner_membership, member_client):
        response = member_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(owner_membership.library.id), 'name': 'Nope',
        }})
        errors = get_graphql_errors(response)
        assert 'not the owner' in errors['errors'][0]['message']
        owner_membership.library.refresh_from_db()
        assert owner_membership.library.name != 'Nope'

    def test_requires_login(self, owner_membership, anonymous_client):
        response = anonymous_client.post_graphql(UPDATE_LIBRARY, {'input': {
            'libraryId': str(owner_membership.library.id), 'name': 'Nope',
        }})
        get_graphql_errors(response)

    def test_library_setting_includes_import_path(self, owner_membership, owner_client):
        LibraryPath.objects.create(
            library=owner_membership.library, type='Im', backend_type='Lo',
            path='/data/import/', delete_after_import=True)
        response = owner_client.post_graphql("""
            query LibrarySetting($libraryId: UUID) {
                librarySetting(libraryId: $libraryId) {
                    sourceFolder importPath deleteAfterImport watchPhotos
                }
            }
        """, {'libraryId': str(owner_membership.library.id)})
        setting = get_graphql_content(response)['data']['librarySetting']
        assert setting['sourceFolder'] == '/data/photos/'
        assert setting['importPath'] == '/data/import/'
        assert setting['deleteAfterImport'] is True


CREATE_LIBRARY = """
    mutation CreateLibrary($input: CreateLibraryInput!) {
        createLibrary(input: $input) { ok libraryId }
    }
"""


class TestCreateLibraryFromSettings:
    def test_creates_library_with_owner_membership(self, db):
        membership = LibraryUserFactory(owner=True)
        user = membership.user
        user.has_created_library = False
        user.is_staff = True
        user.save()
        client = ApiClient(user=user)
        response = client.post_graphql(CREATE_LIBRARY, {'input': {
            'name': 'Second Library', 'backendType': 'Lo', 'path': '/data/second/',
        }})
        content = get_graphql_content(response)
        library_id = content['data']['createLibrary']['libraryId']
        library = Library.objects.get(id=library_id)
        assert library.name == 'Second Library'
        assert library.paths.get(type='St').path == '/data/second/'
        assert LibraryUser.objects.get(library=library, user=user).owner is True
        # Settings-area creation must not touch the onboarding wizard flags
        user.refresh_from_db()
        assert user.has_created_library is False

    def test_requires_login(self, anonymous_client):
        response = anonymous_client.post_graphql(CREATE_LIBRARY, {'input': {
            'name': 'Nope', 'backendType': 'Lo', 'path': '/data/nope/',
        }})
        errors = get_graphql_errors(response)
        assert 'Not logged in' in errors['errors'][0]['message']


LIBRARY_USERS = """
    query LibraryUsers($libraryId: UUID!) {
        libraryUsers(libraryId: $libraryId) { owner user { id username } }
    }
"""


class TestMembers:
    def test_members_can_list_members(self, owner_membership, member_membership, member_client):
        response = member_client.post_graphql(
            LIBRARY_USERS, {'libraryId': str(owner_membership.library.id)})
        users = get_graphql_content(response)['data']['libraryUsers']
        assert len(users) == 2
        by_name = {u['user']['username']: u['owner'] for u in users}
        assert by_name[owner_membership.user.username] is True
        assert by_name[member_membership.user.username] is False

    def test_non_members_cannot_list_members(self, owner_membership, db):
        outsider = LibraryUserFactory()
        client = ApiClient(user=outsider.user)
        response = client.post_graphql(
            LIBRARY_USERS, {'libraryId': str(owner_membership.library.id)})
        get_graphql_errors(response)

    def test_add_by_exact_username(self, owner_membership, owner_client, db):
        newcomer = UserFactory()
        response = owner_client.post_graphql("""
            mutation Add($libraryId: ID!, $username: String!) {
                addLibraryUser(libraryId: $libraryId, username: $username) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id), 'username': newcomer.username})
        assert get_graphql_content(response)['data']['addLibraryUser']['ok'] is True
        membership = LibraryUser.objects.get(library=owner_membership.library, user=newcomer)
        assert membership.owner is False

    def test_add_unknown_username_gives_vague_error(self, owner_membership, owner_client):
        response = owner_client.post_graphql("""
            mutation Add($libraryId: ID!, $username: String!) {
                addLibraryUser(libraryId: $libraryId, username: $username) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id), 'username': 'does-not-exist'})
        errors = get_graphql_errors(response)
        message = errors['errors'][0]['message']
        assert 'Unable to add' in message
        assert 'exist' not in message

    def test_add_requires_owner(self, owner_membership, member_client, db):
        newcomer = UserFactory()
        response = member_client.post_graphql("""
            mutation Add($libraryId: ID!, $username: String!) {
                addLibraryUser(libraryId: $libraryId, username: $username) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id), 'username': newcomer.username})
        get_graphql_errors(response)

    def test_owner_can_remove_member(self, owner_membership, member_membership, owner_client):
        response = owner_client.post_graphql("""
            mutation Remove($libraryId: ID!, $userId: ID!) {
                removeLibraryUser(libraryId: $libraryId, userId: $userId) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id),
              'userId': str(member_membership.user.id)})
        assert get_graphql_content(response)['data']['removeLibraryUser']['ok'] is True
        assert not LibraryUser.objects.filter(pk=member_membership.pk).exists()

    def test_cannot_remove_last_owner(self, owner_membership, owner_client):
        response = owner_client.post_graphql("""
            mutation Remove($libraryId: ID!, $userId: ID!) {
                removeLibraryUser(libraryId: $libraryId, userId: $userId) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id),
              'userId': str(owner_membership.user.id)})
        errors = get_graphql_errors(response)
        assert 'last owner' in errors['errors'][0]['message']
        assert LibraryUser.objects.filter(pk=owner_membership.pk).exists()

    def test_member_can_leave(self, owner_membership, member_membership):
        client = ApiClient(user=member_membership.user)
        response = client.post_graphql("""
            mutation Remove($libraryId: ID!, $userId: ID!) {
                removeLibraryUser(libraryId: $libraryId, userId: $userId) { ok }
            }
        """, {'libraryId': str(owner_membership.library.id),
              'userId': str(member_membership.user.id)})
        assert get_graphql_content(response)['data']['removeLibraryUser']['ok'] is True
        assert not LibraryUser.objects.filter(pk=member_membership.pk).exists()

    def test_set_owner_and_last_owner_guard(self, owner_membership, member_membership, owner_client):
        set_owner = """
            mutation SetOwner($libraryId: ID!, $userId: ID!, $owner: Boolean!) {
                setLibraryUserOwner(libraryId: $libraryId, userId: $userId, owner: $owner) { ok }
            }
        """
        library_id = str(owner_membership.library.id)
        response = owner_client.post_graphql(set_owner, {
            'libraryId': library_id, 'userId': str(member_membership.user.id), 'owner': True})
        assert get_graphql_content(response)['data']['setLibraryUserOwner']['ok'] is True
        member_membership.refresh_from_db()
        assert member_membership.owner is True
        # Demote the second owner again, then demoting the last one must fail
        response = owner_client.post_graphql(set_owner, {
            'libraryId': library_id, 'userId': str(member_membership.user.id), 'owner': False})
        get_graphql_content(response)
        response = owner_client.post_graphql(set_owner, {
            'libraryId': library_id, 'userId': str(owner_membership.user.id), 'owner': False})
        errors = get_graphql_errors(response)
        assert 'last owner' in errors['errors'][0]['message']


CREATE_INVITATION = """
    mutation Invite($libraryId: ID!, $expiresDays: Int) {
        createLibraryInvitation(libraryId: $libraryId, expiresDays: $expiresDays) {
            ok
            invitation { id url expiresAt }
        }
    }
"""

INVITATION_INFO = """
    query Info($token: String!) {
        invitationInfo(token: $token) { valid libraryName invitedBy }
    }
"""

ACCEPT_INVITATION = """
    mutation Accept($token: String!) {
        acceptLibraryInvitation(token: $token) { ok libraryId }
    }
"""


class TestInvitations:
    def test_lifecycle(self, owner_membership, owner_client, db):
        library = owner_membership.library
        response = owner_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(library.id)})
        invitation = get_graphql_content(response)['data']['createLibraryInvitation']['invitation']
        token = invitation['id']
        assert invitation['url'] == f'/invite/{token}'

        # Listed as pending for the owner
        response = owner_client.post_graphql("""
            query Pending($libraryId: UUID!) {
                libraryInvitations(libraryId: $libraryId) { id }
            }
        """, {'libraryId': str(library.id)})
        assert [i['id'] for i in get_graphql_content(response)['data']['libraryInvitations']] == [token]

        # Public info (anonymous)
        anon = ApiClient(user=AnonymousUser())
        info = get_graphql_content(anon.post_graphql(INVITATION_INFO, {'token': token}))
        assert info['data']['invitationInfo'] == {
            'valid': True, 'libraryName': library.name,
            'invitedBy': owner_membership.user.username}

        # An existing logged-in user accepts
        joiner = UserFactory()
        joiner_client = ApiClient(user=joiner)
        content = get_graphql_content(joiner_client.post_graphql(ACCEPT_INVITATION, {'token': token}))
        assert content['data']['acceptLibraryInvitation']['ok'] is True
        assert LibraryUser.objects.get(library=library, user=joiner).owner is False

        # Consumed: no longer valid, no longer listed
        info = get_graphql_content(anon.post_graphql(INVITATION_INFO, {'token': token}))
        assert info['data']['invitationInfo']['valid'] is False
        assert info['data']['invitationInfo']['libraryName'] is None
        response = owner_client.post_graphql("""
            query Pending($libraryId: UUID!) {
                libraryInvitations(libraryId: $libraryId) { id }
            }
        """, {'libraryId': str(library.id)})
        assert get_graphql_content(response)['data']['libraryInvitations'] == []

    def test_revoked_cannot_be_accepted(self, owner_membership, owner_client, db):
        response = owner_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(owner_membership.library.id)})
        token = get_graphql_content(response)['data']['createLibraryInvitation']['invitation']['id']
        response = owner_client.post_graphql("""
            mutation Revoke($invitationId: ID!) {
                revokeLibraryInvitation(invitationId: $invitationId) { ok }
            }
        """, {'invitationId': token})
        assert get_graphql_content(response)['data']['revokeLibraryInvitation']['ok'] is True
        joiner_client = ApiClient(user=UserFactory())
        errors = get_graphql_errors(joiner_client.post_graphql(ACCEPT_INVITATION, {'token': token}))
        assert 'no longer valid' in errors['errors'][0]['message']

    def test_expired_invitation_invalid(self, owner_membership, db):
        invitation = LibraryInvitation.objects.create(
            library=owner_membership.library, created_by=owner_membership.user,
            expires_at=timezone.now() - timedelta(minutes=1))
        assert LibraryInvitation.get_valid(str(invitation.id)) is None

    def test_bogus_and_malformed_tokens(self, db):
        anon = ApiClient(user=AnonymousUser())
        for token in ['11111111-1111-4111-8111-111111111111', 'not-a-uuid']:
            info = get_graphql_content(anon.post_graphql(INVITATION_INFO, {'token': token}))
            assert info['data']['invitationInfo']['valid'] is False

    def test_create_requires_owner(self, owner_membership, member_client):
        errors = get_graphql_errors(member_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(owner_membership.library.id)}))
        assert 'not the owner' in errors['errors'][0]['message']

    def test_accept_is_idempotent_for_existing_member(self, owner_membership, owner_client, member_membership, member_client):
        response = owner_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(owner_membership.library.id)})
        token = get_graphql_content(response)['data']['createLibraryInvitation']['invitation']['id']
        content = get_graphql_content(member_client.post_graphql(ACCEPT_INVITATION, {'token': token}))
        assert content['data']['acceptLibraryInvitation']['ok'] is True
        # Not consumed - it never granted a membership
        invitation = LibraryInvitation.objects.get(pk=token)
        assert invitation.accepted_at is None


CREATE_USER_VIA_INVITATION = """
    mutation Signup($token: String!, $username: String!, $password: String!) {
        createUserViaInvitation(token: $token, username: $username, password: $password) {
            ok libraryId
        }
    }
"""


class TestCreateUserViaInvitation:
    def test_signs_up_and_joins_library(self, owner_membership, owner_client, db):
        response = owner_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(owner_membership.library.id)})
        token = get_graphql_content(response)['data']['createLibraryInvitation']['invitation']['id']
        anon = ApiClient(user=AnonymousUser())
        content = get_graphql_content(anon.post_graphql(CREATE_USER_VIA_INVITATION, {
            'token': token, 'username': 'invitee', 'password': 'longenoughpw'}))
        assert content['data']['createUserViaInvitation']['ok'] is True
        user = User.objects.get(username='invitee')
        # Invited accounts skip the first-run wizard entirely
        assert user.has_set_personal_info and user.has_created_library
        assert user.has_configured_importing and user.has_configured_image_analysis
        assert user.is_staff is False
        assert LibraryUser.objects.get(library=owner_membership.library, user=user).owner is False
        assert authenticate(username='invitee', password='longenoughpw') == user
        invitation = LibraryInvitation.objects.get(pk=token)
        assert invitation.accepted_by == user

    def test_invalid_token_denied(self, db):
        anon = ApiClient(user=AnonymousUser())
        errors = get_graphql_errors(anon.post_graphql(CREATE_USER_VIA_INVITATION, {
            'token': '11111111-1111-4111-8111-111111111111',
            'username': 'invitee2', 'password': 'longenoughpw'}))
        assert 'no longer valid' in errors['errors'][0]['message']
        assert not User.objects.filter(username='invitee2').exists()

    def test_short_password_denied(self, owner_membership, owner_client, db):
        response = owner_client.post_graphql(
            CREATE_INVITATION, {'libraryId': str(owner_membership.library.id)})
        token = get_graphql_content(response)['data']['createLibraryInvitation']['invitation']['id']
        anon = ApiClient(user=AnonymousUser())
        errors = get_graphql_errors(anon.post_graphql(CREATE_USER_VIA_INVITATION, {
            'token': token, 'username': 'invitee3', 'password': 'short'}))
        assert 'at least 12 characters' in errors['errors'][0]['message']


CREATE_USER = """
    mutation Signup($username: String!, $password: String!, $password1: String!) {
        createUser(username: $username, password: $password, password1: $password1) {
            ok userId
        }
    }
"""


class TestSignupGating:
    def test_signup_blocked_once_users_exist(self, db):
        UserFactory()
        anon = ApiClient(user=AnonymousUser())
        errors = get_graphql_errors(anon.post_graphql(CREATE_USER, {
            'username': 'walkin', 'password': 'longenoughpw', 'password1': 'longenoughpw'}))
        assert 'first-run' in errors['errors'][0]['message']

    def test_first_user_becomes_site_admin(self, db):
        anon = ApiClient(user=AnonymousUser())
        content = get_graphql_content(anon.post_graphql(CREATE_USER, {
            'username': 'firstadmin', 'password': 'longenoughpw', 'password1': 'longenoughpw'}))
        assert content['data']['createUser']['ok'] is True
        assert User.objects.get(username='firstadmin').is_staff is True


class TestProfile:
    def test_update_profile(self, db):
        user = UserFactory()
        client = ApiClient(user=user)
        content = get_graphql_content(client.post_graphql("""
            mutation Update($email: String, $firstName: String, $lastName: String) {
                updateProfile(email: $email, firstName: $firstName, lastName: $lastName) {
                    ok
                    profile { email firstName lastName }
                }
            }
        """, {'email': 'new@example.com', 'firstName': 'New', 'lastName': 'Name'}))
        assert content['data']['updateProfile']['profile'] == {
            'email': 'new@example.com', 'firstName': 'New', 'lastName': 'Name'}
        user.refresh_from_db()
        assert user.email == 'new@example.com'

    def test_invalid_email_rejected(self, db):
        user = UserFactory()
        client = ApiClient(user=user)
        errors = get_graphql_errors(client.post_graphql("""
            mutation Update($email: String) {
                updateProfile(email: $email) { ok }
            }
        """, {'email': 'not-an-email'}))
        assert 'valid email' in errors['errors'][0]['message']

    def test_user_type_does_not_expose_password(self, db):
        client = ApiClient(user=UserFactory())
        errors = get_graphql_errors(client.post_graphql('query { profile { password } }'))
        assert 'password' in errors['errors'][0]['message']

    def test_profile_exposes_is_staff_and_avatar_url(self, db):
        client = ApiClient(user=UserFactory())
        content = get_graphql_content(client.post_graphql(
            'query { profile { isStaff avatarUrl } }'))
        assert content['data']['profile'] == {'isStaff': False, 'avatarUrl': None}


class TestAvatar:
    def test_set_and_clear_avatar(self, db, client):
        user = UserFactory()
        api = ApiClient(user=user)
        content = get_graphql_content(api.post_graphql("""
            mutation SetAvatar($imageBase64: String!) {
                setAvatar(imageBase64: $imageBase64) { ok avatarUrl }
            }
        """, {'imageBase64': png_base64()}))
        avatar_url = content['data']['setAvatar']['avatarUrl']
        assert avatar_url.startswith(f'/avatar/{user.id}.jpg?v=')
        stored = Path(settings.DATA_DIR) / 'cache' / 'avatars' / f'{user.id}.jpg'
        assert stored.exists()
        image = Image.open(stored)
        assert image.size == (256, 256)
        assert image.format == 'JPEG'
        # Capability-URL view serves it without auth
        response = client.get(f'/avatar/{user.id}.jpg')
        assert response.status_code == 200
        assert response['Content-Type'] == 'image/jpeg'
        # Clear
        content = get_graphql_content(api.post_graphql(
            'mutation { clearAvatar { ok } }'))
        assert content['data']['clearAvatar']['ok'] is True
        assert not stored.exists()
        assert client.get(f'/avatar/{user.id}.jpg').status_code == 404

    def test_rejects_non_image(self, db):
        api = ApiClient(user=UserFactory())
        errors = get_graphql_errors(api.post_graphql("""
            mutation SetAvatar($imageBase64: String!) {
                setAvatar(imageBase64: $imageBase64) { ok }
            }
        """, {'imageBase64': base64.b64encode(b'#!/bin/sh\necho hi').decode('ascii')}))
        assert 'Invalid image' in errors['errors'][0]['message']

    def test_data_uri_prefix_accepted(self, db):
        api = ApiClient(user=UserFactory())
        content = get_graphql_content(api.post_graphql("""
            mutation SetAvatar($imageBase64: String!) {
                setAvatar(imageBase64: $imageBase64) { ok }
            }
        """, {'imageBase64': 'data:image/png;base64,' + png_base64()}))
        assert content['data']['setAvatar']['ok'] is True


class TestAdminUserManagement:
    def test_all_users_staff_only(self, db):
        staff = UserFactory(is_staff=True)
        UserFactory()
        content = get_graphql_content(ApiClient(user=staff).post_graphql(
            'query { allUsers { username isActive } }'))
        assert len(content['data']['allUsers']) == 2
        errors = get_graphql_errors(ApiClient(user=UserFactory()).post_graphql(
            'query { allUsers { username } }'))
        assert 'Not authorized' in errors['errors'][0]['message']

    def test_admin_create_user(self, db):
        staff = UserFactory(is_staff=True)
        content = get_graphql_content(ApiClient(user=staff).post_graphql("""
            mutation Create($username: String!, $password: String!, $email: String) {
                adminCreateUser(username: $username, password: $password, email: $email) {
                    ok
                    user { username email isStaff }
                }
            }
        """, {'username': 'staffmade', 'password': 'longenoughpw', 'email': 'sm@example.com'}))
        assert content['data']['adminCreateUser']['user'] == {
            'username': 'staffmade', 'email': 'sm@example.com', 'isStaff': False}
        user = User.objects.get(username='staffmade')
        assert user.has_configured_image_analysis is True

    def test_admin_create_user_requires_staff(self, db):
        errors = get_graphql_errors(ApiClient(user=UserFactory()).post_graphql("""
            mutation Create($username: String!, $password: String!) {
                adminCreateUser(username: $username, password: $password) { ok }
            }
        """, {'username': 'sneaky', 'password': 'longenoughpw'}))
        assert 'Not authorized' in errors['errors'][0]['message']
        assert not User.objects.filter(username='sneaky').exists()

    def test_admin_set_user_active(self, db):
        staff = UserFactory(is_staff=True)
        target = UserFactory()
        client = ApiClient(user=staff)
        content = get_graphql_content(client.post_graphql("""
            mutation SetActive($userId: ID!, $isActive: Boolean!) {
                adminSetUserActive(userId: $userId, isActive: $isActive) {
                    ok
                    user { isActive }
                }
            }
        """, {'userId': str(target.id), 'isActive': False}))
        assert content['data']['adminSetUserActive']['user']['isActive'] is False
        # Cannot change own account
        errors = get_graphql_errors(client.post_graphql("""
            mutation SetActive($userId: ID!, $isActive: Boolean!) {
                adminSetUserActive(userId: $userId, isActive: $isActive) { ok }
            }
        """, {'userId': str(staff.id), 'isActive': False}))
        assert 'own account' in errors['errors'][0]['message']


@pytest.fixture
def demo_owner(db, monkeypatch):
    """The public demo account as reset_demo leaves it: an owner of its library,
    with demo mode on so demo_user_locked applies."""
    monkeypatch.setattr('photonix.web.utils.demo_mode_enabled', lambda: True)
    user = UserFactory(username='demo')
    membership = LibraryUserFactory(user=user, owner=True)
    path = LibraryPath.objects.create(
        library=membership.library, type='St', backend_type='Lo', path='/data/photos/')
    other = LibraryUser.objects.create(library=membership.library, user=UserFactory(), owner=False)
    invitation = LibraryInvitation.objects.create(
        library=membership.library, created_by=user,
        expires_at=timezone.now() + timedelta(days=1))
    return {'membership': membership, 'library': membership.library, 'path': path,
            'other': other, 'invitation': invitation}


def _demo_state():
    return (
        sorted(Library.objects.values_list(
            'id', 'name', 'classification_color_enabled', 'classification_location_enabled',
            'classification_style_enabled', 'classification_object_enabled',
            'classification_face_enabled')),
        sorted(LibraryPath.objects.values_list(
            'id', 'type', 'path', 'watch_for_changes', 'delete_after_import')),
        sorted(LibraryUser.objects.values_list('id', 'user_id', 'owner')),
        sorted(LibraryInvitation.objects.values_list('id', 'revoked')),
        sorted(User.objects.values_list(
            'id', 'username', 'password', 'email', 'first_name', 'is_active', 'avatar_updated_at')),
    )


def _legacy_toggle(field, name):
    return (f"""
        mutation Toggle($libraryId: ID) {{
            {name}(input: {{{field}: false, libraryId: $libraryId}}) {{ ok }}
        }}
    """, lambda d: {'libraryId': str(d['library'].id)})


# Every library/account mutation an owner can reach, with the variables to
# call it as the demo user. Each must be refused with "... in demo mode!".
DEMO_LOCKED_MUTATIONS = {
    'updateLibrary': (UPDATE_LIBRARY, lambda d: {'input': {
        'libraryId': str(d['library'].id), 'name': 'Defaced', 'sourceFolder': '/',
        'classificationColorEnabled': False}}),
    'updateColorEnabled': _legacy_toggle('classificationColorEnabled', 'updateColorEnabled'),
    'updateLocationEnabled': _legacy_toggle('classificationLocationEnabled', 'updateLocationEnabled'),
    'updateStyleEnabled': _legacy_toggle('classificationStyleEnabled', 'updateStyleEnabled'),
    'updateObjectEnabled': _legacy_toggle('classificationObjectEnabled', 'updateObjectEnabled'),
    'updateFaceEnabled': _legacy_toggle('classificationFaceEnabled', 'updateFaceEnabled'),
    'updateSourceFolder': ("""
        mutation Source($libraryId: ID) {
            updateSourceFolder(input: {sourceFolder: "/", libraryId: $libraryId}) { ok }
        }
    """, lambda d: {'libraryId': str(d['library'].id)}),
    'updateWatchPhotos': ("""
        mutation Watch($libraryId: ID) {
            updateWatchPhotos(input: {watchPhotos: true, libraryId: $libraryId}) { ok }
        }
    """, lambda d: {'libraryId': str(d['library'].id)}),
    'addLibraryUser': ("""
        mutation Add($libraryId: ID!, $username: String!) {
            addLibraryUser(libraryId: $libraryId, username: $username) { ok }
        }
    """, lambda d: {'libraryId': str(d['library'].id), 'username': UserFactory().username}),
    'removeLibraryUser': ("""
        mutation Remove($libraryId: ID!, $userId: ID!) {
            removeLibraryUser(libraryId: $libraryId, userId: $userId) { ok }
        }
    """, lambda d: {'libraryId': str(d['library'].id), 'userId': str(d['other'].user_id)}),
    'setLibraryUserOwner': ("""
        mutation SetOwner($libraryId: ID!, $userId: ID!, $owner: Boolean!) {
            setLibraryUserOwner(libraryId: $libraryId, userId: $userId, owner: $owner) { ok }
        }
    """, lambda d: {'libraryId': str(d['library'].id), 'userId': str(d['other'].user_id), 'owner': True}),
    'createLibraryInvitation': (
        CREATE_INVITATION, lambda d: {'libraryId': str(d['library'].id)}),
    'revokeLibraryInvitation': ("""
        mutation Revoke($invitationId: ID!) {
            revokeLibraryInvitation(invitationId: $invitationId) { ok }
        }
    """, lambda d: {'invitationId': str(d['invitation'].id)}),
    'createLibrary': (CREATE_LIBRARY, lambda d: {'input': {
        'name': 'Defaced', 'backendType': 'Lo', 'path': '/'}}),
    'createLibraryOnboarding': (CREATE_LIBRARY, lambda d: {'input': {
        'name': 'Defaced', 'backendType': 'Lo', 'path': '/',
        'userId': str(d['membership'].user_id)}}),
    'PhotoImporting': ("""
        mutation Importing($userId: ID!, $libraryId: ID!, $libraryPathId: ID!) {
            PhotoImporting(input: {watchForChanges: true, addAnotherPath: true,
                                   importPath: "/", deleteAfterImport: true,
                                   userId: $userId, libraryId: $libraryId,
                                   libraryPathId: $libraryPathId}) { ok }
        }
    """, lambda d: {'userId': str(d['membership'].user_id), 'libraryId': str(d['library'].id),
                    'libraryPathId': str(d['path'].id)}),
    'imageAnalysis': ("""
        mutation Analysis($userId: ID!, $libraryId: ID!) {
            imageAnalysis(input: {classificationColorEnabled: false,
                                  classificationStyleEnabled: false,
                                  classificationObjectEnabled: false,
                                  classificationLocationEnabled: false,
                                  classificationFaceEnabled: false,
                                  userId: $userId, libraryId: $libraryId}) { ok }
        }
    """, lambda d: {'userId': str(d['membership'].user_id), 'libraryId': str(d['library'].id)}),
    'updateProfile': ("""
        mutation Profile { updateProfile(email: "x@example.com", firstName: "X") { ok } }
    """, lambda d: {}),
    'changePassword': ("""
        mutation Password { changePassword(oldPassword: "demo", newPassword: "defaced-passphrase") { ok } }
    """, lambda d: {}),
    'setAvatar': ("""
        mutation Avatar($image: String!) { setAvatar(imageBase64: $image) { ok } }
    """, lambda d: {'image': png_base64()}),
    'clearAvatar': ("""
        mutation Clear { clearAvatar { ok } }
    """, lambda d: {}),
}


class TestDemoUserLock:
    @pytest.mark.parametrize('name', list(DEMO_LOCKED_MUTATIONS))
    def test_demo_owner_is_refused(self, demo_owner, name):
        query, variables = DEMO_LOCKED_MUTATIONS[name]
        variables = variables(demo_owner)
        before = _demo_state()
        client = ApiClient(user=demo_owner['membership'].user)
        errors = get_graphql_errors(client.post_graphql(query, variables))
        assert 'in demo mode' in errors['errors'][0]['message']
        assert _demo_state() == before

    def test_other_owner_on_demo_instance_is_not_locked(self, demo_owner):
        # Only the shared demo account is locked, not every owner on the instance
        owner = LibraryUser.objects.create(
            library=demo_owner['library'], user=UserFactory(), owner=True)
        content = get_graphql_content(ApiClient(user=owner.user).post_graphql("""
            mutation Toggle($libraryId: ID) {
                updateColorEnabled(input: {classificationColorEnabled: true, libraryId: $libraryId}) { ok }
            }
        """, {'libraryId': str(demo_owner['library'].id)}))
        assert content['data']['updateColorEnabled']['ok'] is True


# --- Saves that overlap another change to the same user ---

SET_USER_ACTIVE = """
    mutation SetActive($userId: ID!, $isActive: Boolean!) {
        adminSetUserActive(userId: $userId, isActive: $isActive) { ok }
    }
"""

# Mutation name: a check that it still stored its own change
USER_SAVING_MUTATIONS = {
    'updateProfile': lambda user: user.email == 'x@example.com' and user.first_name == 'X',
    'setAvatar': lambda user: user.avatar_updated_at is not None,
    'clearAvatar': lambda user: user.avatar_updated_at is None,
    'createLibraryOnboarding': lambda user: user.has_created_library,
    'PhotoImporting': lambda user: user.has_configured_importing,
    'imageAnalysis': lambda user: user.has_configured_image_analysis,
    'adminSetUserActive': lambda user: not user.is_active,
}


def allowed_request(name, details):
    """A DEMO_LOCKED_MUTATIONS request with its folder moved inside the roots."""
    query, variables = DEMO_LOCKED_MUTATIONS[name]
    variables = variables(details)
    if 'path' in variables.get('input', {}):
        variables['input']['path'] = '/data/photos'
    return query.replace('importPath: "/"', 'importPath: "/data/photos"'), variables


class TestOverlappingUserSaves:
    def change_before_save(self, monkeypatch, **changes):
        """Have another request store changes just before each save()."""
        save = User.save

        def changed_then_save(user, **kwargs):
            User.objects.filter(pk=user.pk).update(**changes)
            save(user, **kwargs)
        monkeypatch.setattr(User, 'save', changed_then_save)

    @pytest.mark.parametrize('name', list(USER_SAVING_MUTATIONS))
    def test_new_password_survives(self, owner_membership, monkeypatch, name):
        user = owner_membership.user
        User.objects.filter(pk=user.pk).update(
            is_staff=True, has_created_library=False, has_configured_importing=False,
            has_configured_image_analysis=False,
            avatar_updated_at=timezone.now() if name == 'clearAvatar' else None)
        if name == 'adminSetUserActive':
            client = ApiClient(user=UserFactory(is_staff=True))
            query, variables = SET_USER_ACTIVE, {'userId': str(user.pk), 'isActive': False}
        else:
            client = ApiClient(user=user)
            query, variables = allowed_request(name, {
                'membership': owner_membership, 'library': owner_membership.library,
                'path': owner_membership.library.paths.first()})
        self.change_before_save(monkeypatch, password='newer-hash')
        content = get_graphql_content(client.post_graphql(query, variables))
        assert list(content['data'].values())[0]['ok'] is True
        user.refresh_from_db()
        assert user.password == 'newer-hash'
        assert USER_SAVING_MUTATIONS[name](user)

    def test_change_password_leaves_the_account_switched_off(self, db, monkeypatch):
        user = user_with_password(GOOD_PASSWORD)
        self.change_before_save(monkeypatch, is_active=False)
        content = get_graphql_content(ApiClient(user=user).post_graphql(
            CHANGE_PASSWORD, {'oldPassword': GOOD_PASSWORD, 'newPassword': 'amber-meadow-bicycle'}))
        assert content['data']['changePassword']['ok'] is True
        user.refresh_from_db()
        assert user.is_active is False
        assert user.check_password('amber-meadow-bicycle')


# --- Tokens after onboarding ---

class TestAfterSignup:
    NO_TOKENS = {'token': None, 'refreshToken': None}

    def after_signup(self, client):
        content = get_graphql_content(client.post_graphql('{ afterSignup { token refreshToken } }'))
        return content['data']['afterSignup']

    def assert_no_tokens(self, client):
        before = get_refresh_token_model().objects.count()
        assert self.after_signup(client) == self.NO_TOKENS
        assert get_refresh_token_model().objects.count() == before

    def onboarding_step(self, client, name, membership):
        details = {'membership': membership}
        if membership.library_id:
            details.update(library=membership.library, path=membership.library.paths.first())
        content = get_graphql_content(client.post_graphql(*allowed_request(name, details)))
        assert list(content['data'].values())[0]['ok'] is True

    def session_client(self, user):
        """A browser holding both an access token and the session createUser starts."""
        client = ApiClient(user=user)
        client.force_login(user, backend='graphql_jwt.backends.JSONWebTokenBackend')
        return client

    @pytest.mark.parametrize('demo', [False, True])
    def test_onboarding_ends_with_working_tokens(self, db, monkeypatch, demo):
        if demo:
            UserFactory(username='demo')
            monkeypatch.setattr('photonix.web.utils.demo_mode_enabled', lambda: True)
            monkeypatch.setattr('photonix.accounts.schema.demo_mode_enabled', lambda: True)
        client = ApiClient(user=AnonymousUser())
        get_graphql_content(client.post_graphql(CREATE_USER, {
            'username': NEW_USERNAME, 'password': GOOD_PASSWORD, 'password1': GOOD_PASSWORD}))
        user = User.objects.get(username=NEW_USERNAME)
        self.onboarding_step(client, 'createLibraryOnboarding', LibraryUser(user=user))
        membership = LibraryUser.objects.get(user=user)
        self.onboarding_step(client, 'PhotoImporting', membership)
        self.assert_no_tokens(client)
        self.onboarding_step(client, 'imageAnalysis', membership)

        tokens = self.after_signup(client)
        assert tokens['token']

        # The tokens replace the session
        self.assert_no_tokens(client)
        profile = '{ profile { username } }'
        errors = get_graphql_errors(client.post_graphql(profile))
        assert errors['errors'][0]['message'] == 'Not logged in'

        content = get_graphql_content(client.post_graphql(
            profile, HTTP_AUTHORIZATION=f"JWT {tokens['token']}"))
        assert content['data']['profile']['username'] == NEW_USERNAME
        content = get_graphql_content(ApiClient(user=AnonymousUser()).post_graphql("""
            mutation Refresh($token: String!) {
                refreshToken(refreshToken: $token) { token payload }
            }
        """, {'token': tokens['refreshToken']}))
        assert content['data']['refreshToken']['payload']['username'] == NEW_USERNAME

    def test_access_token_alone_gets_no_tokens(self, db):
        self.assert_no_tokens(ApiClient(user=UserFactory()))

    def test_access_token_cannot_be_turned_into_a_session(self, owner_membership):
        # Accounts made by create_admin_from_env sign in before this flag is set
        user = owner_membership.user
        user.has_configured_image_analysis = False
        user.save()
        client = ApiClient(user=user)
        self.onboarding_step(client, 'imageAnalysis', owner_membership)
        assert SESSION_KEY not in client.session
        self.assert_no_tokens(client)

    def test_changing_password_gives_an_access_token_no_session(self, db):
        user = user_with_password(GOOD_PASSWORD)
        client = ApiClient(user=user)
        content = get_graphql_content(client.post_graphql(
            CHANGE_PASSWORD, {'oldPassword': GOOD_PASSWORD, 'newPassword': 'amber-meadow-bicycle'}))
        assert content['data']['changePassword']['ok'] is True
        assert SESSION_KEY not in client.session
        self.assert_no_tokens(client)

    def test_session_from_before_a_password_change_gets_no_tokens(self, db):
        user = user_with_password(GOOD_PASSWORD)
        assert self.after_signup(self.session_client(user))['token']
        client = self.session_client(user)
        user.set_password('amber-meadow-bicycle')
        user.save()
        self.assert_no_tokens(client)

    def test_session_of_deactivated_user_gets_no_tokens(self, db):
        user = UserFactory()
        assert self.after_signup(self.session_client(user))['token']
        client = self.session_client(user)
        user.is_active = False
        user.save()
        self.assert_no_tokens(client)


# --- Password rules ---

# Each entry breaks exactly one rule for the account NEW_USERNAME
NEW_USERNAME = 'carolsmithson'
GOOD_PASSWORD = 'quiet-harbour-lantern'
REFUSED_PASSWORDS = {
    'short': ('short-pw-11', 'at least 12 characters'),
    'common': ('password1234', 'too common'),
    'digits': ('830274619385', 'entirely numeric'),
    'username-like': ('carolsmithson1', 'too similar to the username'),
}

CHANGE_PASSWORD = """
    mutation Change($oldPassword: String!, $newPassword: String!) {
        changePassword(oldPassword: $oldPassword, newPassword: $newPassword) { ok }
    }
"""

ADMIN_CREATE_USER = """
    mutation Create($username: String!, $password: String!, $email: String) {
        adminCreateUser(username: $username, password: $password, email: $email) { ok }
    }
"""


def user_with_password(password, **kwargs):
    user = UserFactory(**kwargs)
    user.set_password(password)
    user.save()
    return user


def invitation_for(membership):
    response = ApiClient(user=membership.user).post_graphql(
        CREATE_INVITATION, {'libraryId': str(membership.library.id)})
    return get_graphql_content(response)['data']['createLibraryInvitation']['invitation']['id']


@pytest.mark.parametrize('rule', list(REFUSED_PASSWORDS))
class TestPasswordRules:
    def test_create_user(self, db, rule):
        password, message = REFUSED_PASSWORDS[rule]
        errors = get_graphql_errors(ApiClient(user=AnonymousUser()).post_graphql(CREATE_USER, {
            'username': NEW_USERNAME, 'password': password, 'password1': password}))
        assert message in errors['errors'][0]['message']
        assert not User.objects.exists()

    def test_admin_create_user(self, db, rule):
        password, message = REFUSED_PASSWORDS[rule]
        staff = UserFactory(is_staff=True)
        errors = get_graphql_errors(ApiClient(user=staff).post_graphql(ADMIN_CREATE_USER, {
            'username': NEW_USERNAME, 'password': password}))
        assert message in errors['errors'][0]['message']
        assert not User.objects.filter(username=NEW_USERNAME).exists()

    def test_create_user_via_invitation(self, owner_membership, rule):
        password, message = REFUSED_PASSWORDS[rule]
        token = invitation_for(owner_membership)
        errors = get_graphql_errors(ApiClient(user=AnonymousUser()).post_graphql(
            CREATE_USER_VIA_INVITATION,
            {'token': token, 'username': NEW_USERNAME, 'password': password}))
        assert message in errors['errors'][0]['message']
        assert not User.objects.filter(username=NEW_USERNAME).exists()
        assert LibraryInvitation.get_valid(token) is not None

    def test_change_password(self, db, rule):
        password, message = REFUSED_PASSWORDS[rule]
        user = user_with_password(GOOD_PASSWORD, username=NEW_USERNAME)
        errors = get_graphql_errors(ApiClient(user=user).post_graphql(
            CHANGE_PASSWORD, {'oldPassword': GOOD_PASSWORD, 'newPassword': password}))
        assert message in errors['errors'][0]['message']
        user.refresh_from_db()
        assert user.check_password(GOOD_PASSWORD)


class TestPasswordRuleDetails:
    @pytest.mark.parametrize('field,value', [
        ('first_name', 'Bartholomew'),
        ('last_name', 'Featherstonehaugh'),
        ('email', 'marigold.pennyworth@example.com'),
    ])
    def test_new_password_is_compared_with_name_and_email(self, db, field, value):
        user = user_with_password(GOOD_PASSWORD, **{field: value})
        password = value.split('@')[0] + '1'
        errors = get_graphql_errors(ApiClient(user=user).post_graphql(
            CHANGE_PASSWORD, {'oldPassword': GOOD_PASSWORD, 'newPassword': password}))
        assert 'too similar to the' in errors['errors'][0]['message']

    def test_admin_create_user_compares_with_email(self, db):
        staff = UserFactory(is_staff=True)
        errors = get_graphql_errors(ApiClient(user=staff).post_graphql(ADMIN_CREATE_USER, {
            'username': 'someone', 'password': 'marigold.pennyworth1',
            'email': 'marigold.pennyworth@example.com'}))
        assert 'too similar to the email' in errors['errors'][0]['message']

    def test_create_user_checks_fields_match_first(self, db):
        errors = get_graphql_errors(ApiClient(user=AnonymousUser()).post_graphql(CREATE_USER, {
            'username': NEW_USERNAME, 'password': GOOD_PASSWORD, 'password1': 'short'}))
        assert 'do not match' in errors['errors'][0]['message']
        assert not User.objects.exists()

    def test_wrong_old_password_is_reported_before_new_password(self, db):
        user = user_with_password(GOOD_PASSWORD)
        content = get_graphql_content(ApiClient(user=user).post_graphql(
            CHANGE_PASSWORD, {'oldPassword': 'not-the-password', 'newPassword': 'a'}))
        assert content['data']['changePassword']['ok'] is False
        user.refresh_from_db()
        assert user.check_password(GOOD_PASSWORD)

    def test_existing_short_password_still_works_and_can_be_changed(self, db):
        user = user_with_password('short')
        content = get_graphql_content(ApiClient(user=AnonymousUser()).post_graphql("""
            mutation Login($username: String!, $password: String!) {
                tokenAuth(username: $username, password: $password) { token }
            }
        """, {'username': user.username, 'password': 'short'}))
        assert content['data']['tokenAuth']['token']
        content = get_graphql_content(ApiClient(user=user).post_graphql(
            CHANGE_PASSWORD, {'oldPassword': 'short', 'newPassword': GOOD_PASSWORD}))
        assert content['data']['changePassword']['ok'] is True
        user.refresh_from_db()
        assert user.check_password(GOOD_PASSWORD)


class TestCreateAdminFromEnv:
    def run(self, monkeypatch, password):
        monkeypatch.setenv('ADMIN_USERNAME', NEW_USERNAME)
        if password is None:
            monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
        else:
            monkeypatch.setenv('ADMIN_PASSWORD', password)
        call_command('create_admin_from_env')

    def test_good_password_creates_admin(self, db, monkeypatch):
        self.run(monkeypatch, GOOD_PASSWORD)
        user = User.objects.get(username=NEW_USERNAME)
        assert user.is_staff and user.has_set_personal_info
        assert user.check_password(GOOD_PASSWORD)

    @pytest.mark.parametrize('rule', list(REFUSED_PASSWORDS))
    def test_refused_password_creates_nothing(self, db, monkeypatch, capsys, rule):
        password, message = REFUSED_PASSWORDS[rule]
        with pytest.raises(SystemExit) as exit_info:
            self.run(monkeypatch, password)
        assert exit_info.value.code == 1
        assert message in capsys.readouterr().out
        assert not User.objects.exists()

    def test_missing_password_fails_for_new_admin(self, db, monkeypatch):
        with pytest.raises(SystemExit) as exit_info:
            self.run(monkeypatch, None)
        assert exit_info.value.code == 1
        assert not User.objects.exists()

    @pytest.mark.parametrize('password', [None, 'short', 'another-fine-passphrase'])
    def test_existing_user_is_left_alone(self, db, monkeypatch, capsys, password):
        user_with_password(GOOD_PASSWORD, username=NEW_USERNAME)
        self.run(monkeypatch, password)  # Returns normally, so exit status 0
        assert 'already exists' in capsys.readouterr().out
        assert User.objects.get().check_password(GOOD_PASSWORD)

    def test_user_created_concurrently_is_left_alone(self, db, monkeypatch, capsys):
        user_with_password(GOOD_PASSWORD, username=NEW_USERNAME)
        real_exists = QuerySet.exists
        missed = []

        def exists_missing_the_first_time(queryset):
            if queryset.model is User and not missed:
                missed.append(True)
                return False
            return real_exists(queryset)

        monkeypatch.setattr(QuerySet, 'exists', exists_missing_the_first_time)
        self.run(monkeypatch, 'another-fine-passphrase')  # Exit status 0
        assert missed
        assert 'already exists' in capsys.readouterr().out
        assert User.objects.get().check_password(GOOD_PASSWORD)

    def test_other_integrity_errors_still_fail(self, db, monkeypatch):
        def fail(*args, **kwargs):
            raise IntegrityError('some other constraint')

        monkeypatch.setattr(User, 'save', fail)
        with pytest.raises(IntegrityError):
            self.run(monkeypatch, GOOD_PASSWORD)


class TestCreateUserCommand:
    def test_refused_password_is_asked_for_again(self, db, monkeypatch, capsys):
        module = 'photonix.photos.management.commands.create_user'
        answers = iter(['password1234', GOOD_PASSWORD])
        monkeypatch.setattr(f'{module}.getpass', lambda prompt: next(answers))
        # Library assignment is interactive and not under test
        monkeypatch.setattr(f'{module}.Command.show_libraries_list', lambda self, user: None)
        call_command('create_user', username=NEW_USERNAME, password='short-pw-11')
        out = capsys.readouterr().out
        assert 'at least 12 characters' in out and 'too common' in out
        assert User.objects.get().check_password(GOOD_PASSWORD)

    def test_password_is_compared_with_the_username(self, db, monkeypatch, capsys):
        module = 'photonix.photos.management.commands.create_user'
        monkeypatch.setattr(f'{module}.getpass', lambda prompt: GOOD_PASSWORD)
        monkeypatch.setattr(f'{module}.Command.show_libraries_list', lambda self, user: None)
        call_command('create_user', username=NEW_USERNAME, password='carolsmithson1')
        assert 'too similar to the username' in capsys.readouterr().out
        assert User.objects.get().check_password(GOOD_PASSWORD)


# --- The first-run wizard ---

WIZARD_SIGNUP = """
    mutation Signup($username: String!, $password: String!, $password1: String!) {
        createUser(username: $username, password: $password, password1: $password1) {
            ok userId username
        }
    }
"""


def signup_input(username=NEW_USERNAME, password=GOOD_PASSWORD, confirm=None):
    return {'username': username, 'password': password, 'password1': confirm or password}


def library_input(user, name='Holidays', path='/data/photos'):
    return {'input': {'name': name, 'backendType': 'Lo', 'path': path, 'userId': str(user.pk)}}


class TestSetupWizard:
    OTHER_PASSWORD = 'amber-meadow-bicycle'

    def signed_up(self):
        """A browser that has done the first step, and the account it made."""
        client = ApiClient(user=AnonymousUser())
        get_graphql_content(client.post_graphql(WIZARD_SIGNUP, signup_input()))
        return client, User.objects.get()

    def refused(self, client, query, variables):
        return get_graphql_errors(client.post_graphql(query, variables))['errors'][0]['message']

    def assert_unchanged(self, user):
        user.refresh_from_db()
        assert User.objects.get(pk=user.pk).username == NEW_USERNAME
        assert user.check_password(GOOD_PASSWORD)

    @pytest.mark.parametrize('username, message', [
        ('', 'Username is required!'),
        ('   ', 'Username is required!'),
        ('x' * 151, 'Username is too long (maximum 150 characters)!'),
    ])
    def test_bad_username_is_refused(self, anonymous_client, username, message):
        assert self.refused(anonymous_client, WIZARD_SIGNUP, signup_input(username)) == message
        assert not User.objects.exists()

    def test_username_is_stripped(self, anonymous_client):
        content = get_graphql_content(anonymous_client.post_graphql(
            WIZARD_SIGNUP, signup_input(f'  {NEW_USERNAME} ')))
        assert content['data']['createUser']['username'] == NEW_USERNAME
        assert User.objects.get().username == NEW_USERNAME

    def test_resubmitting_edits_the_account(self, db):
        client, user = self.signed_up()
        elsewhere = get_refresh_token_model().objects.create(user=user)
        content = get_graphql_content(client.post_graphql(
            WIZARD_SIGNUP, signup_input(' renamed ', self.OTHER_PASSWORD)))
        assert content['data']['createUser']['userId'] == str(user.pk)
        user = User.objects.get()
        assert user.username == 'renamed' and user.is_staff
        assert user.check_password(self.OTHER_PASSWORD)
        elsewhere.refresh_from_db()
        assert elsewhere.revoked
        # The wizard carries on with the same session
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))

    def test_resubmitting_the_same_name_is_allowed(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(WIZARD_SIGNUP, signup_input()))
        assert User.objects.get().pk == user.pk

    @pytest.mark.parametrize('variables, message', [
        (signup_input('  '), 'Username is required!'),
        (signup_input('taken'), 'Username already exists!'),
        (signup_input('renamed', OTHER_PASSWORD, 'something-else-entirely'), 'do not match'),
        (signup_input('renamed', 'password1234'), 'too common'),
        (signup_input('carolsmithson', 'carolsmithson1'), 'too similar'),
    ])
    def test_edit_follows_the_rules_for_new_accounts(self, db, variables, message):
        client, user = self.signed_up()
        UserFactory(username='taken')
        assert message in self.refused(client, WIZARD_SIGNUP, variables)
        self.assert_unchanged(user)

    def test_anonymous_caller_cannot_edit(self, db):
        _, user = self.signed_up()
        message = self.refused(
            ApiClient(user=AnonymousUser()), WIZARD_SIGNUP,
            signup_input('renamed', self.OTHER_PASSWORD))
        assert 'first-run' in message
        self.assert_unchanged(user)

    def test_access_token_cannot_edit(self, db):
        _, user = self.signed_up()
        assert 'first-run' in self.refused(
            ApiClient(user=user), WIZARD_SIGNUP, signup_input('renamed', self.OTHER_PASSWORD))
        self.assert_unchanged(user)

    def test_session_not_started_by_setup_cannot_edit(self, db):
        user = user_with_password(
            GOOD_PASSWORD, username=NEW_USERNAME, has_configured_image_analysis=False)
        client = ApiClient(user=AnonymousUser())
        client.force_login(user, backend='django.contrib.auth.backends.ModelBackend')
        assert 'first-run' in self.refused(
            client, WIZARD_SIGNUP, signup_input('renamed', self.OTHER_PASSWORD))
        self.assert_unchanged(user)

    def test_finished_setup_cannot_be_edited(self, db):
        client, user = self.signed_up()
        user.has_configured_image_analysis = True
        user.save()
        assert 'first-run' in self.refused(
            client, WIZARD_SIGNUP, signup_input('renamed', self.OTHER_PASSWORD))
        self.assert_unchanged(user)

    def test_session_from_before_a_password_change_cannot_edit(self, db):
        client, user = self.signed_up()
        user.set_password(self.OTHER_PASSWORD)
        user.save()
        assert 'first-run' in self.refused(client, WIZARD_SIGNUP, signup_input('renamed'))
        assert User.objects.get().username == NEW_USERNAME

    def test_edit_overtaken_by_a_password_change_is_refused(self, db, monkeypatch):
        client, user = self.signed_up()

        def change_then_validate(password, account=None):
            User.objects.filter(pk=user.pk).update(password='newer-hash')

        monkeypatch.setattr('photonix.accounts.schema.validate_new_password', change_then_validate)
        assert self.refused(
            client, WIZARD_SIGNUP, signup_input('renamed', self.OTHER_PASSWORD)) == 'Not logged in'
        user = User.objects.get()
        assert (user.username, user.password) == (NEW_USERNAME, 'newer-hash')

    def test_demo_visitor_edits_only_their_own_account(self, db, monkeypatch):
        monkeypatch.setattr('photonix.accounts.schema.demo_mode_enabled', lambda: True)
        other = user_with_password(GOOD_PASSWORD, username='someone')
        client = ApiClient(user=AnonymousUser())
        get_graphql_content(client.post_graphql(WIZARD_SIGNUP, signup_input()))
        get_graphql_content(client.post_graphql(WIZARD_SIGNUP, signup_input('renamed')))
        assert sorted(User.objects.values_list('username', flat=True)) == ['renamed', 'someone']
        assert 'already exists' in self.refused(client, WIZARD_SIGNUP, signup_input('someone'))
        other.refresh_from_db()
        assert other.check_password(GOOD_PASSWORD)

    def test_resubmitting_edits_the_library(self, db):
        client, user = self.signed_up()
        first = get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        second = get_graphql_content(client.post_graphql(
            CREATE_LIBRARY, library_input(user, ' Family ', '/data/photos/family')))
        assert first['data'] == second['data']
        library = Library.objects.get()
        assert library.name == 'Family'
        assert library.paths.get().path == '/data/photos/family'
        assert LibraryUser.objects.get().owner

    def test_library_edit_keeps_the_folder_rules(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        assert 'Folder must be' in self.refused(
            client, CREATE_LIBRARY, library_input(user, 'Family', '/etc'))
        assert Library.objects.get().name == 'Holidays'
        assert LibraryPath.objects.get().path == '/data/photos'

    def test_library_edit_needs_a_site_admin(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        user.is_staff = False
        user.save()
        assert 'Only admins' in self.refused(client, CREATE_LIBRARY, library_input(user, 'Family'))
        assert Library.objects.get().name == 'Holidays'

    def test_setup_library_is_left_alone_by_others_and_afterwards(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        library = Library.objects.get()
        variables = library_input(user, 'Defaced', '/data/defaced')
        self.refused(ApiClient(user=AnonymousUser()), CREATE_LIBRARY, variables)
        self.refused(ApiClient(user=UserFactory(is_staff=True)), CREATE_LIBRARY, variables)
        user.has_configured_image_analysis = True
        user.save()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, variables))
        library.refresh_from_db()
        assert library.name == 'Holidays'
        assert library.paths.get().path == '/data/photos'

    def import_step(self, client, user, path=None):
        library = Library.objects.get()
        get_graphql_content(client.post_graphql("""
            mutation ($input: PhotoImportingInput!) {
                PhotoImporting(input: $input) { ok }
            }
        """, {'input': {
            'watchForChanges': True, 'addAnotherPath': bool(path), 'importPath': path or '',
            'userId': str(user.pk), 'libraryId': str(library.pk),
            'libraryPathId': str(library.paths.get(type='St').pk)}}))
        return list(library.paths.filter(type='Im').values_list('path', flat=True))

    def test_resubmitting_the_import_step_edits_the_import_folder(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        assert self.import_step(client, user, '/data/first') == ['/data/first']
        assert self.import_step(client, user, '/data/second') == ['/data/second']
        assert self.import_step(client, user) == []

    def test_only_the_setup_session_removes_import_folders(self, db):
        client, user = self.signed_up()
        get_graphql_content(client.post_graphql(CREATE_LIBRARY, library_input(user)))
        self.import_step(client, user, '/data/first')
        assert self.import_step(ApiClient(user=user), user) == ['/data/first']

    @pytest.mark.parametrize('name, message', [
        ('   ', 'Library name cannot be blank!'),
        ('x' * 129, 'Library name is too long (maximum 128 characters)!'),
    ])
    def test_library_name_rules(self, owner_membership, owner_client, name, message):
        library = owner_membership.library
        user = owner_membership.user
        user.is_staff = True
        user.save()
        for query, variables in (
                (CREATE_LIBRARY, {'input': {'name': name, 'backendType': 'Lo', 'path': '/data/photos'}}),
                (CREATE_LIBRARY, library_input(user, name)),
                (UPDATE_LIBRARY, {'input': {'libraryId': str(library.id), 'name': name}})):
            assert self.refused(owner_client, query, variables) == message
        assert Library.objects.get().name == library.name
