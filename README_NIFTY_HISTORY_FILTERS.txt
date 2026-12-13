FINANDATA — CUSTOM THRESHOLD FILTERS FOR GAP, RETURN AND INTRADAY MOVEMENT

Replace:
  web_ui.py
  static/index.html
  static/customer.html

All three metrics now support independent custom comparisons:
- Opening gap %
- Daily return %
- Intraday movement %

Each supports:
  Any
  Greater than (>)
  Greater than or equal (>=)
  Less than (<)
  Less than or equal (<=)
  Between two thresholds (inclusive)

Examples:
  Opening gap > 0.50%
  Opening gap < -0.50%
  Daily return > 1.00%
  Daily return < -1.00%
  Daily return between -0.50% and +0.50%
  Intraday movement > 2.00%
  Intraday movement between 1.00% and 2.50%

The existing categories remain available:
- Opening gap: All sessions / Gap up / Gap down / Near flat (±0.10%)
- Daily return: All returns / Positive / Negative / Near flat (±0.10%)

Category and numeric conditions are combined (AND). If you select a category,
choose thresholds that fit that category. Reset restores all conditions to Any.
