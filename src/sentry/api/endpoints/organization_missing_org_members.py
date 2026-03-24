from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import timedelta
from email.headerregistry import Address
from functools import reduce
from typing import Any

from django.db.models import Count, Q, OuterRef, Subquery, CharField
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from sentry import roles
from sentry.api.api_owners import ApiOwner
from sentry.api.api_publish_status import ApiPublishStatus
from sentry.api.base import cell_silo_endpoint
from sentry.api.bases.organization import OrganizationEndpoint, OrganizationPermission
from sentry.api.serializers import Serializer, serialize
from sentry.constants import ObjectStatus
from sentry.integrations.base import IntegrationFeatures
from sentry.integrations.services.integration import integration_service
from sentry.integrations.types import IntegrationProviderSlug
from sentry.models.commit import Commit
from sentry.models.repository import Repository
from sentry.models.organizationmember import OrganizationMember
from sentry.models.commitauthor import CommitAuthor
from sentry.models.organization import Organization

FILTERED_EMAILS = {
    "%%@gmail.com",
    "%%@yahoo.com",
    "%%@icloud.com",
    "%%@hotmail.com",
    "%%@outlook.com",
    "%%@noreply.github.com",
    "%%@localhost",
    "action@github.com",
}


class MissingOrgMemberSerializer(Serializer):
    def serialize(self, obj, attrs, user, **kwargs):
        formatted_external_id = _format_external_id(obj.external_id)

        return {
            "email": obj.email,
            "externalId": formatted_external_id,
            "commitCount": obj.commit__count,
        }


class MissingMembersPermission(OrganizationPermission):
    scope_map = {"GET": ["org:write"]}


def _format_external_id(external_id: str | None) -> str | None:
    formatted_external_id = external_id

    if external_id is not None and ":" in external_id:
        formatted_external_id = external_id.split(":")[1]

    return formatted_external_id


def _get_missing_organization_members(
    organization: Organization,
    provider: str,
    integration_ids: Sequence[int],
    shared_domain: str | None,
) -> list[Any]:
    org_id = organization.id
    thirty_days_ago = timezone.now() - timedelta(days=30)

    # 1. Filtramos los repositorios válidos
    repo_ids = Repository.objects.filter(
        organization_id=org_id,
        provider="integrations:" + provider,
        integration_id__in=integration_ids
    ).values_list("id", flat=True)

    # 2. Obtenemos los emails de los miembros actuales para excluirlos (Upper case)
    existing_emails = OrganizationMember.objects.filter(
        organization_id=org_id
    ).extra(
        select={'upper_email': 'UPPER(COALESCE(email, user_email))'}
    ).values_list('upper_email', flat=True)

    # 3. Construimos el QuerySet base de CommitAuthor
    queryset = CommitAuthor.objects.filter(
        organization_id=org_id,
        commit__organization_id=org_id,
        commit__date_added__gte=thirty_days_ago,
        commit__repository_id__in=repo_ids
    ).exclude(
        external_id__isnull=True
    ).annotate(
        commit__count=Count("commit")
    )

    # 4. Filtros de email (Lógica de dominios)
    if shared_domain:
        queryset = queryset.filter(email__icontains=shared_domain)
    else:
        for filtered_email in FILTERED_EMAILS:
            # Quitamos los '%%' del inicio para usar el lookup de Django
            clean_domain = filtered_email.replace("%%", "")
            queryset = queryset.exclude(email__iendswith=clean_domain)

    # 5. Filtros finales (No emails con '+', no miembros existentes)
    queryset = queryset.exclude(email__contains="+")
    
    # Excluir si el email (en mayúsculas) ya existe en la organización
    # Nota: Usamos extra porque Sentry usa un esquema de DB que a veces requiere SQL manual para UPPER en filtros complejos
    queryset = queryset.extra(
        where=['UPPER(sentry_commitauthor.email::text) NOT IN (SELECT UPPER(COALESCE(email, user_email)) FROM sentry_organizationmember WHERE organization_id = %s)'],
        params=[org_id]
    )

    return list(queryset.order_by("-commit__count")[:50])

def _get_shared_email_domain(organization: Organization) -> str | None:
    # if a member has user_email=None, then they have yet to accept an invite
    org_owners = organization.get_members_with_org_roles(roles=[roles.get_top_dog().id]).exclude(
        Q(user_email=None) | Q(user_email="")
    )

    def _get_email_domain(email: str) -> str | None:
        try:
            domain = Address(addr_spec=email).domain
        except Exception:
            return None

        return domain

    owner_email_domains = {_get_email_domain(owner.user_email) for owner in org_owners}

    # all owners have the same email domain
    if len(owner_email_domains) == 1:
        return owner_email_domains.pop()

    return None


@cell_silo_endpoint
class OrganizationMissingMembersEndpoint(OrganizationEndpoint):
    owner = ApiOwner.ECOSYSTEM
    publish_status = {
        "GET": ApiPublishStatus.EXPERIMENTAL,
    }

    permission_classes = (MissingMembersPermission,)

    def get(self, request: Request, organization: Organization) -> Response:
        # ensure the organization has an integration with the commit feature
        integrations = integration_service.get_integrations(
            organization_id=organization.id, status=ObjectStatus.ACTIVE
        )

        def provider_reducer(dict, integration):
            if not integration.has_feature(feature=IntegrationFeatures.COMMITS):
                return dict
            if dict.get(integration.provider):
                dict[integration.provider].append(integration.id)
            else:
                dict[integration.provider] = [integration.id]

            return dict

        integration_provider_to_ids: dict[str, Sequence[int]] = reduce(
            provider_reducer, integrations, defaultdict(list)
        )

        shared_domain = _get_shared_email_domain(organization)

        missing_org_members = []

        for integration_provider, integration_ids in integration_provider_to_ids.items():
            # TODO(cathy): allow other integration providers
            if integration_provider != IntegrationProviderSlug.GITHUB.value:
                continue

            queryset = _get_missing_organization_members(
                organization, integration_provider, integration_ids, shared_domain
            )

            missing_members_for_integration = {
                "integration": integration_provider,
                "users": serialize(queryset, request.user, serializer=MissingOrgMemberSerializer()),
            }

            missing_org_members.append(missing_members_for_integration)

        return Response(
            missing_org_members,
            status=status.HTTP_200_OK,
        )
