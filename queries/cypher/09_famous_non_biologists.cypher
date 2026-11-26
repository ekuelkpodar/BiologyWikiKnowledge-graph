// title: Most-famous people in the source list who are not biologists
// question: Which entries in the 'biologist' list did the classifier reject, ranked by Wikipedia sitelinks?
MATCH (p:Person {in_seed: true})
WHERE p.biologist_category IN ['non_biologist', 'fictional', 'other_scientist']
RETURN p.name AS name, p.description AS description, p.biologist_category AS category,
       p.is_biologist_confidence AS confidence, p.sitelinks AS sitelinks
ORDER BY p.sitelinks DESC LIMIT 10
