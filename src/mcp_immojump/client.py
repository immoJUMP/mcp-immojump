from __future__ import annotations

import uuid
import re
import os

import copy
import logging
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx


_DEFAULT_ALLOWED_BASE_URLS = {
    'http://localhost:8081',
    'https://beta.immojump.de',
    'https://immojump.de',
}

# Allow operators to whitelist additional ImmoJUMP-compatible base URLs
# at runtime via env. Comma-separated, e.g.:
#   ALLOWED_BASE_URLS_EXTRA=https://opulibra-estate.de,https://customer2.de
# Empty / unset env keeps the default set.
def _load_extra_base_urls() -> set[str]:
    raw = os.getenv('ALLOWED_BASE_URLS_EXTRA', '') or ''
    return {u.strip().rstrip('/') for u in raw.split(',') if u.strip()}


ALLOWED_BASE_URLS = _DEFAULT_ALLOWED_BASE_URLS | _load_extra_base_urls()


logger = logging.getLogger(__name__)


def _normalize_datetime(value: Any) -> Any:
    """Coerce a user-supplied value into ISO datetime (UTC).

    Accepts:
    - date-only strings "YYYY-MM-DD" -> "YYYY-MM-DDT00:00:00+00:00"
    - full ISO datetime strings (with or without tz) -> normalized to UTC
    - None / empty -> returned unchanged
    - Non-string / unparseable -> returned unchanged (backend validates)
    """
    if value is None:
        return value
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    try:
        if len(text) == 10 and text[4] == '-' and text[7] == '-':
            dt = datetime.fromisoformat(text)
        else:
            normalized = text[:-1] + '+00:00' if text.endswith('Z') else text
            dt = datetime.fromisoformat(normalized)
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


# Keep backward-compat alias used in tests
_normalize_due_date = _normalize_datetime


def _normalize_date_only(value: Any) -> Any:
    """Coerce a user-supplied value into date-only string "YYYY-MM-DD".

    Accepts:
    - date-only strings "YYYY-MM-DD" -> returned as-is
    - full ISO datetime strings -> truncated to date part
    - None / empty / non-string / unparseable -> returned unchanged
    """
    if value is None:
        return value
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    # Already date-only
    if len(text) == 10 and text[4] == '-' and text[7] == '-':
        return text
    # Full datetime — extract the date part from the input (user's local date,
    # not UTC-converted) since date-only columns represent calendar dates.
    try:
        # Validate it parses as a datetime, then take the first 10 chars
        normalized = text[:-1] + '+00:00' if text.endswith('Z') else text
        datetime.fromisoformat(normalized)  # validate only
        return text[:10]
    except ValueError:
        return value


def _normalize_payload_dates(payload: dict[str, Any], datetime_fields: tuple[str, ...] = (), date_fields: tuple[str, ...] = ()) -> None:
    """Normalize date/datetime fields in a payload dict in-place."""
    for field in datetime_fields:
        if field in payload:
            payload[field] = _normalize_datetime(payload[field])
    for field in date_fields:
        if field in payload:
            payload[field] = _normalize_date_only(payload[field])


def _normalize_activity_payload(payload: dict[str, Any]) -> None:
    """Map MCP-friendly aliases (advertised in the tool docstring) onto the
    real ActivitySchema field names so the backend's strict Marshmallow
    validation accepts them.

    The tools/activities.py docstring promises:
      - activity_status -> backend field is `status`
      - due_date        -> backend field is `scheduled_end`
      - contact_id      -> backend field is `contact_ids` (list)

    The alias key is ALWAYS removed (the backend would 400 on it),
    but the real field wins if both are present.
    """
    if 'activity_status' in payload:
        alias = payload.pop('activity_status')
        payload.setdefault('status', alias)
    if 'due_date' in payload:
        alias = payload.pop('due_date')
        payload.setdefault('scheduled_end', alias)
    if 'contact_id' in payload:
        alias = payload.pop('contact_id')
        if 'contact_ids' not in payload:
            payload['contact_ids'] = [alias] if alias else []



#: Field names the deals tool docstring advertised until 10/2026 although the
#: backend's DealSchema never knew them (strict Marshmallow -> 400). Mapped so
#: agents following old prompts or memories still land.
_DEAL_SCALAR_ALIASES = {'title': 'name', 'value': 'deal_amount', 'notes': 'description'}
_DEAL_LIST_ALIASES = {'immobilie_id': 'immobilie_ids', 'contact_id': 'contact_ids'}


def _normalize_deal_payload(payload: dict[str, Any]) -> None:
    """Map legacy deal field names onto DealSchema in-place.

    Unlike the activity aliases, a legacy key that contradicts the real field
    is an error, not a silent tie-break: one of the two values would otherwise
    vanish without the caller noticing. ``pipeline_id`` has no counterpart at
    all — the pipeline follows from ``status_id`` — so it is rejected instead
    of being dropped.
    """
    if 'pipeline_id' in payload:
        raise ValueError(
            'Deals haben kein Feld pipeline_id — die Pipeline ergibt sich aus status_id. '
            'Status der Deal-Pipeline per pipeline_statuses_list holen und status_id setzen.'
        )
    for alias, field in _DEAL_SCALAR_ALIASES.items():
        if alias not in payload:
            continue
        value = payload.pop(alias)
        if field in payload and payload[field] != value:
            raise ValueError(f'{alias} und {field} sind widersprüchlich — nur {field} angeben.')
        payload[field] = value
    for alias, field in _DEAL_LIST_ALIASES.items():
        if alias not in payload:
            continue
        value = payload.pop(alias)
        as_list = [value] if value else []
        if field in payload and list(payload[field] or []) != as_list:
            raise ValueError(f'{alias} und {field} sind widersprüchlich — nur {field} (Liste) angeben.')
        payload[field] = as_list


#: Keys the backend adds to a validation error so the caller can fix the call
#: itself, in the order they help most: what was wrong, what to write instead,
#: which values are allowed. See ``modules/utils/validation_errors.py``.
#: ``message`` matters when ``error`` is only a generic headline ("Valuation
#: Failed") and the reason sits next to it; ``code`` lets the model branch on
#: a stable reason (e.g. ``VALUATION_PROPERTY_TYPE_UNSUPPORTED``).
_HINT_KEYS = (
    'message', 'errors', 'error', 'field_suggestions', 'valid_values', 'valid_fields', 'code',
)

#: Rendered hints are read by a model, so they compete with everything else in
#: its context. Long enum lists get cut rather than allowed to bury the message.
_HINT_VALUE_LIMIT = 8
_HINT_TEXT_LIMIT = 600


def _render_hint_value(value: Any) -> str:
    if isinstance(value, dict):
        return '; '.join(f'{k}: {_render_hint_value(v)}' for k, v in value.items())
    if isinstance(value, (list, tuple)):
        shown = [str(v) for v in value[:_HINT_VALUE_LIMIT]]
        if len(value) > _HINT_VALUE_LIMIT:
            shown.append(f'… (+{len(value) - _HINT_VALUE_LIMIT})')
        return ', '.join(shown)
    return str(value)


def _render_hints(payload: dict[str, Any], message: str) -> str:
    """Flatten the backend's hint fields into one readable line.

    Without this the model only ever sees "Validierungsfehler." and has to
    guess field names and enum values — measured at four wasted calls for a
    single unknown field.
    """
    parts: list[str] = []
    for key in _HINT_KEYS:
        value = payload.get(key)
        if not value:
            continue
        rendered = _render_hint_value(value)
        # A plain-string ``error``/``errors`` is usually the message itself.
        if rendered and rendered != message:
            parts.append(f'{key}: {rendered}')
    if not parts:
        return ''
    text = ' | '.join(parts)
    if len(text) > _HINT_TEXT_LIMIT:
        text = text[:_HINT_TEXT_LIMIT].rstrip() + '…'
    return text


# The backend's READ_ONLY_TOKEN message says how to get a write key, but not
# that the AI app keeps using the old one until it is reconnected — and the
# model otherwise retries the write a few times before giving up.
_READ_ONLY_NEXT_STEP = (
    'So geht es weiter: In immoJUMP unter Einstellungen → Schnittstellen-Zugang → '
    'Zugänge für andere einen Zugang mit „Lesen und ändern“ anlegen, dann die '
    'immoJUMP-Verbindung in der KI-App (z. B. ChatGPT → Einstellungen → Apps/Connectors) '
    'trennen und mit dem neuen Schlüssel neu verbinden. Nicht erneut versuchen: '
    'Mit dem aktuellen Schlüssel scheitert jede Änderung.'
)


_PLAIN_ID = re.compile(r'[A-Za-z0-9_-]+')


def _path_id(field_name: str, value: Any) -> str:
    """An ID that stays exactly one path segment.

    httpx collapses ``..`` segments, so an unchecked ID could turn e.g. a
    "delete link" call into a DELETE on a different route.
    """
    text = str(value).strip() if value is not None else ''
    if not _PLAIN_ID.fullmatch(text):
        raise ValueError(f'{field_name} must be a plain ID (letters, digits, "-", "_"), got {value!r}')
    return text


def _path_uuid(field_name: str, value: Any) -> str:
    text = str(value).strip() if value is not None else ''
    try:
        uuid.UUID(text)
    except ValueError:
        raise ValueError(f'{field_name} must be a UUID, got {value!r}') from None
    if not _PLAIN_ID.fullmatch(text):  # uuid.UUID also takes "{...}" and "urn:uuid:..."
        raise ValueError(f'{field_name} must be a UUID, got {value!r}')
    return text


class ImmojumpAPIError(RuntimeError):
    """Raised when the ImmoJUMP API returns an error response.

    The rendered text is what the model gets to see, so it carries the
    backend's hints (allowed values, valid field names, "did you mean …")
    instead of just the headline message. ``payload`` keeps the untouched
    response for callers that prefer to branch on data.
    """

    def __init__(self, status_code: int, message: str, payload: dict[str, Any] | None = None):
        self.payload = payload or {}
        hints = _render_hints(self.payload, message)
        rendered = f'ImmoJUMP API error ({status_code}): {message}'
        if hints:
            rendered = f'{rendered} — {hints}'
        if status_code == 403 and self.payload.get('code') == 'READ_ONLY_TOKEN':
            rendered = f'{rendered} — {_READ_ONLY_NEXT_STEP}'
        super().__init__(rendered)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class ImmojumpCredentials:
    base_url: str
    token: str
    organisation_id: str

    def __post_init__(self) -> None:
        normalized_base_url = normalize_base_url(self.base_url)
        if normalized_base_url not in ALLOWED_BASE_URLS:
            allowed = ', '.join(sorted(ALLOWED_BASE_URLS))
            raise ValueError(f'base_url not allowed: {normalized_base_url}. Allowed: {allowed}')
        if not str(self.token or '').strip():
            raise ValueError('token is required')

        object.__setattr__(self, 'base_url', normalized_base_url)
        object.__setattr__(self, 'token', str(self.token).strip())
        object.__setattr__(self, 'organisation_id', str(self.organisation_id or '').strip())


def normalize_base_url(base_url: str) -> str:
    return str(base_url or '').strip().rstrip('/')


def _normalize_id(value: Any) -> str:
    return str(value or '').strip()


def _normalize_feed_message_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``data`` with ``text`` aliased to ``message``.

    The org-feed backend reads ``message`` from the JSON body. Earlier
    versions of the MCP docstrings instructed callers to send ``text``,
    which silently produced empty posts. We preserve the original keys and
    only fill ``message`` when it is missing or empty, so legacy callers
    keep working without changing their payload shape.
    """
    payload = dict(data or {})
    message = payload.get('message')
    if not (isinstance(message, str) and message.strip()):
        text = payload.get('text')
        if isinstance(text, str) and text.strip():
            payload['message'] = text
    return payload


def _canonical_timestamp(value: Any) -> str | None:
    text = str(value or '').strip()
    if not text:
        return None
    try:
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return str(value).strip()


class ImmojumpAPIClient:
    def __init__(
        self,
        credentials: ImmojumpCredentials,
        *,
        timeout_seconds: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.credentials = credentials
        headers = {
            'Authorization': f'Bearer {credentials.token}',
            'Accept': 'application/json',
        }
        if credentials.organisation_id:
            headers['X-Organisation-Id'] = credentials.organisation_id
        self._client = httpx.Client(
            base_url=credentials.base_url,
            timeout=timeout_seconds,
            transport=transport,
            headers=headers,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> 'ImmojumpAPIClient':
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _request_raw(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Perform the request and raise on HTTP errors, returning the raw
        response so callers can inspect headers (e.g. upload skip metadata)."""
        response = self._client.request(method, path, **kwargs)
        if response.status_code >= 400:
            payload: dict[str, Any] = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    payload = parsed
                message = parsed.get('error') or parsed.get('message') or str(parsed)
            except Exception:
                message = response.text
            if not isinstance(message, str):
                message = str(message)
            raise ImmojumpAPIError(response.status_code, message, payload)
        return response

    def _request(self, method: str, path: str, **kwargs) -> Any:
        response = self._request_raw(method, path, **kwargs)
        if not response.content:
            return {}
        try:
            return response.json()
        except Exception:
            return {'raw': response.text}

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connection_test(self) -> Any:
        return self._request(
            'GET',
            '/api/contacts/count',
            params={'organisation_id': self.credentials.organisation_id},
        )

    # ------------------------------------------------------------------
    # Immobilien / Properties
    # ------------------------------------------------------------------

    def immobilien_list(
        self,
        *,
        page: int = 1,
        per_page: int = 25,
    ) -> Any:
        return self._request(
            'GET',
            '/api/v2/immobilien',
            params={
                'organisation_id': self.credentials.organisation_id,
                'page': page,
                'per_page': per_page,
            },
        )

    def immobilien_search(
        self,
        *,
        search: str | None = None,
        status_ids: list[str] | None = None,
        tag_ids: list[str] | None = None,
        page: int = 1,
        per_page: int = 25,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'page': page,
            'per_page': per_page,
        }
        if search:
            params['search'] = search
        # The route reads both filters with request.args.getlist, i.e. as
        # repeated parameters (?status_ids=1&status_ids=2). A comma-joined
        # value is one unknown ID and filters everything out.
        if status_ids:
            params['status_ids'] = [str(s) for s in status_ids]
        if tag_ids:
            params['tag_ids'] = [str(t) for t in tag_ids]
        return self._request('GET', '/api/v2/immobilien/search', params=params)

    def immobilien_count(self) -> Any:
        return self._request(
            'GET',
            '/api/immobilien/count',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def property_intelligence_get(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/immobilien/{immobilie_id}/intelligence')

    def property_intelligence_settings(self, *, immobilie_id: str, data: dict) -> Any:
        return self._request('PUT', f'/api/immobilien/{immobilie_id}/intelligence/settings', json=data)

    def property_intelligence_decide(self, *, immobilie_id: str, data: dict) -> Any:
        return self._request('POST', f'/api/immobilien/{immobilie_id}/intelligence/decisions', json=data)

    def property_intelligence_analyze(self, *, immobilie_id: str) -> Any:
        return self._request('POST', f'/api/immobilien/{immobilie_id}/intelligence/analyze')

    def immobilien_get(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/v2/immobilien/{immobilie_id}')

    def immobilien_stand_get(self, *, immobilie_id: str) -> Any:
        # Never follow up with POST .../stand/gesehen: that marks the summary as
        # seen by the token's user and clears their "new since last visit".
        immobilie_id = _path_id('immobilie_id', immobilie_id)
        return self._request('GET', f'/api/immobilien/{immobilie_id}/stand')

    def immobilien_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/v2/immobilien', json=payload)

    def immobilien_update_status(self, *, immobilie_id: str, status_id: int | str | None) -> Any:
        # PUT on the property reads nothing but status_id; null clears the
        # status, a missing key is rejected with 400. Fields go through PATCH.
        payload = {'status_id': int(status_id) if status_id is not None else None}
        return self._request('PUT', f'/api/v2/immobilien/{immobilie_id}', json=payload)

    def immobilien_patch(self, *, immobilie_id: str, data: dict[str, Any]) -> Any:
        return self._request('PATCH', f'/api/v2/immobilien/{immobilie_id}', json=data)

    def immobilien_delete(self, *, immobilie_id: str) -> Any:
        return self._request('DELETE', f'/api/v2/immobilien/{immobilie_id}')

    def immobilien_duplicate(self, *, immobilie_id: str) -> Any:
        return self._request('POST', f'/api/v2/immobilien/{immobilie_id}/duplicate')

    def immobilien_transfer(self, *, immobilie_id: str, target_organisation_id: str) -> Any:
        return self._request(
            'POST',
            f'/api/v2/immobilien/{immobilie_id}/transfer',
            json={'target_organisation_id': target_organisation_id},
        )

    def immobilien_contacts(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/v2/immobilien/{immobilie_id}/contacts')

    def immobilien_split_units(
        self,
        *,
        immobilie_id: str,
        unit_ids: list[str],
        target_type: str | None = None,
    ) -> Any:
        payload: dict[str, Any] = {'unit_ids': list(unit_ids)}
        if target_type:
            payload['target_type'] = target_type
        return self._request('POST', f'/api/v2/immobilien/{immobilie_id}/split-units', json=payload)

    # Links of a property (resource links: listing URL, data room, Drive folder)

    def immobilien_links_list(self, *, immobilie_id: str) -> Any:
        immobilie_id = _path_id('immobilie_id', immobilie_id)
        return self._request('GET', f'/api/resource-links/immobilie/{immobilie_id}')

    def immobilien_links_add(
        self,
        *,
        immobilie_id: str,
        url: str,
        title: str,
        notes: str | None = None,
    ) -> Any:
        # The route validates title (1-255), url (http/https only) and notes
        # (max 4000) and answers 400 with the offending field; nothing is
        # checked or derived here.
        immobilie_id = _path_id('immobilie_id', immobilie_id)
        payload: dict[str, Any] = {'title': title, 'url': url}
        if notes is not None:
            payload['notes'] = notes
        return self._request('POST', f'/api/resource-links/immobilie/{immobilie_id}', json=payload)

    def immobilien_links_delete(self, *, link_id: str) -> Any:
        link_id = _path_uuid('link_id', link_id)
        return self._request('DELETE', f'/api/resource-links/{link_id}')

    # ------------------------------------------------------------------
    # Contacts – CRUD
    # ------------------------------------------------------------------

    def contacts_list(
        self,
        *,
        page: int = 1,
        per_page: int = 25,
        search: str | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'page': page,
            'per_page': per_page,
        }
        if search:
            params['q'] = search
        return self._request('GET', '/api/contacts', params=params)

    def contacts_get(self, *, contact_id: str) -> Any:
        return self._request('GET', f'/api/contacts/{contact_id}')

    def contacts_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/contacts', json=payload)

    def contacts_update(self, *, contact_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/contacts/{contact_id}', json=data)

    def contacts_update_status(self, *, contact_id: str, status_id: int | str) -> Any:
        return self._request('PUT', f'/api/contacts/{contact_id}/status', json={'status_id': int(status_id)})

    def contacts_delete(self, *, contact_id: str) -> Any:
        return self._request('DELETE', f'/api/contacts/{contact_id}')

    def contacts_count(self) -> Any:
        return self._request(
            'GET',
            '/api/contacts/count',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def contacts_bulk_delete(self, *, contact_ids: list[str]) -> Any:
        return self._request(
            'POST',
            '/api/contacts/bulk-delete',
            json={'ids': contact_ids},
        )

    def contacts_get_immobilien(self, *, contact_id: str) -> Any:
        return self._request('GET', f'/api/contacts/{contact_id}/immobilien')

    def contacts_get_activities(self, *, contact_id: str) -> Any:
        return self._request('GET', f'/api/contacts/{contact_id}/activities')

    def contacts_merge_logs(self) -> Any:
        return self._request(
            'GET',
            '/api/contacts/merge/logs',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def contacts_merge_restore(self, *, log_id: str) -> Any:
        return self._request('POST', '/api/contacts/merge/restore', json={'log_id': log_id})

    # ------------------------------------------------------------------
    # Contacts – Import (existing)
    # ------------------------------------------------------------------

    def contacts_import_unified(
        self,
        *,
        source_type: str,
        dry_run: bool,
        smart: bool = True,
        source_text: str | None = None,
        file_path: str | None = None,
        sheet_name: str | None = None,
        mapping_overrides: dict[str, Any] | None = None,
    ) -> Any:
        if file_path:
            file_name = Path(file_path).name
            with open(file_path, 'rb') as fh:
                files = {'file': (file_name, fh, 'application/octet-stream')}
                data = {
                    'organisation_id': self.credentials.organisation_id,
                    'source_type': source_type,
                    'dry_run': str(bool(dry_run)).lower(),
                    'smart': str(bool(smart)).lower(),
                }
                if source_text:
                    data['source_text'] = source_text
                if sheet_name:
                    data['sheet_name'] = sheet_name
                if mapping_overrides:
                    import json

                    data['mapping_overrides'] = json.dumps(mapping_overrides)
                return self._request('POST', '/api/contacts/import-unified', data=data, files=files)

        payload: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'source_type': source_type,
            'dry_run': bool(dry_run),
            'smart': bool(smart),
        }
        if source_text is not None:
            payload['source_text'] = source_text
        if sheet_name:
            payload['sheet_name'] = sheet_name
        if mapping_overrides is not None:
            payload['mapping_overrides'] = mapping_overrides
        return self._request('POST', '/api/contacts/import-unified', json=payload)

    def contacts_job_status(self, *, job_id: str) -> Any:
        return self._request('GET', f'/api/contacts/import-jobs/{job_id}')

    def contacts_job_resume(self, *, job_id: str) -> Any:
        return self._request('POST', f'/api/contacts/import-jobs/{job_id}/resume')

    def contacts_job_cancel(self, *, job_id: str) -> Any:
        return self._request('POST', f'/api/contacts/import-jobs/{job_id}/cancel')

    def contacts_duplicates_preview(
        self,
        *,
        by: str = 'email,phone,mobile,name',
        min_count: int = 2,
        limit_groups: int = 200,
        ignore_generic_names: bool = True,
    ) -> Any:
        return self._request(
            'GET',
            '/api/contacts/duplicates',
            params={
                'organisation_id': self.credentials.organisation_id,
                'by': by,
                'min_count': int(min_count),
                'limit_groups': int(limit_groups),
                'ignore_generic_names': 'true' if ignore_generic_names else 'false',
            },
        )

    def contacts_merge_apply(self, *, primary_id: str, duplicate_ids: list[str]) -> Any:
        return self._request(
            'POST',
            '/api/contacts/merge',
            json={
                'primary_id': primary_id,
                'duplicate_ids': duplicate_ids,
            },
        )

    # ------------------------------------------------------------------
    # Activities
    # ------------------------------------------------------------------

    def activities_meta(self) -> Any:
        return self._request(
            'GET',
            '/api/activities/activities/meta',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def activities_list(
        self,
        *,
        page: int = 1,
        per_page: int = 25,
        search: str | None = None,
        status: str | None = None,
        type: str | None = None,
        priority: str | None = None,
        assigned_to: str | None = None,
        immobilien_tag_ids: str | None = None,
        unscheduled: bool = False,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'page': page,
            'per_page': per_page,
        }
        if search:
            params['q'] = search
        if status:
            params['status'] = status
        if type:
            params['type'] = type
        if priority:
            params['priority'] = priority
        if assigned_to:
            params['assigned_to'] = assigned_to
        if immobilien_tag_ids:
            params['immobilien_tag_ids'] = immobilien_tag_ids
        if unscheduled:
            params['unscheduled'] = 'true'
        return self._request('GET', '/api/activities/activities', params=params)

    def activities_get(self, *, activity_id: str) -> Any:
        return self._request('GET', f'/api/activities/activities/{activity_id}')

    def activities_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        _normalize_payload_dates(payload, datetime_fields=('due_date',))
        _normalize_activity_payload(payload)
        return self._request('POST', '/api/activities/activities', json=payload)

    def activities_create_for_property(self, *, immobilie_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        _normalize_payload_dates(payload, datetime_fields=('due_date',))
        _normalize_activity_payload(payload)
        return self._request(
            'POST',
            f'/api/activities/activities/immobilie/{immobilie_id}',
            json=payload,
        )

    def activities_update(self, *, activity_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_payload_dates(payload, datetime_fields=('due_date',))
        _normalize_activity_payload(payload)
        return self._request('PUT', f'/api/activities/activities/{activity_id}', json=payload)

    def activities_delete(self, *, activity_id: str) -> Any:
        return self._request('DELETE', f'/api/activities/activities/{activity_id}')

    def activities_list_by_property(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/activities/activities/immobilie/{immobilie_id}')

    def activities_statistics(self) -> Any:
        return self._request(
            'GET',
            '/api/activities/activities/statistics',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def activities_structure_description(self, *, text: str) -> Any:
        return self._request(
            'POST',
            '/api/activities/structure-description',
            json={'description': text},
        )

    def activities_calendar_generate_link(self) -> Any:
        return self._request(
            'POST',
            '/api/activities/calendar/generate-link',
            json={'organisation_id': self.credentials.organisation_id},
        )

    # ------------------------------------------------------------------
    # Activity Templates (existing)
    # ------------------------------------------------------------------

    def activity_templates_list(self) -> Any:
        return self._request(
            'GET',
            '/api/activity-templates/activity_templates',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def activity_templates_recurring_list(self) -> Any:
        return self._request(
            'GET',
            '/api/activity-templates/activity_templates/recurring',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def activity_templates_by_status(self, *, status_id: int | str) -> Any:
        return self._request(
            'GET',
            f'/api/activity-templates/activity_templates/status/{status_id}',
        )

    def activity_template_get(self, *, template_id: str) -> Any:
        return self._request(
            'GET',
            f'/api/activity-templates/activity_templates/{template_id}',
        )

    def activity_template_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data or {})
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request(
            'POST',
            '/api/activity-templates/activity_templates',
            json=payload,
        )

    def activity_template_update(self, *, template_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data or {})
        replace_outcomes = bool(payload.pop('replace_outcomes', False))
        dry_run = bool(payload.pop('dry_run', False))
        if_updated_at = payload.pop('if_updated_at', None)

        current_template = self.activity_template_get(template_id=template_id)
        if not isinstance(current_template, dict):
            raise ImmojumpAPIError(500, 'Unexpected activity template response format')

        self._assert_if_updated_at_matches(current_template=current_template, if_updated_at=if_updated_at)

        if 'outcomes' in payload:
            incoming_outcomes = payload.get('outcomes')
            if incoming_outcomes is None:
                incoming_outcomes = []
            if not isinstance(incoming_outcomes, list):
                raise ImmojumpAPIError(400, 'outcomes must be a list')

            existing_outcomes = current_template.get('outcomes') or []
            if not isinstance(existing_outcomes, list):
                existing_outcomes = []
            if replace_outcomes:
                resolved_outcomes = copy.deepcopy(incoming_outcomes)
            else:
                resolved_outcomes = self._merge_outcomes_by_id(
                    existing_outcomes=existing_outcomes,
                    incoming_outcomes=incoming_outcomes,
                )
            self._validate_outcome_actions(outcomes=resolved_outcomes)
            payload['outcomes'] = resolved_outcomes

        preview = self._build_update_preview(
            template_id=template_id,
            current_template=current_template,
            update_payload=payload,
            replace_outcomes=replace_outcomes,
        )
        self._log_nested_update_changes(template_id=template_id, preview=preview)

        if dry_run:
            return preview

        return self._request(
            'PUT',
            f'/api/activity-templates/activity_templates/{template_id}',
            json=payload,
        )

    def activity_template_delete(self, *, template_id: str) -> Any:
        return self._request(
            'DELETE',
            f'/api/activity-templates/activity_templates/{template_id}',
        )

    def activity_templates_batch_move(self, *, template_ids: list[str], target_status_id: int | str) -> Any:
        return self._request(
            'POST',
            '/api/activity-templates/activity_templates/status/batch_move',
            json={
                'template_ids': template_ids,
                'target_status_id': target_status_id,
            },
        )

    # ------------------------------------------------------------------
    # Deals
    # ------------------------------------------------------------------

    def deals_list(
        self,
        *,
        pipeline_id: str | None = None,
        status_id: str | None = None,
        search: str | None = None,
    ) -> Any:
        # /api/deals is not paginated: it returns every matching deal as a
        # plain list, so we deliberately send no page/per_page.
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
        }
        if pipeline_id:
            params['pipeline_id'] = pipeline_id
        if status_id:
            params['status_id'] = status_id
        if search:
            params['search'] = search
        return self._request('GET', '/api/deals', params=params)

    def deals_get(self, *, deal_id: str) -> Any:
        return self._request('GET', f'/api/deals/{deal_id}')

    def deals_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        _normalize_deal_payload(payload)
        _normalize_payload_dates(payload, datetime_fields=('expected_close_date',))
        return self._request('POST', '/api/deals', json=payload)

    def deals_update(self, *, deal_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_deal_payload(payload)
        _normalize_payload_dates(payload, datetime_fields=('expected_close_date',))
        return self._request('PATCH', f'/api/deals/{deal_id}', json=payload)

    # ------------------------------------------------------------------
    # Tickets
    # ------------------------------------------------------------------

    def tickets_statuses(self) -> Any:
        return self._request(
            'GET',
            '/api/tickets/statuses',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def tickets_list(
        self,
        *,
        page: int = 1,
        per_page: int = 25,
        status: str | None = None,
        search: str | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'page': page,
            'per_page': per_page,
        }
        if status:
            params['status'] = status
        if search:
            params['search'] = search
        return self._request('GET', '/api/tickets', params=params)

    def tickets_get(self, *, ticket_id: str) -> Any:
        return self._request('GET', f'/api/tickets/{ticket_id}')

    def tickets_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        # organisation_id comes from X-Organisation-Id header, not body
        payload.pop('organisation_id', None)
        _normalize_payload_dates(payload, datetime_fields=('due_date',))
        return self._request('POST', '/api/tickets', json=payload)

    def tickets_update(self, *, ticket_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_payload_dates(payload, datetime_fields=('due_date',))
        return self._request('PUT', f'/api/tickets/{ticket_id}', json=payload)

    def tickets_delete(self, *, ticket_id: str) -> Any:
        return self._request('DELETE', f'/api/tickets/{ticket_id}')

    def tickets_change_status(self, *, ticket_id: str, status_id: str) -> Any:
        return self._request('PATCH', f'/api/tickets/{ticket_id}/status', json={'status_id': status_id})

    def tickets_list_comments(self, *, ticket_id: str) -> Any:
        return self._request('GET', f'/api/tickets/{ticket_id}/activities')

    def tickets_add_comment(self, *, ticket_id: str, data: dict[str, Any]) -> Any:
        return self._request('POST', f'/api/tickets/{ticket_id}/activities', json=data)

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------

    def documents_list(self, *, immobilie_id: str) -> Any:
        # The route lists the documents of exactly one property (immobilien_id,
        # required) and has no pagination.
        return self._request('GET', '/api/documents/documents', params={'immobilien_id': immobilie_id})

    def documents_delete(self, *, document_id: str) -> Any:
        return self._request('DELETE', f'/api/documents/documents/{document_id}')

    def documents_rename(self, *, document_id: str, name: str) -> Any:
        return self._request('PUT', f'/api/documents/documents/{document_id}/rename', json={'new_filename': name})

    def documents_analyze(self, *, document_id: str) -> Any:
        return self._request('POST', f'/api/documents/documents/{document_id}/analyze')

    def documents_analyze_details(self, *, document_id: str) -> Any:
        return self._request('POST', f'/api/documents/documents/{document_id}/analyze/details')

    def documents_mark_reviewed(self, *, document_id: str) -> Any:
        return self._request('POST', f'/api/documents/documents/{document_id}/mark-reviewed')

    def documents_analysis_results(
        self,
        *,
        immobilie_id: str | None = None,
        document_id: str | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
        }
        if immobilie_id:
            params['immobilie_id'] = immobilie_id
        if document_id:
            params['document_id'] = document_id
        return self._request('GET', '/api/documents/analysis-results', params=params)

    def documents_clear_analysis(self, *, immobilie_id: str | None = None) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
        }
        if immobilie_id:
            params['immobilie_id'] = immobilie_id
        return self._request('DELETE', '/api/documents/analysis-results', params=params)

    # ------------------------------------------------------------------
    # Uploads (documents + images)
    # ------------------------------------------------------------------

    @staticmethod
    def _prepare_upload_payload(
        *,
        filename: str | None,
        content: bytes | str | None,
        content_base64: str | None,
        file_path: str | None,
    ) -> tuple[str, bytes]:
        """Resolve an upload source into a ``(filename, bytes)`` pair.

        Exactly one source is expected: a local ``file_path``, raw ``content``
        (bytes or str), or ``content_base64``.  When the bytes come from
        memory a ``filename`` is required so the backend keeps the correct
        extension for parsing/analysis.
        """
        if file_path:
            path = Path(file_path)
            return (filename or path.name), path.read_bytes()
        if content_base64 is not None:
            import base64
            if not filename:
                raise ValueError('filename is required when uploading base64 content')
            return filename, base64.b64decode(content_base64)
        if content is not None:
            if isinstance(content, str):
                content = content.encode('utf-8')
            if not filename:
                raise ValueError('filename is required when uploading raw content')
            return filename, content
        raise ValueError('one of file_path, content, or content_base64 is required')

    def documents_upload(
        self,
        *,
        filename: str | None = None,
        content: bytes | str | None = None,
        content_base64: str | None = None,
        file_path: str | None = None,
        immobilie_id: str | None = None,
        allow_duplicate_upload: bool = False,
    ) -> Any:
        """Upload a single document via the property bulk-upload endpoint."""
        name, blob = self._prepare_upload_payload(
            filename=filename,
            content=content,
            content_base64=content_base64,
            file_path=file_path,
        )
        data: dict[str, Any] = {'organisation_id': self.credentials.organisation_id}
        if immobilie_id:
            data['immobilien_id'] = immobilie_id
        if allow_duplicate_upload:
            data['allow_duplicate_upload'] = 'true'
        files = {'files[]': (name, blob, 'application/octet-stream')}
        response = self._request_raw(
            'POST', '/api/documents/documents/bulk-upload', data=data, files=files
        )

        documents: Any = []
        if response.content:
            try:
                documents = response.json()
            except Exception:
                documents = {'raw': response.text}

        # The backend reports skipped files (SHA-256 duplicates, empty or
        # unreadable files) via headers with an otherwise-empty body, so a
        # bare list would hide why nothing was stored. Surface them.
        import json as _json

        def _header_list(header_name: str) -> list:
            raw = response.headers.get(header_name)
            if not raw:
                return []
            try:
                return _json.loads(raw)
            except (ValueError, TypeError):
                return []

        result: dict[str, Any] = {'documents': documents}
        duplicates = _header_list('X-Upload-Duplicate-Files')
        skipped_empty = _header_list('X-Upload-Empty-Files')
        failed = _header_list('X-Upload-Failed-Files')
        if duplicates:
            result['duplicates'] = duplicates
        if skipped_empty:
            result['skipped_empty'] = skipped_empty
        if failed:
            result['failed'] = failed
        return result

    def image_upload(
        self,
        *,
        filename: str | None = None,
        content: bytes | str | None = None,
        content_base64: str | None = None,
        file_path: str | None = None,
        immobilie_id: str | None = None,
        content_type: str | None = None,
    ) -> Any:
        """Upload an image for a property via the direct-upload endpoint."""
        name, blob = self._prepare_upload_payload(
            filename=filename,
            content=content,
            content_base64=content_base64,
            file_path=file_path,
        )
        if not content_type:
            import mimetypes
            content_type = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        data: dict[str, Any] = {}
        if immobilie_id:
            data['immobilie_id'] = immobilie_id
        files = {'file': (name, blob, content_type)}
        return self._request('POST', '/api/images/upload-direct', data=data, files=files)

    # ------------------------------------------------------------------
    # Loans
    # ------------------------------------------------------------------

    def loans_list(self) -> Any:
        org_id = self.credentials.organisation_id
        # orga_id is the filter older backends read; organisation_id feeds the
        # enterprise gate and is the filter name newer backends accept too.
        return self._request(
            'GET',
            '/api/loans',
            params={'organisation_id': org_id, 'orga_id': org_id},
        )

    def loans_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        _normalize_payload_dates(payload, date_fields=('start_date', 'amortization_start_date'))
        return self._request('POST', '/api/loans', json=payload)

    def loans_update(self, *, loan_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_payload_dates(payload, date_fields=('start_date', 'amortization_start_date'))
        return self._request('PUT', f'/api/loans/{loan_id}', json=payload)

    def loans_delete(self, *, loan_id: str) -> Any:
        return self._request('DELETE', f'/api/loans/{loan_id}')

    def loans_list_by_property(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/immobilien/{immobilie_id}/loans')

    def loans_outstanding(self, *, immobilie_ids: list[str], as_of: str | None = None) -> Any:
        payload: dict[str, Any] = {'immobilie_ids': immobilie_ids}
        if as_of:
            payload['as_of'] = _normalize_date_only(as_of)
        return self._request('POST', '/api/loans/outstanding', json=payload)

    # ------------------------------------------------------------------
    # Units (Multi-family)
    # ------------------------------------------------------------------

    def units_list(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/units/immobilie/{immobilie_id}/units')

    def units_count(self) -> Any:
        return self._request(
            'GET',
            '/api/units/units/count',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def units_create(self, *, immobilie_id: str, data: dict[str, Any]) -> Any:
        return self._request('POST', f'/api/units/unit/{immobilie_id}', json=data)

    def units_update(self, *, unit_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/units/unit/{unit_id}', json=data)

    def units_delete(self, *, unit_id: str) -> Any:
        return self._request('DELETE', f'/api/units/unit/{unit_id}')

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    def tags_list(self, *, entity_type: str | None = None) -> Any:
        params: dict[str, Any] = {}
        if entity_type:
            params['for'] = entity_type
        return self._request(
            'GET',
            f'/api/{self.credentials.organisation_id}/tags',
            params=params,
        )

    def tags_create(self, *, data: dict[str, Any]) -> Any:
        return self._request(
            'POST',
            f'/api/{self.credentials.organisation_id}/tags',
            json=data,
        )

    def tags_update(self, *, tag_id: str, data: dict[str, Any]) -> Any:
        return self._request(
            'PUT',
            f'/api/{self.credentials.organisation_id}/tags/{tag_id}',
            json=data,
        )

    def tags_delete(self, *, tag_id: str) -> Any:
        return self._request('DELETE', f'/api/tags/{tag_id}')

    def tags_get_entity(self, *, entity_type: str, entity_id: str) -> Any:
        return self._request('GET', f'/api/tags/{entity_type}/{entity_id}')

    def tags_update_entity(self, *, entity_type: str, entity_id: str, tag_ids: list[str]) -> Any:
        return self._request(
            'PUT',
            f'/api/tags/{entity_type}/{entity_id}',
            json=tag_ids,
        )

    # ------------------------------------------------------------------
    # Pipelines (existing)
    # ------------------------------------------------------------------

    def pipeline_count(self) -> Any:
        return self._request(
            'GET',
            f'/api/pipelines/{self.credentials.organisation_id}/pipelines/count',
        )

    def pipeline_list(self) -> Any:
        return self._request(
            'GET',
            f'/api/pipelines/{self.credentials.organisation_id}/pipelines',
        )

    def pipeline_get(self, *, pipeline_id: int | str) -> Any:
        return self._request('GET', f'/api/pipelines/pipelines/{pipeline_id}')

    def pipeline_create(self, *, data: dict[str, Any]) -> Any:
        return self._request(
            'POST',
            f'/api/pipelines/{self.credentials.organisation_id}/pipelines',
            json=data,
        )

    def pipeline_update(self, *, pipeline_id: int | str, data: dict[str, Any]) -> Any:
        return self._request(
            'PUT',
            f'/api/pipelines/pipelines/{pipeline_id}',
            json=data,
        )

    def pipeline_delete(self, *, pipeline_id: int | str) -> Any:
        return self._request('DELETE', f'/api/pipelines/pipelines/{pipeline_id}')

    def pipeline_export(self, *, pipeline_id: int | str, format: str = 'yaml') -> Any:
        return self._request(
            'GET',
            f'/api/pipelines/pipelines/{pipeline_id}/export',
            params={'format': format},
        )

    def pipeline_import(self, *, payload: dict[str, Any] | str) -> Any:
        params = {'organisation_id': self.credentials.organisation_id}
        if isinstance(payload, str):
            return self._request(
                'POST',
                '/api/pipelines/pipelines/import',
                content=payload.encode('utf-8'),
                params=params,
                headers={'Content-Type': 'application/x-yaml'},
            )
        return self._request(
            'POST',
            '/api/pipelines/pipelines/import',
            json=payload,
            params=params,
        )

    def pipeline_statuses_list(self, *, pipeline_id: int | str) -> Any:
        return self._request(
            'GET',
            f'/api/pipelines/pipelines/{pipeline_id}/statuses',
        )

    def pipeline_status_create(self, *, pipeline_id: int | str, data: dict[str, Any]) -> Any:
        return self._request(
            'POST',
            f'/api/pipelines/pipelines/{pipeline_id}/statuses',
            json=data,
        )

    def pipeline_status_delete(self, *, pipeline_id: int | str, status_id: int | str) -> Any:
        return self._request(
            'DELETE',
            f'/api/pipelines/pipelines/{pipeline_id}/statuses/{status_id}',
        )

    # ------------------------------------------------------------------
    # Statuses (existing)
    # ------------------------------------------------------------------

    def status_list(self) -> Any:
        return self._request(
            'GET',
            '/api/statuses/statuses',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def status_update(self, *, status_id: int | str, data: dict[str, Any]) -> Any:
        return self._request(
            'PUT',
            f'/api/statuses/statuses/{status_id}',
            json=data,
        )

    def status_delete(self, *, status_id: int | str) -> Any:
        return self._request('DELETE', f'/api/statuses/statuses/{status_id}')

    def status_swap_order(
        self,
        *,
        current_status_id: int | str,
        target_status_id: int | str,
        current_status_order: int,
        target_status_order: int,
    ) -> Any:
        return self._request(
            'PUT',
            f'/api/statuses/statuses/swap/{current_status_id}/{target_status_id}',
            json={
                'current_status_order': current_status_order,
                'target_status_order': target_status_order,
            },
        )

    def status_inbound_aliases_list(self, *, status_id: int | str) -> Any:
        return self._request(
            'GET',
            f'/api/statuses/statuses/{status_id}/inbound-aliases',
        )

    def status_inbound_alias_create(self, *, status_id: int | str, prefix: str | None = None) -> Any:
        payload: dict[str, Any] = {}
        if prefix:
            payload['prefix'] = prefix
        return self._request(
            'POST',
            f'/api/statuses/statuses/{status_id}/inbound-aliases',
            json=payload,
        )

    # ------------------------------------------------------------------
    # Organisation
    # ------------------------------------------------------------------

    def organisation_list(self) -> Any:
        return self._request('GET', '/api/organisations')

    def organisation_get(self, *, org_id: str) -> Any:
        return self._request('GET', f'/api/organisations/{org_id}')

    def organisation_update(self, *, org_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/organisations/{org_id}', json=data)

    def organisation_members(self, *, org_id: str) -> Any:
        return self._request('GET', f'/api/organisations/{org_id}/members')

    def organisation_update_member(self, *, org_id: str, user_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/organisations/{org_id}/members/{user_id}', json=data)

    def organisation_update_member_profile(self, *, org_id: str, user_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/organisations/{org_id}/members/{user_id}/profile', json=data)

    def organisation_update_member_roles(self, *, org_id: str, user_id: str, role_ids: list[str]) -> Any:
        return self._request(
            'PUT',
            f'/api/organisations/{org_id}/members/{user_id}/roles',
            json={'role_ids': role_ids},
        )

    def organisation_remove_member(self, *, org_id: str, user_id: str) -> Any:
        return self._request('DELETE', f'/api/organisations/{org_id}/members/{user_id}')

    def organisation_invites(self, *, org_id: str) -> Any:
        return self._request('GET', f'/api/organisations/{org_id}/invites')

    def organisation_invite(self, *, org_id: str, data: dict[str, Any]) -> Any:
        return self._request('POST', f'/api/organisations/{org_id}/invites', json=data)

    def organisation_cancel_invite(self, *, org_id: str, invite_id: str) -> Any:
        return self._request('DELETE', f'/api/organisations/{org_id}/invites/{invite_id}')

    def organisation_roles(self, *, org_id: str) -> Any:
        return self._request('GET', f'/api/organisations/{org_id}/roles')

    def organisation_create_role(self, *, org_id: str, data: dict[str, Any]) -> Any:
        return self._request('POST', f'/api/organisations/{org_id}/roles', json=data)

    def organisation_update_role(self, *, org_id: str, role_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/organisations/{org_id}/roles/{role_id}', json=data)

    def organisation_delete_role(self, *, org_id: str, role_id: str) -> Any:
        return self._request('DELETE', f'/api/organisations/{org_id}/roles/{role_id}')

    def organisation_report_design(self, *, org_id: str) -> Any:
        return self._request('GET', f'/api/organisations/{org_id}/report-design')

    def organisation_rebuild_report_design(self, *, org_id: str) -> Any:
        return self._request('POST', f'/api/organisations/{org_id}/report-design')

    # ------------------------------------------------------------------
    # Organisation Feed
    # ------------------------------------------------------------------

    def feed_list(
        self,
        *,
        cursor: str | None = None,
        channel_id: str | None = None,
        limit: int = 25,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'limit': limit,
        }
        if cursor:
            params['cursor'] = cursor
        if channel_id:
            params['channel_id'] = channel_id
        return self._request('GET', '/api/organisation-feed', params=params)

    def feed_by_context(
        self,
        *,
        context_type: str,
        context_id: str,
    ) -> Any:
        # Endpoint uses /by-context?type=&id= (not context_type/context_id).
        return self._request(
            'GET',
            '/api/organisation-feed/by-context',
            params={
                'organisation_id': self.credentials.organisation_id,
                'type': context_type,
                'id': context_id,
            },
        )

    def feed_create_post(self, *, data: dict[str, Any]) -> Any:
        payload = _normalize_feed_message_payload(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/organisation-feed/post', json=payload)

    def feed_edit_post(self, *, event_id: str, data: dict[str, Any]) -> Any:
        return self._request('PATCH', f'/api/organisation-feed/{event_id}', json=data)

    def feed_toggle_reaction(self, *, event_id: str, emoji: str) -> Any:
        return self._request(
            'POST',
            f'/api/organisation-feed/{event_id}/reactions',
            json={'emoji': emoji},
        )

    def feed_list_comments(self, *, event_id: str) -> Any:
        return self._request('GET', f'/api/organisation-feed/{event_id}/comments')

    def feed_add_comment(self, *, event_id: str, data: dict[str, Any]) -> Any:
        payload = _normalize_feed_message_payload(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', f'/api/organisation-feed/{event_id}/comments', json=payload)

    def feed_edit_comment(self, *, comment_id: str, data: dict[str, Any]) -> Any:
        return self._request('PATCH', f'/api/organisation-feed/comments/{comment_id}', json=data)

    def feed_delete_comment(self, *, comment_id: str) -> Any:
        return self._request('DELETE', f'/api/organisation-feed/comments/{comment_id}')

    def feed_mark_seen(self, *, event_id: str) -> Any:
        return self._request('POST', f'/api/organisation-feed/{event_id}/seen')

    def feed_comment_object(self, *, data: dict[str, Any]) -> Any:
        payload = _normalize_feed_message_payload(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/organisation-feed/comment-object', json=payload)

    def feed_channels(self) -> Any:
        return self._request(
            'GET',
            '/api/organisation-feed/channels',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def feed_create_channel(self, *, name: str) -> Any:
        return self._request(
            'POST',
            '/api/organisation-feed/channels',
            json={'name': name, 'organisation_id': self.credentials.organisation_id},
        )

    def feed_rename_channel(self, *, channel_id: str, name: str) -> Any:
        return self._request(
            'PATCH',
            f'/api/organisation-feed/channels/{channel_id}',
            json={'name': name},
        )

    def feed_delete_channel(self, *, channel_id: str) -> Any:
        return self._request('DELETE', f'/api/organisation-feed/channels/{channel_id}')

    # ------------------------------------------------------------------
    # Email Messages
    # ------------------------------------------------------------------

    def email_list(
        self,
        *,
        folder: str | None = None,
        page: int = 1,
        per_page: int = 25,
        search: str | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            'organisation_id': self.credentials.organisation_id,
            'page': page,
            'per_page': per_page,
        }
        if folder:
            params['folder'] = folder
        if search:
            params['q'] = search
        return self._request('GET', '/api/email-messages', params=params)

    def email_get(self, *, message_id: str) -> Any:
        return self._request('GET', f'/api/email-messages/{message_id}')

    def email_thread(self, *, thread_id: str) -> Any:
        return self._request('GET', f'/api/email-messages/threads/{thread_id}')

    def email_mark_read(self, *, message_ids: list[str], read: bool = True) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/mark-read',
            json={'message_ids': message_ids, 'is_read': read},
        )

    def email_mark_starred(self, *, message_ids: list[str], starred: bool = True) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/mark-starred',
            json={'message_ids': message_ids, 'is_starred': starred},
        )

    def email_archive(self, *, message_ids: list[str]) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/archive',
            json={'message_ids': message_ids},
        )

    def email_trash(self, *, message_ids: list[str]) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/trash',
            json={'message_ids': message_ids},
        )

    def email_move(self, *, message_ids: list[str], folder: str) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/move',
            json={'message_ids': message_ids, 'folder': folder},
        )

    def email_folders(self) -> Any:
        return self._request(
            'GET',
            '/api/email-messages/folders',
            params={'organisation_id': self.credentials.organisation_id},
        )

    def email_create_folder(self, *, name: str) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/folders',
            json={'name': name, 'organisation_id': self.credentials.organisation_id},
        )

    def email_rename_folder(self, *, old_name: str, new_name: str) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/folders/rename',
            json={'old_name': old_name, 'new_name': new_name},
        )

    def email_delete_folder(self, *, name: str) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/folders/delete',
            json={'name': name},
        )

    def email_search(self, *, query: str) -> Any:
        return self._request(
            'GET',
            '/api/email-messages/search',
            params={
                'organisation_id': self.credentials.organisation_id,
                'q': query,
            },
        )

    def email_by_contact(self, *, contact_id: str) -> Any:
        return self._request('GET', f'/api/email-messages/contact/{contact_id}')

    def email_sync(self) -> Any:
        return self._request(
            'POST',
            '/api/email-messages/sync',
            json={'organisation_id': self.credentials.organisation_id},
        )

    # ------------------------------------------------------------------
    # Email Account Send
    # ------------------------------------------------------------------

    def email_account_send(
        self,
        *,
        account_id: str,
        subject: str,
        body_html: str,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        signature_id: str | None = None,
    ) -> Any:
        """Send an email via an organisation email account."""
        payload: dict[str, Any] = {
            'subject': subject,
            'html': body_html,
            'to': to,
        }
        if cc:
            payload['cc'] = cc
        if bcc:
            payload['bcc'] = bcc
        if signature_id:
            payload['signature_id'] = signature_id
        return self._request(
            'POST',
            f'/api/org/email-accounts/{account_id}/send',
            json=payload,
        )

    def email_account_send_with_template(
        self,
        *,
        account_id: str,
        subject: str,
        body_html: str,
        to: list[str],
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        contact_ids: list[str] | None = None,
        template_id: str | None = None,
        variables: dict[str, Any] | None = None,
        signature_id: str | None = None,
    ) -> Any:
        """Send an email via an organisation email account, optionally rendered
        from a communication template and logged at the given contacts.

        Uses /send-email: the plain /send route reads only subject, html,
        recipients and signature and would drop template_id, variables and
        contact_ids without an error.
        """
        payload: dict[str, Any] = {
            'subject': subject,
            'html': body_html,
            'to': to,
        }
        if cc:
            payload['cc'] = cc
        if bcc:
            payload['bcc'] = bcc
        if contact_ids:
            payload['contact_ids'] = contact_ids
        if template_id:
            payload['template_id'] = template_id
        if variables:
            payload['variables'] = variables
        if signature_id:
            payload['signature_id'] = signature_id
        return self._request(
            'POST',
            f'/api/org/email-accounts/{account_id}/send-email',
            json=payload,
        )

    # ------------------------------------------------------------------
    # Valuation
    # ------------------------------------------------------------------

    def valuation_request(
        self,
        *,
        immobilie_id: str,
        provider: str | None = None,
        force_refresh: bool = False,
    ) -> Any:
        # Address, living space, property type and year come from the property
        # itself — the backend reads them server-side.
        payload: dict[str, Any] = {'immobilie_id': immobilie_id}
        if provider:
            payload['provider'] = provider
        # Strict: an agent may send the string "false", which is truthy and would
        # trigger a paid revaluation.
        if force_refresh is True or (isinstance(force_refresh, str) and force_refresh.strip().lower() == 'true'):
            payload['force_refresh'] = True
        return self._request('POST', '/api/valuation/request', json=payload)

    def valuation_history(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/valuation/history/{immobilie_id}')

    def valuation_providers(self) -> Any:
        return self._request('GET', '/api/valuation/providers')

    # ------------------------------------------------------------------
    # Custom Fields
    # ------------------------------------------------------------------

    def custom_fields_definitions_list(self, *, model: str) -> Any:
        return self._request(
            'GET',
            '/api/custom-fields/definitions',
            params={
                'organisation_id': self.credentials.organisation_id,
                'model': model,
            },
        )

    def custom_fields_definition_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/custom-fields/definitions', json=payload)

    def custom_fields_definition_update(self, *, definition_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/custom-fields/definitions/{definition_id}', json=data)

    def custom_fields_definition_delete(self, *, definition_id: str) -> Any:
        return self._request('DELETE', f'/api/custom-fields/definitions/{definition_id}')

    def custom_fields_views_list(self, *, model: str) -> Any:
        return self._request(
            'GET',
            '/api/custom-fields/views',
            params={
                'organisation_id': self.credentials.organisation_id,
                'model': model,
            },
        )

    def custom_fields_view_create(self, *, data: dict[str, Any]) -> Any:
        payload = dict(data)
        payload.setdefault('organisation_id', self.credentials.organisation_id)
        return self._request('POST', '/api/custom-fields/views', json=payload)

    def custom_fields_view_update(self, *, view_id: str, data: dict[str, Any]) -> Any:
        return self._request('PUT', f'/api/custom-fields/views/{view_id}', json=data)

    def custom_fields_view_delete(self, *, view_id: str) -> Any:
        return self._request('DELETE', f'/api/custom-fields/views/{view_id}')

    def custom_fields_values_get(self, *, model: str, target_id: str) -> Any:
        return self._request(
            'GET',
            '/api/custom-fields/values',
            params={'model': model, 'target_id': target_id},
        )

    def custom_fields_values_set(self, *, model: str, target_id: str, values: dict[str, Any]) -> Any:
        return self._request(
            'PUT',
            '/api/custom-fields/values',
            json={
                'model': model,
                'target_id': target_id,
                'values': values,
            },
        )

    # ------------------------------------------------------------------
    # Milestones
    # ------------------------------------------------------------------

    def milestones_list(self, *, immobilie_id: str) -> Any:
        return self._request('GET', f'/api/milestones/immobilie/{immobilie_id}')

    def milestones_create(self, *, immobilie_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_payload_dates(payload, datetime_fields=('date', 'completed_at'))
        return self._request(
            'POST',
            f'/api/milestones/immobilie/{immobilie_id}',
            json=payload,
        )

    def milestones_update(self, *, milestone_id: str, data: dict[str, Any]) -> Any:
        payload = dict(data)
        _normalize_payload_dates(payload, datetime_fields=('date', 'completed_at'))
        return self._request('PUT', f'/api/milestones/{milestone_id}', json=payload)

    def milestones_delete(self, *, milestone_id: str) -> Any:
        return self._request('DELETE', f'/api/milestones/{milestone_id}')

    # ------------------------------------------------------------------
    # User
    # ------------------------------------------------------------------

    def user_me(self) -> Any:
        return self._request('GET', '/api/user/me')

    def user_update_profile(self, *, data: dict[str, Any]) -> Any:
        return self._request('PUT', '/api/user/profile', json=data)

    # ------------------------------------------------------------------
    # Activity template update helpers (existing, private)
    # ------------------------------------------------------------------

    def _assert_if_updated_at_matches(self, *, current_template: dict[str, Any], if_updated_at: Any) -> None:
        if if_updated_at is None:
            return
        expected = _canonical_timestamp(if_updated_at)
        actual = _canonical_timestamp(current_template.get('updated_at'))
        if expected != actual:
            raise ImmojumpAPIError(
                409,
                'Template wurde zwischenzeitlich geändert. '
                'Bitte neu laden und Update erneut ausführen.',
            )

    @staticmethod
    def _merge_outcomes_by_id(
        *,
        existing_outcomes: list[dict[str, Any]],
        incoming_outcomes: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = [copy.deepcopy(outcome) for outcome in existing_outcomes]
        existing_by_id: dict[str, dict[str, Any]] = {}

        for outcome in merged:
            outcome_id = _normalize_id(outcome.get('id'))
            if outcome_id:
                existing_by_id[outcome_id] = outcome

        for incoming in incoming_outcomes:
            if not isinstance(incoming, dict):
                raise ImmojumpAPIError(400, 'Each outcome must be an object')
            incoming_copy = copy.deepcopy(incoming)
            incoming_id = _normalize_id(incoming_copy.get('id'))
            target = existing_by_id.get(incoming_id) if incoming_id else None
            if target is None:
                merged.append(incoming_copy)
                continue
            for key, value in incoming_copy.items():
                target[key] = value

        return merged

    def _status_index(self) -> dict[str, dict[str, Any]]:
        statuses = self.status_list()
        index: dict[str, dict[str, Any]] = {}
        if not isinstance(statuses, list):
            return index
        for status in statuses:
            if not isinstance(status, dict):
                continue
            key = _normalize_id(status.get('id'))
            if key:
                index[key] = status
        return index

    @staticmethod
    def _status_name(status_payload: dict[str, Any]) -> str:
        return str(status_payload.get('name') or '').strip()

    @staticmethod
    def _status_org_id(status_payload: dict[str, Any]) -> str:
        pipeline = status_payload.get('pipeline') or {}
        return _normalize_id(pipeline.get('organisation_id'))

    def _resolve_template_org_id(
        self,
        *,
        template_payload: dict[str, Any],
        status_index: dict[str, dict[str, Any]],
    ) -> str:
        direct_org = _normalize_id(template_payload.get('organisation_id'))
        if direct_org:
            return direct_org
        status_id = _normalize_id(template_payload.get('status_id'))
        if status_id and status_id in status_index:
            return self._status_org_id(status_index[status_id])
        return ''

    def _validate_outcome_actions(self, *, outcomes: list[dict[str, Any]]) -> None:
        status_index: dict[str, dict[str, Any]] | None = None
        template_cache: dict[str, dict[str, Any]] = {}

        def _load_status_index() -> dict[str, dict[str, Any]]:
            nonlocal status_index
            if status_index is None:
                status_index = self._status_index()
            return status_index

        for outcome in outcomes:
            if not isinstance(outcome, dict):
                raise ImmojumpAPIError(400, 'Each outcome must be an object')
            actions = outcome.get('actions') or []
            if not isinstance(actions, list):
                raise ImmojumpAPIError(400, 'outcome.actions must be a list')

            for action in actions:
                if not isinstance(action, dict):
                    raise ImmojumpAPIError(400, 'Each action must be an object')
                action_type = str(action.get('type') or '').upper().strip()
                if action_type == 'STATUS_CHANGE':
                    target_status_id = _normalize_id(action.get('target_status_id'))
                    if not target_status_id:
                        raise ImmojumpAPIError(400, 'STATUS_CHANGE action requires target_status_id')
                    status_payload = _load_status_index().get(target_status_id)
                    if not status_payload:
                        raise ImmojumpAPIError(400, f'STATUS_CHANGE target_status_id not found: {target_status_id}')
                    target_status_name = action.get('target_status_name')
                    if target_status_name is not None:
                        expected_name = self._status_name(status_payload)
                        incoming_name = str(target_status_name).strip()
                        if incoming_name != expected_name:
                            raise ImmojumpAPIError(
                                400,
                                f'target_status_name mismatch for status {target_status_id}: '
                                f"expected '{expected_name}', got '{incoming_name}'",
                            )

                if action_type == 'CREATE_ACTIVITY':
                    template_id = _normalize_id(action.get('template_id'))
                    if not template_id:
                        continue
                    target_template = template_cache.get(template_id)
                    if target_template is None:
                        payload = self.activity_template_get(template_id=template_id)
                        if not isinstance(payload, dict):
                            raise ImmojumpAPIError(400, 'Invalid template payload for CREATE_ACTIVITY')
                        target_template = payload
                        template_cache[template_id] = target_template
                    target_org = self._resolve_template_org_id(
                        template_payload=target_template,
                        status_index=_load_status_index(),
                    )
                    if not target_org:
                        raise ImmojumpAPIError(
                            400,
                            f'Cannot resolve organisation for CREATE_ACTIVITY template_id {template_id}',
                        )
                    if target_org != self.credentials.organisation_id:
                        raise ImmojumpAPIError(
                            400,
                            f'CREATE_ACTIVITY template_id {template_id} belongs to another organisation',
                        )

    @staticmethod
    def _outcome_identity(outcome: dict[str, Any], index: int) -> str:
        outcome_id = _normalize_id(outcome.get('id'))
        if outcome_id:
            return f'id:{outcome_id}'
        key = _normalize_id(outcome.get('key'))
        if key:
            return f'key:{key}'
        return f'index:{index}'

    @classmethod
    def _build_outcomes_diff(
        cls,
        *,
        old_outcomes: list[dict[str, Any]],
        new_outcomes: list[dict[str, Any]],
    ) -> dict[str, Any]:
        old_map = {cls._outcome_identity(outcome, idx): outcome for idx, outcome in enumerate(old_outcomes)}
        new_map = {cls._outcome_identity(outcome, idx): outcome for idx, outcome in enumerate(new_outcomes)}
        keys = sorted(set(old_map.keys()) | set(new_map.keys()))

        changed: list[dict[str, Any]] = []
        added: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        action_changes: list[dict[str, Any]] = []

        for key in keys:
            old_item = old_map.get(key)
            new_item = new_map.get(key)
            if old_item is None and new_item is not None:
                added.append({'id': new_item.get('id'), 'key': new_item.get('key'), 'new': new_item})
                if new_item.get('actions'):
                    action_changes.append(
                        {'id': new_item.get('id'), 'key': new_item.get('key'), 'old': None, 'new': new_item.get('actions')}
                    )
                continue
            if new_item is None and old_item is not None:
                removed.append({'id': old_item.get('id'), 'key': old_item.get('key'), 'old': old_item})
                if old_item.get('actions'):
                    action_changes.append(
                        {'id': old_item.get('id'), 'key': old_item.get('key'), 'old': old_item.get('actions'), 'new': None}
                    )
                continue
            if old_item == new_item:
                continue
            field_diff: dict[str, Any] = {}
            for field_name in sorted(set(old_item.keys()) | set(new_item.keys())):
                old_value = old_item.get(field_name)
                new_value = new_item.get(field_name)
                if old_value != new_value:
                    field_diff[field_name] = {'old': old_value, 'new': new_value}
            if 'actions' in field_diff:
                action_changes.append(
                    {
                        'id': new_item.get('id') or old_item.get('id'),
                        'key': new_item.get('key') or old_item.get('key'),
                        'old': field_diff['actions']['old'],
                        'new': field_diff['actions']['new'],
                    }
                )
            changed.append(
                {
                    'id': new_item.get('id') or old_item.get('id'),
                    'key': new_item.get('key') or old_item.get('key'),
                    'fields': field_diff,
                }
            )

        return {
            'changed': changed,
            'added': added,
            'removed': removed,
            'action_changes': action_changes,
        }

    @classmethod
    def _build_update_preview(
        cls,
        *,
        template_id: str,
        current_template: dict[str, Any],
        update_payload: dict[str, Any],
        replace_outcomes: bool,
    ) -> dict[str, Any]:
        predicted_template = copy.deepcopy(current_template)
        for field_name, value in update_payload.items():
            predicted_template[field_name] = copy.deepcopy(value)

        changed_fields: dict[str, Any] = {}
        for field_name in sorted(set(current_template.keys()) | set(predicted_template.keys())):
            if field_name == 'outcomes':
                continue
            old_value = current_template.get(field_name)
            new_value = predicted_template.get(field_name)
            if old_value != new_value:
                changed_fields[field_name] = {'old': old_value, 'new': new_value}

        old_outcomes = current_template.get('outcomes') if isinstance(current_template.get('outcomes'), list) else []
        new_outcomes = predicted_template.get('outcomes') if isinstance(predicted_template.get('outcomes'), list) else []
        outcomes_diff = cls._build_outcomes_diff(old_outcomes=old_outcomes, new_outcomes=new_outcomes)
        if outcomes_diff['changed'] or outcomes_diff['added'] or outcomes_diff['removed']:
            changed_fields['outcomes'] = outcomes_diff

        return {
            'dry_run': True,
            'template_id': str(template_id),
            'replace_outcomes': bool(replace_outcomes),
            'has_changes': bool(changed_fields),
            'changed_fields': changed_fields,
            'request_payload': copy.deepcopy(update_payload),
        }

    def _log_nested_update_changes(self, *, template_id: str, preview: dict[str, Any]) -> None:
        changed_fields = preview.get('changed_fields') or {}
        outcomes_diff = changed_fields.get('outcomes') or {}
        if not outcomes_diff:
            return
        changed_outcome_ids = []
        for block in ('changed', 'added', 'removed'):
            for item in outcomes_diff.get(block, []):
                outcome_ref = _normalize_id(item.get('id')) or _normalize_id(item.get('key'))
                if outcome_ref:
                    changed_outcome_ids.append(outcome_ref)
        logger.info(
            'activity_template_update_nested_changes template_id=%s outcome_refs=%s action_changes=%s',
            template_id,
            changed_outcome_ids,
            outcomes_diff.get('action_changes', []),
        )
