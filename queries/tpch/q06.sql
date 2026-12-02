-- TPC-H Q6: forecasting revenue change
-- Revenue gained if small discounts on low-quantity items had been dropped in 1994. Single-table
-- filter and sum, no joins.
SELECT sum(l_extendedprice * l_discount) AS revenue
FROM lineitem
WHERE l_shipdate >= date '1994-01-01'
  AND l_shipdate < date '1994-01-01' + interval '1' year
  AND l_discount BETWEEN 0.05 AND 0.07
  AND l_quantity < 24
