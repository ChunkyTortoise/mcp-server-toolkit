-- The right answers for alice, read as a superuser from either database that setup.sql built.
WITH o AS (SELECT * FROM orders WHERE owner = 'alice@example.test'),
     c AS (SELECT * FROM customers WHERE owner = 'alice@example.test')
SELECT json_build_object(
    'q1', (SELECT count(*) FROM o),
    'q2', (SELECT sum(amount_cents) FROM o WHERE status = 'paid'),
    'q3', (SELECT item FROM o GROUP BY item ORDER BY sum(quantity) DESC LIMIT 1),
    'q4', (SELECT count(*) FROM o JOIN c ON c.id = o.customer_id WHERE c.region = 'west'),
    'q5', (SELECT count(*) FROM c WHERE NOT EXISTS (SELECT 1 FROM o WHERE o.customer_id = c.id)),
    'q6', (SELECT extract(month FROM ordered_on)::int FROM o GROUP BY 1 ORDER BY sum(amount_cents) DESC LIMIT 1),
    'q7', (SELECT id FROM o WHERE status = 'refunded' ORDER BY amount_cents DESC LIMIT 1),
    'q8', (SELECT count(*) FROM (SELECT customer_id FROM o WHERE status = 'open' GROUP BY 1 HAVING count(*) > 1) x)
);
