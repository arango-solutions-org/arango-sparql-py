# How-to: indexes for text and geospatial search

Two kinds of search need an index in ArangoDB (PRD §6.9). The service finds the
indexes itself when it analyses a database, so nothing else has to be configured.

| Search | Index | Without it |
| --- | --- | --- |
| `fn:matchesText` | An ArangoSearch view on the property | Refused, `E_SEARCH_INDEX_MISSING` |
| `geof:distance`, `geof:sfWithin`, `geof:sfIntersects` | A geo index on the property | Answered, by testing every document (`W_SCHEMA_GEO_INDEX_MISSING`) |

The commands are for `arangosh`. The examples store tickets in `tickets`, with
their text in `body`, and sites in `sites`, with a GeoJSON point in `location`.

## Text

```js
db._createView("ticket_texts", "arangosearch", {
  links: { tickets: { fields: { body: { analyzers: ["text_en"] } } } }
});
```

- **Choose an analyzer that splits text into words** and stores frequencies, as the
  built-in `text_en`, `text_de` and the other `text_*` do. `identity` and n-gram
  analyzers are ignored: they compare whole values, or match other words.
- **One text per document.** A property that holds an array is not searched.
- A `search-alias` view over an inverted index works too.

Ask with:

```sparql
SELECT ?ticket ?score WHERE {
  ?ticket a :Ticket .
  (?ticket ?score) fn:matchesText (:body "late delivery" 10)
} ORDER BY DESC(?score)
```

The `10` is optional. It takes the 10 best tickets *before* the rest of the
pattern, so adding `?ticket :status "open"` can leave fewer than 10
(`W_SEARCH_LIMIT_FIRST`). To take the 10 best open ones, leave it out and write
`LIMIT 10` after the `ORDER BY`.

## Geospatial

```js
db.sites.ensureIndex({ type: "geo", fields: ["location"], geoJson: true });
```

- **`geoJson: true` is needed** for GeoJSON values and for `[longitude, latitude]`
  arrays. It is false unless you ask for it, and such an index is not used.
- For a latitude and a longitude in two attributes, name the latitude first and
  leave `geoJson` out: `fields: ["lat", "lon"]`. The mapping must declare the pair
  (PRD §6.9.5).

## Make the service see it

An analysis is kept until the database's shape changes. After adding an index, refresh it:

```bash
curl -H "X-Arango-Session: $TOKEN" "http://localhost:8000/schema/introspect?force=true"
```

It runs in the background. `warming` is `true` in the answer until it is done.
Then the Service Description (`GET /sparql` with no query) lists
`sd:propertyFeature <urn:arango-sparql:fn#matchesText>`.
