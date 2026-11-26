// title: Universities that educated the most Nobel laureates in this graph
// question: Where did Nobel Prize in Physiology or Medicine winners study?
MATCH (p:Person)-[:RECEIVED]->(:Award {qid: 'Q80061'})
MATCH (p)-[:EDUCATED_AT]->(i:Institution)
RETURN i.name AS institution, count(DISTINCT p) AS laureates,
       collect(DISTINCT p.name)[..5] AS examples
ORDER BY laureates DESC LIMIT 10
