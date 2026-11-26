// title: Nobel laureates who advised or taught other Nobel laureates
// question: Which Nobel laureates (Physiology/Medicine or Chemistry) mentored a future laureate?
MATCH (a:Person)
WHERE EXISTS { (a)-[:RECEIVED]->(n:Award) WHERE n.qid IN ['Q80061', 'Q44585'] }
MATCH path = (a)-[:ADVISED|INFLUENCED*1..3]->(b:Person)
WHERE a <> b AND EXISTS { (b)-[:RECEIVED]->(n:Award) WHERE n.qid IN ['Q80061', 'Q44585'] }
WITH a, b, min(length(path)) AS hops
RETURN a.name AS mentor, b.name AS laureate, hops
ORDER BY hops, mentor, laureate LIMIT 25
