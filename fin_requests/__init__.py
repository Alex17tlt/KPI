"""Standalone Financial Requests bot service (Telegram + Slack + Google Sheets).

Designed to run independently alongside the KPI tracker today and merge cleanly
into `app/` later: all tables are prefixed with `fin_`, domain logic has zero
SDK dependencies, and configuration is isolated behind `FIN_*` env vars.
"""
