import source
import blacklists

from rest_framework import viewsets
from rest_framework import mixins as rf_mixins
from rest_framework.decorators import action
from rest_framework.response import Response
from source.seed_operations import locked_source

from . import serializers


class CategoryViewSet(rf_mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = serializers.CategorySerializer
    queryset = source.models.Category.objects.all()


class SourceViewSet(rf_mixins.RetrieveModelMixin, rf_mixins.UpdateModelMixin,
                    viewsets.GenericViewSet):
    """
    Viewset that does not implement listing, deleting and creating of sources.
    """
    serializer_class = serializers.SourceSerializer
    queryset = source.models.Source.objects.all()
    http_method_names = ['head', 'get', 'patch']


class SeedViewSet(viewsets.GenericViewSet, rf_mixins.RetrieveModelMixin,
                  rf_mixins.UpdateModelMixin):
    """
    Viewset for updating seeds
    """
    serializer_class = serializers.SeedSerializer
    queryset = source.models.Seed.objects.all()

    def update(self, request, *args, **kwargs):
        source_id = self.get_object().source_id
        with locked_source(source_id):
            # UpdateModelMixin re-reads the seed before validation and saving.
            self.queryset = self.get_queryset().filter(source_id=source_id)
            return super().update(request, *args, **kwargs)


class BlacklistViewSet(viewsets.GenericViewSet, rf_mixins.RetrieveModelMixin,
                       rf_mixins.ListModelMixin):
    serializer_class = serializers.BlacklistSerializer
    queryset = blacklists.models.Blacklist.objects.all()

    @action(methods=['get'], detail=False)
    def lastchanged(self, request):
        return Response({
            'lastChanged': blacklists.models.Blacklist.last_change(),
        })
