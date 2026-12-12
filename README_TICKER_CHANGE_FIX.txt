Finandata customer ticker change fix

Files in this package:
- web_ui.py: updated backend file. Replace the deployed web_ui.py with this file.
- static/customer.html: unchanged customer dashboard HTML included for completeness.

Root cause:
The index_ticker() function normalises Upstox quotes into `change` and `change_pct`,
while /api/customer/ticker was only forwarding `net_change` and `percent_change`.
The customer API therefore discarded the change fields.

Fix:
/api/customer/ticker now maps:
- change -> net_change
- change_pct -> percent_change
It also preserves previous_close when available and keeps the existing safe-field allowlist.

Validation:
- Python syntax compilation passed with `python -m py_compile web_ui.py`.
- No broker, authentication, order execution, or trading logic was changed.

Deployment:
1. Back up the current web_ui.py.
2. Replace web_ui.py with the supplied web_ui.py.
3. Keep static/customer.html unchanged (included as the current matching dashboard).
4. Commit and deploy on Render.
5. After deployment, check /api/customer/ticker while logged in as a customer.
   Each quote should include net_change and percent_change when Upstox supplies
   net_change or an OHLC close from which the backend can calculate it.

Note: If Upstox itself does not return net_change or a usable OHLC close,
the API will correctly leave the change unavailable rather than fabricate it.
