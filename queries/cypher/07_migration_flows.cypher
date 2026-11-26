// title: Cross-border migration: country of birth -> country of death
// question: Where did biologists who died abroad come from and go to?
MATCH (p:Person {is_biologist: true})-[:BORN_IN]->(:Place)-[:LOCATED_IN]->(c1:Country),
      (p)-[:DIED_IN]->(:Place)-[:LOCATED_IN]->(c2:Country)
WHERE c1 <> c2
RETURN c1.name AS born_in, c2.name AS died_in, count(DISTINCT p) AS people
ORDER BY people DESC LIMIT 10
