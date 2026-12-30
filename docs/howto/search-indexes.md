# How-to: indexes for text, geospatial and vector search

Three kinds of search need an index in ArangoDB (PRD §6.9). The service finds the
indexes itself when it analyses a database. Only vector search needs settings too.

| Search | Index | Without it |
| --- | --- | --- |
| `fn:matchesText` | An ArangoSearch view on the property | Refused, `E_SEARCH_INDEX_MISSING` |
| `fn:nearText` | A vector index on the property that holds the embeddings, and an embedding provider | Refused, `E_SEARCH_INDEX_MISSING` or `E_EMBEDDING_UNAVAILABLE` |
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

## Vector

The server must be started with vector indexes on (`--vector-index`, or
`--experimental-vector-index` before that name existed). Store the embeddings
first, because the index is trained on them:

```js
db.tickets.ensureIndex({
  type: "vector", fields: ["bodyEmbedding"], sparse: true,
  params: { metric: "cosine", dimension: 384, nLists: 100 }
});
```

- **`dimension`** is the length of your model's embeddings: 384 for `all-minilm`, used
  below.
- **`sparse: true`** lets a document leave the attribute out. It still may not be `null`.
- **`nLists`** should be at most the number of documents that have an embedding. With
  fewer documents ArangoDB still makes the index, with `trainingState: "unusable"`.
  Searches still answer correctly (tested on 3.12.12).

**The search text goes to an embedding provider,** so this is off until you turn it
on. Anything that answers OpenAI's `POST /embeddings` will do. To keep the text in
your own network, name a server there, such as Ollama:

```bash
EMBEDDING_ENABLED=true
EMBEDDING_BASE_URL=http://ollama:11434/v1
EMBEDDING_API_KEY=            # only if the server needs one
EMBEDDING_SPACES='{"tickets-v1": {"model": "all-minilm", "texts": {"support": {"Ticket.body": "bodyEmbedding"}}}}'
```

- **`model` must be the model that made the stored embeddings.** The service refuses
  one with another number of dimensions. It cannot tell two models of the same size
  apart, and the wrong one gives wrong answers.
- `texts` says which text the embeddings are of: here, in the database `support`,
  `Ticket.bodyEmbedding` holds the embeddings of `Ticket.body`. Use the names
  `/schema/introspect` shows.
- `tickets-v1` is a name of your choice. If you shortened the embeddings, add their
  size: `"dimensions": 512`.

Ask with:

```sparql
SELECT ?ticket ?score WHERE {
  ?ticket a :Ticket .
  (?ticket ?score) fn:nearText (:body "the customer is frustrated" 20)
} ORDER BY DESC(?score)
```

The `20` is required: it takes the 20 nearest tickets *before* the rest of the
pattern. The index can miss one of them, and the answer says so
(`W_SEARCH_APPROXIMATE`). With the metric `l2` a lower score is nearer, so leave out
`DESC`.

## Make the service see it

An analysis is kept until the database's shape changes. After adding an index, refresh it:

```bash
curl -H "X-Arango-Session: $TOKEN" "http://localhost:8000/schema/introspect?force=true"
```

It runs in the background. `warming` is `true` in the answer until it is done.
Then the Service Description (`GET /sparql` with no query) lists
`sd:propertyFeature <urn:arango-sparql:fn#matchesText>`, and `…#nearText` where a
provider is set up.

## Translate on the command line

To see the AQL of a search without a session, save the schema once and pass it:

```bash
curl -H "X-Arango-Session: $TOKEN" "http://localhost:8000/schema/introspect?include_owl=true" > schema.json
arango-sparql-py translate query.rq --mapping-file schema.json
```

- This needs the `cli` and `service` extras. No database is contacted.
- Save the schema again after adding an index.
- `schema.json` names your collections, fields and views, so treat it as internal.
- `fn:nearText` still sends its text to the embedding provider, with the same
  `EMBEDDING_*` settings as the service.
- `--ontology` takes your own ontology, and `--tenant` one tenant's name.
