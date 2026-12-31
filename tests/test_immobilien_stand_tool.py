"""``immobilien_stand_get``: the stored "Stand der Dinge" of a property, read only.

Backend contract: immo-calc ``modules/routes/objekt_stand_routes.py``
(``GET /api/immobilien/<id>/stand``). The route answers 200 even when there is
nothing to show, so the tool says in plain words why. It must never call
``POST .../stand/gesehen``: that would reset "new since your last visit" for
the user whose token the agent uses.
"""

from __future__ import annotations

import httpx
import pytest

import mcp_immojump._shared as shared
from mcp_immojump.client import ImmojumpAPIClient, ImmojumpAPIError

TOOL = 'immobilien_stand_get'
CREDS = {'token': 'tok', 'organisation_id': 'org-1', 'base_url': 'http://localhost:8081'}

QUELLE = {'art': 'aktivitaet', 'id': 'akt-1', 'label': 'Anruf', 'datum': '2026-12-01T10:00:00Z'}
STAND = {
    'id': 'stand-1',
    'erstellt_at': '2026-12-02T08:00:00Z',
    'kernsatz': 'Der Makler wartet auf unser Angebot.',
    'punkte': [{'etikett': 'Preis', 'text': 'Verhandelbar.', 'quellen': [QUELLE]}],
    'ereignisse': [{'text': 'Exposé erhalten', 'datum': '2026-12-01', 'quellen': [QUELLE]}],
    'zusagen': [{'key': 'z1', 'text': 'Schickt die Mieterliste', 'wer': 'Makler', 'bis': None,
                 'quellen': [QUELLE]}],
    'feedback': None,
}
#: Answer of a server without ``variante`` and ``neu_seit_besuch``.
AKTIV_ALT = {
    'aktiv': True, 'can_edit': True, 'stand': STAND, 'veraltet': False, 'neue_eintraege': 0,
    'in_arbeit': False, 'kann_aktualisieren': True, 'aktualisieren_hinweis': None,
}
AKTIV_NEU = {
    **AKTIV_ALT,
    'variante': 'bestand',
    'neu_seit_besuch': {
        'seit': '2026-12-01T09:30:00Z', 'anzahl': 1,
        'eintraege': [{'text': 'Makler hat das Exposé geschickt', 'datum': '2026-12-20T14:05:00Z',
                       'quelle': QUELLE}],
    },
}


@pytest.fixture(scope='module')
def tools():
    from mcp_immojump.server import mcp
    return dict(mcp._tool_manager._tools.items())


@pytest.fixture
def backend(monkeypatch):
    """Answer every call with ``backend.response`` and record the requests."""
    class Backend:
        response = httpx.Response(200, json=AKTIV_NEU)
        requests: list[httpx.Request] = []

    state = Backend()
    state.requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        return state.response

    monkeypatch.setattr(
        shared, 'ImmojumpAPIClient',
        lambda creds: ImmojumpAPIClient(creds, transport=httpx.MockTransport(handler)),
    )
    return state


def test_sends_exactly_one_get_without_body(tools, backend):
    """The exact request; immo-calc pins the same one against the real route."""
    tools[TOOL].fn(immobilie_id='imm-1', **CREDS)

    [request] = backend.requests
    assert request.method == 'GET'
    assert str(request.url) == 'http://localhost:8081/api/immobilien/imm-1/stand'
    assert request.headers['Authorization'] == 'Bearer tok'
    assert request.headers['X-Organisation-Id'] == 'org-1'
    assert request.headers['Accept'] == 'application/json'
    assert 'Content-Type' not in request.headers
    assert request.read() == b''


@pytest.mark.parametrize('answer', [AKTIV_NEU, AKTIV_ALT], ids=['new server', 'older server'])
def test_passes_an_active_stand_through_unchanged(tools, backend, answer):
    backend.response = httpx.Response(200, json=answer)

    assert tools[TOOL].fn(immobilie_id='imm-1', **CREDS) == {'ok': True, 'result': answer}


def test_not_active_is_explained_in_plain_words(tools, backend):
    backend.response = httpx.Response(200, json={'aktiv': False})

    answer = tools[TOOL].fn(immobilie_id='imm-1', **CREDS)

    assert answer['result'] == {'aktiv': False}
    assert 'nicht freigeschaltet' in answer['hinweis']
    assert 'Rechte' in answer['hinweis']


def test_first_summary_in_progress(tools, backend):
    payload = {**AKTIV_NEU, 'stand': None, 'in_arbeit': True, 'veraltet': True}
    backend.response = httpx.Response(200, json=payload)

    answer = tools[TOOL].fn(immobilie_id='imm-1', **CREDS)

    assert answer['result'] == payload
    assert 'wird gerade erstellt' in answer['hinweis']


@pytest.mark.parametrize('grund', ['Es gibt noch zu wenig Einträge.', None])
def test_no_summary_and_none_in_progress_gives_the_reason_of_the_server(tools, backend, grund):
    payload = {**AKTIV_ALT, 'stand': None, 'aktualisieren_hinweis': grund}
    backend.response = httpx.Response(200, json=payload)

    hinweis = tools[TOOL].fn(immobilie_id='imm-1', **CREDS)['hinweis']

    assert 'noch keine Zusammenfassung' in hinweis
    assert 'wird gerade erstellt' not in hinweis
    assert 'None' not in hinweis
    if grund:
        assert grund in hinweis


@pytest.mark.parametrize('status, message', [
    (403, 'Nur für das Team.'), (404, 'Immobilie nicht gefunden.'), (500, 'Interner Fehler'),
])
def test_server_errors_are_errors_not_an_empty_stand(tools, backend, status, message):
    backend.response = httpx.Response(status, json={'message': message})

    with pytest.raises(ImmojumpAPIError, match=message) as error:
        tools[TOOL].fn(immobilie_id='imm-1', **CREDS)
    assert error.value.status_code == status


@pytest.mark.parametrize('response', [
    httpx.Response(200, text='<!doctype html><title>immoJUMP</title>'), httpx.Response(200, json=[]),
], ids=['html', 'list'])
def test_an_answer_that_is_no_stand_is_an_error(tools, backend, response):
    """E.g. the web app's HTML page from a server that does not know the route."""
    backend.response = response

    with pytest.raises(ValueError, match='Stand der Dinge'):
        tools[TOOL].fn(immobilie_id='imm-1', **CREDS)


@pytest.mark.parametrize('immobilie_id', ['../search', 'imm-1/x', 'imm-1?x=1', '', None, '..'])
def test_rejects_ids_that_change_the_path(tools, backend, immobilie_id):
    with pytest.raises(ValueError, match='immobilie_id'):
        tools[TOOL].fn(immobilie_id=immobilie_id, **CREDS)
    assert backend.requests == []


def test_is_read_only_and_needs_only_the_property(tools):
    tool = tools[TOOL]
    assert tool.annotations.readOnlyHint is True
    assert tool.parameters['required'] == ['immobilie_id']
    assert {'token', 'organisation_id', 'base_url'} <= set(tool.parameters['properties'])


def test_there_is_no_writing_counterpart(tools):
    """No refresh, no "seen", no "Einsprechen" over MCP."""
    assert [name for name in tools if 'stand' in name.split('_')] == [TOOL]
    assert not [name for name in tools if 'einsprechen' in name or 'gesehen' in name]


def test_is_offered_by_every_server_with_property_tools():
    from mcp_immojump.server import mcp as full
    from mcp_immojump.servers.profi import mcp as profi
    from mcp_immojump.servers.properties import mcp as properties
    from mcp_immojump.servers.standard import mcp as standard
    for server in (standard, profi, properties, full):
        assert TOOL in server._tool_manager._tools


def test_description_says_when_to_use_it_and_what_counts_as_done(tools):
    description = ' '.join(tools[TOOL].description.split())
    for needle in ('Wie ist der Stand bei', 'Stand der Dinge', 'kernsatz', 'punkte', 'ereignisse',
                   'zusagen', 'quellen', 'changes nothing', 'erledigt', 'hinweis',
                   'variante', 'neu_seit_besuch'):
        assert needle in description, needle
