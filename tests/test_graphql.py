
import datetime
import os
from pathlib import Path
import unittest
from unittest import mock

from asgiref.sync import async_to_sync
from django.contrib.auth import authenticate
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from graphql_jwt.refresh_token.utils import get_refresh_token_model
from graphql_jwt.shortcuts import create_refresh_token
import pytest

from .conftest import ApiClient
from .factories import LibraryUserFactory, UserFactory
from .utils import get_graphql_content
from photonix.photos.models import Tag, PhotoTag, Library, LibraryPath, Photo
from photonix.photos.utils.db import record_photo
from photonix.accounts.models import User
from photonix.accounts.sessions import revoke_refresh_tokens


class TestGraphQL(unittest.TestCase):
    """Test cases for graphql API's."""

    _library_user = None
    _library = None

    def setUp(self):
        """Make user login before each test case run."""
        super().setUp()
        login_mutation = """
            mutation TokenAuth($username: String!, $password: String!) {
                tokenAuth(username: $username, password: $password) {
                  token
                  refreshToken
                }
              }
        """
        self.api_client.post_graphql(login_mutation, {
            'username': self.defaults['user'].username,
            'password': self.defaults['password']})

    @pytest.fixture(autouse=True)
    def defaults_values(self, db, api_client):
        """Created default user and library."""
        self.api_client = api_client
        self._library_user = LibraryUserFactory()
        self._library = self._library_user.library

        user = self._library_user.user
        user.set_password('quiet-harbour-lantern')
        user.save()

        LibraryPath.objects.create(library=self._library, type="St", backend_type='Lo', path='/data/photos/')
        snow_path = str(Path(__file__).parent / 'photos' / 'snow.jpg')
        snow_photo = record_photo(snow_path, self._library)

        tree_path = str(Path(__file__).parent / 'photos' / 'tree.jpg')
        tree_photo = record_photo(tree_path, self._library)

        self.defaults = {
            'library_user': self._library_user,
            'library': self._library,
            'user': user,
            'snow_photo': snow_photo,
            'tree_photo': tree_photo,
            'password': 'quiet-harbour-lantern',
        }

    def test_user_login_environment(self):
        """Test user logged in successfully or not."""
        environment_query = """
            query{
                environment {
                  demo
                  firstRun
                  form
                  userId
                  libraryId
                  libraryPathId
                }
            }
        """
        response = self.api_client.post_graphql(environment_query)
        assert response.status_code == 200
        data = get_graphql_content(response)
        self.assertFalse(data['data']['environment']['firstRun'])

    def test_environment_analysis_disabled_only_in_demo_with_classification_disabled(self):
        """analysisDisabled means stored-results mode: DEMO on and CLASSIFICATION_DISABLED=1."""
        query = 'query { environment { analysisDisabled } }'
        cases = [
            (True, '1', None, True),
            (True, '0', None, False),
            (True, None, None, False),
            (False, '1', None, False),  # ML in another container, toggles still work
            (False, None, None, False),
            (True, '1', 'dev', False),  # dev runs real classifiers
        ]
        for demo, disabled, env, expected in cases:
            with self.subTest(demo=demo, classification_disabled=disabled, env=env):
                with mock.patch('photonix.accounts.schema.demo_mode_enabled', return_value=demo), \
                        mock.patch.dict(os.environ):
                    os.environ.pop('CLASSIFICATION_DISABLED', None)
                    os.environ.pop('ENV', None)
                    if env is not None:
                        os.environ['ENV'] = env
                    if disabled is not None:
                        os.environ['CLASSIFICATION_DISABLED'] = disabled
                    response = self.api_client.post_graphql(query)
                data = get_graphql_content(response)
                assert data['data']['environment']['analysisDisabled'] is expected
        # TODO: Test to make sure the user is actually logged in here - userId etc. should be set

    def test_get_photo(self):
        # self.api_client.set_user(self.defaults['user'])
        query = """
            query PhotoQuery($id: UUID) {
                photo(id: $id) {
                    url
                }
            }
        """
        response = self.api_client.post_graphql(query, {'id': str(self.defaults['snow_photo'].id)})
        assert response.status_code == 200
        data = get_graphql_content(response)
        assert data['data']['photo']['url'].startswith('/thumbnails')

    def test_get_photos(self):
        # self.api_client.set_user(self.defaults['user'])
        query = """
            {
                allPhotos {
                    edges {
                        node {
                            url
                        }
                    }
                }
            }
        """
        response = self.api_client.post_graphql(query, {'id': str(self.defaults['snow_photo'].id)})
        assert response.status_code == 200
        data = get_graphql_content(response)
        assert len(data['data']['allPhotos']['edges']) == 2
        assert data['data']['allPhotos']['edges'][0]['node']['url'].startswith('/thumbnails')

    def test_filter_photos(self):
        tree_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['snow_photo'], tag=tree_tag, confidence=1.0)
        multi_filter = 'library_id:{0} tag:{1}'.format(self.defaults['library'].id,tree_tag.id)
        # self.api_client.set_user(self.defaults['user'])
        query = """
            query PhotoQuery($filters: String) {
                allPhotos(multiFilter: $filters) {
                    edges {
                        node {
                            id
                        }
                    }
                }
            }
        """
        response = self.api_client.post_graphql(query, {'filters': multi_filter})

        assert response.status_code == 200
        data = get_graphql_content(response)
        assert len(data['data']['allPhotos']['edges']) == 1
        assert data['data']['allPhotos']['edges'][0]['node']['id'] == str(self.defaults['snow_photo'].id)

        # Add 'Tree' tag to another photo. Querying again should return 2 photos
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=tree_tag, confidence=1.0)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})

        assert response.status_code == 200
        data = get_graphql_content(response)
        assert len(data['data']['allPhotos']['edges']) == 2

        # Add 'Tree' to the last photo again (allowed). Querying should not return duplicates
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=tree_tag, confidence=0.9)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        assert response.status_code == 200
        data = get_graphql_content(response)
        assert len(data['data']['allPhotos']['edges']) == 2

    def test_photos_around_honours_multi_filter(self):
        """photosAround navigation must stay within the active filter context."""
        Photo.objects.update(thumbnailed_version=1)  # photosAround hides unthumbnailed photos
        tree_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        PhotoTag.objects.get_or_create(photo=self.defaults['snow_photo'], tag=tree_tag, confidence=1.0)

        query = """
            query PhotosAround($photoId: UUID!, $multiFilter: String) {
                photosAround(photoId: $photoId, multiFilter: $multiFilter) {
                    photoIds
                    currentIndex
                }
            }
        """
        # Without a filter both photos are navigable
        response = self.api_client.post_graphql(
            query, {'photoId': str(self.defaults['snow_photo'].id)})
        assert response.status_code == 200
        data = get_graphql_content(response)
        photo_ids = data['data']['photosAround']['photoIds']
        assert str(self.defaults['snow_photo'].id) in photo_ids
        assert str(self.defaults['tree_photo'].id) in photo_ids

        # With a tag filter only matching photos (plus the target) remain
        multi_filter = 'library_id:{0} tag:{1}'.format(self.defaults['library'].id, tree_tag.id)
        response = self.api_client.post_graphql(
            query, {'photoId': str(self.defaults['snow_photo'].id), 'multiFilter': multi_filter})
        assert response.status_code == 200
        data = get_graphql_content(response)
        photo_ids = data['data']['photosAround']['photoIds']
        assert photo_ids == [str(self.defaults['snow_photo'].id)]
        assert data['data']['photosAround']['currentIndex'] == 0

    def test_all_libraries(self):
        """Test list of libraries."""
        query = """
            {
                allLibraries {
                    id
                    name
                }
            }
        """
        response = self.api_client.post_graphql(query)
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert len(data['data']['allLibraries']) == 1
        self.assertEqual(data['data']['allLibraries'][0]['id'], str(self.defaults['library'].id), "Library id not matched.")
        self.assertEqual(data['data']['allLibraries'][0]['name'], self.defaults['library'].name, "Library name not matched.")

    def test_user_profile_data(self):
        """Test profile data."""
        query = """
            {
                profile {
                  id
                  username
                  email
                }
            }
        """
        response = self.api_client.post_graphql(query)
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertEqual(data['data']['profile']['id'], str(self.defaults['user'].id), "user id not matched.")
        self.assertEqual(data['data']['profile']['username'], self.defaults['user'].username, "username not matched.")
        self.assertEqual(data['data']['profile']['email'], self.defaults['user'].email, "email not matched.")

    def test_library_setting_data(self):
        """Test library setting data."""
        query = """
            query LibrarySetting($libraryId: UUID) {
                librarySetting(libraryId: $libraryId) {
                  library {
                    name
                    classificationColorEnabled
                    classificationStyleEnabled
                    classificationObjectEnabled
                    classificationLocationEnabled
                    classificationFaceEnabled
                    classificationEventEnabled
                    classificationClipEnabled
                  }
                  sourceFolder
                }
            }
        """
        response = self.api_client.post_graphql(query, {'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertEqual(data['data']['librarySetting']['library']['name'], self.defaults['library'].name)
        self.assertTrue(data['data']['librarySetting']['library']['classificationColorEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationStyleEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationObjectEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationLocationEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationFaceEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationEventEnabled'])
        self.assertTrue(data['data']['librarySetting']['library']['classificationClipEnabled'])
        self.assertEqual(data['data']['librarySetting']['sourceFolder'], self.defaults['library'].paths.all()[0].path)

    def test_library_update_style_enabled_mutation(self):
        """Test library updateStyleEnabled mutation response."""
        mutation = """
            mutation updateStyleEnabled(
                $classificationStyleEnabled: Boolean!
                $libraryId: ID
              ) {
                updateStyleEnabled(
                  input: {
                    classificationStyleEnabled: $classificationStyleEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationStyleEnabled
                }
              }
        """
        response = self.api_client.post_graphql(mutation, {'classificationStyleEnabled':True,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert tuple(tuple(data.values())[0].values())[0].get('classificationStyleEnabled')

    def test_library_update_event_enabled_mutation(self):
        """Test library updateEventEnabled mutation response."""
        mutation = """
            mutation updateEventEnabled(
                $classificationEventEnabled: Boolean!
                $libraryId: ID
              ) {
                updateEventEnabled(
                  input: {
                    classificationEventEnabled: $classificationEventEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationEventEnabled
                }
              }
        """
        response = self.api_client.post_graphql(mutation, {'classificationEventEnabled':True,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert tuple(tuple(data.values())[0].values())[0].get('classificationEventEnabled')

    def test_library_update_clip_enabled_mutation(self):
        """Test library updateClipEnabled mutation response."""
        mutation = """
            mutation updateClipEnabled(
                $classificationClipEnabled: Boolean!
                $libraryId: ID
              ) {
                updateClipEnabled(
                  input: {
                    classificationClipEnabled: $classificationClipEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationClipEnabled
                }
              }
        """
        response = self.api_client.post_graphql(mutation, {'classificationClipEnabled':True,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert tuple(tuple(data.values())[0].values())[0].get('classificationClipEnabled')

    def test_library_update_color_enabled_mutation(self):
        """Test library updateColorEnabled mutation response."""
        mutation = """
            mutation updateColorEnabled(
                $classificationColorEnabled: Boolean!
                $libraryId: ID
              ) {
                updateColorEnabled(
                  input: {
                    classificationColorEnabled: $classificationColorEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationColorEnabled
                }
            }
        """
        response = self.api_client.post_graphql(mutation, {'classificationColorEnabled':True,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert tuple(tuple(data.values())[0].values())[0].get('classificationColorEnabled')

    def test_library_update_location_enabled_mutation(self):
        """Test library updateLocationEnabled mutation response."""
        mutation = """
            mutation updateLocationEnabled(
                $classificationLocationEnabled: Boolean!
                $libraryId: ID
              ) {
                updateLocationEnabled(
                  input: {
                    classificationLocationEnabled: $classificationLocationEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationLocationEnabled
                }
            }
        """
        response = self.api_client.post_graphql(mutation, {'classificationLocationEnabled':False,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertFalse(tuple(tuple(data.values())[0].values())[0].get('classificationLocationEnabled'))

    def test_library_update_object_enabled_mutation(self):
        """Test library updateObjectEnabled mutation response."""
        mutation = """
            mutation updateObjectEnabled(
                $classificationObjectEnabled: Boolean!
                $libraryId: ID
              ) {
                updateObjectEnabled(
                  input: {
                    classificationObjectEnabled: $classificationObjectEnabled
                    libraryId: $libraryId
                  }
                ) {
                  classificationObjectEnabled
                }
            }
        """
        response = self.api_client.post_graphql(mutation, {'classificationObjectEnabled':False,'libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertFalse(tuple(tuple(data.values())[0].values())[0].get('classificationObjectEnabled'))

    def test_library_update_source_folder_mutation(self):
        """Test library updateSourceFolder mutation response."""
        mutation = """
            mutation updateSourceFolder($sourceFolder: String!, $libraryId: ID) {
                updateSourceFolder(
                  input: { sourceFolder: $sourceFolder, libraryId: $libraryId }
                ) {
                  sourceFolder
                }
            }
        """
        response = self.api_client.post_graphql(mutation, {'sourceFolder': '/data/photos/','libraryId': str(self.defaults['library'].id)})
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertEqual(tuple(tuple(data.values())[0].values())[0].get('sourceFolder'),self.defaults['library'].paths.all()[0].path)

    def test_change_password_mutation(self):
        """Test change password mutation response."""
        mutation = """
            mutation changePassword (
                $oldPassword: String!,
                $newPassword: String!
              ) {
                  changePassword(oldPassword:$oldPassword,newPassword:$newPassword) {
                    ok
                }
              }
        """
        response = self.api_client.post_graphql(mutation, {'oldPassword': self.defaults['password'],'newPassword': 'amber-meadow-bicycle'})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert tuple(tuple(data.values())[0].values())[0].get('ok')

    CHANGE_PASSWORD = """
        mutation changePassword($oldPassword: String!, $newPassword: String!) {
            changePassword(oldPassword: $oldPassword, newPassword: $newPassword) { ok refreshToken }
        }
    """
    NEW_PASSWORD = 'amber-meadow-bicycle'

    def change_password(self, old_password, new_password=NEW_PASSWORD):
        response = self.api_client.post_graphql(
            self.CHANGE_PASSWORD, {'oldPassword': old_password, 'newPassword': new_password})
        return get_graphql_content(response)['data']['changePassword']

    def refresh(self, token):
        """Refresh as a separate device. Returns the response's JSON."""
        return ApiClient(user=AnonymousUser()).post_graphql("""
            mutation Refresh($token: String!) {
                refreshToken(refreshToken: $token) { token refreshToken }
            }
        """, {'token': token}).json()

    def assert_live(self, token):
        """Checked in the database because refreshing would use the token up."""
        assert get_refresh_token_model().objects.filter(token=token, revoked__isnull=True).exists()

    def assert_refused(self, token):
        assert self.refresh(token)['errors'][0]['message'] == 'Invalid refresh token'

    def later(self, **delta):
        return mock.patch('django.utils.timezone.now', return_value=timezone.now() + datetime.timedelta(**delta))

    def swap(self, token):
        """Refresh and return the refresh token that comes back."""
        response = self.refresh(token)
        assert 'errors' not in response
        return response['data']['refreshToken']['refreshToken']

    def revoke(self, token):
        """Log out as a separate device."""
        response = ApiClient(user=AnonymousUser()).post_graphql("""
            mutation Revoke($token: String!) { revokeToken(refreshToken: $token) { revoked } }
        """, {'token': token})
        assert 'errors' not in response.json()

    def test_refresh_can_be_repeated_if_the_new_token_never_arrived(self):
        """As when the page is reloaded before the browser stores the new token."""
        token = create_refresh_token(self.defaults['user']).get_token()
        new_token = self.swap(token)
        assert new_token != token
        count = get_refresh_token_model().objects.count()
        with self.later(seconds=50):
            assert self.swap(token) == new_token
        assert get_refresh_token_model().objects.count() == count
        self.assert_live(new_token)
        # Repeating it doesn't extend the time allowed
        with self.later(seconds=70):
            self.assert_refused(token)

    def test_repeated_refresh_follows_later_swaps(self):
        first = create_refresh_token(self.defaults['user']).get_token()
        third = self.swap(self.swap(first))
        assert self.swap(first) == third
        self.assert_live(third)

    def test_logging_out_ends_every_token_of_the_session(self):
        other_device = create_refresh_token(self.defaults['user']).get_token()
        other_user = create_refresh_token(UserFactory()).get_token()
        for logged_out_with in ('newest', 'older'):
            with self.subTest(logged_out_with):
                tokens = [create_refresh_token(self.defaults['user']).get_token()]
                for _ in range(2):
                    tokens.append(self.swap(tokens[-1]))
                self.revoke(tokens[-1] if logged_out_with == 'newest' else tokens[0])
                for token in tokens:
                    self.assert_refused(token)
                self.assert_live(other_device)
                self.assert_live(other_user)

    def test_change_password_also_ends_replaced_tokens(self):
        token = create_refresh_token(self.defaults['user']).get_token()
        new_token = self.swap(token)
        assert self.change_password(self.defaults['password'])['ok'] is True
        self.assert_refused(token)
        self.assert_refused(new_token)

    def test_deactivating_also_ends_replaced_tokens(self):
        target = UserFactory()
        token = create_refresh_token(target).get_token()
        new_token = self.swap(token)
        get_graphql_content(ApiClient(user=UserFactory(is_staff=True)).post_graphql("""
            mutation Deactivate($userId: ID!) {
                adminSetUserActive(userId: $userId, isActive: false) { ok }
            }
        """, {'userId': str(target.id)}))
        self.assert_refused(token)
        self.assert_refused(new_token)

    def test_revoked_token_stays_refused_if_the_clock_steps_back(self):
        token = create_refresh_token(self.defaults['user']).get_token()
        revoke_refresh_tokens(self.defaults['user'])
        with self.later(hours=-1):
            self.assert_refused(token)

    def test_expired_refresh_token_is_refused(self):
        token = create_refresh_token(self.defaults['user']).get_token()
        get_refresh_token_model().objects.filter(token=token).update(
            created=timezone.now() - datetime.timedelta(days=366))
        assert self.refresh(token)['errors'][0]['message'] == 'Refresh token is expired'

    def test_refresh_sets_the_cookies(self):
        client = ApiClient(user=AnonymousUser())
        token = create_refresh_token(self.defaults['user']).get_token()
        for _ in range(2):  # The second is a repeat within the grace period
            data = client.post_graphql("""
                mutation Refresh($token: String!) {
                    refreshToken(refreshToken: $token) { token refreshToken }
                }
            """, {'token': token}).json()['data']['refreshToken']
            assert client.cookies['JWT'].value == data['token']
            assert client.cookies['JWT-refresh-token'].value == data['refreshToken']

    def test_refresh_overtaken_by_a_password_change_is_refused(self):
        user = self.defaults['user']
        token = create_refresh_token(user).get_token()

        def change_password_then_lock(pk):
            other = User.objects.get(pk=user.pk)
            other.set_password(self.NEW_PASSWORD)
            other.save()
            return User.objects.select_for_update().filter(pk=pk)

        with mock.patch('photonix.accounts.sessions._locked_user', change_password_then_lock):
            self.assert_refused(token)

    def test_change_password_ends_other_sessions(self):
        other_device = create_refresh_token(self.defaults['user']).get_token()
        other_user = create_refresh_token(UserFactory()).get_token()
        result = self.change_password(self.defaults['password'])
        assert result['ok'] is True
        self.assert_refused(other_device)
        self.assert_live(other_user)

    def test_change_password_keeps_this_session(self):
        token = self.change_password(self.defaults['password'])['refreshToken']
        refreshed = self.refresh(token)
        assert 'errors' not in refreshed
        assert refreshed['data']['refreshToken']['token']

    def test_change_password_with_wrong_old_password_keeps_sessions(self):
        token = create_refresh_token(self.defaults['user']).get_token()
        tokens = get_refresh_token_model().objects.count()
        assert self.change_password('not-the-password') == {'ok': False, 'refreshToken': None}
        self.assert_live(token)
        assert get_refresh_token_model().objects.count() == tokens

    def test_refused_new_password_keeps_sessions(self):
        token = create_refresh_token(self.defaults['user']).get_token()
        response = self.api_client.post_graphql(
            self.CHANGE_PASSWORD, {'oldPassword': self.defaults['password'], 'newPassword': 'password1234'})
        assert 'too common' in response.json()['errors'][0]['message']
        self.assert_live(token)

    def test_change_password_requires_login(self):
        response = ApiClient(user=AnonymousUser()).post_graphql(
            self.CHANGE_PASSWORD, {'oldPassword': '', 'newPassword': self.NEW_PASSWORD})
        assert 'do not have permission' in response.json()['errors'][0]['message']

    def test_saving_user_without_password_change_keeps_sessions(self):
        user = self.defaults['user']
        token = create_refresh_token(user).get_token()
        user.first_name = 'Priya'
        user.save()
        User.objects.get(pk=user.pk).save()
        self.assert_live(token)

    def test_password_hash_upgrade_at_sign_in_keeps_sessions(self):
        user = self.defaults['user']
        token = create_refresh_token(user).get_token()
        old_hash = PBKDF2PasswordHasher().encode(self.defaults['password'], 'saltsaltsaltsaltsaltsa', iterations=1000)
        User.objects.filter(pk=user.pk).update(password=old_hash)
        response = ApiClient(user=AnonymousUser()).post_graphql("""
            mutation Login($username: String!, $password: String!) {
                tokenAuth(username: $username, password: $password) { token }
            }
        """, {'username': user.username, 'password': self.defaults['password']})
        assert get_graphql_content(response)['data']['tokenAuth']['token']
        user.refresh_from_db()
        assert user.password != old_hash
        self.assert_live(token)

    def test_setting_password_outside_graphql_ends_sessions(self):
        user = User.objects.get(pk=self.defaults['user'].pk)
        saves = {
            'save': user.save,
            'update_fields': lambda: user.save(update_fields=['password']),
            'asave': lambda: async_to_sync(user.asave)(),
        }
        for name, save in saves.items():
            with self.subTest(name):
                token = create_refresh_token(user).get_token()
                user.set_password(self.NEW_PASSWORD)
                save()
                self.assert_refused(token)

    def test_sessions_end_when_the_new_password_is_stored(self):
        user = User.objects.get(pk=self.defaults['user'].pk)
        token = create_refresh_token(user).get_token()
        user.set_password(self.NEW_PASSWORD)
        user.save(update_fields=['first_name'])
        self.assert_live(token)
        user.save()
        self.assert_refused(token)

    def test_password_is_not_stored_if_sessions_cannot_be_ended(self):
        user = User.objects.get(pk=self.defaults['user'].pk)
        user.set_password(self.NEW_PASSWORD)
        with mock.patch('photonix.accounts.models.revoke_refresh_tokens', side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                user.save()
        assert User.objects.get(pk=user.pk).check_password(self.defaults['password'])

        # Trying again still ends them
        token = create_refresh_token(user).get_token()
        user.save()
        assert User.objects.get(pk=user.pk).check_password(self.NEW_PASSWORD)
        self.assert_refused(token)

    def test_switching_an_account_off_or_on_ends_sessions(self):
        target = UserFactory()
        token = create_refresh_token(target).get_token()
        staff = ApiClient(user=UserFactory(is_staff=True))

        def set_active(is_active):
            get_graphql_content(staff.post_graphql("""
                mutation SetActive($userId: ID!, $isActive: Boolean!) {
                    adminSetUserActive(userId: $userId, isActive: $isActive) { ok }
                }
            """, {'userId': str(target.id), 'isActive': is_active}))

        set_active(False)
        assert get_refresh_token_model().objects.get(token=token).revoked
        # A session left from when the account was switched off some other way
        token = create_refresh_token(target).get_token()
        set_active(True)
        self.assert_refused(token)

    def sign_in(self, client, password):
        return client.post_graphql("""
            mutation Login($username: String!, $password: String!) {
                tokenAuth(username: $username, password: $password) { token refreshToken }
            }
        """, {'username': self.defaults['user'].username, 'password': password})

    def test_sign_in_overtaken_by_an_account_change_is_refused(self):
        def change_password(user):
            user.set_password(self.NEW_PASSWORD)
            user.save()

        def deactivate(user):
            User.objects.filter(pk=user.pk).update(is_active=False)

        for change in (change_password, deactivate):
            with self.subTest(change.__name__):
                def authenticate_then_change(*args, **kwargs):
                    user = authenticate(*args, **kwargs)
                    change(User.objects.get(pk=user.pk))
                    return user

                before = get_refresh_token_model().objects.count()
                client = ApiClient(user=AnonymousUser())
                with mock.patch('graphql_jwt.decorators.authenticate', authenticate_then_change):
                    response = self.sign_in(client, self.defaults['password'])
                wrong_password = self.sign_in(ApiClient(user=AnonymousUser()), 'not-the-password')
                assert response.json() == wrong_password.json()
                assert response.json()['errors'][0]['message'] == 'Please enter valid credentials'
                assert not client.cookies.get('JWT') and not client.cookies.get('JWT-refresh-token')
                assert response.wsgi_request.user.is_anonymous
                assert get_refresh_token_model().objects.count() == before

    def test_password_change_overtaken_by_another_is_refused(self):
        user = self.defaults['user']

        def authenticate_then_change(*args, **kwargs):
            authenticated = authenticate(*args, **kwargs)
            other = User.objects.get(pk=user.pk)
            other.set_password(self.NEW_PASSWORD)
            other.save()
            return authenticated

        with mock.patch('photonix.accounts.schema.authenticate', authenticate_then_change):
            result = self.change_password(self.defaults['password'], 'velvet-canyon-teapot')
        assert result == {'ok': False, 'refreshToken': None}
        assert User.objects.get(pk=user.pk).check_password(self.NEW_PASSWORD)

    def test_password_is_not_changed_if_this_session_cannot_be_renewed(self):
        with mock.patch('photonix.accounts.schema.create_refresh_token', side_effect=RuntimeError):
            response = self.api_client.post_graphql(
                self.CHANGE_PASSWORD,
                {'oldPassword': self.defaults['password'], 'newPassword': self.NEW_PASSWORD})
        assert response.json()['errors']
        assert User.objects.get(pk=self.defaults['user'].pk).check_password(self.defaults['password'])

    def test_hash_upgrade_does_not_overwrite_a_newer_password(self):
        user = self.defaults['user']

        def old_hash(password):
            return PBKDF2PasswordHasher().encode(password, 'saltsaltsaltsaltsaltsa', iterations=1000)

        stale = User.objects.get(pk=user.pk)
        stale.password = old_hash(self.defaults['password'])
        user.set_password(self.NEW_PASSWORD)
        user.save()
        stale.check_password(self.defaults['password'])
        assert User.objects.get(pk=user.pk).password == user.password
        assert stale.password != user.password

        # Upgraded by another sign-in first: same password, so its hash is adopted
        stale.password = old_hash(self.NEW_PASSWORD)
        assert stale.check_password(self.NEW_PASSWORD)
        assert stale.password == user.password

    def test_photo_rating_mutation(self):
        """Test photo rating mutation response."""
        mutation = """
            mutation photoRating(
               $photoId: ID!,$starRating:Int!,
               ) {
                photoRating(photoId: $photoId,starRating:$starRating) {
                    photo {
                      starRating
                      aperture
                      takenBy
                      flash
                    }
                }
            }
        """
        response = self.api_client.post_graphql(mutation, {'photoId': self.defaults['snow_photo'].id,'starRating':4})
        data = get_graphql_content(response)
        assert response.status_code == 200
        self.assertEqual(tuple(tuple(tuple(data.values())[0].values())[0].values())[0].get('starRating'),4)
        self.assertEqual(tuple(tuple(tuple(data.values())[0].values())[0].values())[0].get('aperture'), str(self.defaults['snow_photo'].aperture))

    def test_create_generic_tag_mutation(self):
        """Test create_generic_tag mutation response."""
        mutation = """
            mutation createGenericTag(
                $name: String!,
                $photoId: ID!
              ) {
                createGenericTag(name: $name, photoId: $photoId) {
                  ok
                  photoTagId
                  tagId
                  name
                }
            }
        """
        response = self.api_client.post_graphql(
            mutation, {'name': 'snow-photo', 'photoId': self.defaults['snow_photo'].id})
        data = get_graphql_content(response)
        created_generic_tag_obj = Tag.objects.get(name='snow-photo')
        assert tuple(tuple(data.values())[0].values())[0].get('ok')
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('photoTagId'),
            str(created_generic_tag_obj.photo_tags.all()[0].id))
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('tagId'),
            str(created_generic_tag_obj.id))
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('name'),
            'snow-photo')

    def test_remove_generic_tag_mutation(self):
        """Test remove_generic_tag mutation response."""
        mutation = """
            mutation createGenericTag(
                $name: String!,
                $photoId: ID!
              ) {
                createGenericTag(name: $name, photoId: $photoId) {
                  ok
                  photoTagId
                  tagId
                  name
                }
            }
        """
        response = self.api_client.post_graphql(
            mutation, {'name': 'snow-photo', 'photoId': self.defaults['snow_photo'].id})
        data = get_graphql_content(response)
        created_generic_tag_obj = Tag.objects.get(name='snow-photo')
        assert tuple(tuple(data.values())[0].values())[0].get('ok')
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('photoTagId'),
            str(created_generic_tag_obj.photo_tags.all()[0].id))
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('tagId'),
            str(created_generic_tag_obj.id))
        self.assertEqual(
            tuple(tuple(data.values())[0].values())[0].get('name'),
            'snow-photo')

        mutation = """
            mutation removeGenericTag(
                $tagId: ID!,
                $photoId: ID!
              ) {
                removeGenericTag(tagId:$tagId, photoId:$photoId) {
                  ok
                }
              }
        """
        response = self.api_client.post_graphql(
            mutation, {'tagId': created_generic_tag_obj.id, 'photoId': self.defaults['snow_photo'].id})
        data = get_graphql_content(response)
        assert tuple(tuple(data.values())[0].values())[0].get('ok')
        self.assertFalse(Photo.objects.get(id=self.defaults['snow_photo'].id).photo_tags.filter(id=created_generic_tag_obj.id))
        self.assertFalse(Tag.objects.filter(id=created_generic_tag_obj.id))

    def test_get_photo_detail_api(self):
        """Test valid resposne of get photo api."""
        query = """
            query Photo($id: UUID) {
                photo(id: $id) {
                  id
                  takenAt
                  takenBy
                  aperture
                  exposure
                  isoSpeed
                  focalLength
                  flash
                  meteringMode
                  driveMode
                  shootingMode
                  starRating
                  camera {
                    id
                    make
                    model
                  }
                  lens {
                    id
                    name
                  }
                  location
                  altitude
                  url
                  locationTags {
                    id
                    tag {
                      id
                      name
                      parent {
                        id
                      }
                    }
                  }
                  objectTags {
                    id
                    tag {
                      name
                    }
                    positionX
                    positionY
                    sizeX
                    sizeY
                  }
                  colorTags {
                    id
                    tag {
                      name
                    }
                    significance
                  }
                  styleTags {
                    id
                    tag {
                      name
                    }
                  }
                  genericTags {
                    id
                    tag {
                      id
                      name
                    }
                  }
                  width
                  height
                }
              }
        """
        tree_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=tree_tag, confidence=1.0)
        response = self.api_client.post_graphql(query, {'id': str(self.defaults['tree_photo'].id)})
        assert response.status_code == 200
        data = get_graphql_content(response)
        self.assertEqual(data['data']['photo']['id'], str(self.defaults['tree_photo'].id))
        self.assertEqual(data['data']['photo']['aperture'], str(self.defaults['tree_photo'].aperture))
        self.assertEqual(data['data']['photo']['exposure'], self.defaults['tree_photo'].exposure)
        self.assertEqual(data['data']['photo']['isoSpeed'], self.defaults['tree_photo'].iso_speed)
        self.assertEqual(str(data['data']['photo']['focalLength']), self.defaults['tree_photo'].focal_length)
        self.assertEqual(data['data']['photo']['meteringMode'], self.defaults['tree_photo'].metering_mode)
        self.assertFalse(data['data']['photo']['flash'])
        self.assertEqual(data['data']['photo']['camera']['id'], str(self.defaults['tree_photo'].camera.id))
        self.assertEqual(data['data']['photo']['width'], self.defaults['tree_photo'].dimensions[0])
        self.assertEqual(data['data']['photo']['height'], self.defaults['tree_photo'].dimensions[1])
        self.assertEqual(data['data']['photo']['objectTags'][0]['id'], str(tree_photo_tag.id))
        self.assertEqual(data['data']['photo']['objectTags'][0]['tag']['name'], tree_tag.name)
        assert data['data']['photo']['url'].startswith('/thumbnails')

    def test_filter_photos_by_date_api(self):
        """Test photo filtering API by passing date with all scenarios."""
        tree_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=tree_tag, confidence=1.0)
        taken_at_date = self.defaults['snow_photo'].taken_at
        # Filter photos by current year only example 'library_id:{0} 2021'
        multi_filter = 'library_id:{0} {1}'.format(self.defaults['library'].id, taken_at_date.year)
        query = """
            query Photos($filters: String) {
                allPhotos(multiFilter: $filters) {
                  edges {
                    node {
                      id
                      location
                      starRating
                    }
                  }
                }
            }
        """
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 2)
        self.assertEqual(data['data']['allPhotos']['edges'][1]['node']['id'], str(self.defaults['snow_photo'].id))
        self.assertEqual(data['data']['allPhotos']['edges'][0]['node']['id'], str(self.defaults['tree_photo'].id))
        # Filter photos by month name only example 'library_id:{0} March 2017'
        multi_filter = 'library_id:{0} {1} {2}'.format(self.defaults['library'].id, taken_at_date.strftime('%B').lower(),taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

        # Filter photos by first 3 letter of month name only example 'library_id:{0} Mar' 2017
        multi_filter = 'library_id:{0} {1} {2}'.format(self.defaults['library'].id, taken_at_date.strftime('%b').lower(), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

        # Filter photos by date and current month name. example 'library_id:{0} March 18 2017'
        multi_filter = 'library_id:{0} {1} {2} {3}'.format(self.defaults['library'].id, taken_at_date.strftime('%b').lower(), taken_at_date.strftime("%d"), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

        # Filter photos by date and current month name and year example 'library_id:{0} 18 March 2021'.
        multi_filter = 'library_id:{0} {1} {2} {3}'.format(self.defaults['library'].id, taken_at_date.strftime("%d"), taken_at_date.strftime('%b').lower(), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

        # Filter photos by date having some other words like in of etc example 'library_id:{0} party in mar 2021'.
        multi_filter = 'library_id:{0} party in {1} {2}'.format(self.defaults['library'].id, taken_at_date.strftime('%b').lower(), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 0)# Because photos having this date but any photo not having party tag.

        # Filter photos by date having some other words like in of etc and any tag name with date example 'library_id:{0} Tree in mar 2021'.
        taken_at_date = self.defaults['tree_photo'].taken_at
        multi_filter = 'library_id:{0} Tree in {1} {2}'.format(self.defaults['library'].id, taken_at_date.strftime('%b').lower(), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

        # Filter photos by tag id and month name example 'library_id:{0} tag:id mar 2018'.
        multi_filter = 'library_id:{0} tag:{1} {2} {3}'.format(self.defaults['library'].id, tree_tag.id, taken_at_date.strftime('%B').lower(), taken_at_date.year)
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allPhotos']['edges']), 1)

    def test_filter_photos_for_map_api(self):
        """Test photo filtering API for map."""
        tree_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        tree_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=tree_tag, confidence=1.0)
        taken_at_date = self.defaults['tree_photo'].taken_at
        multi_filter = 'library_id:{0} tag:{1} {2} {3}'.format(self.defaults['library'].id, tree_tag.id, taken_at_date.strftime('%B').lower(),taken_at_date.year)
        query = """
            query Photos($filters: String) {
                mapPhotos(multiFilter: $filters) {
                  edges {
                    node {
                      id
                      url
                      location
                    }
                  }
                }
              }
        """
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['mapPhotos']['edges']), 1)
        self.assertEqual(data['data']['mapPhotos']['edges'][0]['node']['id'], str(self.defaults['tree_photo'].id))
        assert data['data']['mapPhotos']['edges'][0]['node']['url'].startswith('/thumbnails')
        assert data['data']['mapPhotos']['edges'][0]['node']['location']

    def test_filter_with_exposure_range_api(self):
        """Test photo filtering by exposure_range example 1/1124."""
        multi_filter = 'library_id:{0} exposure:1/4000-1/1600-1/1124-1/1000-1/800-1/500-1/400'.format(self.defaults['library'].id)
        query = """
            query Photos($filters: String) {
                mapPhotos(multiFilter: $filters) {
                  edges {
                    node {
                      id
                      url
                      location
                    }
                  }
                }
              }
        """
        response = self.api_client.post_graphql(query, {'filters': multi_filter})
        data = get_graphql_content(response)
        # mapPhotos query exclude(latitude__isnull=True, longitude__isnull=True) thats why result return only one photo.
        self.assertEqual(len(data['data']['mapPhotos']['edges']), 1)

    def test_response_of_get_filters_api(self):
        """Test response of get filters api."""
        object_type_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Tree', type='O')
        object_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=object_type_tag, confidence=1.0)
        # object_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['snow_photo'], tag=tree_tag, confidence=1.0)
        color_type_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='Yellow', type='C')
        color_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['tree_photo'], tag=color_type_tag, confidence=1.0)
        # object_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['snow_photo'], tag=tree_tag, confidence=1.0)
        white_color_tag, _ = Tag.objects.get_or_create(library=self.defaults['library'], name='White', type='C')
        white_color_photo_tag, _ = PhotoTag.objects.get_or_create(photo=self.defaults['snow_photo'], tag=white_color_tag, confidence=1.0)
        multi_filter = 'aperture:1.3-10'
        query = """
            query AllFilters($libraryId: UUID, $multiFilter: String) {
                allLocationTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                  parent {
                    id
                  }
                }
                allObjectTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                }
                allPersonTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                }
                allColorTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                }
                allStyleTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                }
                allEventTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  id
                  name
                }
                allCameras(libraryId: $libraryId) {
                  id
                  make
                  model
                }
                allLenses(libraryId: $libraryId) {
                  id
                  name
                }
                allGenericTags(libraryId: $libraryId, multiFilter: $multiFilter) {
                  name
                  id
                }
                allApertures(libraryId: $libraryId)
                allExposures(libraryId: $libraryId)
                allIsoSpeeds(libraryId: $libraryId)
                allFocalLengths(libraryId: $libraryId)
                allMeteringModes(libraryId: $libraryId)
                allDriveModes(libraryId: $libraryId)
                allShootingModes(libraryId: $libraryId)
              }
        """
        response = self.api_client.post_graphql(query, {'libraryId': self.defaults['library'].id,'multiFilter': multi_filter})
        data = get_graphql_content(response)
        self.assertEqual(len(data['data']['allObjectTags']), 1)
        self.assertEqual(data['data']['allObjectTags'][0]['name'], object_type_tag.name)
        self.assertEqual(len(data['data']['allColorTags']), 2)
        self.assertEqual(data['data']['allColorTags'][0]['name'], white_color_tag.name)
        self.assertEqual(data['data']['allColorTags'][1]['name'], color_type_tag.name)
        self.assertEqual(data['data']['allApertures'][0], float(self.defaults['tree_photo'].aperture))
        self.assertEqual(data['data']['allCameras'][0]['id'], str(self.defaults['snow_photo'].camera.id))
        self.assertEqual(str(data['data']['allFocalLengths'][0]), self.defaults['snow_photo'].focal_length)


@pytest.mark.django_db
class TestGraphQLOnboarding(unittest.TestCase):
    """Check onboarding(user sign up) process queries."""

    @pytest.fixture(autouse=True)
    def use_fixture(self, api_client):
        """Method to use unittest.TestCase and api_client fixture together in one class."""
        self.api_client = api_client

    def test_onboarding_steps(self):
        """Check all the steps of onboarding(user sign up) process."""
        from django.contrib.auth.models import AnonymousUser
        from .conftest import ApiClient

        # First-run onboarding happens before any user or JWT exists, so drive
        # it with an anonymous client. createUser establishes a session cookie
        # that the client carries into the remaining steps.
        self.api_client = ApiClient(user=AnonymousUser())
        environment_query = """
            query{
                environment {
                  demo
                  firstRun
                  form
                  userId
                  libraryId
                  libraryPathId
                }
            }
        """
        response = self.api_client.post_graphql(environment_query)
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert data['data']['environment']['firstRun']
        assert data['data']['environment']['form'] == 'has_set_personal_info'
        self.assertFalse(User.objects.all().count())
        mutation = """
            mutation ($username: String!,$password:String!,$password1:String!) {
                createUser(username: $username,password:$password,password1:$password1) {
                    hasSetPersonalInfo
                    userId
                }
            }
        """
        response = self.api_client.post_graphql(
            mutation, {'username': 'demo', 'password': 'copper-window-orchard', 'password1': 'copper-window-orchard'})
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert data['data']['createUser']['hasSetPersonalInfo']
        assert User.objects.all().count() == 1
        assert User.objects.first().has_set_personal_info
        self.assertFalse(User.objects.first().has_created_library)
        # createUser now starts a session so the remaining onboarding steps
        # run as the authenticated new user.
        self.assertEqual(response.wsgi_request.user.username, 'demo')
        mutation = """
            mutation ($name: String!,$backendType: String!,$path: String!,$userId: ID!) 
                {
                    createLibrary(input:{
                        name:$name,
                        backendType:$backendType,
                        path:$path,
                        userId:$userId
                    }) {
                        hasCreatedLibrary
                        userId
                        libraryId
                        libraryPathId
                    }
                }
        """
        response = self.api_client.post_graphql(
            mutation, {
                'name': 'demo library', 'backendType': 'Lo',
                'path': '/data/photos', 'userId': data['data']['createUser']['userId'],
            })
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert data['data']['createLibrary']['hasCreatedLibrary']
        assert User.objects.first().has_created_library
        self.assertFalse(User.objects.first().has_configured_importing)
        mutation = """
            mutation ($watchForChanges: Boolean!,$addAnotherPath: Boolean!,$importPath: String!,
                $deleteAfterImport: Boolean!,$userId: ID!,$libraryId: ID!,$libraryPathId: ID!)
                {
                    PhotoImporting(input:{
                        watchForChanges:$watchForChanges,
                        addAnotherPath:$addAnotherPath,
                        importPath:$importPath,
                        deleteAfterImport:$deleteAfterImport,
                        userId:$userId,
                        libraryId:$libraryId,
                        libraryPathId:$libraryPathId
                    }) {
                        hasConfiguredImporting
                        userId
                        libraryId
                    }
                }
        """
        response = self.api_client.post_graphql(
            mutation, {
                'watchForChanges': True, 'addAnotherPath': True,
                'importPath': '/data/photos', 'deleteAfterImport': True,
                'userId': data['data']['createLibrary']['userId'],
                'libraryId': data['data']['createLibrary']['libraryId'],
                'libraryPathId': data['data']['createLibrary']['libraryPathId']
            })
        data = get_graphql_content(response)
        assert response.status_code == 200
        assert data['data']['PhotoImporting']['hasConfiguredImporting']
        assert User.objects.first().has_configured_importing
        self.assertFalse(User.objects.first().has_configured_image_analysis)
        mutation = """
            mutation (
                $classificationColorEnabled: Boolean!,
                $classificationStyleEnabled: Boolean!,
                $classificationObjectEnabled: Boolean!,
                $classificationLocationEnabled: Boolean!,
                $classificationFaceEnabled: Boolean!,
                $classificationEventEnabled: Boolean!,
                $classificationClipEnabled: Boolean!,
                $userId: ID!,$libraryId: ID!,
                ) {
                    imageAnalysis(input:{
                        classificationColorEnabled:$classificationColorEnabled,
                        classificationStyleEnabled:$classificationStyleEnabled,
                        classificationObjectEnabled:$classificationObjectEnabled,
                        classificationLocationEnabled:$classificationLocationEnabled,
                        classificationFaceEnabled:$classificationFaceEnabled,
                        classificationEventEnabled:$classificationEventEnabled,
                        classificationClipEnabled:$classificationClipEnabled,
                        userId:$userId,
                        libraryId:$libraryId,
                    }) {
                        hasConfiguredImageAnalysis
                        userId
                    }
                }
        """
        library_id = data['data']['PhotoImporting']['libraryId']
        response = self.api_client.post_graphql(
            mutation, {
                'classificationColorEnabled': True,
                'classificationStyleEnabled': True,
                'classificationObjectEnabled': False,
                'classificationLocationEnabled': False,
                'classificationFaceEnabled': False,
                'classificationEventEnabled': True,
                'classificationClipEnabled': True,
                'userId': data['data']['PhotoImporting']['userId'],
                'libraryId': data['data']['PhotoImporting']['libraryId'],
            })
        data = get_graphql_content(response)
        library = Library.objects.get(pk=library_id)
        assert User.objects.all().count() == 1
        assert response.status_code == 200
        assert data['data']['imageAnalysis']['hasConfiguredImageAnalysis']
        assert library.classification_color_enabled
        assert library.classification_style_enabled
        assert library.classification_event_enabled
        assert library.classification_clip_enabled
        self.assertFalse(library.classification_object_enabled)
        self.assertFalse(library.classification_location_enabled)
        self.assertTrue(
            User.objects.filter(
                username='demo', has_set_personal_info=True,
                has_created_library=True, has_configured_importing=True,
                has_configured_image_analysis=True).exists()
        )
        assert response.wsgi_request.user.username == 'demo'


