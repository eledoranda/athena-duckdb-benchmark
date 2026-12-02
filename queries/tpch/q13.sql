-- TPC-H Q13: customer distribution
-- How many customers have 0, 1, 2 ... orders, ignoring orders whose comment mentions special
-- requests. LEFT OUTER JOIN, then a second aggregation.
SELECT c_count, count(*) AS custdist
FROM (
  SELECT c_custkey, count(o_orderkey) AS c_count
  FROM customer LEFT OUTER JOIN orders
    ON c_custkey = o_custkey AND o_comment NOT LIKE '%special%requests%'
  GROUP BY c_custkey
) AS c_orders
GROUP BY c_count
ORDER BY custdist DESC, c_count DESC
