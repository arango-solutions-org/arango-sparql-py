# Field service fixture

A small company that services equipment at customer sites: 12 sites, 8
customers, 40 tickets and 5 notes. It is the shared test data of the search
extensions (PRD §6.9): text, geospatial and vector search.

| File | Holds |
| --- | --- |
| `data.json` | Every record, once. Both ArangoDB layouts and the RDF are derived from it, so they cannot disagree |
| `questions.yml` | The questions the data exists to answer, each with its SPARQL and its answer, stated by hand |

`tests/helpers/field_service.py` loads them. `tests/test_field_service.py`
checks the answers without a database, and
`tests/integration/test_field_service_live.py` on ArangoDB.

## The traps

Change a record only after checking which trap it sets.

| Record | Trap |
| --- | --- |
| `north-in`, `north-out` | 4.9 km and 5.1 km from the depot at (13.40, 52.50) |
| `yard` | Stored as a polygon that contains the depot. ArangoDB would give the distance to its centroid; it has no distance |
| `canal` | Stored as a line, inside the district. It has no distance either, but it is within the district |
| `boundary` | Exactly on the district's western edge, where ArangoDB and OGC disagree |
| `fiji-west`, `fiji-east` | 4 km apart, on either side of the antimeridian |
| `swapped` | Latitude and longitude the wrong way round, so it is in the Gulf of Aden |
| `unsurveyed`, `unplaced` | `location` is null; `location` is missing |
| `t04`, `t05` | "delivered" and "deliver" do not have the stem of "delivery" |
| `t03`, `t35` | "Deliveries" and "DELIVERY!!!" do |
| `t16`, `t17`, `t19` | Frustrated, without using the word |
| `t20` | "The customer is delighted": most of the words of "the customer is frustrated" and none of the meaning |
| `t31`, `t32` | "café" and "Cafe" |
| `t36`, `t37`, `t38`, `t39` | The body is `?`, empty, missing, null. None has an embedding |
| `n1`–`n5` | Notes match the ticket questions better than any ticket, in the same attribute, view and (in the labelled layout) collection. They must never be in a ticket answer |

## The embeddings

Eight numbers per record, one per topic (`topics` in `data.json`), chosen by
hand so that the nearest neighbours can be read off. No model made them and no
test needs one: `query_embeddings` holds the vector of each search text.
