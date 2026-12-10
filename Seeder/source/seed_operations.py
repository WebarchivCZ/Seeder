from contextlib import contextmanager

from django.db import transaction
from django.shortcuts import get_object_or_404

from .models import Seed, Source


LAST_SEED = 'last_seed'
MAIN_SEED = 'main_seed'


@contextmanager
def locked_source(source_id):
    """Serialize seed writes against the same parent Source."""
    with transaction.atomic():
        # Seed-addressed operations have historically included inactive parents.
        yield get_object_or_404(Source._base_manager.select_for_update(), pk=source_id)


@contextmanager
def locked_seed(seed_id):
    source_id = get_object_or_404(Seed.objects.only('source_id'), pk=seed_id).source_id
    with locked_source(source_id) as source:
        yield get_object_or_404(source.seed_set, pk=seed_id)


def seed_delete_reason(source, seed_id):
    if source.seed_set.count() == 1:
        return LAST_SEED

    main_seed = source.main_seed
    if main_seed is not None and main_seed.pk == seed_id:
        return MAIN_SEED

    return None
