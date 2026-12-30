// Sample queries the service writes from the connected database's schema
// (GET /sample-queries, PRD §10.7), and the query the editor opens with.

export interface SampleQuery {
  id: string;
  description: string;
  category: string;
  sparql: string;
}

// What the editor holds until a database's own first sample is known. A comment:
// every query needs a class the database has, so no fixed one would run.
export const NO_STARTER = "# Connect to a database, and a query for its data appears here.\n";

// The fixed query the editor opened with before the samples came from the
// schema. A browser may still have it saved, and it runs nowhere.
const OLD_STARTER = `PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX ex:   <http://example.org/>

SELECT ?person ?name
WHERE {
  ?person a ex:Person ;
          ex:name ?name .
}
LIMIT 100
`;

/** Whether the editor holds nothing of the user's: it may be replaced. */
export function isStarter(sparql: string, starter: string): boolean {
  return !sparql.trim() || [NO_STARTER, OLD_STARTER, starter].includes(sparql);
}
