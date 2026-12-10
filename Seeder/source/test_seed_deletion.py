from contextlib import ExitStack
from html import unescape
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
import reversion
from reversion.models import Revision, Version

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import Group, User
from django.db import DatabaseError, connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from django.utils.translation import override

from rest_framework.authtoken.models import Token

from harvests.models import ExternalTopicCollection, Harvest, TopicCollection
from search_blob.models import Blob
from source import constants
from source.models import Category, Seed, Source
from source.seed_operations import LAST_SEED, MAIN_SEED


LAST_SEED_MESSAGE = (
    "The source's last seed cannot be deleted. "
    "Add another seed and select the main seed first."
)
MAIN_SEED_MESSAGE = 'The main seed cannot be deleted. Select another main seed first.'
DELETED_MESSAGE = 'The seed was deleted.'
DELETE_COPY = {
    'en': {
        LAST_SEED: LAST_SEED_MESSAGE,
        MAIN_SEED: MAIN_SEED_MESSAGE,
        None: DELETED_MESSAGE,
        'button': 'Delete',
        'dialog': 'Delete seed?',
    },
    'cs': {
        LAST_SEED: 'Poslední semínko zdroje nelze smazat. Nejprve přidejte jiné semínko a zvolte hlavní.',
        MAIN_SEED: 'Hlavní semínko nelze smazat. Nejprve zvolte jiné hlavní semínko.',
        None: 'Semínko bylo smazáno.',
        'button': 'Smazat',
        'dialog': 'Smazat semínko?',
    },
}


class SeedDeletionTests(TestCase):
    @classmethod
    def setUpClass(cls):
        # Build the checked-in catalogs even when the checkout has no .mo files.
        with ExitStack() as stack:
            locale_root = stack.enter_context(TemporaryDirectory())
            for locale in ('cs', 'en_US'):
                relative_dir = Path(locale) / 'LC_MESSAGES'
                source = Path(settings.BASE_DIR) / 'locale' / relative_dir / 'django.po'
                target = Path(locale_root) / relative_dir / 'django.mo'
                target.parent.mkdir(parents=True)
                with source.open('rb') as po, target.open('wb') as mo:
                    write_mo(mo, read_po(po, locale=locale))
            stack.enter_context(override_settings(LOCALE_PATHS=[locale_root]))
            super().setUpClass()
            cls.locale_stack = stack.pop_all()

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            cls.locale_stack.close()

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username='owner')
        cls.other = User.objects.create_user(username='other')
        cls.admin = User.objects.create_superuser('admin', 'admin@example.com', 'test')
        cls.service = User.objects.create_user(username='service')
        cls.tech = User.objects.create_user(username='tech-user')
        cls.tech.groups.add(Group.objects.get_or_create(name='Tech')[0])
        cls.inactive = User.objects.create_user(username='inactive', is_active=False)
        cls.category = Category.objects.create(name='Seeds', slug='seeds')

    def setUp(self):
        self.source = self.make_source()

    @property
    def active_users(self):
        return (self.owner, self.other, self.admin, self.service, self.tech)

    def make_source(self, name='Synthetic source'):
        return Source.objects.create(
            name=name, state=constants.STATE_VOTE, category=self.category,
            created_by=self.owner, owner=self.owner,
        )

    def make_seed(self, url='https://secondary.example.com/', **kwargs):
        return Seed.objects.create(source=self.source, url=url, **kwargs)

    def web_client(self, user=None, language='en'):
        client = Client(
            enforce_csrf_checks=True, HTTP_HOST='127.0.0.1', HTTP_ACCEPT_LANGUAGE=language,
        )
        if user is not None:
            client.force_login(user)
        response = client.get(settings.LOGIN_URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn(settings.CSRF_COOKIE_NAME, client.cookies)
        return client

    def post_delete(self, client, pk, data=None, **headers):
        csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
        return client.post(
            reverse('source:seed_delete', args=[pk]), data or {},
            HTTP_X_CSRFTOKEN=csrf, **headers,
        )

    def assert_message(self, response, level, text):
        self.assertEqual(
            [(message.level, message.message, message.extra_tags) for message in
             messages.get_messages(response.wsgi_request)],
            [(level, text, 'seed-deletion-feedback')],
        )
        self.assertIn('private', response.get('Cache-Control', ''))
        self.assertIn('no-store', response.get('Cache-Control', ''))

    def assert_delete_feedback(self, response, target, role, text):
        self.assertEqual(response.redirect_chain, [(target, 302)])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'role="{role}"')
        self.assertIn(text, unescape(response.content.decode(response.charset)))

    def assert_no_domain_queries(self, queries):
        tables = [connection.ops.quote_name(model._meta.db_table) for model in (Source, Seed)]
        for query in queries:
            for table in tables:
                self.assertNotIn(table, query['sql'])

    def assert_login_required(self, client, seed_ids, **headers):
        for pk in seed_ids:
            with self.subTest(pk=pk):
                with CaptureQueriesContext(connection) as queries:
                    response = self.post_delete(client, pk, **headers)
                self.assertRedirects(
                    response,
                    settings.LOGIN_URL + '?next=' + reverse('source:seed_delete', args=[pk]),
                    fetch_redirect_response=False,
                )
                self.assert_no_domain_queries(queries)

    def assert_edit_login_required(self, client, pk):
        edit_url = reverse('source:seed_edit', args=[pk])
        self.assertRedirects(
            client.get(edit_url), settings.LOGIN_URL + '?next=' + edit_url,
            fetch_redirect_response=False,
        )

    def test_anonymous_expired_session_and_token_require_login_before_lookup(self):
        self.make_seed(main_seed=True)
        secondary = self.make_seed()
        seed_ids = [secondary.pk, secondary.pk + 1000]
        token = Token.objects.create(user=self.owner)
        for language in DELETE_COPY:
            with self.subTest(language=language):
                anonymous = self.web_client(language=language)
                self.assert_login_required(anonymous, seed_ids)
                self.assert_edit_login_required(anonymous, secondary.pk)

                expired = self.web_client(self.owner, language)
                session = expired.session
                session.set_expiry(-60)
                session.save()
                self.assert_login_required(expired, seed_ids)
                self.assert_edit_login_required(expired, secondary.pk)

                self.assert_login_required(
                    anonymous, seed_ids, HTTP_AUTHORIZATION='Token ' + token.key,
                )
        self.assertTrue(Seed.objects.filter(pk=secondary.pk).exists())

    def test_inactive_account_with_default_backend_gets_login_redirect(self):
        seed = self.make_seed()
        for language in DELETE_COPY:
            with self.subTest(language=language):
                client = self.web_client(self.inactive, language)
                self.assert_login_required(client, [seed.pk, seed.pk + 1000])
                self.assert_edit_login_required(client, seed.pk)

    @override_settings(AUTHENTICATION_BACKENDS=[
        'django.contrib.auth.backends.AllowAllUsersModelBackend',
    ])
    def test_explicit_inactive_principal_is_rejected_before_lookup(self):
        self.make_seed(main_seed=True)
        secondary = self.make_seed()
        for language in DELETE_COPY:
            with self.subTest(language=language):
                client = self.web_client(self.inactive, language)
                for pk in (secondary.pk, secondary.pk + 1000):
                    with CaptureQueriesContext(connection) as queries:
                        response = self.post_delete(client, pk)
                    self.assertEqual(response.status_code, 403)
                    self.assert_no_domain_queries(queries)
                edit = client.get(reverse('source:seed_edit', args=[secondary.pk]))
                self.assertNotContains(edit, 'id="seed-delete-trigger"')
                self.assertNotContains(edit, 'id="seed-delete-form"')
        self.assertTrue(Seed.objects.filter(pk=secondary.pk).exists())

    def test_each_active_account_may_delete_side_seed_and_only_that_seed(self):
        main = self.make_seed(url='https://main.example.com/', main_seed=True)
        survivor = self.make_seed(url='https://survivor.example.com/')
        other_source = self.make_source('Forged parent')
        other_seed = Seed.objects.create(source=other_source, url='https://forged.example.com/')

        for user in self.active_users:
            with self.subTest(user=user.username):
                candidate = self.make_seed(url=main.url, state=constants.SEED_STATE_OLD)
                response = self.post_delete(self.web_client(user), candidate.pk, {
                    'source': other_source.pk, 'source_id': other_source.pk,
                    'url': other_seed.url,
                })
                self.assertRedirects(response, self.source.get_absolute_url(), fetch_redirect_response=False)
                self.assert_message(response, messages.SUCCESS, DELETED_MESSAGE)
                self.assertEqual(set(self.source.seed_set.values_list('pk', flat=True)), {
                    main.pk, survivor.pk,
                })
                self.assertEqual(self.source.main_seed.pk, main.pk)
                self.assertEqual(self.source.url, main.url)
                self.assertTrue(other_source.seed_set.filter(pk=other_seed.pk).exists())

    def test_last_row_is_protected_in_every_state_for_each_active_account(self):
        for state, _label in constants.SEED_STATES:
            self.source = self.make_source(name=state)
            last = self.make_seed(state=state, main_seed=True, active=False)
            for user in self.active_users:
                with self.subTest(state=state, user=user.username):
                    response = self.post_delete(self.web_client(user), last.pk)
                    self.assertRedirects(response, self.source.get_absolute_url(), fetch_redirect_response=False)
                    self.assert_message(response, messages.ERROR, LAST_SEED_MESSAGE)
                    self.assertTrue(self.source.seed_set.filter(pk=last.pk, main_seed=True).exists())

    def test_effective_include_flag_is_protected_even_for_admin(self):
        side = self.make_seed()
        main = self.make_seed(url='https://main.example.com/', main_seed=True)
        for user in self.active_users:
            with self.subTest(user=user.username):
                response = self.post_delete(self.web_client(user), main.pk)
                self.assertRedirects(response, self.source.get_absolute_url(), fetch_redirect_response=False)
                self.assert_message(response, messages.ERROR, MAIN_SEED_MESSAGE)
                self.assertEqual(self.source.main_seed.pk, main.pk)
                self.assertTrue(self.source.seed_set.filter(pk=side.pk, main_seed=False).exists())

    def test_fallback_uses_lowest_pk_even_without_include_and_ignores_ineligible_flag(self):
        for state in (constants.SEED_STATE_EXCLUDE, constants.SEED_STATE_OLD):
            with self.subTest(state=state):
                self.source = self.make_source(name=state)
                fallback = self.make_seed(state=state)
                flagged = self.make_seed(state=constants.SEED_STATE_OLD, main_seed=True)
                self.assertEqual(self.source.main_seed.pk, fallback.pk)
                response = self.post_delete(self.web_client(self.admin), fallback.pk)
                self.assert_message(response, messages.ERROR, MAIN_SEED_MESSAGE)
                response = self.post_delete(self.web_client(self.admin), flagged.pk)
                self.assert_message(response, messages.SUCCESS, DELETED_MESSAGE)
                self.assertFalse(self.source.seed_set.filter(pk=flagged.pk).exists())
                self.assertEqual(self.source.main_seed.pk, fallback.pk)
                self.assertFalse(self.source.main_seed.main_seed)

    def test_first_effective_flag_wins_and_secondary_flags_do_not_block(self):
        older = self.make_seed(state=constants.SEED_STATE_EXCLUDE)
        first = self.make_seed(main_seed=True)
        second = self.make_seed()
        # Older datasets can contain several flagged rows without going through Seed.save().
        self.source.seed_set.filter(pk__in=[older.pk, second.pk]).update(main_seed=True)
        self.assertEqual(self.source.main_seed.pk, first.pk)
        for seed in (older, second):
            with self.subTest(pk=seed.pk):
                response = self.post_delete(self.web_client(self.other), seed.pk)
                self.assert_message(response, messages.SUCCESS, DELETED_MESSAGE)
                self.assertEqual(self.source.main_seed.pk, first.pk)

    def test_edit_controls_and_delete_feedback_for_each_role_and_language(self):
        last = self.make_seed(main_seed=True)
        self.source = self.make_source('Source with multiple seeds')
        main = self.make_seed(main_seed=True)
        for user in self.active_users:
            for language, copy in DELETE_COPY.items():
                client = self.web_client(user, language)
                secondary = self.make_seed()
                for seed, reason in ((last, LAST_SEED), (main, MAIN_SEED), (secondary, None)):
                    with self.subTest(user=user.username, language=language, reason=reason):
                        edit = client.get(reverse('source:seed_edit', args=[seed.pk]))
                        self.assertEqual(edit.status_code, 200)
                        self.assertEqual(edit.context['seed_delete_reason'], reason)
                        self.assertIn('Cookie', edit['Vary'])
                        self.assertIn('private', edit.get('Cache-Control', ''))
                        self.assertIn('no-store', edit.get('Cache-Control', ''))
                        if reason is None:
                            self.assertContains(edit, 'id="seed-delete-trigger"')
                            self.assertContains(edit, 'id="seed-delete-form"')
                            self.assertContains(edit, copy['dialog'])
                        else:
                            self.assertContains(
                                edit,
                                '<button type="button" class="btn btn-danger" disabled '
                                f'aria-describedby="seed-delete-reason">{copy["button"]}</button>',
                                html=True,
                            )
                            self.assertInHTML(
                                f'<p class="help-block" id="seed-delete-reason">{copy[reason]}</p>',
                                unescape(edit.content.decode(edit.charset)),
                            )
                            self.assertNotContains(edit, 'id="seed-delete-trigger"')
                            self.assertNotContains(edit, 'id="seed-delete-form"')

                        before = set(seed.source.seed_set.values_list('pk', 'url', 'main_seed', 'state'))
                        post = self.post_delete(client, seed.pk, follow=True)
                        self.assert_delete_feedback(
                            post, seed.source.get_absolute_url(),
                            'status' if reason is None else 'alert', copy[reason],
                        )
                        expected = before if reason else {row for row in before if row[0] != seed.pk}
                        self.assertEqual(
                            set(seed.source.seed_set.values_list('pk', 'url', 'main_seed', 'state')), expected,
                        )

    def test_invalid_edit_keeps_bound_url_and_confirmation_names_stored_seed(self):
        self.make_seed(main_seed=True)
        secondary = self.make_seed(url='https://stored.example.com/')
        changed_url = 'https://edited.example.com/'
        client = self.web_client(self.other)
        response = client.post(reverse('source:seed_edit', args=[secondary.pk]), {
            'url': changed_url,
            'state': 'invalid-state',
        }, HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value)
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertIn('state', form.errors)
        self.assertNotIn('url', form.errors)
        self.assertEqual(form.instance.url, changed_url)
        self.assertContains(response, f'value="{changed_url}"')
        target = response.context['seed_delete_target']
        self.assertEqual((target.pk, target.url), (secondary.pk, secondary.url))
        self.assertContains(
            response,
            f'<p id="seed-delete-description">The seed “{secondary.url}” will be permanently deleted. '
            'This action cannot be undone.</p>', html=True,
        )
        delete_url = reverse('source:seed_delete', args=[secondary.pk])
        self.assertContains(response, f'method="post" action="{delete_url}"')
        self.assertNotContains(response, f'“{changed_url}”')
        self.assertEqual(Seed.objects.get(pk=secondary.pk).url, secondary.url)

    def test_inactive_parent_shows_feedback_on_source_list_without_exposing_detail(self):
        for language, copy in DELETE_COPY.items():
            with self.subTest(language=language):
                self.source = self.make_source(f'Inactive source {language}')
                main = self.make_seed(url='https://main.example.com/', main_seed=True)
                secondary = self.make_seed()
                Source.objects.filter(pk=self.source.pk).update(active=False)
                client = self.web_client(self.other, language)
                detail = self.source.get_absolute_url()
                self.assertEqual(client.get(detail).status_code, 404)

                for seed, reason, survivors in (
                    (main, MAIN_SEED, {main.pk, secondary.pk}),
                    (secondary, None, {main.pk}),
                    (main, LAST_SEED, {main.pk}),
                ):
                    with self.subTest(reason=reason):
                        response = self.post_delete(client, seed.pk, follow=True)
                        self.assert_delete_feedback(
                            response, reverse('source:list'),
                            'status' if reason is None else 'alert', copy[reason],
                        )
                        self.assertNotContains(response, self.source.name)
                        self.assertEqual(set(self.source.seed_set.values_list('pk', flat=True)), survivors)
                        self.assertEqual(self.source.main_seed.pk, main.pk)
                        self.assertEqual(self.source.url, main.url)
                self.source.refresh_from_db()
                self.assertFalse(self.source.active)
                self.assertEqual(client.get(detail).status_code, 404)

    def test_source_list_preserves_ordinary_flash_for_next_page_with_or_without_seed_feedback(self):
        detail = self.source.get_absolute_url()
        editable = self.make_seed(main_seed=True)
        self.source = self.make_source('Inactive source with a protected seed')
        protected = self.make_seed(main_seed=True)
        Source.objects.filter(pk=self.source.pk).update(active=False)
        listing = reverse('source:list')
        ordinary = 'Changes successfully saved.'

        for with_seed_feedback in (False, True):
            with self.subTest(with_seed_feedback=with_seed_feedback):
                client = self.web_client(self.other)
                edit = client.post(reverse('source:seed_edit', args=[editable.pk]), {
                    'url': editable.url, 'state': editable.state, 'main_seed': 'on',
                }, HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value)
                self.assertRedirects(edit, detail, fetch_redirect_response=False)
                if with_seed_feedback:
                    delete = self.post_delete(client, protected.pk)
                    self.assertRedirects(delete, listing, fetch_redirect_response=False)

                export = client.get(listing, {'_export': 'csv'})
                self.assertEqual(export.status_code, 200)
                self.assertTrue(export['Content-Type'].startswith('text/csv'))
                self.assertNotContains(export, LAST_SEED_MESSAGE)
                self.assertNotContains(export, ordinary)

                response = client.get(listing)
                self.assertNotContains(response, ordinary)
                self.assertContains(response, escape(LAST_SEED_MESSAGE), count=int(with_seed_feedback))
                self.assertNotContains(client.get(listing), escape(LAST_SEED_MESSAGE))

                first_detail = client.get(detail)
                self.assertContains(first_detail, ordinary, count=1)
                self.assertNotContains(first_detail, escape(LAST_SEED_MESSAGE))
                self.assertNotContains(client.get(detail), ordinary)

    def test_get_csrf_missing_repeat_and_no_api_delete(self):
        main = self.make_seed(main_seed=True)
        secondary = self.make_seed()
        client = self.web_client(self.other)
        url = reverse('source:seed_delete', args=[secondary.pk])

        self.assertEqual(client.get(url).status_code, 405)
        for token in ('', 'invalid'):
            with self.subTest(token=token):
                self.assertEqual(client.post(url, HTTP_X_CSRFTOKEN=token).status_code, 403)
        self.assertTrue(self.source.seed_set.filter(pk=secondary.pk).exists())
        self.assertEqual(client.delete(
            reverse('seed-detail', args=[secondary.pk]),
            HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
        ).status_code, 405)

        self.assertEqual(self.post_delete(client, secondary.pk + 1000).status_code, 404)
        self.assertEqual(self.post_delete(client, secondary.pk).status_code, 302)
        repeat = self.post_delete(self.web_client(self.other), secondary.pk)
        self.assertEqual(repeat.status_code, 404)
        self.assertEqual(list(messages.get_messages(repeat.wsgi_request)), [])
        self.assertEqual(list(self.source.seed_set.values_list('pk', flat=True)), [main.pk])

    def test_failed_delete_rolls_back_without_success_message(self):
        self.make_seed(main_seed=True)
        secondary = self.make_seed()
        real_delete = Seed.delete

        def fail_after_delete(seed):
            real_delete(seed)
            raise DatabaseError('synthetic failure')

        client = self.web_client(self.other)
        with patch.object(Seed, 'delete', fail_after_delete):
            with patch('source.views.messages.success') as add_message:
                with self.assertRaises(DatabaseError):
                    self.post_delete(client, secondary.pk)
        add_message.assert_not_called()
        self.assertTrue(self.source.seed_set.filter(pk=secondary.pk).exists())

    def test_late_html_and_api_seed_update_return_not_found(self):
        main = self.make_seed(main_seed=True)
        secondary = self.make_seed()
        client = self.web_client(self.owner)
        self.assertEqual(self.post_delete(client, secondary.pk).status_code, 302)
        csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
        edit = client.post(reverse('source:seed_edit', args=[secondary.pk]), {
            'url': secondary.url, 'state': secondary.state, 'main_seed': 'on',
        }, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(edit.status_code, 404)
        for method in (client.patch, client.put):
            response = method(
                reverse('seed-detail', args=[secondary.pk]),
                {'url': secondary.url, 'state': secondary.state, 'main_seed': True},
                content_type='application/json', HTTP_X_CSRFTOKEN=csrf,
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response['Content-Type'], 'application/json')
            self.assertEqual(response.json(), {'detail': 'Not found.'})
        self.assertEqual(list(self.source.seed_set.values_list('pk', flat=True)), [main.pk])

    def test_source_nested_update_rejects_source_without_seed(self):
        client = self.web_client(self.owner)
        response = client.patch(
            reverse('source-detail', args=[self.source.pk]),
            {'name': 'Should not be saved', 'seed': {'url': 'https://replacement.example.com/'}},
            content_type='application/json',
            HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json(), {'detail': 'Not found.'})
        self.source.refresh_from_db()
        self.assertEqual(self.source.name, 'Synthetic source')
        self.assertFalse(self.source.seed_set.exists())

    def test_delete_keeps_existing_search_and_revision_effects(self):
        self.make_seed(main_seed=True)
        secondary = self.make_seed(url='https://index-only.example.com/')
        with reversion.create_revision():
            secondary.save()
        self.source.save()
        blob = Blob.objects.get(record_id=self.source.pk, record_type__model='source')
        self.assertIn(secondary.url, blob.blob)
        versions_before = list(Version.objects.get_for_object(secondary).values_list('pk', flat=True))
        self.assertTrue(versions_before)
        revision_count = Revision.objects.count()

        client = self.web_client(self.owner)
        with patch('source.screenshots.take_screenshot_for_source') as screenshot:
            response = self.post_delete(client, secondary.pk)
        self.assertEqual(response.status_code, 302)
        screenshot.assert_not_called()
        blob.refresh_from_db()
        self.assertIn(secondary.url, blob.blob)
        self.assertNotIn(secondary.url, self.source.get_search_blob())
        self.assertEqual(Revision.objects.count(), revision_count)
        self.assertEqual(list(Version.objects.get_for_object(secondary).values_list('pk', flat=True)),
                         versions_before)

    def test_public_views_and_harvest_keep_their_main_url_and_filters(self):
        main = self.make_seed(url='https://main.example.com/', main_seed=True)
        secondary = self.make_seed()
        excluded = self.make_seed(url='https://excluded.example.com/', state=constants.SEED_STATE_EXCLUDE)
        old = self.make_seed(url='https://old.example.com/', state=constants.SEED_STATE_OLD)
        # Set the public fixture state without triggering a screenshot against a URL.
        Source.objects.filter(pk=self.source.pk).update(
            state=constants.STATE_RUNNING, frequency=4, slug='public-seeds',
        )
        self.source.refresh_from_db()
        collection = ExternalTopicCollection.objects.create(
            title_cs='Semínka', title_en='Seeds', owner=self.owner, active=True,
        )
        internal = TopicCollection.objects.create(
            title_cs='Interní', title_en='Internal', owner=self.owner,
            external_collection=collection, all_open=True,
        )
        internal.custom_sources.add(self.source)
        harvest = Harvest(target_frequency=['4'])
        archive_url = self.source.wayback_url
        self.assertEqual(harvest.get_seeds_by_frequency(), {main.url, secondary.url})
        self.assertEqual(collection.get_seeds(), {main.url, secondary.url, excluded.url, old.url})

        response = self.post_delete(self.web_client(self.owner), secondary.pk)
        self.assert_message(response, messages.SUCCESS, DELETED_MESSAGE)
        self.assertEqual(self.source.main_seed.pk, main.pk)
        self.assertEqual(self.source.url, main.url)
        self.assertEqual(self.source.wayback_url, archive_url)
        self.assertEqual(harvest.get_seeds_by_frequency(), {main.url})
        self.assertEqual(collection.get_seeds(), {main.url, excluded.url, old.url})

        public = Client(HTTP_HOST='127.0.0.1', HTTP_ACCEPT_LANGUAGE='en')
        with override('en'):
            urls = (
                reverse('www:source_detail', args=[self.source.slug]),
                reverse('www:category_detail', args=[self.category.slug]),
                reverse('www:collection_detail', args=[collection.slug]),
            )
        for url in urls:
            with self.subTest(url=url):
                response = public.get(url)
                self.assertEqual(response.status_code, 200)
                # The existing visual catalogue template appends a space inside href.
                # Allow only trailing HTML whitespace, never another path or query.
                self.assertRegex(
                    response.content.decode(response.charset),
                    r'href="{}[ \t\r\n\f]*"'.format(re.escape(str(escape(archive_url)))),
                )
                self.assertNotContains(response, secondary.url)

    @skipUnless(connection.vendor == 'postgresql', 'Full XLSX uses PostgreSQL string_agg.')
    def test_full_xlsx_excludes_only_deleted_seed(self):
        from openpyxl import load_workbook

        main = self.make_seed(url='https://main.example.com/', main_seed=True)
        secondary = self.make_seed()
        excluded = self.make_seed(url='https://excluded.example.com/', state=constants.SEED_STATE_OLD)
        Source.objects.filter(pk=self.source.pk).update(slug='seeds-in-export')
        client = self.web_client(self.owner)

        def exported_urls():
            response = client.get(reverse('source:list'), {'full_export': 'true'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            workbook = load_workbook(BytesIO(response.content), read_only=True)
            try:
                rows = workbook.active.iter_rows(values_only=True)
                headings = next(rows)
                source_id, seed_urls = headings.index('id'), headings.index('seed_urls')
                row = next(row for row in rows if row[source_id] == self.source.pk)
                return set(row[seed_urls].split(','))
            finally:
                workbook.close()

        self.assertEqual(exported_urls(), {main.url, secondary.url, excluded.url})
        self.assertEqual(self.post_delete(client, secondary.pk).status_code, 302)
        self.assertEqual(exported_urls(), {main.url, excluded.url})
