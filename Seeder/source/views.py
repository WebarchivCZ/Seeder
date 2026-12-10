from django.urls import reverse
from django.views import View
from django.views.generic import DetailView
from django.http import Http404, HttpResponseRedirect
from django.core.exceptions import PermissionDenied
from django.contrib.auth.decorators import login_required
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_control
from django.utils.translation import ugettext_lazy as _
from django.views.generic.base import TemplateView
from django.views.generic.edit import FormView
from django.db.models import Q
from django.contrib import messages

from dal import autocomplete
from formtools.wizard.views import SessionWizardView
from datetime import datetime

from contracts.models import Contract
from core.generic_views import ObjectMixinFixed, MessageView
from publishers import forms as publisher_forms
from core import generic_views
from comments.views import CommentViewGeneric

from . import forms, models, tables, field_filters, constants, seed_operations


def show_publisher_create_form(wizard):
    """
        Django form wizard condition
    """
    cleaned_data = wizard.get_cleaned_data_for_step('source') or {}
    return not cleaned_data.get('publisher', False)


def show_publisher_choose_form(wizard):
    """
        Django form wizard condition
    """
    cleaned_data = wizard.get_cleaned_data_for_step('source') or {}
    return cleaned_data.get('publisher', False)


class SourceView(generic_views.LoginMixin, MessageView):
    view_name = 'sources'
    model = models.Source

    def dispatch(self, request, *args, **kwargs):
        if hasattr(self, "get_object"):
            msg = (_("Zdroje se stavem 'Archivován' a 'Archivován bez smlouvy' "
                     "musí mít vybranou Frekvenci sklízení"), messages.ERROR)
            obj = self.get_object()
            if isinstance(obj, models.Source):
                # Archiving states should have Frequency set
                if (obj.state in constants.ARCHIVING_STATES and
                        obj.frequency is None):
                    self.add_message(*msg)
            elif isinstance(obj, models.Seed):
                if (obj.source.state in constants.ARCHIVING_STATES and
                        obj.source.frequency is None):
                    self.add_message(*msg)
        else:
            pass
        return super().dispatch(request, *args, **kwargs)


class AddSource(generic_views.LoginMixin, SessionWizardView):
    template_name = 'add_source.html'
    # view_name = 'add_source'

    form_list = (
        ('source', forms.SourceForm),
        ('duplicity', forms.DuplicityForm),
        ('choose_publisher', publisher_forms.ContactChoiceForm),
        ('create_publisher', publisher_forms.PublisherForm),
    )

    template_names = {
        'duplicity': 'duplicity_check.html',
    }

    titles = {
        'source': _('Add source'),
        'create_publisher': _('Add publisher'),
        'choose_publisher': _('Choose contact person'),
        'duplicity': _('Check for duplicities'),
    }

    condition_dict = {
        'create_publisher': show_publisher_create_form,
        'choose_publisher': show_publisher_choose_form
    }

    def get_title(self):
        return self.titles[self.steps.current]

    def get_form(self, step=None, data=None, files=None):
        """
            Dynamically set source form according to user rights
        """
        step = step or self.steps.current
        is_manager = self.request.user.has_perm('core.manage_sources')
        form_class = self.form_list[step]

        if step == 'source' and is_manager:
            form_class = forms.ManagementSourceForm
            form = form_class(prefix=self.get_form_prefix(step, form_class),
                              data=data, files=files)
            owner = form.fields['owner']
            owner.initial = self.request.user
            return form

        elif step == 'choose_publisher':
            publisher = self.get_cleaned_data_for_step('source')['publisher']
            form = form_class(prefix=self.get_form_prefix(step, form_class),
                              data=data, files=files)
            contact = form.fields['contact']
            contact.queryset = publisher.contactperson_set.all()
            if contact.queryset.exists():
                contact.initial = contact.queryset.first()
            return form

        return form_class(prefix=self.get_form_prefix(step, form_class),
                          data=data, files=files)

    def get_template_names(self):
        if self.steps.current in self.template_names:
            return self.template_names[self.steps.current]
        return super().get_template_names()

    def get_duplicities(self):
        """
        Returns queryset with similar records
        """

        source_data = self.get_cleaned_data_for_step('source')
        publisher_data = self.get_cleaned_data_for_step('create_publisher')
        filters = (Q(name__icontains=source_data['name']) |
                   Q(seed__url=source_data['main_url']))
        if publisher_data:
            filters |= Q(publisher__name__icontains=publisher_data['name'])

        return models.Source.objects.filter(filters).distinct()

    def done(self, form_list, **kwargs):
        form_dict = kwargs['form_dict']
        user = self.request.user
        source_form = form_dict['source']
        publisher_new = form_dict.get('create_publisher', None)
        publisher_choice = form_dict.get('choose_publisher', None)
        is_manager = user.has_perm('core.manage_sources')

        source = source_form.save(commit=False)
        source.created_by = user

        if not is_manager or not source.created_by:
            source.owner = user

        if publisher_new:
            source.publisher, source.publisher_contact = publisher_new.save()
        if publisher_choice:
            # this forms has two modes - create new object or choose existing
            contact = publisher_choice.cleaned_data['contact']
            if not contact:
                contact = publisher_choice.save(commit=False)
                contact.publisher = source.publisher
                contact.save()
            source.publisher_contact = contact
        source.save()
        # Since Keywords are Many2Many, they cannot be saved on commit=False,
        # hence save_m2m must be called on the form after committing the object
        source_form.save_m2m()

        models.Seed(
            url=source_form.cleaned_data['main_url'],
            source=source
        ).save()

        return HttpResponseRedirect(source.get_absolute_url())


class SourceDetail(SourceView, DetailView, CommentViewGeneric):
    template_name = 'source.html'
    context_object_name = 'source'
    threaded_comments = True


class SourceEdit(SourceView, generic_views.EditView):
    form_class = forms.SourceEditForm
    template_name = 'edit_source.html'


class DeleteView(View, SourceView, ObjectMixinFixed):
    def post(self, request, *args, **kwargs):
        s = self.get_object()

        if not request.user.is_superuser:
            self.add_message(
                _("You dont have permission for deactivating source"),
                messages.ERROR
            )
            return HttpResponseRedirect(s.get_absolute_url())

        s.active = False
        s.save()

        s.delete_blob()  # remove from search

        self.add_message(
            _('Source deactivated, it might still appear in searches.'),
            messages.SUCCESS
        )
        return HttpResponseRedirect(reverse('source:list'))


class SeedAdd(SourceView, generic_views.ObjectMixinFixed, FormView):
    form_class = forms.SeedEdit

    title = _('Add seed')
    template_name = 'add_form.html'

    def post(self, request, *args, **kwargs):
        with seed_operations.locked_source(kwargs['pk']) as source:
            if not source.active:
                raise Http404
            self.object = source
            return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        seed = form.save(commit=False)
        seed.source = self.object
        seed.save()
        return HttpResponseRedirect(self.object.get_absolute_url())


@method_decorator(cache_control(private=True, no_store=True), name='dispatch')
class SeedEdit(SourceView, generic_views.EditView):
    form_class = forms.SeedEdit
    model = models.Seed
    template_name = "edit_seed.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # A bound ModelForm can change the in-memory instance during validation.
        target = self.get_object()
        context['seed_delete_target'] = target
        context['seed_delete_reason'] = seed_operations.seed_delete_reason(
            target.source, target.pk,
        )
        return context

    def post(self, request, *args, **kwargs):
        with seed_operations.locked_seed(kwargs['pk']) as seed:
            self.object = seed
            form = self.get_form()
            if form.is_valid():
                return self.form_valid(form)
            return self.form_invalid(form)


@method_decorator(cache_control(private=True, no_store=True), name='dispatch')
class SeedDelete(View):
    protection_messages = {
        seed_operations.LAST_SEED: _(
            "The source's last seed cannot be deleted. "
            "Add another seed and select the main seed first."
        ),
        seed_operations.MAIN_SEED: _(
            'The main seed cannot be deleted. Select another main seed first.'
        ),
    }

    @method_decorator(login_required)
    def post(self, request, *args, **kwargs):
        if not request.user.is_active:
            raise PermissionDenied

        with seed_operations.locked_seed(kwargs['pk']) as seed:
            source = seed.source
            redirect_url = source.get_absolute_url() if source.active else reverse('source:list')
            reason = seed_operations.seed_delete_reason(source, seed.pk)
            if reason is None:
                seed.delete()

        if reason is None:
            messages.success(request, _('The seed was deleted.'), extra_tags='seed-deletion-feedback')
        else:
            messages.error(request, self.protection_messages[reason], extra_tags='seed-deletion-feedback')
        return HttpResponseRedirect(redirect_url)


class History(SourceView, generic_views.HistoryView):
    """
        History log
    """
    pass


class SourceList(SourceView, generic_views.FilteredListView):
    title = _('Sources')
    template_name = 'source_list.html'
    table_class = tables.SourceTable
    filterset_class = field_filters.SourceFilter

    add_link = 'source:add'

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        if isinstance(response, TemplateResponse):
            feedback = []
            for message in messages.get_messages(self.request):
                if message.extra_tags == 'seed-deletion-feedback':
                    feedback.append(message)
                else:
                    # Preserve ordinary messages for the next page that renders them.
                    messages.add_message(
                        self.request, message.level, message.message, extra_tags=message.extra_tags,
                    )
            response.context_data['seed_deletion_feedback'] = feedback
        return response

    def get_df_for_full_export(self):
        from .models import Source
        return Source.export_all_sources()


class CategoryAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return models.Category.objects.none()

        qs = models.Category.objects.all()
        if self.q:
            qs = qs.filter(name__icontains=self.q)
        return qs.distinct()


class SubcategoryAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return models.SubCategory.objects.none()
        qs = models.SubCategory.objects.all()

        category = self.forwarded.get('category', None)
        if category:
            qs = qs.filter(category=category)

        if self.q:
            qs = qs.filter(name__icontains=self.q)
        return qs.distinct()


class SourceAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return models.Source.objects.none()

        qs = models.Source.objects.all()
        if self.q:
            qs = qs.filter(
                Q(name__icontains=self.q) |
                Q(seed__url__icontains=self.q)
            )
        return qs.distinct()


class SourcePublicAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return models.Source.objects.none()

        qs = models.Source.objects.archiving()
        if self.q:
            qs = qs.filter(
                Q(name__icontains=self.q) |
                Q(seed__url__icontains=self.q)
            )
        return qs.distinct()


class KeywordAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return models.KeyWord.objects.none()

        qs = models.KeyWord.objects.all()
        if self.q:
            qs = qs.filter(word__icontains=self.q)
        return qs.distinct()


class SourceDump(TemplateView):
    template_name = 'dump.txt'

    content_type = 'text/text'

    def get_context_data(self, **kwargs):
        c = super().get_context_data(**kwargs)
        c['urls'] = models.Seed.objects.public_seeds(
        ).all().values_list('url', flat=True)
        return c
