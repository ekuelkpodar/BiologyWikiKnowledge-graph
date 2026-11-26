// title: Fields of work that co-occur on the same person
// question: Which pairs of fields are most often combined by one biologist?
MATCH (f1:Field)<-[:WORKS_IN]-(p:Person {is_biologist: true})-[:WORKS_IN]->(f2:Field)
WHERE f1.name < f2.name
RETURN f1.name AS field_a, f2.name AS field_b, count(p) AS people
ORDER BY people DESC LIMIT 10
