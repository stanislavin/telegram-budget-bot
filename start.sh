#!/bin/sh
set -e
# Tailnet access removed (Dec 2026): the bot reaches the Mac's models through the
# public sprintbox proxy (llm.stanislavin.online) with a Bearer key instead —
# set LOCAL_LLM_URL / LOCAL_LLM_MODEL / LOCAL_LLM_API_KEY in the Koyeb env.
exec python bot.py
