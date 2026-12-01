# Ferry workers: Claude Code on ByteDance's Ferry gateway, which serves TRAE's internal models
# (GPT-6.2, DeepSeek, GLM, Doubao…) over Anthropic's Messages protocol from this machine. The
# models are Claude Code IDs (claude-gpt-6-2-sol, claude-deepseek-v4-1-flash…; `ferry models`
# lists them). Loaded into bin/claudesec after ark.py (see agents/README.md).

FERRY_PORT = 8790


def ferry_env():
    return {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{os.environ.get('FERRY_PORT') or FERRY_PORT}",
        "ANTHROPIC_AUTH_TOKEN": "ferry",  # a placeholder: the gateway is local and Ferry ignores it
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",  # /model lists the gateway's models
        # Auto mode's server-side review doesn't get through a local gateway; without this a
        # worker stops on "Auto mode can't check actions in this session" (see claude-ark-deepseek).
        "CLAUDE_CODE_AUTO_MODE_SERVER": "0",
    }


def ferry_settings(settings):
    """Put Ferry's endpoint into the worker's own settings file. The env above reaches claude
    through bin/claude-ferry, but claude may be a launcher script of the user's (AgentLodge's
    unsets ANTHROPIC_AUTH_TOKEN); settings' env is applied by claude itself, after that."""
    conf = json.loads(settings.read_text()) if settings.exists() else {}
    conf["env"] = {**(conf.get("env") or {}), **ferry_env()}
    settings.write_text(json.dumps(conf, indent=2) + "\n")


@register_agent
class Ferry(ClaudeCode):
    name, label = "ferry", "Claude Code (Ferry)"
    describe = "Claude Code（模型经本机 Ferry 网关，跑 TRAE 的内场模型）"
    commands = ("claude-ferry", "claude")
    model_key = "ferry_worker_model"
    resume_cmd = "claude-ferry --resume"

    def available(self):
        return Agent.available(self)

    def ready(self):
        return tr(f"{shutil.which('claude-ferry')}，默认 {config()['ferry_worker_model']}；模型见 `ferry models`",
                  f"{shutil.which('claude-ferry')}, default {config()['ferry_worker_model']}; models: `ferry models`")

    def command(self, name, model, d, cfg, resume=None, prompt=True):
        ferry_settings(d / "settings.json")
        return super().command(name, model, d, cfg, resume=resume, prompt=prompt)

    def launcher(self, model):
        # "default" (no model picked anywhere): let the gateway's FERRY_DEFAULT_MODEL answer.
        return ["claude-ferry", *(["--model", model] if model not in (None, "", "default") else [])]

    def preflight(self, model=None):
        """Refuse before a window opens when the gateway isn't up: `ferry start` fixes that."""
        port = int(os.environ.get("FERRY_PORT") or FERRY_PORT)
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        except OSError:
            sys.exit(f"a Ferry worker needs its gateway running: `ferry start` (127.0.0.1:{port})")
