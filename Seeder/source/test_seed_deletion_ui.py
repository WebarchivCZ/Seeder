from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.messages.constants import DEFAULT_LEVELS, ERROR, SUCCESS
from django.contrib.messages.storage.base import Message
from django.forms import Form
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse
from django.utils.html import escape
from django.utils.translation import override

from source.models import Seed
from source.tables import SourceTable


class SeedDeletionTemplateTests(SimpleTestCase):
    def test_long_url_is_escaped_in_a_separate_confirmation_form(self):
        target_url = 'https://seed.example.invalid/' + 'a' * 2000 + '?q=<seed>&x="one"'
        seed = Seed(pk=738, url='https://unsaved.example.invalid/')
        user = SimpleNamespace(
            is_authenticated=True, is_active=True, is_superuser=False, groups=Mock(),
        )
        user.groups.values_list.return_value = []
        with override('en'), patch(
                'core.templatetags.core.SiteConfiguration.get_solo',
                return_value=SimpleNamespace(wayback_maintenance=False)):
            html = render_to_string('edit_seed.html', {
                'object': seed,
                'seed': seed,
                'seed_delete_target': SimpleNamespace(pk=seed.pk, url=target_url),
                'seed_delete_reason': None,
                'user': user,
                'form': Form(),
                'csrf_token': 'test-csrf-token',
            })

        edit_form_end = html.index('</form>', html.index('enctype="multipart/form-data"'))
        dialog_start = html.index('id="seedDeleteModal"')
        self.assertLess(html.index('</h1>'), dialog_start)
        self.assertLess(edit_form_end, dialog_start)
        self.assertInHTML(
            '<p id="seed-delete-description">The seed “{}” will be permanently deleted. '
            'This action cannot be undone.</p>'.format(escape(target_url)),
            html,
        )
        action = reverse('source:seed_delete', args=[seed.pk])
        delete_form = html[html.index('id="seed-delete-form"'):].split('</form>', 1)[0]
        self.assertIn('method="post" action="{}"'.format(action), delete_form)
        self.assertIn('name="csrfmiddlewaretoken" value="test-csrf-token"', delete_form)

    def test_seed_deletion_feedback_uses_status_and_alert(self):
        user = SimpleNamespace(
            is_authenticated=True, is_active=True, is_superuser=False, groups=Mock(),
        )
        user.groups.values_list.return_value = []
        request = RequestFactory().get(reverse('source:list'))
        request.LANGUAGE_CODE = 'en'
        seed_deletion_feedback = [
            Message(SUCCESS, 'The seed was deleted.', extra_tags='seed-deletion-feedback'),
            Message(ERROR, 'The main seed cannot be deleted.', extra_tags='seed-deletion-feedback'),
        ]
        other_message = Message(SUCCESS, 'Other messages belong on the detail page.')
        context = {
            'DEFAULT_MESSAGE_LEVELS': DEFAULT_LEVELS,
            'user': user,
            'table': SourceTable([]),
            'filter': SimpleNamespace(form=Form()),
            'messages': [*seed_deletion_feedback, other_message],
        }
        with override('en'), patch(
                'core.templatetags.core.SiteConfiguration.get_solo',
                return_value=SimpleNamespace(wayback_maintenance=False)):
            source_list = render_to_string('source_list.html', {
                **context,
                'messages': [other_message],
                'seed_deletion_feedback': seed_deletion_feedback,
            }, request=request)
            default_list = render_to_string('filtered_list.html', context, request=request)
            opted_in_list = render_to_string('filtered_list.html', {
                **context, 'view': SimpleNamespace(show_list_messages=True),
            }, request=request)
            detail_feedback = render_to_string('seed_deletion_messages.html', {
                **context, 'show_other_messages': True,
            })

        self.assertInHTML(
            '<div class="seed-deletion-feedback alert alert-success" role="status">The seed was deleted.</div>',
            source_list, count=1,
        )
        self.assertInHTML(
            '<div class="seed-deletion-feedback alert alert-danger" role="alert">The main seed cannot be deleted.</div>',
            source_list, count=1,
        )
        self.assertNotIn('Other messages belong on the detail page.', source_list)
        self.assertRegex(
            source_list,
            r'<div class="table-responsive source-list-results" role="region" aria-label="Sources" tabindex="0">\s*<table',
        )
        self.assertNotIn('source-list-results', default_list)
        self.assertNotIn('Other messages belong on the detail page.', default_list)
        self.assertNotIn('The seed was deleted.', default_list)
        self.assertIn('Other messages belong on the detail page.', opted_in_list)
        self.assertIn('data-dismiss="alert"', opted_in_list)
        self.assertIn('Other messages belong on the detail page.', detail_feedback)
        self.assertIn('aria-label="Close"', detail_feedback)
