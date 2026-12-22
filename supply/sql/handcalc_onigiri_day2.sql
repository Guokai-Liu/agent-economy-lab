-- 独立手算示例：饭团（onigiri）第 2 天。
-- 预期：opening=0, receipt=15, sold=12, expired=3, terminal=0, closing=0。
WITH moves AS (
    SELECT move_type, quantity
    FROM inventory_moves
    WHERE sku = 'onigiri' AND day = 2
)
SELECT
    COALESCE(SUM(CASE WHEN move_type = 'opening' THEN quantity END), 0) AS opening_qty,
    COALESCE(SUM(CASE WHEN move_type = 'receipt' THEN quantity END), 0) AS receipt_qty,
    COALESCE(SUM(CASE WHEN move_type = 'sale' THEN -quantity END), 0) AS sold_qty,
    COALESCE(SUM(CASE WHEN move_type = 'expiry' THEN -quantity END), 0) AS expired_qty,
    COALESCE(SUM(CASE WHEN move_type = 'terminal' THEN -quantity END), 0) AS terminal_qty,
    COALESCE(SUM(quantity), 0) AS closing_qty
FROM moves;
