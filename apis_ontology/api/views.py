"""
Views for custom API.

I.e. project-specific endpoints (not APIS built-in API).
"""

from apis_core.apis_metainfo.models import Uri
from apis_core.apis_relations.models import TempTriple
from django.contrib.postgres.expressions import ArraySubquery, Subquery
from django.db.models import Case, F, Func, Max, Min, OuterRef, Q, Value, When
from django.db.models.fields import CharField, IntegerField
from django.db.models.functions import Concat, JSONObject
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import mixins, pagination, permissions, viewsets

from apis_ontology.models import (
    Archive,
    Character,
    Expression,
    Glossar,
    Interpretatem,
    MetaCharacter,
    Organisation,
    Person,
    PhysicalObject,
    Place,
    ResearchPerspective,
    Topic,
    Work,
    WorkType,
)

from .filters import WorkPreviewSearchFilter
from .serializers import (
    CharacterDetailSerializer,
    GlossarDetailDataSerializer,
    GlossarPreviewSerializer,
    MetaCharacterDetailSerializer,
    PlaceDetailDataSerializer,
    PlacePreviewSerializer,
    ResearchPerspectiveDetailDataSerializer,
    TopicDetailDataSerializer,
    WorkDetailSerializer,
    WorkPreviewSerializer,
    get_work_type_data,
)


# Search result priority -> WorkType names (lower = first), see #411.
# Types not listed are sorted last.
WORK_TYPE_PRIORITY = {
    1: [
        "Roman",
        "Erzählung",
    ],
    2: [
        "Kinder- und Jugendbuch",
        "Essay",
        "Rede",
        "Poetik-Vorlesung",
        "Beitrag in Periodikum",
    ],
    3: [
        "Lyrik",
        "Drama",
        "Hörspieldrehbuch",
        "Filmdrehbuch, Filmvorlage",
    ],
    4: [
        "Paratext",
        "Hörspiel",
        "Literatursendung",
        "Übersetzung von Werken Frischmuths",
        "Übersetzung von Werken anderer Autor:innen",
        "Film",
        "Interview",
        "Korrespondenz",
        "Nachdichtung von Barbara Frischmuth",
        "Rezension",
        "literarischer Sachtext",
    ],
    5: [
        "Monografie",
        "Sammelband",
    ],
    6: [
        "Artikel",
        "Journalartikel",
        "Dissertation",
        "Diplomarbeit",
        "Hochschulschrift",
        "wissenschaftlicher Beitrag",
    ],
    7: [
        "anderweitige journalistische Rezeption",
        "Besprechung",
        "Ankündigung",
        "Porträt",
        "Bericht",
        "Vorabdruck",
    ],
    8: [
        "Musik",
        "Kunstwerk",
        "Drama-, Opernaufführung",
        "produktive Rezeption",
        "Hörspielübersetzung, Hörspielbearbeitung",
        "religiöser Text",
        "Nachschlagewerk",
    ],
}


class WorkPreviewPagination(pagination.LimitOffsetPagination):
    default_limit = 20
    max_limit = 100

    def paginate_queryset(self, queryset, request, view=None):
        self.facets = self.calculate_facets(queryset)
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        response = super(WorkPreviewPagination, self).get_paginated_response(data)
        response.data.update(
            {
                self.limit_query_param: self.limit,
                self.offset_query_param: self.offset,
                "facets": self.facets,
            }
        )
        return pagination.Response(dict(sorted(response.data.items())))

    def _build_work_type_hierarchy(self, items):
        # Create initial count dictionary
        counts = {}
        hierarchy = {}

        # First pass: Count direct occurrences and build hierarchy
        for item in items:
            if not item:
                continue
            type_id = item.get("id")
            parent_id = item.get("parent")

            if type_id not in counts:
                counts[type_id] = {
                    "id": type_id,
                    "name": item.get("name"),
                    "count": 1,
                    "parent": parent_id,
                    "children": [],
                }
            else:
                counts[type_id]["count"] += 1

            if parent_id:
                # Recursively fetch all parent data until root
                current_parent_id = parent_id
                while current_parent_id:
                    if current_parent_id not in hierarchy:
                        hierarchy[current_parent_id] = set()
                    if current_parent_id not in counts:
                        parent_data = get_work_type_data(current_parent_id)
                        counts[current_parent_id] = parent_data
                        # Add this type to its parent's hierarchy
                        if parent_data.get("parent"):
                            if parent_data["parent"] not in hierarchy:
                                hierarchy[parent_data["parent"]] = set()
                            hierarchy[parent_data["parent"]].add(current_parent_id)
                        current_parent_id = parent_data.get("parent")
                    else:
                        current_parent_id = counts[current_parent_id].get("parent")
                # Add original type to its immediate parent's hierarchy
                hierarchy[parent_id].add(type_id)

        # Fetch any missing data for types without parents
        for type_id, data in counts.items():
            if not data:
                counts[type_id] = get_work_type_data(type_id)

        # Second pass: Add child counts to parents and build tree
        processed_nodes = set()

        def aggregate_counts(type_id):
            total = counts[type_id]["count"]
            if type_id in hierarchy:
                for child_id in hierarchy[type_id]:
                    child_total = aggregate_counts(child_id)
                    total += child_total
                    if counts[child_id]["id"] not in processed_nodes:
                        counts[type_id]["children"].append(
                            {
                                "id": counts[child_id]["id"],
                                "key": counts[child_id]["name"],
                                "count": counts[child_id]["count"],
                                "children": counts[child_id]["children"],
                            }
                        )
                        processed_nodes.update([counts[child_id]["id"]])
            counts[type_id]["count"] = total
            return total

        # Start aggregation from root nodes (those without parents)
        root_nodes = [type_id for type_id, data in counts.items() if not data["parent"]]
        result = []
        for root in root_nodes:
            aggregate_counts(root)
            result.append(
                {
                    "id": counts[root]["id"],
                    "key": counts[root]["name"],
                    "count": counts[root]["count"],
                    "children": counts[root]["children"],
                }
            )

        return result

    def get_facet_data(self, field, queryset):
        # Special handling for work_type field
        if field == "work_type":
            items = []
            for item in queryset.all():
                attr_value = getattr(item, field)
                if attr_value:
                    items.extend(attr_value)
            return self._build_work_type_hierarchy(items)

        # Regular facet calculation for other fields
        res = {}
        for item in queryset.all():
            attr_value = getattr(item, field)
            # given that we use array fields there can be list of lists in annotations
            if attr_value and isinstance(attr_value[0], list):
                flattened_list = [x for sublist in attr_value for x in sublist]
            else:
                flattened_list = attr_value
            # Count 
            for k in flattened_list:
                if k in res:
                    res[k] += 1
                else:
                    res[k] = 1
        return sorted(
            [{"key": k, "count": v} for k, v in res.items()], key=lambda x: x["key"]
        )

    def calculate_facets(self, queryset):
        # Implement facet calculation
        res = {}
        for field in queryset.query.annotations.keys():
            if field.startswith("facet_"):
                res[field.replace("facet_", "")] = self.get_facet_data(field, queryset)
            elif field == "work_type":
                res["work_type"] = self.get_facet_data(field, queryset)
        res["primary_works"] = queryset.filter(primary_work=True).count()
        res["secondary_works"] = queryset.all().count() - res["primary_works"]

        return res

    def get_schema_operation_parameters(self, view):
        params = [
            {
                "name": self.limit_query_param,
                "in": "query",
                "description": "Number of results to return per page.",
                "required": False,
                "schema": {
                    "type": "integer",
                    "default": self.default_limit,
                    "maximum": self.max_limit,
                    "minimum": 1,
                },
            },
            {
                "name": self.offset_query_param,
                "in": "query",
                "description": "The initial index from which to return the results.",
                "required": False,
                "schema": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                },
            },
        ]
        return params

    def get_paginated_response_schema(self, schema):
        res_schema = super(WorkPreviewPagination, self).get_paginated_response_schema(
            schema
        )
        props = res_schema["properties"]
        new_props = {
            self.limit_query_param: {
                "type": "integer",
                "example": 100,
                "maximum": self.max_limit,
                "default": self.default_limit,
                "minimum": 1,
            },
            self.offset_query_param: {
                "type": "integer",
                "example": 300,
                "minimum": 0,
                "default": 0,
            },
            "facets": {
                "properties": {
                    "language": {
                        "type": "array",
                        "nullable": True,
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {
                                    "type": "string",
                                },
                                "count": {
                                    "type": "integer",
                                },
                            },
                        },
                        "example": [
                            {
                                "key": "Deutsch",
                                "count": 100,
                            }
                        ],
                    },
                    "topic": {
                        "type": "array",
                        "nullable": True,
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {
                                    "type": "string",
                                },
                                "count": {
                                    "type": "integer",
                                },
                            },
                        },
                        "example": [
                            {
                                "key": "Traum",
                                "count": 3,
                            }
                        ],
                    },
                    "work_type": {
                        "type": "array",
                        "nullable": True,
                        "items": {"$ref": "#/components/schemas/WorkTypeFacet"},
                        "example": [
                            {
                                "id": 4,
                                "key": "Prosa",
                                "count": 150,
                                "children": [
                                    {
                                        "id": 5,
                                        "key": "Roman",
                                        "count": 50,
                                        "children": [],
                                    }
                                ],
                            }
                        ],
                    },
                    "primary_works": {
                        "type": "integer",
                        "nullable": False,
                        "description": "Returns the number of primary works.",
                    },
                    "secondary_works": {
                        "type": "integer",
                        "nullable": False,
                        "description": "Returns the number of secondary works.",
                    },
                },
                "type": "object",
                "nullable": True,
            },
        }

        props.update(new_props)
        res_schema["properties"] = dict(sorted(props.items()))

        return res_schema


class WorkPreviewViewSet(viewsets.ReadOnlyModelViewSet):
    """
    API endpoint which returns minimal, partial Work objects
    enriched with data from other, related entities.

    The full result set is meant to populate the default view of the
    "Search" page on the Vue.js frontend (initial view, view when
    search has been cleared).
    """

    serializer_class = WorkPreviewSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    pagination_class = WorkPreviewPagination
    filter_backends = [DjangoFilterBackend]
    filterset_class = WorkPreviewSearchFilter

    def get_queryset(self):
        work_type_parent = WorkType.objects.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"), triple_set_from_obj__prop__id=7
        ).values("id")
        work_types = (
            WorkType.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["has type"],
            )
            .annotate(parent=Subquery(work_type_parent[:1]))
            .values(
                json=JSONObject(
                    id="id", name="name", name_plural="name_plural", parent="parent"
                )
            )
        )
        work_type_names = WorkType.objects.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"),
            triple_set_from_obj__prop__name_forward__in=["has type"],
        ).values_list("name", flat=True)

        expression_publisher = Organisation.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_reverse__in=["has publisher"],
        ).values("name")

        expression_places = (
            Place.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["is published in"],
            )
            .distinct()
            .values_list("name")
        )

        authors = (
            Person.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__name_forward__in=[
                    "is author of",
                ],
            )
            .order_by("id")
            .values(
                json=JSONObject(
                    id="id", label=Concat("surname", Value(", "), "forename")
                )
            )
        )

        related_expressions = (
            Expression.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_reverse__in=["realises"],
            ).annotate(
                publisher=Subquery(expression_publisher[:1]),
                places=ArraySubquery(expression_places),
            )
        ).values(
            json=JSONObject(
                title="title",
                subtitle="subtitle",
                edition="edition",
                edition_type="edition_type",
                language="language",
                publication_date="publication_date_iso_formatted",
                publisher="publisher",
                place_of_publication="places",
            )
        )

        facet_languages = (
            Expression.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_reverse__in=["realises"],
                language__len__gt=0,
            )
            .distinct()
            .values("language")
        )

        filter_years = Expression.objects.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"),
            triple_set_from_obj__prop__name_reverse__in=["realises"],
            publication_date_iso_formatted__isnull=False,
        )

        facet_topics = Topic.objects.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"),
            triple_set_from_obj__prop__name_forward__in=["is about topic"],
        ).values_list("name")

        works = (
            Work.objects.filter(include_for_search=True)
            .annotate(
                expression_data=ArraySubquery(related_expressions),
                work_type=ArraySubquery(work_types),
                work_type_names=ArraySubquery(work_type_names),
                facet_language=ArraySubquery(facet_languages),
                facet_topic=ArraySubquery(facet_topics),
                authors=ArraySubquery(authors),
                min_year=Subquery(
                    filter_years.annotate(
                        year=Min("publication_date_iso_formatted__year")
                    ).values("year")[:1]
                ),
                max_year=Subquery(
                    filter_years.annotate(
                        year=Max("publication_date_iso_formatted__year")
                    ).values("year")[:1]
                ),
            )
            .annotate(
                work_type_priority=Case(
                    *[
                        When(work_type_names__overlap=names, then=Value(prio))
                        for prio, names in sorted(WORK_TYPE_PRIORITY.items())
                    ],
                    output_field=IntegerField(),
                )
            )
            .order_by(F("work_type_priority").asc(nulls_last=True), "title", "subtitle")
        )

        return works


class WorkDetailViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """API endpoint which returns full Work objects.

    The full result set is meant to populate the detail view of the
    "Work" page on the Vue.js frontend.
    """

    serializer_class = WorkDetailSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    filter_backends = [DjangoFilterBackend]

    def get_queryset(self):
        related_uris = Uri.objects.filter(
            Q(root_object_id=OuterRef("pk")),
            ~Q(uri__startswith="https://frischmuth-dev.acdh-dev.oeaw.ac.at"),
        ).values_list("uri", flat=True)

        work_types = WorkType.objects.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"),
            triple_set_from_obj__prop__name_forward__in=["has type"],
        ).values(
            json=JSONObject(
                id="id",
                name="name",
                name_plural="name_plural",
            )
        )

        expression_publisher = Organisation.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_reverse__in=["has publisher"],
        ).values(
            json=JSONObject(
                id="id",
                name="name",
            )
        )

        related_places = (
            Place.objects.all()
            .annotate(
                uris=ArraySubquery(related_uris),
            )
            .values(
                json=JSONObject(
                    id="id",
                    name="name",
                    alternative_name="alternative_name",
                    description="description",
                    longitude="longitude",
                    latitude="latitude",
                    relation_type="triple_set_from_obj__prop__name_forward",
                    uris="uris",
                )
            )
            .order_by("name")
        )

        expression_places = related_places.filter(
            triple_set_from_obj__subj_id=OuterRef("pk"),
            triple_set_from_obj__prop__name_forward__in=["is published in"],
        ).distinct()

        related_persons = (
            Person.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__name_forward__in=[
                    "is author of",
                    "is editor of",
                ],
            )
            .annotate(
                uris=ArraySubquery(related_uris),
            )
            .values(
                json=JSONObject(
                    id="id",
                    forename="forename",
                    surname="surname",
                    fallback_name="fallback_name",
                    relation_type="triple_set_from_subj__prop__name_reverse",
                    uris="uris",
                )
            )
            .order_by("surname", "forename")
        )

        related_work = Work.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward="is realised in",
        ).values("id")

        included_expressions = (
            Expression.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__name_forward="expression is part of expression",
            )
            .annotate(related_work_id=Subquery(related_work[:1]))
            .filter(related_work_id__isnull=False)
            .values(json=JSONObject(id="id", title="title", work_id="related_work_id"))
        )
        related_expression_tt = (
            Expression.objects.filter(pk=OuterRef("obj_id"))
            .annotate(related_work_id=Subquery(related_work[:1]))
            .filter(related_work_id__isnull=False)
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    work_id="related_work_id",
                    publication_date="publication_date_iso_formatted",
                )
            )
        )
        included_in_expressions = (
            TempTriple.objects.filter(
                subj_id=OuterRef("pk"),
                prop__name_forward__in=[
                    "expression is part of expression",
                    "is realised in",
                ],
            )
            .annotate(
                expression=Subquery(related_expression_tt[:1]),
                kind=Case(
                    When(
                        prop__name_forward="expression is part of expression",
                        then=Value("Sammelband"),
                    ),
                    When(
                        prop__name_forward="is realised in",
                        then=Value("Zeitung"),
                    ),
                    default=Value("other"),
                    output_field=CharField(),
                ),
            )
            .filter(expression__isnull=False)
            .values(
                json=JSONObject(
                    id="expression__id",
                    title="expression__title",
                    publication_date="expression__publication_date",
                    kind="kind",
                    work_id="expression__work_id",
                )
            )
        )

        related_expressions = (
            (
                Expression.objects.filter(
                    triple_set_from_obj__subj_id=OuterRef("pk"),
                    triple_set_from_obj__prop__name_reverse__in=["realises"],
                ).annotate(
                    publisher=Subquery(expression_publisher[:1]),
                    places=ArraySubquery(expression_places),
                    persons=ArraySubquery(related_persons),
                    included_works=ArraySubquery(included_expressions),
                    included_in=ArraySubquery(included_in_expressions),
                )
            )
            .values(
                json=JSONObject(
                    title="title",
                    subtitle="subtitle",
                    edition="edition",
                    edition_type="edition_type",
                    language="language",
                    publication_date="publication_date_iso_formatted",
                    publisher="publisher",
                    place_of_publication="places",
                    persons="persons",
                    included_works="included_works",
                    included_in="included_in",
                    relevant_pages="relevant_pages",
                )
            )
            .order_by("title", "subtitle")
        )
        metacharacter = MetaCharacter.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
        ).values(
            json=JSONObject(
                id="id",
                name="name",
            )
        )

        related_characters = (
            Character.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["features"],
            )
            .annotate(metacharacter=Subquery(metacharacter[:1]))
            .values(
                json=JSONObject(
                    id="id",
                    forename="forename",
                    surname="surname",
                    fallback_name="fallback_name",
                    relevancy="relevancy",
                    fictionality="fictionality",
                    metacharacter="metacharacter",
                )
            )
            .order_by("surname", "forename", "fallback_name")
        )

        work_places = (
            related_places.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
            )
            .order_by("name")
            .distinct()
        )

        related_archive = Archive.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=["holds"],
        ).values(
            json=JSONObject(
                id="id",
                name="name",
                description="description",
                location="location",
                website="website",
            )
        )

        held_physical_objects = (
            PhysicalObject.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["holds or supports"],
            )
            .values(json=JSONObject(id="id", name="name"))
            .order_by("name")
        )

        related_physical_objects = (
            PhysicalObject.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__name_forward__in=["relates to"],
            )
            .annotate(
                archive=Subquery(related_archive),
                holds_or_supports=ArraySubquery(held_physical_objects),
            )
            .values(
                json=JSONObject(
                    id="id",
                    name="name",
                    description="description",
                    vorlass_doc_reference="vorlass_doc_reference",
                    archive="archive",
                    holds_or_supports="holds_or_supports",
                )
            )
            .order_by("name")
        )

        topics = (
            Topic.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["is about topic"],
            )
            .values(
                json=JSONObject(
                    id="id",
                    name="name",
                    alternative_name="alternative_name",
                    description="description",
                    notes="notes",
                )
            )
            .order_by("name")
        )
        research_perspectives = (
            ResearchPerspective.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=[
                    "applies research perspective"
                ],
            )
            .values(
                json=JSONObject(
                    id="id",
                    name="name",
                    alternative_name="alternative_name",
                    description="description",
                    notes="notes",
                )
            )
            .order_by("name")
        )
        authors = Person.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=[
                "is author of",
            ],
        ).values(
            json=JSONObject(
                id="id",
                forename="forename",
                surname="surname",
                fallback_name="fallback_name",
            )
        )
        source_works = (
            Work.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
                triple_set_from_obj__prop__name_forward__in=["has source"],
            )
            .annotate(authors=ArraySubquery(authors))
            .values(
                json=JSONObject(
                    id="id", title="title", subtitle="subtitle", authors="authors"
                )
            )
        )

        forward_work_relations = (
            Work.objects.filter(
                triple_set_from_obj__subj_id=OuterRef("pk"),
            )
            .annotate(authors=ArraySubquery(authors))
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    subtitle="subtitle",
                    relation_type="triple_set_from_obj__prop__name_forward",
                    authors="authors",
                )
            )
            .order_by("title", "subtitle")
        )
        reverse_work_relations = (
            Work.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
            )
            .annotate(authors=ArraySubquery(authors))
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    subtitle="subtitle",
                    relation_type="triple_set_from_subj__prop__name_reverse",
                    authors="authors",
                )
            )
            .order_by("title", "subtitle")
        )
        related_interpretatems = (
            Interpretatem.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__name_forward__in=["interprets"],
            )
            .annotate(sources=ArraySubquery(source_works))
            .values(
                json=JSONObject(id="id", description="description", sources="sources")
            )
            .order_by("name", "description")
        )

        works = (
            Work.objects.all()
            .annotate(
                expression_data=ArraySubquery(related_expressions),
                work_type=ArraySubquery(work_types),
                related_characters=ArraySubquery(related_characters),
                related_physical_objects=ArraySubquery(related_physical_objects),
                related_topics=ArraySubquery(topics),
                related_research_perspectives=ArraySubquery(research_perspectives),
                related_persons=ArraySubquery(related_persons),
                related_places=ArraySubquery(work_places),
                related_interpretatems=ArraySubquery(related_interpretatems),
                forward_work_relations=ArraySubquery(forward_work_relations),
                reverse_work_relations=ArraySubquery(reverse_work_relations),
            )
            .annotate(
                combined_work_relations=Func(
                    F("forward_work_relations"),
                    F("reverse_work_relations"),
                    function="array_cat",
                )
            )
            .order_by("title", "subtitle")
        )
        return works


class PlaceViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns Place objects by id only
    """

    serializer_class = PlaceDetailDataSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        authors = Person.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=[
                "is author of",
            ],
        ).order_by("surname", "forename", "fallback_name")
        work_relations = (
            Work.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
                triple_set_from_subj__prop__id__in=[2, 3],
            )
            .annotate(
                authors=ArraySubquery(
                    authors.values(
                        json=JSONObject(
                            id="id",
                            forename="forename",
                            surname="surname",
                            fallback_name="fallback_name",
                        )
                    )
                ),
                author=Subquery(authors.values("surname")[:1]),
            )
            .order_by("author", "title")
            .values(
                json=JSONObject(
                    id="id", title="title", subtitle="subtitle", authors="authors"
                )
            )
        )
        res = Place.objects.all().annotate(related_works=ArraySubquery(work_relations))
        return res


class ResearchPerspectiveViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns ResearchPerspective objects by id only
    """

    serializer_class = ResearchPerspectiveDetailDataSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        authors = Person.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=[
                "is author of",
            ],
        ).order_by("surname", "forename", "fallback_name")
        work_relations = (
            Work.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
            )
            .annotate(
                authors=ArraySubquery(
                    authors.values(
                        json=JSONObject(
                            id="id",
                            forename="forename",
                            surname="surname",
                            fallback_name="fallback_name",
                        )
                    )
                ),
                author=Subquery(authors.values("surname")[:1]),
            )
            .order_by("author", "title")
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    subtitle="subtitle",
                    authors="authors",
                )
            )
        )
        res = ResearchPerspective.objects.all().annotate(
            related_works=ArraySubquery(work_relations)
        )
        return res


class TopicViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns ResearchPerspective objects by id only
    """

    serializer_class = TopicDetailDataSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        authors = Person.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=[
                "is author of",
            ],
        ).order_by("surname", "forename", "fallback_name")
        work_relations = (
            Work.objects.filter(
                triple_set_from_subj__obj_id=OuterRef("pk"),
            )
            .annotate(
                authors=ArraySubquery(
                    authors.values(
                        json=JSONObject(
                            id="id",
                            forename="forename",
                            surname="surname",
                            fallback_name="fallback_name",
                        )
                    )
                ),
                author=Subquery(authors.values("surname")[:1]),
            )
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    subtitle="subtitle",
                    authors="authors",
                )
            )
            .order_by("author", "title")
        )
        res = Topic.objects.all().annotate(related_works=ArraySubquery(work_relations))
        return res


class MetaCharacterViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns Metacharacter objects by id only
    """

    serializer_class = MetaCharacterDetailSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        authors = Person.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
            triple_set_from_subj__prop__name_forward__in=[
                "is author of",
            ],
        ).values(
            json=JSONObject(
                id="id",
                forename="forename",
                surname="surname",
                fallback_name="fallback_name",
            )
        )
        work_relations = (
            Work.objects.filter(
                triple_set_from_subj__obj__triple_set_from_obj__subj_id=OuterRef("pk"),
            )
            .annotate(authors=ArraySubquery(authors))
            .order_by("title")
            .values(
                json=JSONObject(
                    id="id",
                    title="title",
                    subtitle="subtitle",
                    authors="authors",
                )
            )
        )
        res = MetaCharacter.objects.all().annotate(
            related_works=ArraySubquery(work_relations),
        )
        return res


class GlossarViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns Glossary objects by id only
    """

    serializer_class = GlossarDetailDataSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        work_relations = Work.objects.filter(
            triple_set_from_subj__obj_id=OuterRef("pk"),
        ).values(
            json=JSONObject(
                id="id",
                title="title",
                subtitle="subtitle",
            )
        )
        res = Glossar.objects.all().annotate(
            related_works=ArraySubquery(work_relations)
        )
        return res


class CharacterDetailViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """
    API endpoint which returns Character objects by id only
    """

    serializer_class = CharacterDetailSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        uris = Uri.objects.filter(
            Q(root_object__triple_set_from_obj__subj_id=OuterRef("pk")),
            Q(root_object__triple_set_from_obj__prop__name_forward="is based on"),
            ~Q(uri__startswith="https://frischmuth-dev.acdh-dev.oeaw.ac.at"),
        ).values_list("uri", flat=True)
        res = Character.objects.all().annotate(uris=ArraySubquery(uris))
        return res


class GlossarPreviewViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = GlossarPreviewSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    queryset = Glossar.objects.all()


class PlacePreviewViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PlacePreviewSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    queryset = Place.objects.filter(
        triple_set_from_obj__prop__id__in=[1, 2, 3]
    ).distinct()
