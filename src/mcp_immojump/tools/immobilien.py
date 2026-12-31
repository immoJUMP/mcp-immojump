from .._shared import _call_with_client, _ok, _require_dict, _require_list, destructive_op, read_only, write_op


def _stand_hinweis(stand_antwort) -> str | None:
    """Why there is no summary to read, in words the agent can pass on; None if there is one."""
    if not isinstance(stand_antwort, dict) or 'aktiv' not in stand_antwort:
        raise ValueError('Dieser immoJUMP-Server liefert (noch) keinen „Stand der Dinge“.')
    if not stand_antwort['aktiv']:
        return (
            'Der „Stand der Dinge“ ist hier nicht verfügbar: Entweder ist er für diese Organisation '
            'nicht freigeschaltet, oder dem Zugang fehlen die Rechte, Aktivitäten, Dokumente und '
            'Kontakte zu lesen. Über den Stand des Objekts sagt das nichts aus.'
        )
    if stand_antwort.get('stand') is not None:
        return None
    if stand_antwort.get('in_arbeit'):
        return 'Die erste Zusammenfassung wird gerade erstellt. Bitte später noch einmal abrufen.'
    grund = stand_antwort.get('aktualisieren_hinweis')
    return ' '.join(filter(None, ['Zu diesem Objekt gibt es noch keine Zusammenfassung.', grund]))


def register(mcp):
    @mcp.tool(annotations=read_only())
    def property_intelligence_get(immobilie_id, token=None, organisation_id=None, base_url=None):
        """Load the investor overview: chosen profile, missing documents, opportunities, risks and
        preferences."""
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.property_intelligence_get(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def property_intelligence_settings(
        immobilie_id, data, token=None, organisation_id=None, base_url=None
    ):
        """Update the personal settings of the investor overview. data takes only these keys:
        - profile_id: UUID of one of your own search profiles in this organisation, or null
        - phase: "initial" (first check) or "purchase" (purchase decision)
        - checklist: {category: status}, e.g. {"grundbuch": "requested"}; only the
          given categories change. Status: missing, requested, present, incomplete,
          reviewed, not_relevant
        - extra_categories: list of further document categories to track
        - target_yield: gross target yield in percent, 1 to 15, or null for the default
        Categories: expose, mieterliste, mietvertrag, energieausweis, grundbuch,
        grundriss, wohnflaechenberechnung, betriebskosten, teilungserklaerung,
        wirtschaftsplan, hausgeldabrechnung, weg_protokoll, baulasten, altlasten,
        bauunterlagen, versicherung, kaufvertrag, rechnung, finanzierung, sonstiges.
        Any other key or value is rejected with a generic 400; business rules stay
        in the backend."""
        payload = _require_dict(field_name="data", value=data)
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.property_intelligence_settings(
                immobilie_id=immobilie_id, data=payload
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def property_intelligence_decide(
        immobilie_id, data, token=None, organisation_id=None, base_url=None
    ):
        """Record an explicit customer decision. data: outcome pursue/hold/reject, reason
        renovation/location/price/yield/other, request_id (a new UUID; resending the
        same one is idempotent) and optional note (text, at most 2000 characters).
        Never infer consent."""
        payload = _require_dict(field_name="data", value=data)
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.property_intelligence_decide(
                immobilie_id=immobilie_id, data=payload
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def property_intelligence_analyze(
        immobilie_id, token=None, organisation_id=None, base_url=None
    ):
        """Request a deeper source-grounded assessment. Consumes an AI analysis allowance; may take
        45 seconds."""
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.property_intelligence_analyze(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_list(
        token=None,
        organisation_id=None,
        page=1,
        per_page=25,
        base_url=None,
    ):
        """List properties for the organisation with pagination.

        Returns a paginated list of Immobilie objects.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_list(page=int(page), per_page=int(per_page)),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_search(
        token=None,
        organisation_id=None,
        search=None,
        status_ids=None,
        tag_ids=None,
        page=1,
        per_page=25,
        base_url=None,
    ):
        """Search properties by text, status IDs, and/or tag IDs.

        - search: free-text query (address, title, etc.)
        - status_ids: list of pipeline status IDs to filter by
        - tag_ids: list of tag IDs to filter by
        """

        # Local import keeps the module's import line untouched (parallel PRs).
        from .._shared import _id_list

        status_list = _id_list(field_name='status_ids', value=status_ids) if status_ids else None
        tag_list = _id_list(field_name='tag_ids', value=tag_ids) if tag_ids else None

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_search(
                search=search,
                status_ids=status_list,
                tag_ids=tag_list,
                page=int(page),
                per_page=int(per_page),
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_count(
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Return the total number of properties for the organisation."""

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_count(),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_get(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Get full details for a single property by ID.

        Returns all fields: address, financials, status, tags, units, etc.

        Links of the property (listing URL, data room, Drive folder, ...) come
        as resource_links (id, title, url, notes, order_index) where the backend
        already returns that field; if it is missing, call immobilien_links_list.
        Links and the listing URL do NOT belong in the notes field (notes) and
        not in daten: read them with immobilien_links_list, add them with
        immobilien_links_add and remove them with immobilien_links_delete.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_get(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_stand_get(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Read where a property stands ("Wie ist der Stand bei Objekt X?").

        Returns the stored "Stand der Dinge": a summary per property with a key
        sentence (kernsatz), points (punkte), events (ereignisse), open promises
        by others (zusagen) and the sources (quellen) of each entry. Reading
        changes nothing on the property and does not mark anything as seen. If
        a property has enough history but no summary yet, the first read queues
        one in the background (limited per organisation and day); read again
        later to get it.
        Call something done (erledigt) only if a source proves it; a promise in
        zusagen is still open.

        - erstellt_at is the age of the summary; veraltet and neue_eintraege say
          whether newer entries are not part of it yet
        - variante (ankauf or bestand) and neu_seit_besuch (what is new since the
          user's last visit) are missing on older servers
        - hinweis, next to result, says in plain words why there is no summary:
          not available, being created right now, or not enough material yet

        For the raw entries use activities_list_by_property and documents_list.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_stand_get(immobilie_id=immobilie_id),
        )
        hinweis = _stand_hinweis(result)
        return {**_ok(result), 'hinweis': hinweis} if hinweis else _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_create(
        data,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Create a new property.

        data fields (all optional; other top-level keys are ignored):
        - name: display name, defaults to daten.adresse
        - type: property type code, one of ETW, EFH, MFH, WGH, GEW, Sonstiges
          (default ETW). German labels such as "Mehrfamilienhaus" are accepted;
          anything else is rejected with HTTP 400 and valid_values.
        - daten: the property data, e.g. {"adresse": "Roermonder Str. 15,
          52072 Aachen", "kaufpreis": 380000, "baujahr": 1965}
        - status_id: pipeline status to place the property in

        Links and the listing URL do NOT belong in the notes field (notes) and
        not in daten. If the property comes from a listing or any other web page,
        always call immobilien_links_add right after creating it (url = that
        page, title "Inserat" for the listing) -- without being asked. Only then
        is the source a clickable link on the property that people and agents
        find again; a URL inside notes is plain text nobody can filter for.
        immobilien_links_list reads the links, immobilien_links_delete removes one.
        """

        payload = _require_dict(field_name='data', value=data)
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_create(data=payload),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_update_status(
        immobilie_id,
        status_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Move a property to another pipeline status, or take it out of the pipeline.

        status_id: integer ID of the target status (use pipeline_statuses_list
        to find valid status IDs for a pipeline); null removes the property
        from its pipeline. Changes nothing but the status -- property fields
        go through immobilien_patch.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_update_status(
                immobilie_id=immobilie_id,
                status_id=status_id,
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_patch(
        immobilie_id,
        data,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Partial update of a property (PATCH -- only provided fields change).
        Does not move the property in the pipeline: status_id at the top level of
        data is rejected with 400 (code STATUS_VIA_PUT) and nothing is changed; a
        text status, or a status_id inside a nested "daten" block, is dropped with a
        warning while the other fields are saved. Use immobilien_update_status for
        the pipeline status.

        Only include the fields you want to modify, e.g.
        {"kaufpreis": 350000, "wohnflaeche": 85}
        type takes the property type code ETW, EFH, MFH, WGH, GEW or Sonstiges
        (German labels such as "Gewerbe" are accepted).

        Links and the listing URL do NOT belong in the notes field (notes) and
        not in daten: they are not updated here. Use immobilien_links_list,
        immobilien_links_add and immobilien_links_delete instead. If you are
        about to write a web address into notes, stop and call
        immobilien_links_add with it; notes may say what the link is about.
        """

        payload = _require_dict(field_name='data', value=data)
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_patch(immobilie_id=immobilie_id, data=payload),
        )
        return _ok(result)

    @mcp.tool(annotations=destructive_op())
    def immobilien_delete(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Delete a property permanently."""

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_delete(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_duplicate(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Create a copy of an existing property.

        Returns the new property with a fresh ID.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_duplicate(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_transfer(
        immobilie_id,
        target_organisation_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Transfer a property to another organisation."""

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_transfer(
                immobilie_id=immobilie_id,
                target_organisation_id=target_organisation_id,
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_contacts(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """List contacts linked to a property (sellers, buyers, agents, etc.)."""

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_contacts(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=read_only())
    def immobilien_links_list(
        immobilie_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """List the links stored on a property (listing URL, data room, Drive folder, ...).

        Returns a list of links with id, title, url, notes and order_index. The
        id is what immobilien_links_delete takes. Call this before
        immobilien_links_add to see whether a URL is already there.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_links_list(immobilie_id=immobilie_id),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_links_add(
        immobilie_id,
        url,
        title,
        notes=None,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Add a link to a property. This is the place for the listing URL
        (ImmoScout, Kleinanzeigen, the agent's website, ...), the data room, a
        Drive folder and any other web address that belongs to the property --
        not the property's notes field and not daten. Call it right after
        immobilien_create whenever the property comes from a web page, without
        being asked.

        - url: the web address; only http and https are accepted
        - title: label of the link, 1 to 255 characters. For the listing URL use
          "Inserat": the web app recognises the listing link by that title or by
          the portal's host. It shows it in the column "Zur Anzeige" only when
          the property has no listing link from an import (an imported link
          keeps priority) -- do not promise that the column switches.
        - notes: optional remark on the link, at most 4000 characters

        Call immobilien_links_list first and do not add a URL twice; the backend
        does not check for duplicates. An invalid value is rejected with HTTP 400
        and the offending field. Returns the created link with its id.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_links_add(
                immobilie_id=immobilie_id,
                url=url,
                title=title,
                notes=notes,
            ),
        )
        return _ok(result)

    @mcp.tool(annotations=destructive_op())
    def immobilien_links_delete(
        link_id,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Remove a link from a property permanently.

        link_id: UUID of the link (the id from immobilien_links_list), not the
        property ID; anything but a UUID is rejected before a request is sent.
        Only pass ids that immobilien_links_list returned for this property.
        An unknown link_id is answered with HTTP 404.
        """

        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_links_delete(link_id=link_id),
        )
        return _ok(result)

    @mcp.tool(annotations=write_op())
    def immobilien_split_units(
        immobilie_id,
        unit_ids,
        target_type=None,
        token=None,
        organisation_id=None,
        base_url=None,
    ):
        """Split units of a multi-family property (type MFH) into separate properties.

        - unit_ids: list of unit IDs to split off (units_list shows them); each
          becomes its own property with a copy of the data, tags and status
        - target_type: property type of the new properties, one of ETW, EFH,
          MFH, WGH, GEW, Sonstiges (default ETW)

        The original MFH stays unchanged. Returns the created properties.
        """

        ids = _require_list(field_name='unit_ids', value=unit_ids)
        result = _call_with_client(
            base_url=base_url,
            token=token,
            organisation_id=organisation_id,
            callback=lambda client: client.immobilien_split_units(
                immobilie_id=immobilie_id,
                unit_ids=ids,
                target_type=target_type,
            ),
        )
        return _ok(result)
