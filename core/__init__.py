"""Phase 0 decoupled core abstractions for ClaudeSec / Agent Secretary.

Modules:
- core.host: SessionHost protocol & TmuxSessionHost (Phase 1 PtyDaemonHost boundary)
- core.secretary_runtime: SecretaryRuntime abstraction (Claude Code, Agy, future Path B API)
- core.umb: Unified Messaging Bus (Envelope v2, blob offload, UDS/FIFO doorbell, coalescing, Claude UDS)
- core.router: Four-stage multi-engine task router & quota/error circuit breaker
"""
