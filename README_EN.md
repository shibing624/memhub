<p align="center">
  <a href="https://github.com/shibing624/memhub">
    <img src="https://raw.githubusercontent.com/shibing624/memhub/main/docs/public/logo.png" height="130" alt="memhub Logo" />
  </a>
</p>

<h1 align="center">memhub</h1>

<p align="center">
  <b>Local-first Personal Memory Hub &amp; Python Memory SDK across 18 AI Tools</b><br />
  Give Claude Code, Codex, Cursor, Agentica, OpenClaw, and 13 more tools one shared long-term memory that <b>evolves versions, distills coding fixes, and syncs via Git</b>.<br />
  <sub>100% Open-Source &amp; Local-First · Zero Account or Telemetry · +13.4% Online Satisfactory Replies &amp; −79.8% Stale Answers · #1 on Ad-MemBench, LoCoMo, LongMemEval-S &amp; PersonaMem-v2</sub>
</p>

<p align="center">
  <a href="https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf"><img src="https://img.shields.io/badge/Paper-PDF%20(arXiv%20pending)-b31b1b.svg" alt="Technical Paper PDF" /></a>
  <a href="https://badge.fury.io/py/memhub"><img src="https://badge.fury.io/py/memhub.svg" alt="PyPI version" /></a>
  <a href="https://github.com/shibing624/memhub/stargazers"><img src="https://img.shields.io/github/stars/shibing624/memhub?style=flat&color=yellow" alt="GitHub stars" /></a>
  <a href="https://github.com/shibing624/memhub/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License Apache 2.0" /></a>
  <a href="https://github.com/shibing624/memhub/blob/main/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-green.svg" alt="Python 3.11+" /></a>
  <a href="https://github.com/shibing624/memhub/issues"><img src="https://img.shields.io/github/issues/shibing624/memhub.svg" alt="GitHub issues" /></a>
  <a href="#community--support"><img src="https://img.shields.io/badge/wechat-group-green.svg?logo=wechat" alt="Wechat Group" /></a>
</p>

<p align="center">
  <a href="https://github.com/shibing624/memhub/blob/main/README.md">简体中文</a> | English | <a href="https://shibing624.github.io/memhub">Documentation</a> | <a href="https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf">Paper PDF</a>
</p>

<p align="center">
  <a href="#why-memhub">Why memhub</a> •
  <a href="#quickstart">Quickstart</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#for-developers">Python SDK / MCP</a>
</p>

https://github.com/user-attachments/assets/1fba5e03-219d-414e-8c96-8e63a11200fd

---

## Why memhub

Project rules set in Cursor don't carry over to Claude Code or Codex. When your architecture or preferences change, append-only activity plugins keep feeding both outdated and current claims into the prompt. And hard-won bug fixes get buried inside raw terminal logs instead of becoming reusable knowledge.

`memhub` is not a tool-call activity logger — it maintains **one local, version-evolving memory** shared across your coding agents and applications:

| Dimension | `memhub` | `claude-mem` | `mem0` |
|---|---|---|---|
| **Memory model** | **Versioned memory**: new facts supersede stale claims with history preserved | Append-only tool observations; old and new claims accumulate | Generic chat CRUD without version chains or validity windows |
| **Coding awareness** | **Distills reusable bug fixes + live project rules** with file/branch drift checks | Logs file reads, edits, and session summaries | Plain-text snippets unaware of coding traces or branches |
| **Cold start & sync** | **`memhub scan` imports past chats across 18 tools**; serverless Git / cloud-folder sync | Captures sessions after install; cloud sync tied to official account | Custom ingestion scripts; sync requires hosted cloud or server |
| **Privacy & prod/bench evals** | **100% local-first, no account or telemetry**; **−79.8%** stale replies online, **38 ms** median read; #1 across 4 offline suites | Installer prompts cloud trial & opt-out telemetry; no public memory eval | LoCoMo 69.61 (vs **80.84**), Ad-MemBench 79.26 (vs **93.70**) |

### Highlights

- **Shared across 18 AI tools, useful on Day 1**: Connects Claude Code, Codex, Cursor, Agentica, OpenClaw, and more to one local store. Incrementally imports existing local transcripts so past work isn't lost.
- **Automatic state evolution**: When preferences or technical decisions change, our closed-set write-adjudication model `MEMJEV` (with event-time guard) retires outdated statements, links version history, and pairs current facts with dated raw excerpts (see [Paper PDF](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf) & [Architecture](https://github.com/shibing624/memhub/blob/main/docs/architecture.md)).
- **Purpose-built for coding**: Distills debugging sessions into *symptom → root cause & fix → touched files* while stripping noisy command output and automated background callbacks. Project-wide rules stay pinned, and renamed/deleted files trigger drift warnings.
- **Sub-100ms production reads & full ownership**: Production synchronous reads take **38 ms** median (**92 ms** P95, **165 ms** P99), 5k+ fact lexical recall takes **~0.17s**, and prefix caching achieves an **88.9%** hit rate. Includes `memhub ui` browser management, `<private>...</private>` redaction tags, and secret scrubbing.

---

## Quickstart

### 1. Connect your local AI tools

```bash
pip install "memhub[all]"

# 1. Start the background local Core (auto-starts at login, binds 127.0.0.1 only)
memhub install-service

# 2. Auto-detect and connect AI tools installed on this machine
memhub install-host
# Or target one tool: memhub install-host claude-code / codex / cursor / agentica / ...

# 3. (Optional) Import existing local session history
memhub scan --source all

# 4. Search from CLI or manage memories visually in your browser
memhub recall "what technical decisions did we make"
memhub ui                          # Opens http://127.0.0.1:8765/ui
```

<p align="center">
  <img src="https://raw.githubusercontent.com/shibing624/memhub/main/docs/public/ui-mem.png" width="840" alt="memhub ui browser dashboard" />
</p>

Once connected, `memhub` runs invisibly: completed turns are distilled asynchronously in the background, and relevant project conventions, user preferences, and verified fixes are injected before each prompt (agents can also query/update via MCP).

<details>
<summary>Supported 18 AI tools &amp; integration matrix</summary>

| Host Tools | Prompt Recall | Auto Capture | MCP Tools | History Import (`scan`) |
|---|:---:|:---:|:---:|:---:|
| **Claude Code** / **Codex** / **Cursor** / **Agentica** | ✅ | ✅ | ✅ | ✅ |
| **OpenCode** / **CodeBuddy** / **WorkBuddy** / **Kimi Code** | ✅ | ✅ | ✅ | ✅ |
| **ZCode** / **Qoder** / **GitHub Copilot** / **AWS Kiro** | ✅ | ✅ | ✅ | ✅ |
| **Trae** | ✅ | ✅ | ✅ | — |
| **Kimi CLI** | MCP + Skill | ✅ | ✅ | ✅ |
| **DeepSeek Harness** | MCP + Skill | `scan`, or `hub_capture_dsh` | ✅ | ✅ |
| **Hermes** / **Cline** / **Pi** | MCP + Skill | `scan` | ✅ | ✅ |
| **OpenClaw** | Skill + CLI | `scan` | — | ✅ |

</details>

### 2. Sync across machines (zero server, zero re-embedding)

Every machine keeps a full local index for offline recall; devices exchange compressed change logs with zero LLM or embedding calls on the receiving machine:

```bash
memhub connect git git@github.com:you/my-memory.git                          # Recommended: private Git repo
memhub connect dir "~/Library/Mobile Documents/com~apple~CloudDocs/memhub"   # Or: iCloud / Dropbox / Syncthing folder
memhub connect ssh user@your-server                                          # Or: your own SSH server
```

See [Cross-Tool Memory Hub](https://github.com/shibing624/memhub/blob/main/docs/memhub.md) and [Multi-Device Sync](https://github.com/shibing624/memhub/blob/main/docs/memhub-server.md).

---

## Benchmarks

> Full experimental protocols, clustered confidence intervals, ablations, and historical runs are in [docs/benchmarks.md](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) and our paper [*Remembering What Still Holds* (PDF)](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf) (submitted to arXiv; preprint link pending).

### 1. Two-Week Online A/B Test in Production (Tencent Advertising Support)

Tested on 10% of production accounts matched 1:1 against a random 10% baseline sample (returning accounts: 1,240 baseline accounts / 4,620 sessions vs. 1,218 treatment accounts / 4,540 sessions; both arms share the same agent, non-thinking **Qwen3.8-27B** reader, and business tools, differing only in versioned vs. append-only memory):

| Metric | Baseline (Append-only) | **memhub (Versioned)** | Absolute Δ | Relative Δ |
|---|:---:|:---:|:---:|:---:|
| **Satisfactory reply ↑** | 64.2% | **72.8%** | +8.6 pp | **+13.4%** |
| **Outdated fact used ↓** | 11.4% | **2.3%** | −9.1 pp | **−79.8%** |
| **Repeated question ↓** | 14.8% | **6.1%** | −8.7 pp | **−58.8%** |
| **Memory complaint ↓** | 8.9% | **4.2%** | −4.7 pp | **−52.8%** |
| **Human handoff (arm-level) ↓** | 13.1% | **11.9%** | −1.2 pp | **−9.2%** |
| **Like / Dislike rate** | 0.28% / 0.14% | **0.30% / 0.11%** | +0.02 / −0.03 pp | **+7.1% / −21.4%** |
| **Mean first-token latency** | 3.1 s | **3.2 s** | unchanged | — |

- **Production Serving Latency**: Synchronous memory read **38 ms** median (**92 ms** P95, **165 ms** P99, 0 timeouts); async 5-turn batched write **1.42 s** median (**3.18 s** P95); cosine shortcut skips **41.2%** of decision calls and `MEMJEV` scores the rest in **42 ms** median; **88.9%** prompt prefix cache hit rate.

### 2. Cross-Day Service Benchmark (Ad-MemBench) & Mechanism Diagnostics

On **Ad-MemBench** (540 cross-day questions from 279 accounts sampled across 3 months of logs, including 217 change questions; shared non-thinking Qwen3.8-27B reader; GLM-5.3 pre-labeled + expert finalized, $\kappa=0.895 / 0.958$):

| Evidence & Budget | Median History Tokens | Completeness ↑ | Stale ↓ (217 change q.) |
|---|:---:|:---:|:---:|
| Recent history (1.2k) | 980 | 65.00% | 19.35% |
| Raw-turn RAG (k=4) | 1,112 | 72.78% | 21.20% |
| Mem0 (k=2) | 122 | 76.11% | 10.14% |
| Recent history (4k) | 2,680 | 89.63% | 0.92% |
| Raw-turn RAG (k=16) | 2,855 | 90.56% | 1.38% |
| Mem0 (k=50) | 570 | 79.26% | 3.69% |
| **memhub (Ours)** | 2,815 | **93.70%** (506/540) | **0.46%** (only 1/217) |

- **Key Diagnostics & Ablations**:
  - **Write-policy replay (106 known-target changes)**: Versioned retired old values and kept only the new one current in **98/106** cases (Append-only left both current and retrieved stale claims in **106/106**).
  - **Decision accuracy (600 stratified writes)**: Self-hosted `MEMJEV` ([`train-jev`](https://github.com/shibing624/train-jev)) achieves **85.83%** agreement vs. `Jev 1.13.0` 81.17%, and **88.79%** vs. 77.57% on state-changing decisions (**+11.22 pp**).
  - **Event-time guard (all 6 arrival permutations)**: Converges to the latest value in **6/6** orders vs. **2/6** with arrival clocks.
  - **Dated excerpts ablation (LongMemEval-S, 500 q.)**: Facts only 81.80% → **+ Excerpts 88.20%** (Assistant turn: 53.57% → **83.93%**, +30.36 pp).

### 3. Full Public Memory Benchmarks (Same LLM & Embeddings)

Evaluated from empty stores using **Qwen3.8-27B** reader, **DeepSeek-V4-Flash** judge, and **bge-m3** embeddings (earlier 308/24/476-question ingestion-latency runs are also preserved in [docs/benchmarks.md](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md)):

| System | LoCoMo All (1,540 q) | LoCoMo Held-out (1,232 q) | LongMemEval-S Common (100 q) | LongMemEval-S All (500 q) | PersonaMem-v2 All (964 q) |
|---|:---:|:---:|:---:|:---:|:---:|
| **memhub** | **80.84%** | **80.52%** | **89.00%** | **88.20%** | **51.24%** |
| Raw turns | 78.25% | 77.52% | 83.00% | 82.60% | 47.30% |
| Hy-Memory 2.0.4 (ultra) | 72.73% | 72.89% | 73.00% | — | 45.44% |
| Mem0 2.2.1 | 69.61% | 69.72% | 69.00% | — | 49.90% |

`memhub` ranks **#1 across all three full public benchmarks** (+11.23 pp over Mem0 and +8.11 pp over Hy-Memory on LoCoMo; +5.60 pp over raw-turn retrieval on all 500 LongMemEval-S questions).

### 4. End-to-End CLI Host Evaluation

Tested in an empty workspace on project codenames, timeouts, and pre-merge checks stored only in memory ([details](https://github.com/shibing624/memhub/blob/main/docs/host-eval.md)):

| Mode | Claude Code | Codex | OpenCode | kimi-cli | kimi-code |
|---|:---:|:---:|:---:|:---:|:---:|
| Native (without memhub) | 0/5 | 0/5 | 0/5 | 0/5 | 0/5 |
| **With memhub** | **5/5** | **5/5** | **5/5** | **5/5** | **5/5** |

---

## For Developers

Embed `memhub` directly in your own agents or backends via the standalone Python SDK, MCP server, or multi-tenant FastAPI REST service:

```bash
pip install memhub
```

```python
from memhub import SyncMemoryClient

with SyncMemoryClient() as memory:
    memory.add(content="I live in Shanghai and recently stopped eating spicy food.", user_id="alice")
    res = memory.search(query="recommend a restaurant for alice", user_id="alice")
```

The first run generates `~/.memhub/config.yaml` — plug in any OpenAI-compatible endpoints:

```yaml
jev_api_key: ""    # Write-decision model key (default: https://api.typesafe.ai/v1/systemone)
llm_api_key: ""    # Extraction & synthesis LLM key (supports custom llm_base_url)
embed_api_key: ""  # Embedding model key (supports custom embed_base_url)
```

- [Installation & Config](https://github.com/shibing624/memhub/blob/main/docs/getting-started/installation.md) · [Python SDK Quickstart](https://github.com/shibing624/memhub/blob/main/docs/getting-started/quickstart.md) · [Framework Integrations](https://github.com/shibing624/memhub/blob/main/docs/integrations.md) · [MCP & REST Server](https://github.com/shibing624/memhub/blob/main/docs/mcp_integration.md) · [Runnable `examples/`](https://github.com/shibing624/memhub/tree/main/examples)

---

## Roadmap

- [x] Dual-system layered memory + write-adjudicated version evolution
- [x] Cross-tool Memory Hub across 18 AI tools, history import & `memhub ui` dashboard
- [x] Serverless multi-device sync (private Git / cloud folder / SSH)
- [x] Coding procedure distillation, pinned project rules & file drift checks
- [x] Two-week production A/B validation & #1 on Ad-MemBench / LoCoMo / LongMemEval-S / PersonaMem-v2 & 5/5 real CLI host eval
- [ ] Hosted HTTP MCP for stateless remote agents
- [ ] Multi-hop retrieval enhancements (LoCoMo multi-hop)
- [ ] Code-memory benchmark evaluations (CodeMemoryBench, etc.)

Feedback and feature requests welcome in [Issues](https://github.com/shibing624/memhub/issues).

## News

- [2026/12/03] **Technical Paper Released**: Published [*Remembering What Still Holds: Versioned Long-Term Memory for Chat Agents in Deployed Advertising Support*](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf) (submitted to arXiv, preprint pending), reporting our two-week production A/B results (+13.4% satisfactory replies, −79.8% stale answers, 38 ms read latency), Ad-MemBench (540 questions, 93.70%), full public benchmarks, and diagnostic ablations.
- [2026/11/22] **v0.2.5**: Whole-turn `<private>` blocks and `memhub_excluded_projects`; optional DeepSeek Harness live capture; scheduled tasks and background reports stay out of memory; memory tool replies are size-capped. See [Release-v0.2.5](https://github.com/shibing624/memhub/releases/tag/v0.2.5).
- [2026/11/12] **v0.2.4**: Expanded to 18 AI hosts; `memhub install-host` auto-detects installed tools; added `memhub doctor` and budgeted progressive disclosure; unified Agentica CLI/Web/Desktop/IM capture. See [Release-v0.2.4](https://github.com/shibing624/memhub/releases/tag/v0.2.4).
- [2026/11/03] **v0.2.3**: Automatic Cursor capture & prompt recall; added `memhub remember`; refreshed light-theme `memhub ui` and compact vector storage. See [Release-v0.2.3](https://github.com/shibing624/memhub/releases/tag/v0.2.3).

<details>
<summary>Earlier releases</summary>

- [2026/11/02] **v0.2.2**: Unified package & CLI under `memhub`; launched `memhub ui` dashboard and float16 snapshot sync. See [Release-v0.2.2](https://github.com/shibing624/memhub/releases/tag/v0.2.2).
- [2026/11/01] **v0.2.1**: Local-first multi-device change-log sync, removing persistent SSH tunnels. See [Release-v0.2.1](https://github.com/shibing624/memhub/releases/tag/v0.2.1).
- [2026/10/24] **v0.2.0**: Unified chat and coding memory APIs with automatic procedure distillation from tool traces. See [Release-v0.2.0](https://github.com/shibing624/memhub/releases/tag/v0.2.0).
- [2026/10/23] **v0.1.4**: Local cross-tool Memory Hub & #1 across LoCoMo / LongMemEval / PersonaMem-v2. See [Release-v0.1.4](https://github.com/shibing624/memhub/releases/tag/v0.1.4).
- [2026/06/18] **v0.1.0**: Initial open-source release. Full history in [CHANGELOG](https://github.com/shibing624/memhub/blob/main/CHANGELOG.md).

</details>

## Documentation

Full documentation: **[https://shibing624.github.io/memhub](https://shibing624.github.io/memhub)**

| User & Developer Guides | Architecture & Design Deep Dives |
|---|---|
| [Cross-Tool Memory Hub](https://github.com/shibing624/memhub/blob/main/docs/memhub.md) · [Multi-Device Sync](https://github.com/shibing624/memhub/blob/main/docs/memhub-server.md) | [System Architecture](https://github.com/shibing624/memhub/blob/main/docs/architecture.md) |
| [Installation & Config](https://github.com/shibing624/memhub/blob/main/docs/getting-started/installation.md) · [SDK Quickstart](https://github.com/shibing624/memhub/blob/main/docs/getting-started/quickstart.md) | [Four-Layer Cognitive Memory](https://github.com/shibing624/memhub/blob/main/docs/memory_layers.md) |
| [Framework Integrations](https://github.com/shibing624/memhub/blob/main/docs/integrations.md) · [MCP & REST API](https://github.com/shibing624/memhub/blob/main/docs/mcp_integration.md) | [JEV Write Adjudication & Version Chains](https://github.com/shibing624/memhub/blob/main/docs/jev-memory-design.md) |
| [Benchmarks & Paper Experiments](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) · [CLI Host Evaluation](https://github.com/shibing624/memhub/blob/main/docs/host-eval.md) | [Technical Paper PDF (arXiv pending)](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf) · [Runnable Examples](https://github.com/shibing624/memhub/blob/main/examples/README.md) |

## Community & Support

> If `memhub` saves you from repeating yourself across AI tools, please give it a ⭐ Star!

- **GitHub Issues**: [Report bugs or request features](https://github.com/shibing624/memhub/issues)
- **WeChat Group**: Add `xuming624` with note `llm`

<img src="https://github.com/shibing624/agentica/blob/main/docs/assets/wechat.jpeg" width="200" alt="WeChat Group QR" />

## Citation

```bibtex
@article{xu2026versionedmemory,
  author  = {Xu, Ming and Sun, Yiding and Shang, Linfang and Hu, Lingxiang and Zheng, Ning and Xu, Wei},
  title   = {Remembering What Still Holds: Versioned Long-Term Memory for Chat Agents in Deployed Advertising Support},
  journal = {arXiv preprint (submitted)},
  year    = {2026},
  url     = {https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf}
}

@misc{xu2026memhub,
  author    = {Xu, Ming},
  title     = {memhub: Personal Memory Hub and Dual-System Layered Memory SDK for AI Agents},
  year      = {2026},
  publisher = {GitHub},
  url       = {https://github.com/shibing624/memhub}
}
```

## License & Acknowledgements

[Apache License 2.0](https://github.com/shibing624/memhub/blob/main/LICENSE) · Contributions welcome ([CONTRIBUTING.md](https://github.com/shibing624/memhub/blob/main/CONTRIBUTING.md)) · Built with thanks to [Chroma](https://github.com/chroma-core/chroma), [Kuzu](https://github.com/kuzudb/kuzu), [FastAPI](https://github.com/tiangolo/fastapi), [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), and [mem0](https://github.com/mem0ai/mem0).
