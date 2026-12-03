# Secure runtime commands

The agent image and every host-side helper use the checked-in `uv.lock`.
OpenShell itself must be installed as NVIDIA's native CLI (the similarly named
PyPI package is only its Python SDK), and an OpenShell gateway must be running.

```bash
cd 3_orchestrating_deep_research
cp .env.example .env
uv sync --frozen

# Import the two endpointless credential profiles and create/update providers.
uv run python openshell/run.py setup

# Build the locked image, create the sandbox, run the agent, and download runs/.
uv run python openshell/run.py run \
  "Compare Linear against Jira and Asana"
```

The run command prints the generated sandbox name. It stays available so the
effective composed policy and its decisions can be examined:

```bash
uv run python openshell/run.py inspect <sandbox-name>
uv run python openshell/run.py demo <sandbox-name>
uv run python openshell/run.py delete <sandbox-name>
```

Use `run --delete` when policy inspection is not needed. Run artifacts are
downloaded before deletion.

The denial demo checks three independent controls: an unlisted host (Reddit),
an allowed host reached by the wrong executable, and an allowed host/executable
pair using an unapproved HTTP method. The real agent can only call Nebius
`POST /v1/chat/completions` and Tavily `POST /search`. Tavily is also told to
exclude X/Twitter and Reddit from returned search results.
