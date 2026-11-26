// title: Age at receiving major biology awards
// question: How old were laureates when they received the most prestigious prizes?
MATCH (p:Person)-[r:RECEIVED]->(a:Award)
WHERE a.qid IN ['Q80061', 'Q44585', 'Q1031994', 'Q737051'] AND r.year IS NOT NULL
  AND p.birth_year IS NOT NULL AND p.birth_precision IN ['day', 'month', 'year']
WITH a, r.year - p.birth_year AS age
RETURN a.name AS award, count(*) AS laureates, min(age) AS youngest,
       round(avg(age), 1) AS mean_age, percentileDisc(age, 0.5) AS median_age, max(age) AS oldest
ORDER BY laureates DESC
