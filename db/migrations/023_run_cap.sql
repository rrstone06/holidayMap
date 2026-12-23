-- Brant, Dec 22, 2026: runs stopped after 25 to 30 pages. claude_monthly_usd_cap still limits the total.
UPDATE settings SET value = '1000000' WHERE key = 'claude_run_token_cap';
