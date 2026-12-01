# Cursor workers: Cursor's `agent` CLI in a window. Loaded into bin/claudesec (see agents/README.md).
# Its hooks are global, in ~/.cursor/hooks.json; its stop hook asks for a missing report with a
# follow-up message, up to three times (loop_count). A Ctrl+C ends the turn with status "error",
# so `claudesec interrupt` leaves a mark that tells the two apart.

CURSOR_FALLBACK_MODEL = "gpt-5.6-sol-high"
AGENT_START = "[claudesec] Cursor agent, model "
CURSOR_AT_WORK = {"STARTING", "PROGRESS"}


@register_agent
class Cursor(Agent):
    name, label, describe = "cursor", "Cursor", "Cursor agent"
    commands = ("agent",)
    model_key = "cursor_worker_model"
    resume_cmd = "agent --resume"
    interrupt_key = "C-c"  # its Escape only drops a queued message
    send_busy = "queued until its turn ends"
    protocol = "cursor"
    hook_events = {"sessionStart": "start", "beforeSubmitPrompt": "prompt", "stop": "stop"}
    nags = 3
    up = re.compile(r"Cursor Agent|Add a follow-up|ctrl\+c to stop")
    up_after = 4

    def room(self, what, but=None, prefix=""):
        """Refuse when cursor_max_running Cursor workers are already at work: each agent is a local
        process tree that can take whole cores (the user's CPU, 2026-10-24)."""
        limit = cursor_limit()
        busy = cursor_busy(but)
        if limit and len(busy) >= limit:
            sys.exit(f"{prefix}{what}: {len(busy)} Cursor workers are already at work ({', '.join(busy)}), the limit "
                     f"(cursor_max_running in config.json) is {limit}. Wait for one to finish, or do it with a "
                     f"subagent or yourself.")

    def preflight(self, model=None):
        check_cursor_http1()
        problem = cursor_model_problem(model) if model else None
        if problem:
            sys.exit(problem)

    def status_note(self):
        return (tr(f" · 在跑 {len(cursor_busy())}/{cursor_limit()}", f" · at work {len(cursor_busy())}/{cursor_limit()}")
                if cursor_limit() else "")

    def command(self, name, model, d, cfg, resume=None, prompt=True):
        return cursor_command(name, model, *(["--resume", resume] if resume else []), d=d if prompt else None)

    def spawn_command(self, name, model, d, cfg):
        # `hook cursor-launch` runs the agent: it retries or falls back when the model is refused,
        # and records a failure instead of a STARTING that never ends.
        return cursor_launch_command(name, model)

    def confirm_resume(self, name, pane, d, sid):
        """A resumed Cursor chat fires no sessionStart, so there is no session id to wait for:
        the agent drawing its screen and staying up is as good as it gets."""
        screen = ""
        for i in range(20):
            time.sleep(1)
            screen = pane_text(pane, suggestion="drop")
            if (d / "exit").exists() or tmux("display", "-p", "-t", pane, "#{pane_dead}", check=False).strip() != "0":
                return "agent exited", screen
            if i >= self.up_after and self.up.search(screen):
                return "ok", screen
        return "agent did not come up within 20s", screen

    def running_model(self, w):
        return cursor_running_model(w.get("window"))

    def model_matches(self, model, shown):
        return cursor_model_matches(model, shown)

    def interrupt(self, name, w):
        (worker_dir(name) / "interrupted").write_text(now())  # its stop hook then sees status "error"
        return super().interrupt(name, w)

    def conversation_exists(self, sid):
        return cursor_chat_exists(sid)

    def follow(self, sid, cwd, old=None):
        """Cursor keeps chats by the md5 of the directory; one is moved only out of old, the
        directory the worker is known to have left."""
        chats = Path.home() / ".cursor" / "chats"
        src = chats / hashlib.md5(str(old).encode()).hexdigest() / sid if old else None
        dst = chats / hashlib.md5(str(cwd).encode()).hexdigest() / sid
        if not src or not src.is_dir() or src == dst or dst.exists():
            return None
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return f"chat {sid} moved to {dst.parent}"

    def hooks_file(self):
        return Path.home() / ".cursor" / "hooks.json"

    def empty_hooks(self):
        return {"version": 1, "hooks": {}}

    def session_id(self, data):
        return data.get("session_id") or data.get("conversation_id")

    def start_reply(self, rules):
        return {"additional_context": rules}

    def stop_event(self, data):
        return data.get("status"), data.get("loop_count", 0)

    def stop_reply(self, reminder=None):
        return {"followup_message": reminder} if reminder else None

    def error_text(self, w):
        return cursor_error_text(w.get("window"))

    def hooks(self):
        # Before `hook agent-*`: what ~/.cursor/hooks.json may still call until the next install.
        return {"cursor-session-start": lambda: hook_agent_start("cursor"),
                "cursor-prompt": lambda: hook_agent_prompt("cursor"),
                "cursor-stop": lambda: hook_agent_stop("cursor"),
                "cursor-launch": hook_cursor_launch}


def cursor_launch_command(name, model):
    """What a spawned Cursor worker's window runs. nice goes after the VAR=value assignments:
    put before them, it takes the first one for the command to run, and the window dies at once."""
    return (f"CLAUDESEC_MODEL={shlex.quote(model)} CLAUDESEC_HOME={shlex.quote(str(HOME))} {cursor_nice()}"
            f"{shlex.quote(str(SELF))} hook cursor-launch {shlex.quote(name)}")


def cursor_command(name, model, *extra, d=None):
    """The worker's agent command; with d, its first message comes from d/initial.md."""
    env = f"CLAUDESEC_WORKER={shlex.quote(name)} CLAUDESEC_HOME={shlex.quote(str(HOME))}"
    return (env + " " + cursor_nice() + " ".join(shlex.quote(a) for a in ["agent", "--model", model, "--trust", *extra])
            + (" " + shlex.quote(pointer_message(d / "initial.md")) if d else ""))


def cursor_busy(but=None):
    """Cursor workers whose agent is at work on this machine: a live window and a turn under way.
    One idling at its prompt (done, waiting on the user) costs next to no CPU and doesn't count."""
    alive = alive_windows()
    return sorted(n for n, w in read_registry()[1].items()
                  if w.get("agent") == "cursor" and n != but and w["status"] in CURSOR_AT_WORK and w.get("window") in alive)


def cursor_limit():
    """cursor_max_running as it applies: a number set in config.json as is (0: no limit), else half
    this machine's cores, at least one (the user, 2026-10-26: the devbox can run plenty)."""
    value = config().get("cursor_max_running")
    if value is None or str(value).lower() == "auto":
        return max(1, (os.cpu_count() or 2) // 2)
    return int(value)


def cursor_nice():
    """`nice -n N ` before a Cursor agent's command, or nothing."""
    n = int(config().get("cursor_nice") or 0)
    return f"nice -n {n} " if n > 0 and shutil.which("nice") else ""


def check_cursor_http1():
    """Over HTTP/2 the agent stalls on agentn.us.api5.cursor.sh on the Mac's network, whatever the
    model; say so rather than leave a worker that never answers. Only a warning: the file is the
    user's. The devbox (Linux) talks HTTP/2 fine (two long tool-using runs, 2026-10-22)."""
    if sys.platform != "darwin":
        return
    path = Path.home() / ".cursor" / "cli-config.json"
    try:
        on = (json.loads(path.read_text()).get("network") or {}).get("useHttp1ForAgent") is True
    except (OSError, ValueError, AttributeError):
        on = False
    if not on:
        print(f"WARNING: {path} does not set \"network\": {{\"useHttp1ForAgent\": true}}. Without it the "
              "agent talks HTTP/2 to agentn.us.api5.cursor.sh and, on this network, stalls on "
              "\"Connection stalled\" with any model, so the worker never gets through a turn. "
              "To fix: back the file up, add that key under \"network\" (leave the rest as it is), "
              "then restart the worker: close and spawn it again, or shelve and wake it.", flush=True)


def cursor_chat_exists(chat):
    return bool(chat) and any((Path.home() / ".cursor" / "chats").glob(f"*/{chat}"))


def cursor_error_text(window):
    """The error a Cursor agent printed at the end of a failed turn ("Error: Model Blocked"): its
    stop hook says only "error". The screen may lag the hook by a moment."""
    if not window:
        return ""
    for _ in range(3):
        lines = [l.strip() for l in pane_text(window, suggestion="drop").splitlines() if l.strip()]
        hits = [l for l in lines[-40:] if re.search(r"\b(Error|error|ERROR)\b|Blocked|blocked", l)]
        if hits:
            return " ".join(hits[-1].split())[:200]
        time.sleep(1)
    return ""


def hook_cursor_launch(name):
    """What a spawned Cursor worker's window runs: its agent, in the foreground. Cursor now and
    then answers a model variant string with "Cannot use this model" and exits, though the same
    string works a minute later (devbox, 2026-10-22). Refused, the model is tried once more; refused
    again, CURSOR_FALLBACK_MODEL stands in for it, which the worker's summary and log say. Any
    other failure is left to hook_agent_exit."""
    model = os.environ.get("CLAUDESEC_MODEL") or config()["cursor_worker_model"]
    first = pointer_message(worker_dir(name) / "initial.md")  # not its text: see Agent.first_message
    pane = os.environ.get("TMUX_PANE", "")
    env = {**os.environ, "CLAUDESEC_WORKER": name, "CLAUDESEC_HOME": str(HOME)}
    env.pop("CLAUDESEC_MODEL", None)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C (`claudesec interrupt`) is the agent's

    def run(m):
        print(AGENT_START + m, flush=True)
        return subprocess.run(["agent", "--model", m, "--trust", first], env=env,
                              preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)).returncode

    def refused():  # only what the last run printed
        screen = pane_text(pane, suggestion="drop") if pane else ""
        return "Cannot use this model" in screen.rsplit(AGENT_START, 1)[-1]

    rc = run(model)
    if rc and refused():
        time.sleep(5)
        rc = run(model)
        if rc and refused() and model != CURSOR_FALLBACK_MODEL:
            note = tr(f"模型兜底：{model} 被拒两次，改用 {CURSOR_FALLBACK_MODEL}",
                      f"model fallback: {model} refused twice, using {CURSOR_FALLBACK_MODEL}")
            with registry() as reg:
                w = reg["workers"].get(name)
                if w is not None:
                    w.update(model=CURSOR_FALLBACK_MODEL, last_summary=note)
            append_log(name, "model-fallback", note)
            raise_alert(tr(f"[模型兜底] {name}：{model} 被 Cursor 拒了两次，现在跑的是 {CURSOR_FALLBACK_MODEL}，"
                           f"不是要的模型。确认模型 ID 后 `claudesec model {name} <模型>` 换回去。",
                           f"[model fallback] {name}: Cursor refused {model} twice; it now runs "
                           f"{CURSOR_FALLBACK_MODEL}, not the model asked for. Check the model ID, then "
                           f"`claudesec model {name} <model>` switches it back."))
            rc = run(CURSOR_FALLBACK_MODEL)
    os.environ["CLAUDESEC_RC"] = str(rc)
    hook_agent_exit(name)


# ---------- the model a Cursor worker runs: checked before it starts, read off its window after ----------
# Cursor's agent refuses a model string it doesn't know ("Cannot use this model"), and cursor-launch
# then falls back to CURSOR_FALLBACK_MODEL: config "gemini-4-neon[context=1m,effort=high]" ran two
# workers on GPT-5.6 Sol for a day, the user asking for Gemini (2026-12-01). A parameterized string
# must name every parameter, in the CLI's order ([context=1m,reasoning_effort=high]; [context=1m]
# alone or the two swapped are refused), and `agent --list-models` lists only plain IDs, so a
# string not listed is tried: `agent -p` names the model it resolved in its first line.

CURSOR_MODELS_TTL = 3600         # seconds `agent --list-models` is trusted for
CURSOR_PROBE_TTL = 86400         # seconds a string the agent took is trusted for
CURSOR_EFFORT_WORDS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "fast", "thinking"}


def cursor_models():
    """{id: display name} from `agent --list-models`, kept an hour in cursor-models.json;
    {} when it can't be read (then nothing is refused for it)."""
    path = HOME / "cursor-models.json"
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        data = json.loads(path.read_text())
        if time.time() - data["at"] < CURSOR_MODELS_TTL and data["models"]:
            return data["models"]
    try:
        out = subprocess.run(["agent", "--list-models"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    models = {m[1]: " ".join(m[2].split()) for m in re.finditer(r"^(\S+) - (.+)$", out, re.M)}
    if models:
        with contextlib.suppress(OSError):
            path.write_text(json.dumps({"at": time.time(), "models": models}))
    return models


def cursor_probes():
    path = HOME / "cursor-model-probes.json"
    with contextlib.suppress(OSError, ValueError):
        return {m: p for m, p in json.loads(path.read_text()).items() if time.time() - p["at"] < CURSOR_PROBE_TTL}
    return {}


def cursor_probe(model, wait=45):
    """What Cursor's agent makes of model: ("ok", the display name it resolved), ("refused", its
    words) or ("unknown", why). Its first line says, before any model turn; it is stopped there.
    No CLAUDESEC_WORKER: the agent's hooks leave it alone."""
    d = HOME / "tmp" / "cursor-probe"
    d.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDESEC_WORKER"}
    try:
        p = subprocess.Popen(["agent", "-p", "--trust", "--mode", "ask", "--output-format", "stream-json",
                              "--model", model, "reply with just: ok"], cwd=d, env=env, text=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True)
    except OSError as e:
        return "unknown", str(e)
    try:
        line = p.stdout.readline() if select.select([p.stdout], [], [], wait)[0] else ""
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
    with contextlib.suppress(ValueError):
        shown = json.loads(line).get("model")
        if shown:
            return "ok", " ".join(str(shown).split())
    if "Cannot use this model" in line:
        return "refused", line.split(". Available models", 1)[0].strip()
    return "unknown", line.strip()[:200] or f"no answer within {wait}s"


def cursor_model_problem(model, retry_after=3):
    """None when Cursor's agent runs model as asked (or it can't be told here); else why not, with
    the closest IDs it takes. Refused once, a string is tried again: the agent now and then refuses
    one it takes a minute later (hook_cursor_launch)."""
    models = cursor_models()
    if not models or model in models or model in cursor_probes():
        return None
    verdict, said = cursor_probe(model)
    if verdict == "refused":
        time.sleep(retry_after)
        verdict, said = cursor_probe(model)
    if verdict == "ok":
        probes = cursor_probes()
        probes[model] = {"display": said, "at": time.time()}
        with contextlib.suppress(OSError):
            (HOME / "cursor-model-probes.json").write_text(json.dumps(probes))
        return None
    if verdict == "unknown":
        print(f"WARNING: couldn't check Cursor model {model!r} ({said}); started anyway.", flush=True)
        return None
    import difflib
    base = model.split("[", 1)[0]
    near = difflib.get_close_matches(base, list(models), n=4, cutoff=0.5)
    family = [m for m in cursor_probes() if m.split("[", 1)[0] == base]
    hint = (f" A parameterized model names every parameter, in the CLI's order; one known to work: "
            f"{family[0]}." if "[" in model and family else
            " A parameterized model names every parameter, in the CLI's order "
            "(e.g. gemini-4-neon[context=1m,reasoning_effort=high]); a missing or misspelled one is refused."
            if "[" in model else "")
    return (f"Cursor model {model!r} is not one Cursor's agent takes: {said}. Started on it, the worker "
            f"would run {CURSOR_FALLBACK_MODEL} instead. Closest IDs: {', '.join(near) or '(none)'} "
            f"(all: `agent --list-models`).{hint}")


def cursor_running_model(window):
    """The model a Cursor worker's window shows in its bottom bar ("Gemini 4 Neon 1M High · MAX ·
    57.9%"), or None: the first line under its prompt line with a " · " in it."""
    if not window:
        return None
    lines = pane_text(window, suggestion="drop").splitlines()
    marks = [i for i, l in enumerate(lines) if re.match(r"\s*→ ", l)]
    for line in lines[marks[-1] + 1:] if marks else []:
        if " · " in line:
            return " ".join(line.split(" · ", 1)[0].split()) or None
    return None


def cursor_model_matches(model, shown):
    """Whether shown (the window's bottom bar) is the model asked for: the display name the agent
    gave for it (--list-models, or the probe), the context size aside; failing that, the model
    family (gemini-4-neon: Gemini 4 Neon) in order."""
    def words(s):
        return [w for w in s.lower().split() if not re.fullmatch(r"\d+[km]", w)]
    want = cursor_models().get(model) or (cursor_probes().get(model) or {}).get("display")
    if want:
        return words(want) == words(shown)
    need = [w for w in model.split("[", 1)[0].lower().split("-") if w not in CURSOR_EFFORT_WORDS]
    it = iter(p for w in words(shown) for p in w.split("-"))
    return all(any(w == g for g in it) for w in need)
