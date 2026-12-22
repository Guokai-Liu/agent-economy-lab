-- 商品指标汇总：先聚合 sales，再连接 catalog，避免多表直接连接造成销量重复。
SELECT
    c.sku,
    c.name_zh,
    COALESCE(s.units_sold, 0) AS units_sold,
    COALESCE(s.revenue_cents, 0) AS revenue_cents,
    COALESCE(s.units_sold, 0) * c.unit_cost_cents AS cogs_cents,
    COALESCE(s.revenue_cents, 0) - COALESCE(s.units_sold, 0) * c.unit_cost_cents
        AS gross_margin_cents,
    CASE
        WHEN COALESCE(s.revenue_cents, 0) = 0 THEN NULL
        ELSE ROUND(
            (COALESCE(s.revenue_cents, 0) - COALESCE(s.units_sold, 0) * c.unit_cost_cents)
            * 1.0 / COALESCE(s.revenue_cents, 0), 4)
    END AS gross_margin_rate,
    COALESCE(s.sales_days, 0) AS sales_days
FROM catalog AS c
LEFT JOIN (
    SELECT sku, SUM(units_sold) AS units_sold, SUM(revenue_cents) AS revenue_cents,
           COUNT(DISTINCT day) AS sales_days
    FROM sales
    GROUP BY sku
) AS s ON s.sku = c.sku
ORDER BY c.sku;
