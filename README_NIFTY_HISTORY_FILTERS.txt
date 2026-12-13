FINANDATA — NIFTY 10Y HISTORY CUSTOM INTRADAY MOVEMENT FILTER

Replace:
  web_ui.py
  static/index.html
  static/customer.html

The Opening gap and Daily return filters retain:
  All / Gap up / Gap down / Near flat (±0.10%)
  All / Positive / Negative / Near flat (±0.10%)

Intraday movement now supports a configurable comparison:
  Any movement
  Greater than (>) a custom percentage
  Greater than or equal (≥) a custom percentage
  Less than (<) a custom percentage
  Less than or equal (≤) a custom percentage
  Between two custom percentages

Examples:
  Greater than 2.00% -> only sessions with intraday movement > 2%
  Less than 2.00% -> only sessions with intraday movement < 2%
  Between 1.00% and 2.50% -> sessions within that range, inclusive

The custom threshold inputs accept 0.05% increments. Filters are applied in
both Admin Terminal and Customer Workspace. CSV download exports matching rows.

Deploy all three files together, commit and redeploy Render. Hard-refresh after
deployment (Cmd+Shift+R on Mac / Ctrl+Shift+R on Windows).
