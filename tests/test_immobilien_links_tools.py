"""Tool surface for the links of a property (listing URL, data room, Drive folder).

There was no tool for links, so an agent wrote the listing URL into the
property's free-text notes: not clickable, invisible to the web app's
"Zur Anzeige" column, and gone from every place that reads the property's
links. The three tools wrap the backend's resource-link routes
(immo-calc ``modules/routes/resource_link_routes.py``); ``immobilien_get`` and
``immobilien_patch`` say where links belong, because that is where the agent
looks before it writes.
"""

from __future__ import annotations

import json

import httpx
import pytest

import mcp_immojump.tools.immobilien as immobilien_tools
from mcp_immojump.client import ImmojumpAPIClient, ImmojumpCredentials

LINK_TOOLS = ('immobilien_links_list', 'immobilien_links_add', 'immobilien_links_delete')
LINK_ID = '0b9d6c1e-6f0a-4d0c-9a51-3a1c5f1f2a77'


def _servers():
    from mcp_immojump.server import mcp as full
    from mcp_immojump.servers.crm import mcp as crm
    from mcp_immojump.servers.org import mcp as org
    from mcp_immojump.servers.pipeline import mcp as pipeline
    from mcp_immojump.servers.profi import mcp as profi
    from mcp_immojump.servers.properties import mcp as properties
    from mcp_immojump.servers.standard import mcp as standard
    return {
        'standard': standard, 'profi': profi, 'properties': properties, 'full': full,
        'crm': crm, 'pipeline': pipeline, 'org': org,
    }


@pytest.fixture(scope='module')
def tools():
    from mcp_immojump.server import mcp
    return dict(mcp._tool_manager._tools.items())


@pytest.fixture
def captured(monkeypatch):
    """Run the tool's callback against a mock transport and record the request."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={'id': LINK_ID})

    def fake_call_with_client(*, base_url, token, organisation_id, callback):
        creds = ImmojumpCredentials(base_url='http://localhost:8081', token='tok', organisation_id='org-1')
        with ImmojumpAPIClient(creds, transport=httpx.MockTransport(handler)) as client:
            return callback(client)

    monkeypatch.setattr(immobilien_tools, '_call_with_client', fake_call_with_client)
    return requests


# ---------------------------------------------------------------------------
# Registration: wherever immobilien_get / immobilien_patch / immobilien_delete are
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('server_name', ['standard', 'profi', 'properties', 'full'])
def test_every_server_with_property_tools_offers_the_link_tools(server_name):
    names = set(_servers()[server_name]._tool_manager._tools)
    assert {'immobilien_get', 'immobilien_patch', 'immobilien_delete'} <= names
    missing = [tool for tool in LINK_TOOLS if tool not in names]
    assert not missing, f'{server_name} is missing {missing}'


@pytest.mark.parametrize('server_name', ['crm', 'pipeline', 'org'])
def test_servers_without_property_tools_do_not_get_the_link_tools(server_name):
    names = set(_servers()[server_name]._tool_manager._tools)
    assert not names & set(LINK_TOOLS)


def test_link_tools_carry_the_right_safety_annotations(tools):
    listing = tools['immobilien_links_list'].annotations
    adding = tools['immobilien_links_add'].annotations
    deleting = tools['immobilien_links_delete'].annotations

    assert listing.readOnlyHint is True
    assert adding.readOnlyHint is False and adding.destructiveHint is False
    assert deleting.readOnlyHint is False and deleting.destructiveHint is True


# ---------------------------------------------------------------------------
# Signatures: what the agent has to pass
# ---------------------------------------------------------------------------

def test_links_list_requires_only_the_property(tools):
    schema = tools['immobilien_links_list'].parameters
    assert schema.get('required', []) == ['immobilie_id']
    assert {'token', 'organisation_id', 'base_url'} <= set(schema['properties'])


def test_links_add_requires_property_url_and_title_but_not_notes(tools):
    schema = tools['immobilien_links_add'].parameters
    assert set(schema.get('required', [])) == {'immobilie_id', 'url', 'title'}
    assert {'notes', 'token', 'organisation_id', 'base_url'} <= set(schema['properties'])


def test_links_delete_requires_only_the_link_id(tools):
    schema = tools['immobilien_links_delete'].parameters
    assert schema.get('required', []) == ['link_id']
    assert 'immobilie_id' not in schema['properties']


# ---------------------------------------------------------------------------
# Wire: the exact request the backend route reads
# ---------------------------------------------------------------------------

def test_links_list_reads_the_links_of_the_property(tools, captured):
    result = tools['immobilien_links_list'].fn(immobilie_id='imm-1')

    assert result['ok'] is True
    [request] = captured
    assert request.method == 'GET'
    assert request.url.path == '/api/resource-links/immobilie/imm-1'


def test_links_add_posts_title_url_and_notes(tools, captured):
    result = tools['immobilien_links_add'].fn(
        immobilie_id='imm-1',
        url='https://www.kleinanzeigen.de/s-anzeige/mfh-aachen/123',
        title='Inserat',
        notes='vom Makler bestätigt',
    )

    assert result == {'ok': True, 'result': {'id': LINK_ID}}
    [request] = captured
    assert request.method == 'POST'
    assert request.url.path == '/api/resource-links/immobilie/imm-1'
    assert json.loads(request.read()) == {
        'title': 'Inserat',
        'url': 'https://www.kleinanzeigen.de/s-anzeige/mfh-aachen/123',
        'notes': 'vom Makler bestätigt',
    }


def test_links_add_without_notes_sends_only_title_and_url(tools, captured):
    tools['immobilien_links_add'].fn(
        immobilie_id='imm-1', url='https://drive.google.com/drive/folders/abc', title='Drive-Ordner',
    )

    [request] = captured
    assert json.loads(request.read()) == {
        'title': 'Drive-Ordner',
        'url': 'https://drive.google.com/drive/folders/abc',
    }


def test_links_add_does_not_rewrite_title_or_url(tools, captured):
    """Thin wrapper: no title derivation, no URL clean-up, no duplicate check here."""
    tools['immobilien_links_add'].fn(
        immobilie_id='imm-1',
        url='https://www.immobilienscout24.de/expose/1?utm_source=share',
        title='Exposé beim Makler',
    )

    # exactly one request: the tool does not list first to look for duplicates
    [request] = captured
    assert json.loads(request.read()) == {
        'title': 'Exposé beim Makler',
        'url': 'https://www.immobilienscout24.de/expose/1?utm_source=share',
    }


def test_links_delete_deletes_by_link_id(tools, captured):
    result = tools['immobilien_links_delete'].fn(link_id=LINK_ID)

    assert result['ok'] is True
    [request] = captured
    assert request.method == 'DELETE'
    assert request.url.path == f'/api/resource-links/{LINK_ID}'
    assert not request.content


# ---------------------------------------------------------------------------
# IDs stay one path segment: httpx collapses ".." and a "delete link" call
# would otherwise reach a different DELETE route (e.g. the property itself).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('link_id', [
    '../v2/immobilien/immo-1', f'{LINK_ID}/../../v2/immobilien/immo-1', 'immo-1', '', None, f'{LINK_ID}?x=1',
])
def test_links_delete_rejects_anything_but_a_uuid_without_a_request(tools, captured, link_id):
    with pytest.raises(ValueError, match='link_id'):
        tools['immobilien_links_delete'].fn(link_id=link_id)
    assert captured == []


@pytest.mark.parametrize('immobilie_id', ['../search', 'immo-1/reorder', 'a b', 'immo-1?x=1', '', None, '..'])
def test_links_list_and_add_reject_ids_that_change_the_path(tools, captured, immobilie_id):
    with pytest.raises(ValueError, match='immobilie_id'):
        tools['immobilien_links_list'].fn(immobilie_id=immobilie_id)
    with pytest.raises(ValueError, match='immobilie_id'):
        tools['immobilien_links_add'].fn(immobilie_id=immobilie_id, url='https://example.com', title='Inserat')
    assert captured == []


def test_links_delete_accepts_an_uppercase_uuid(tools, captured):
    tools['immobilien_links_delete'].fn(link_id=LINK_ID.upper())
    assert captured[0].url.path == f'/api/resource-links/{LINK_ID.upper()}'


# ---------------------------------------------------------------------------
# What the agent gets back
# ---------------------------------------------------------------------------

def _client_answering(monkeypatch, response: httpx.Response):
    def fake_call_with_client(*, base_url, token, organisation_id, callback):
        creds = ImmojumpCredentials(base_url='http://localhost:8081', token='tok', organisation_id='org-1')
        transport = httpx.MockTransport(lambda request: response)
        with ImmojumpAPIClient(creds, transport=transport) as client:
            return callback(client)

    monkeypatch.setattr(immobilien_tools, '_call_with_client', fake_call_with_client)


def test_links_list_passes_an_empty_list_through(tools, monkeypatch):
    _client_answering(monkeypatch, httpx.Response(200, json=[]))

    assert tools['immobilien_links_list'].fn(immobilie_id='immo-1') == {'ok': True, 'result': []}


def test_links_delete_of_an_unknown_link_is_an_error_not_a_success(tools, monkeypatch):
    from mcp_immojump.client import ImmojumpAPIError

    _client_answering(monkeypatch, httpx.Response(404, json={'message': 'Resource link not found'}))

    with pytest.raises(ImmojumpAPIError, match='Resource link not found'):
        tools['immobilien_links_delete'].fn(link_id=LINK_ID)


def test_links_add_does_not_promise_that_the_column_switches(tools):
    description = tools['immobilien_links_add'].description
    assert 'Zur Anzeige' in description
    # only a fallback: an imported listing link keeps priority
    assert 'no listing link from an import' in description


# ---------------------------------------------------------------------------
# Descriptions: where links belong
# ---------------------------------------------------------------------------

def test_links_add_says_what_belongs_here_and_how_to_name_the_listing(tools):
    description = tools['immobilien_links_add'].description
    for needle in ('ImmoScout', 'Kleinanzeigen', 'data room', 'Drive', '"Inserat"',
                   'Zur Anzeige', 'immobilien_links_list', 'http', 'https'):
        assert needle in description, needle


def test_links_add_tells_the_agent_not_to_create_a_url_twice(tools):
    description = tools['immobilien_links_add'].description
    assert 'immobilien_links_list' in description
    assert 'twice' in description


def test_links_delete_points_at_the_tool_that_shows_the_link_ids(tools):
    assert 'immobilien_links_list' in tools['immobilien_links_delete'].description


@pytest.mark.parametrize('tool_name', ['immobilien_get', 'immobilien_patch', 'immobilien_create'])
def test_get_and_patch_send_links_to_the_link_tools_not_into_the_notes(tools, tool_name):
    description = tools[tool_name].description
    missing = [tool for tool in LINK_TOOLS if tool not in description]
    assert not missing, f'{tool_name} does not point at {missing}'
    # the sentence names both wrong places explicitly
    assert 'notes' in description
    assert 'daten' in description
    assert 'listing URL' in description


def test_get_stays_correct_without_the_resource_links_field(tools):
    """resource_links in the GET response ships with a later backend release."""
    description = tools['immobilien_get'].description
    assert 'resource_links' in description
    assert 'immobilien_links_list' in description


def test_patch_keeps_what_it_said_before(tools):
    description = tools['immobilien_patch'].description
    for needle in ('STATUS_VIA_PUT', 'immobilien_update_status', 'ETW', 'Sonstiges'):
        assert needle in description, needle


# ---------------------------------------------------------------------------
# The agent stores the listing link on its own. Before these tools existed,
# agents wrote it into the notes of every property they created.
# ---------------------------------------------------------------------------

def test_create_tells_the_agent_to_store_the_source_link_without_being_asked(tools):
    description = ' '.join(tools['immobilien_create'].description.split())
    assert 'always call immobilien_links_add right after creating' in description
    assert 'without being asked' in description
    assert 'title "Inserat"' in description


def test_patch_redirects_a_url_meant_for_the_notes(tools):
    description = ' '.join(tools['immobilien_patch'].description.split())
    assert 'about to write a web address into notes' in description
    assert 'immobilien_links_add' in description


def test_links_add_is_described_as_the_default_step_after_creating(tools):
    description = ' '.join(tools['immobilien_links_add'].description.split())
    assert 'right after immobilien_create' in description
