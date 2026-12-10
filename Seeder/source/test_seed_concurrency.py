from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from time import monotonic, monotonic_ns, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth.models import User
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse

from source.constants import SEED_STATE_EXCLUDE, SEED_STATE_INCLUDE, SEED_STATE_OLD, STATE_VOTE
from source.models import Category, Seed, Source
from source.test_seed_deletion import DELETED_MESSAGE, LAST_SEED_MESSAGE, MAIN_SEED_MESSAGE


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row-level locks.')
class SeedConcurrencyTests(TransactionTestCase):
    timeout = 15
    lock_timing_records = None

    def setUp(self):
        self.owner = User.objects.create_user(username='concurrent-curator')
        self.category = Category.objects.create(name='Concurrency')

    def make_source(self, first_state=SEED_STATE_INCLUDE, *, main_first=True):
        source = Source.objects.create(
            name='Concurrent source', state=STATE_VOTE, category=self.category,
            created_by=self.owner, owner=self.owner,
        )
        first = Seed.objects.create(
            source=source, url='https://first.example.com/',
            state=first_state, main_seed=main_first,
        )
        second = Seed.objects.create(
            source=source, url='https://second.example.com/', main_seed=not main_first,
        )
        return source, first, second

    def run_in_order(self, first_action, second_action, **subtest):
        """Hold the first request's lock until PostgreSQL shows the second waiting on it."""
        first_locked = Event()
        second_lock_started = Event()
        release_first = Event()
        pids = {}
        marks = {}
        table = connection.ops.quote_name(Source._meta.db_table)

        def worker(name, action):
            client = Client(HTTP_HOST='127.0.0.1', HTTP_ACCEPT_LANGUAGE='en')
            try:
                client.force_login(self.owner)
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '30s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    pids[name] = cursor.fetchone()[0]

                def observe_parent_lock(execute, sql, params, many, context):
                    if table not in sql or 'FOR UPDATE' not in sql:
                        return execute(sql, params, many, context)
                    if name == 'second':
                        if second_lock_started.is_set():
                            return execute(sql, params, many, context)
                        second_lock_started.set()
                        marks['second_sql_begin_ns'] = monotonic_ns()
                        result = execute(sql, params, many, context)
                        marks['second_sql_end_ns'] = monotonic_ns()
                        return result
                    if first_locked.is_set():
                        return execute(sql, params, many, context)
                    result = execute(sql, params, many, context)
                    marks['first_sql_acquired_ns'] = monotonic_ns()
                    first_locked.set()
                    if not release_first.wait(self.timeout):
                        raise AssertionError('The concurrent request did not reach the row lock.')
                    return result

                with connection.execute_wrapper(observe_parent_lock):
                    return action(client)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(worker, 'first', first_action)
            try:
                self.assertTrue(first_locked.wait(self.timeout), 'First request did not lock Source.')
                second = pool.submit(worker, 'second', second_action)
                self.assertTrue(
                    second_lock_started.wait(self.timeout), 'Second request did not try to lock Source.',
                )
                self.assertNotEqual(pids['first'], pids['second'])
                deadline = monotonic() + self.timeout
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [pids['second']])
                        blockers = cursor.fetchone()[0]
                        if pids['first'] in blockers:
                            marks['blocking_confirmed_ns'] = monotonic_ns()
                            break
                    else:
                        self.fail('PostgreSQL did not report the first request blocking the second.')
                if self.lock_timing_records is not None:
                    # The observer has proved blocking. Extend it only for the evidence run.
                    sleep(0.1)
            finally:
                marks['first_release_allowed_ns'] = monotonic_ns()
                release_first.set()
            results = first.result(timeout=self.timeout), second.result(timeout=self.timeout)

        if self.lock_timing_records is not None:
            self.lock_timing_records.append({
                'test': self.id(),
                'subtest': subtest,
                'first_backend_pid': pids['first'],
                'second_backend_pid': pids['second'],
                'blocking_backend_pids': blockers,
                'monotonic_ns': marks,
            })
        return results

    def delete(self, client, seed):
        response = client.post(reverse('source:seed_delete', args=[seed.pk]))
        notices = messages.get_messages(response.wsgi_request)
        return response.status_code, [notice.message for notice in notices]

    def html_edit(self, client, seed, **payload):
        return client.post(reverse('source:seed_edit', args=[seed.pk]), {
            'url': seed.url, 'state': seed.state, **payload,
        }).status_code

    def api_edit(self, client, seed, **payload):
        return client.patch(
            reverse('seed-detail', args=[seed.pk]), payload, content_type='application/json',
        ).status_code

    def html_add_main(self, client, source):
        return client.post(reverse('source:add_seed', args=[source.pk]), {
            'url': 'https://replacement.example.com/', 'state': SEED_STATE_INCLUDE,
            'main_seed': 'on',
        }).status_code

    def api_edit_current_main(self, client, source, **payload):
        return client.patch(reverse('source-detail', args=[source.pk]), {
            'seed': payload,
        }, content_type='application/json').status_code

    def test_same_seed_deleted_only_once(self):
        source, main, secondary = self.make_source()
        action = partial(self.delete, seed=secondary)
        self.assertEqual(self.run_in_order(action, action), (
            (302, [DELETED_MESSAGE]), (404, []),
        ))
        self.assertEqual(list(source.seed_set.values_list('pk', flat=True)), [main.pk])

    def test_distinct_deletes_observe_fresh_main_and_total_in_both_orders(self):
        for side_first in (True, False):
            with self.subTest(side_first=side_first):
                source, main, secondary = self.make_source()
                delete_main = partial(self.delete, seed=main)
                delete_side = partial(self.delete, seed=secondary)
                if side_first:
                    self.assertEqual(self.run_in_order(delete_side, delete_main, side_first=side_first), (
                        (302, [DELETED_MESSAGE]), (302, [LAST_SEED_MESSAGE]),
                    ))
                else:
                    self.assertEqual(self.run_in_order(delete_main, delete_side, side_first=side_first), (
                        (302, [MAIN_SEED_MESSAGE]), (302, [DELETED_MESSAGE]),
                    ))
                self.assertEqual(list(source.seed_set.values_list('pk', flat=True)), [main.pk])

    def test_promotion_and_delete_race_via_html_and_api_in_both_orders(self):
        for edit, edit_status, flag in ((self.html_edit, 302, 'on'), (self.api_edit, 200, True)):
            for writer_first in (True, False):
                with self.subTest(writer=edit.__name__, writer_first=writer_first):
                    source, main, secondary = self.make_source()
                    promote = partial(edit, seed=secondary, main_seed=flag)
                    delete = partial(self.delete, seed=secondary)
                    ordered = (promote, delete) if writer_first else (delete, promote)
                    result = self.run_in_order(*ordered, writer=edit.__name__, writer_first=writer_first)
                    if writer_first:
                        self.assertEqual(result, (
                            edit_status, (302, [MAIN_SEED_MESSAGE]),
                        ))
                        self.assertEqual(source.main_seed.pk, secondary.pk)
                        main.refresh_from_db()
                        self.assertFalse(main.main_seed)
                    else:
                        self.assertEqual(result, (
                            (302, [DELETED_MESSAGE]), 404,
                        ))
                        self.assertEqual(list(source.seed_set.values_list('pk', flat=True)), [main.pk])
                        self.assertTrue(source.main_seed.main_seed)

    def test_state_change_and_delete_race_via_html_and_apis_in_both_orders(self):
        writers = ('html_edit', 'api_edit', 'api_edit_current_main')
        for writer in writers:
            for writer_first in (True, False):
                with self.subTest(writer=writer, writer_first=writer_first):
                    source, fallback, main = self.make_source(SEED_STATE_EXCLUDE, main_first=False)
                    request = getattr(self, writer)
                    target = source if writer == 'api_edit_current_main' else main
                    fields = {'state': SEED_STATE_OLD}
                    if writer == 'html_edit':
                        fields['main_seed'] = 'on'
                    def change(client):
                        return request(client, target, **fields)

                    delete = partial(self.delete, seed=fallback)
                    status = 302 if writer == 'html_edit' else 200
                    ordered = (change, delete) if writer_first else (delete, change)
                    result = self.run_in_order(*ordered, writer=writer, writer_first=writer_first)
                    if writer_first:
                        self.assertEqual(result, (
                            status, (302, [MAIN_SEED_MESSAGE]),
                        ))
                        self.assertEqual(source.main_seed.pk, fallback.pk)
                    else:
                        self.assertEqual(result, (
                            (302, [DELETED_MESSAGE]), status,
                        ))
                        self.assertEqual(source.main_seed.pk, main.pk)
                        self.assertFalse(source.seed_set.filter(pk=fallback.pk).exists())
                    main.refresh_from_db()
                    self.assertEqual(main.state, SEED_STATE_OLD)

    def test_adding_a_main_and_deleting_the_previous_main_in_both_orders(self):
        for add_first in (True, False):
            with self.subTest(add_first=add_first):
                source, main, secondary = self.make_source()
                secondary.delete()
                add = partial(self.html_add_main, source=source)
                delete = partial(self.delete, seed=main)
                ordered = (add, delete) if add_first else (delete, add)
                result = self.run_in_order(*ordered, add_first=add_first)
                if add_first:
                    self.assertEqual(result, (302, (302, [DELETED_MESSAGE])))
                    self.assertEqual(source.seed_set.count(), 1)
                else:
                    self.assertEqual(result, ((302, [LAST_SEED_MESSAGE]), 302))
                    main.refresh_from_db()
                    self.assertFalse(main.main_seed)
                self.assertEqual(source.url, 'https://replacement.example.com/')

    def test_partial_seed_update_preserves_sibling_demotion_after_waiting(self):
        source, main, secondary = self.make_source()
        add = partial(self.html_add_main, source=source)
        patch_old_main = partial(self.api_edit, seed=main, comment='Changed concurrently')
        self.assertEqual(self.run_in_order(add, patch_old_main), (302, 200))
        main.refresh_from_db()
        self.assertFalse(main.main_seed)
        self.assertEqual(main.comment, 'Changed concurrently')
        self.assertEqual(source.url, 'https://replacement.example.com/')
        self.assertTrue(source.seed_set.filter(pk=secondary.pk).exists())

    def test_nested_source_update_selects_current_main_after_replacement_and_delete(self):
        for replace_first in (True, False):
            with self.subTest(replace_first=replace_first):
                source, original, replacement = self.make_source()

                def replace_and_delete(client):
                    with transaction.atomic():
                        promoted = self.html_edit(client, replacement, main_seed='on')
                        deleted, notices = self.delete(client, original)
                        self.assertIn(DELETED_MESSAGE, notices)
                        return promoted, deleted

                def update_current_main(client):
                    return self.api_edit_current_main(client, source, comment='Nested update')

                with patch('source.screenshots.take_screenshot_for_source') as screenshot:
                    ordered = ((replace_and_delete, update_current_main) if replace_first else
                               (update_current_main, replace_and_delete))
                    result = self.run_in_order(*ordered, replace_first=replace_first)
                    if replace_first:
                        self.assertEqual(result, ((302, 302), 200))
                    else:
                        self.assertEqual(result, (200, (302, 302)))
                    screenshot.assert_called_once_with(source.pk)
                self.assertEqual(list(source.seed_set.values_list('pk', flat=True)), [replacement.pk])
                replacement.refresh_from_db()
                self.assertEqual(replacement.comment, 'Nested update' if replace_first else '')

    def test_overlapping_nested_source_updates_keep_parent_name_and_seed_comment(self):
        for rename_first in (True, False):
            with self.subTest(rename_first=rename_first):
                source, main, secondary = self.make_source()
                updated_name = 'Renamed concurrently'
                updated_url = 'https://renamed.example.com/'
                updated_comment = 'Edited concurrently'

                def rename(client):
                    return client.patch(reverse('source-detail', args=[source.pk]), {
                        'name': updated_name, 'seed': {'url': updated_url},
                    }, content_type='application/json').status_code

                comment = partial(self.api_edit_current_main, source=source, comment=updated_comment)
                ordered = (rename, comment) if rename_first else (comment, rename)
                with patch('source.screenshots.take_screenshot_for_source') as screenshot:
                    self.assertEqual(self.run_in_order(*ordered, rename_first=rename_first), (200, 200))
                    self.assertEqual(screenshot.call_args_list, [((source.pk,), {}), ((source.pk,), {})])

                source.refresh_from_db()
                main.refresh_from_db()
                self.assertEqual(source.name, updated_name)
                self.assertEqual(source.main_seed.pk, main.pk)
                self.assertEqual(main.url, updated_url)
                self.assertEqual(main.comment, updated_comment)
                self.assertTrue(source.seed_set.filter(pk=secondary.pk).exists())
