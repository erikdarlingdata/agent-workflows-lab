# Engines

Each engine folder here connects the components to one workflow engine. The wiring calls the components and passes their output from one step to the next. The wiring holds no logic of its own, so each component works the same way in every engine.

n8n is wired here (`engines/n8n/`), self-hosted in Docker. Two other contributors wire the same morning check in Windmill (`engines/windmill/`) and LangGraph (`engines/langgraph/`), one engine each, and each runs it separately. Each of those two folders comes with its own pull request. Issue 213 says who owns what and how the three compare notes. Every engine calls the shared components and the step runner as they are, and its wiring holds no logic. Logic that an engine needs goes into a component, so every engine gets it.

The other folders are not engines. `step-runner` runs the steps that every engine calls. `morning-check` holds the steps of the morning check. `sql-agent` holds the missed-run alarm job, which runs outside every engine. `lite-replay` is a recorded Lite for an engine that cannot reach Lite, with recorded answers of the two model steps, so a seat with no model sign-in can run the same night.

Check each workflow export for keys and tokens before you commit it.
