-- 采购未交及逾期明细（截至 :as_of_day 这一天）。
-- 先按订单行汇总收货，再连接订单行，避免多次收货导致主表金额/数量被重复计算。
WITH receipt_by_line AS (
    SELECT order_id, line_no, SUM(received_qty) AS received_qty,
           MAX(received_day) AS last_received_day
    FROM receipt_batches
    GROUP BY order_id, line_no
)
SELECT
    l.order_id, l.line_no, l.sku, c.name_zh, o.supplier, o.order_day,
    l.expected_day,
    l.ordered_qty, l.unit_cost_cents,
    COALESCE(r.received_qty, 0) AS received_qty,
    l.ordered_qty - COALESCE(r.received_qty, 0) AS open_qty,
    r.last_received_day,
    CASE
        WHEN COALESCE(r.received_qty, 0) >= l.ordered_qty THEN '已收齐'
        WHEN :as_of_day > l.expected_day THEN '逾期未交'
        WHEN :as_of_day = l.expected_day THEN '到期日未齐'
        ELSE '未到期'
    END AS status
FROM purchase_order_lines AS l
JOIN purchase_orders AS o ON o.order_id = l.order_id
JOIN catalog AS c ON c.sku = l.sku
LEFT JOIN receipt_by_line AS r
       ON r.order_id = l.order_id AND r.line_no = l.line_no
ORDER BY
    CASE
        WHEN COALESCE(r.received_qty, 0) >= l.ordered_qty THEN 3
        WHEN :as_of_day > l.expected_day THEN 0
        WHEN :as_of_day = l.expected_day THEN 1
        ELSE 2
    END,
    l.expected_day, l.order_id, l.line_no;
