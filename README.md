# Smart Home AIoT Agent Prototype

**Qingjian · 晴间 / 小方** — a local smart-home agent prototype that turns Chinese-language requests into validated, observable actions in a simulated home.

[中文介绍](README.zh-CN.md) · [Whole-home guide](wholehome/README.md) · [Laundry guide](docs/laundry-guide.zh-CN.md)

This personal portfolio project explores the complete path from user intent to tool execution: retrieve relevant device knowledge, select structured actions, validate their scope, execute through MCP, and report the resulting device state. The repository includes the latest whole-home simulator and the earlier Qingjian balcony/laundry assistant.

> **Prototype scope:** home devices and sensor readings are simulated. This repository does not connect to physical appliances or Tencent Cloud. Included residence data is synthetic; personal conversations, voiceprints, photos, videos, and local databases are excluded.

## What it demonstrates

| Area | Implementation |
| --- | --- |
| Agent orchestration | A LangGraph state graph: observe → retrieve → decide → execute → decide, with bounded model calls and explicit failure handling. |
| Tool integration | A real MCP stdio client/server connection, including initialization, tool discovery, structured calls, and errors. |
| Retrieval | Local Markdown knowledge split into passages and searched using Chinese tokens and character bigrams, with source/version references. |
| Reliable execution | Tool allowlists, argument and room-scope validation, command IDs, duplicate detection, atomic simulator writes, and correlated state readback. |
| Automation | Persistent named modes; delayed, scheduled, daily, and AND-condition tasks; deterministic execution without another model call. |
| Member context | Separate preferences, locations, history, modes, and tasks per member, with shared household devices. |
| Voice interaction | Optional macOS Swift/Apple Speech input, wake-word and location gating, state-based spoken feedback, and interruption handling. |
| Speaker recognition | Optional local SpeechBrain ECAPA-TDNN enrollment and verification in an isolated environment, with consent and ambiguous/unknown-speaker rejection. |
| Laundry planning | Weather-based planning, confirmed preferences, execution feedback and replanning, plus image/video-assisted balcony analysis and a schematic 3D view. |

The simulator includes four rooms and an independent desk lamp, with climate, humidity, ventilation, fan, and lighting controls. Simulated environmental trends make command outcomes visible.

## Architecture

```mermaid
flowchart TD
    A[Chinese text / macOS voice] --> B[Wake word, member and location gates]
    B --> C[LangGraph orchestration]
    K[Local Markdown knowledge] --> C
    C <--> D[Codex CLI adapter / labeled rule mode]
    C <--> E[MCP stdio tools]
    E --> F[Validation and SQLite home simulator]
    F --> G[Command receipts and current state]
    G --> C
    G --> H[Web interface / spoken feedback]
    T[Persistent deterministic scheduler] --> F
```

The model adapter requests schema-constrained JSON from Codex CLI. The application validates and dispatches the selected tools, then returns tool results to the next decision. This is application-level structured tool calling; it does not use native OpenAI API `tools/tool_calls`. Retrieval is lexical and does not require a vector database.

## Run the whole-home demo

Use Python 3.13 and run commands from the repository root. The optional voice components require macOS and Xcode Command Line Tools.

```sh
python3.13 -m venv .venv-home
.venv-home/bin/python -m pip install -r wholehome/requirements.lock
.venv-home/bin/python -m wholehome.server
```

Open **http://127.0.0.1:8877**. For an initial text-only walkthrough, select **离线规则演示** in the model selector. That mode uses deterministic rules and makes no model calls. Keep the server local.

For LLM interaction, install Codex CLI separately and sign in with your own supported ChatGPT account. The adapter uses your existing account allowance and requires network access; no credentials are included in this repository. Availability depends on the local CLI and account.

Optional macOS voice helper:

```sh
.venv-home/bin/python wholehome/build_voice.py
```

Approve microphone and speech-recognition permissions when requested by macOS, then explicitly start command listening in the interface. Apple speech recognition may use online services. Speaker recognition is optional; see the [whole-home guide](wholehome/README.md) for its separate environment and model setup.

## Suggested walkthrough

1. Choose the humid/hot scenario and enter **“小方，我在客厅，我觉得有点闷热”**. Inspect the agent trace, tool receipts, and device state. Advance the simulator by five minutes to observe environmental trends.
2. Enter **“小方，书桌太暗了”**. Inspect the independent desk-lamp change and the room/region scope checks.
3. Enter **“小方，10秒后关闭客厅灯光”**. Inspect the persisted task and its single execution. Named modes and condition-based tasks extend the same execution path.

Use Codex mode when demonstrating flexible language understanding. Rule mode supports a limited set of expressions and is labeled separately. Voice testing requires actual microphone input; text tests do not establish speech accuracy.

## Run the laundry assistant

The original Qingjian assistant uses Python 3.9+ and the standard library for its basic planning interface:

```sh
python3 run.py
```

Open **http://127.0.0.1:8765**. Use a demo-weather scenario for a reproducible walkthrough. Live-weather requests use Open-Meteo and require network access. Balcony image/video analysis requires the model adapter; video frame extraction uses a macOS helper. The 3D view is a schematic representation of validated observations, not a measured reconstruction.

## Tests

The prepared portfolio snapshot passed **181 automated tests**: 78 whole-home tests and 103 laundry tests, using Python 3.13.14. This records the local test run for this snapshot, not a CI status or a real-world accuracy benchmark.

```sh
.venv-home/bin/python -m unittest discover -s wholehome/tests -v
.venv-home/bin/python -m unittest discover -s tests -v
```

The suites cover the MCP subprocess path, simulator consistency, automation, member isolation, voice-enrollment controls, planner behavior, feedback, and image-evidence validation. Model responses, weather, and speaker inference are mocked where appropriate; these tests do not measure real-world LLM, microphone, or speaker-recognition accuracy.

## Repository map

```text
wholehome/             LangGraph agent, MCP tools, simulator, automation, voice, web UI
wholehome/knowledge/   Source-aware local knowledge passages
wholehome/tests/       Whole-home integration and unit tests
laundry/               Planning agent, weather, persistence, feedback, spatial analysis
web/                   Laundry interface and balcony schematic
desktop/               macOS desktop wrapper and media helpers
tests/                 Laundry, spatial, persistence and launcher tests
data/home.json         Synthetic residence and schedule example
docs/                  Chinese implementation and version notes
run.py                 Laundry entry point
```

Runtime data is created locally under `runtime/`, which is ignored by Git. The optional speaker setup downloads dependencies/model weights into ignored local directories. Earlier version documents describe historical behavior; use the current module guides for setup.

## Current limits and next steps

- Physical IoT transport, cloud device identity, device models, and real command acknowledgements remain future integration work.
- Environmental and drying models are illustrative and have not been calibrated against physical measurements.
- The prototype has no implicit habit learning, multi-person preference negotiation, automatic room localization, or simultaneous-speaker recognition.
- Scheduled automation requires the local service to remain running and the computer awake. The laundry assistant has no background notification service.
- Speaker matching is an experimental convenience feature, not an authentication system for locks or other sensitive actions. No real-world recognition accuracy is claimed.

Potential extensions include a real-device transport adapter, measured device/environment evaluation, and a documented end-to-end voice benchmark. These are planned directions, not completed features.
