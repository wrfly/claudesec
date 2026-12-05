"""Core abstractions & Phase 1 cross-platform Daemon modules for ClaudeSec / Agent Secretary.

Phase 0 modules:
- core.host: SessionHost protocol & TmuxSessionHost
- core.secretary_runtime: SecretaryRuntime abstraction (Claude Code, Agy, Path B base)
- core.umb: Unified Messaging Bus (Envelope v2, blob offload, UDS doorbell, coalescing, Claude UDS)
- core.router: Four-stage multi-engine task router & quota/error circuit breaker

Phase 1 modules:
- core.umb_store: SQLite WAL persistent UMB store (compatible with legacy events/*.json)
- core.pty_host: Cross-platform PtyDaemonHost (POSIX PTY + Windows ConPTY hook)
- core.direct_secretary: Path B model-agnostic direct API secretary engine (Gemini/Anthropic/OpenAI)
- core.daemon: Local persistent HTTP + WebSocket Daemon & built-in Web Cockpit MVP
"""
