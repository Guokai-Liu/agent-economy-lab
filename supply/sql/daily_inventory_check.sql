-- 日库存核对（V2.0 导入流水；金额单位为整数分，数量单位件）。
-- 口径：期初 + 入库 + 调整 - 销售 - 到期报废 - 末日清理 = 期末。
-- 次日期初应等于上日期末；reconciles_next 为 1 表示衔接成功，最后一天为 NULL（不适用）。
WITH flow AS (
    SELECT
        sku,
        day,
        SUM(CASE WHEN move_type = 'opening' THEN quantity ELSE 0 END) AS opening_qty,
        SUM(CASE WHEN move_type = 'receipt' THEN quantity ELSE 0 END) AS receipt_qty,
        SUM(CASE WHEN move_type = 'sale' THEN -quantity ELSE 0 END) AS sold_qty,
        SUM(CASE WHEN move_type = 'expiry' THEN -quantity ELSE 0 END) AS expired_qty,
        SUM(CASE WHEN move_type = 'terminal' THEN -quantity ELSE 0 END) AS terminal_qty,
        SUM(CASE WHEN move_type = 'adjustment' THEN quantity ELSE 0 END) AS adjustment_qty
    FROM inventory_moves
    GROUP BY sku, day
),
calc AS (
    SELECT *,
           opening_qty + receipt_qty + adjustment_qty - sold_qty - expired_qty - terminal_qty
               AS closing_qty
    FROM flow
)
SELECT
    day, sku, opening_qty, receipt_qty, sold_qty, expired_qty, terminal_qty,
    adjustment_qty, closing_qty,
    LEAD(opening_qty) OVER (PARTITION BY sku ORDER BY day) AS next_opening_qty,
    CASE
        WHEN LEAD(opening_qty) OVER (PARTITION BY sku ORDER BY day) IS NULL THEN NULL
        WHEN LEAD(opening_qty) OVER (PARTITION BY sku ORDER BY day) = closing_qty THEN 1
        ELSE 0
    END AS reconciles_next,
    CASE WHEN closing_qty < 0 THEN 0 ELSE 1 END AS nonnegative
FROM calc
ORDER BY day, sku;
