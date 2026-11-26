// title: Share of women among biologists, by birth century
// question: How has representation of women in the Wikidata biologist set changed?
MATCH (p:Person {is_biologist: true, in_seed: true})
WHERE p.birth_year IS NOT NULL AND p.gender IS NOT NULL AND p.birth_year >= 1600
WITH (p.birth_year / 100) + 1 AS century,
     count(*) AS people,
     sum(CASE WHEN p.gender = 'female' THEN 1 ELSE 0 END) AS women
RETURN century, people, women, round(100.0 * women / people, 1) AS pct_women
ORDER BY century
