// title: Top employers of verified biologists, by century the job started
// question: Which institutions hired biologists, and how has that shifted over time?
MATCH (p:Person {is_biologist: true})-[e:EMPLOYED_BY]->(i:Institution)
WHERE e.start_year >= 1500  // drops a few malformed qualifier years
WITH (e.start_year / 100) + 1 AS century, i, count(DISTINCT p) AS people
ORDER BY century, people DESC
WITH century, collect({institution: i.name, people: people})[..3] AS top3
RETURN century, top3 ORDER BY century
