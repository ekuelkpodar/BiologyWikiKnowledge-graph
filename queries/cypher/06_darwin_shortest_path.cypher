// title: Shortest mentorship/influence chain from Darwin to Watson
// question: How many advising, teaching or influence hops separate Charles Darwin from James Watson?
MATCH (a:Person {qid: 'Q1035'}), (b:Person {qid: 'Q83333'})
MATCH path = shortestPath((a)-[:ADVISED|STUDENT_OF|INFLUENCED*..12]-(b))
RETURN length(path) AS hops,
       [n IN nodes(path) | n.name] AS chain,
       [r IN relationships(path) | type(r)] AS relations
