import source
import publishers
import blacklists

from rest_framework.exceptions import NotFound
from rest_framework.serializers import ModelSerializer
from rest_framework.fields import CharField

from source.seed_operations import locked_source


class SubCategorySerializer(ModelSerializer):
    class Meta:
        model = source.models.SubCategory
        fields = ['id', 'name', 'subcategory_id']


class CategorySerializer(ModelSerializer):
    sub_categories = SubCategorySerializer(source='subcategory_set', many=True)

    class Meta:
        model = source.models.Category
        fields = ['id', 'name', 'sub_categories']


class ContactPersonSerializer(ModelSerializer):
    class Meta:
        model = publishers.models.ContactPerson
        fields = '__all__'


class PublisherSerializer(ModelSerializer):
    contacts = ContactPersonSerializer(
        source='contactperson_set',
        many=True
    )

    class Meta:
        model = publishers.models.Publisher
        fields = '__all__'


class SeedSerializer(ModelSerializer):
    class Meta:
        model = source.models.Seed
        exclude = ['source']


class SourceSerializer(ModelSerializer):
    publisher = PublisherSerializer(read_only=True)
    seed = SeedSerializer(source='main_seed')

    mdt = CharField(read_only=True, source='sub_category.subcategory_id')

    def update(self, instance, validated_data):
        try:
            if 'main_seed' in validated_data:
                # The Source read during request validation may predate another update.
                with locked_source(instance.pk) as current_source:
                    if not current_source.active:
                        raise NotFound()
                    return super().update(current_source, validated_data)
            return super().update(instance, validated_data)
        except source.models.Seed.DoesNotExist as exc:
            raise NotFound() from exc

    class Meta:
        model = source.models.Source
        exclude = ['created_by', 'owner']


class BlacklistSerializer(ModelSerializer):
    class Meta:
        model = blacklists.models.Blacklist
        fields = '__all__'
