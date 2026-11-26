// title: Largest doctoral "academic families"
// question: Whose doctoral-advising tree has the most descendants (any depth)?
MATCH (root:Person)-[:ADVISED*1..]->(d:Person)
WITH root, count(DISTINCT d) AS descendants
ORDER BY descendants DESC LIMIT 10
RETURN root.name AS advisor, root.birth_display AS born, descendants
