#!/usr/bin/env python3
"""Standalone X-link expansion bot for Fluxer guilds.

This is a second, deliberately narrow bot process sharing the main
bot's X expansion state machine (monitor.Monitor) but nothing else:
no conversation queue, history cache, keyword watches, !settings,
persona/memory/LLM, plugins, telemetry, announcements or manga.

It only expands a lone X/Twitter status link in guild channels and
threads into a standalone vxTwitter message, then
suppresses the original card after Fluxer confirms the new card --
exactly the main bot's deterministic behaviour, including quiet
scopes and suppress-unknown flag ownership.

Public / announcement threads (10/11) are joined automatically from
READY / GUILD_CREATE thread lists, THREAD_CREATE / THREAD_LIST_SYNC,
and an active-threads sweep after READY.  Private threads (12) are
never entered proactively: the bot only acts when an event actually
reaches it (it was added as a member, or mentioned), joining then if
needed.  Archived or locked threads are neither joined nor expanded.

Identity and state are fully separate from the main bot:
  config/token/settings: ~/.config/fluxer-x-embed-bot/
  runtime state/log/pid:  ~/muse-fluxer/x-embed-bot-runtime/
Both are overridable with FLUXER_X_EMBED_BOT_CONFIG_DIR /
FLUXER_X_EMBED_BOT_RUNTIME_DIR.  The token is never printed.
"""
import asyncio
import fcntl
import os
import signal
import sys
import threading

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
if PKG_DIR not in sys.path:
    sys.path.insert(0, PKG_DIR)

import fluxer_x_embeds as fxembeds  # noqa: E402
import monitor  # noqa: E402

DEFAULT_CONFIG_DIR = os.path.expanduser(
    "~/.config/fluxer-x-embed-bot")
DEFAULT_RUNTIME_DIR = os.path.join(PKG_DIR, "x-embed-bot-runtime")
PUBLIC_THREAD_TYPES = (10, 11)
PRIVATE_THREAD_TYPE = 12


def config_dir():
    return os.path.expanduser(os.environ.get(
        "FLUXER_X_EMBED_BOT_CONFIG_DIR") or DEFAULT_CONFIG_DIR)


def runtime_dir():
    return os.path.expanduser(os.environ.get(
        "FLUXER_X_EMBED_BOT_RUNTIME_DIR") or DEFAULT_RUNTIME_DIR)


def prepare_config(config, cfg_dir=None, run_dir=None):
    """Force the dedicated profile/scope/paths onto a loaded config.

    Whatever a hand edit put in config.json, this process is always
    x-embed-only and all-scoped; the main bot is configured
    x_embed_scope "none", so exactly one bot claims a post."""
    cfg_dir = cfg_dir or config_dir()
    run_dir = run_dir or runtime_dir()
    config = dict(config or {})
    config.update({
        "runtime_profile": "x-embed-only",
        "x_embed_scope": "all",
        "config_dir": cfg_dir,
        "runtime_dir": run_dir,
        "settings_path": os.path.join(cfg_dir, "settings.json"),
    })
    return config


def load_dedicated_config(cfg_dir=None, run_dir=None):
    cfg_dir = cfg_dir or config_dir()
    run_dir = run_dir or runtime_dir()
    config, token = monitor.load_config_and_token(cfg_dir)
    return prepare_config(config, cfg_dir, run_dir), token


def _thread_archived_or_locked(data, meta=None):
    thread_meta = data.get("thread_metadata") \
        if isinstance(data, dict) else None
    if isinstance(thread_meta, dict) and (
            thread_meta.get("archived") or thread_meta.get("locked")):
        return True
    return bool(meta and (meta.get("archived") or meta.get("locked")))


class XEmbedOnlyMonitor(monitor.Monitor):
    """Monitor narrowed to X-link expansion only."""

    # -- thread membership -------------------------------------------
    def note_thread(self, data, deleted=False):
        super().note_thread(data, deleted=deleted)
        if deleted or not isinstance(data, dict):
            return
        # Public / announcement threads only: join proactively so
        # later X links reach us.  Private threads are never
        # entered from a thread object alone.
        if data.get("type") in PUBLIC_THREAD_TYPES \
                and not _thread_archived_or_locked(data):
            self.join_thread_async(data.get("id"))

    def join_active_threads(self, guild_id):
        """READY sweep: join every viewable active public thread in
        one guild.  Private threads in the listing are ones we are
        already a member of; record membership, never join."""
        try:
            status, payload = self.api.list_active_threads(guild_id)
        except Exception:
            status, payload = None, None
        if status != 200 or not isinstance(payload, dict):
            monitor.log(
                "x-embed-bot: active thread list failed for guild "
                "%s (%s)" % (guild_id, status))
            return 0
        member_of = set()
        for member in payload.get("members") or []:
            if isinstance(member, dict) \
                    and str(member.get("user_id") or "") == self.bot_id \
                    and member.get("id"):
                member_of.add(str(member["id"]))
        joined = 0
        for thread in payload.get("threads") or []:
            if not isinstance(thread, dict) or not thread.get("id"):
                continue
            thread = dict(thread, guild_id=thread.get("guild_id")
                          or guild_id)
            if str(thread["id"]) in member_of:
                with self._thread_lock:
                    self._joined_threads.add(str(thread["id"]))
            # note_thread auto-joins public threads; the joined set
            # above dedupes ones we already belong to.
            self.note_thread(thread)
            if thread.get("type") in PUBLIC_THREAD_TYPES \
                    and not _thread_archived_or_locked(thread):
                joined += 1
        return joined

    def _start_backfill(self, guild_ids):
        """No message backfill (backfilled posts never start X
        expansion, and there is no conversation to catch up on):
        just join the guilds' active public threads."""
        guild_ids = [str(g) for g in guild_ids if g]
        self._note_alive()
        if not guild_ids:
            return

        def run():
            for guild_id in guild_ids:
                self.join_active_threads(guild_id)

        threading.Thread(target=run, name="x-embed-join-threads",
                         daemon=True).start()

    # -- messages ------------------------------------------------------
    def handle_message(self, data, now=None):
        """One gateway MESSAGE_CREATE, X expansion only.

        No history observation, plugin pass, keyword watch, settings
        command, burst or queue: a human guild message at most
        joins its thread (private threads included, since the event
        reaching us means we were added or mentioned) and claims a
        lone X link for the shared state machine."""
        if not isinstance(data, dict):
            return "ignored"
        channel_type = data.get("channel_type")
        if channel_type not in fxembeds.GUILD_MESSAGE_CHANNEL_TYPES:
            return "ignored"
        is_thread = channel_type in monitor.THREAD_CHANNEL_TYPES
        guild_id = str(data["guild_id"]) if data.get("guild_id") \
            else None
        if not guild_id:
            return "ignored"
        author = data.get("author") or {}
        author_id = str(author.get("id") or "")
        channel_id = str(data.get("channel_id") or "")
        if author_id == self.bot_id:
            # Our vxTwitter post may arrive with its card before the
            # send response returns.
            try:
                self._x_embed_note_bot_message(data)
            except Exception as e:
                monitor.log("x-embed: bot message note failed (%s)"
                            % type(e).__name__)
            return "ignored"
        if not author_id or author.get("bot") \
                or data.get("webhook_id") \
                or data.get("type", 0) not in (0, 19):
            return "ignored"
        x_candidate = bool(
            not data.get("backfilled")
            and fxembeds.single_x_target(data.get("content")))
        parent_id = self.thread_parent(
            channel_id, fetch=x_candidate) if is_thread else None
        if parent_id:
            data = dict(data, parent_id=parent_id)
        meta = self.channel_meta_for(channel_id)
        if is_thread and _thread_archived_or_locked(data, meta):
            return "ignored"
        if is_thread:
            # The event reached us, so joining is legitimate for
            # public and private threads alike; it keeps later X
            # links flowing without anyone mentioning this bot again.
            self.join_thread_async(channel_id)
        if not x_candidate:
            return "ignored"
        category_id = self._ensure_channel_category(
            guild_id, channel_id, parent_channel_id=parent_id)
        eff = self.effective_settings(
            guild_id=guild_id, channel_id=channel_id,
            parent_channel_id=parent_id, category_id=category_id)
        try:
            claimed = self._x_embed_handle_create(
                data, eff, parent_id=parent_id,
                category_id=category_id)
        except Exception as e:
            monitor.log("x-embed: create claim failed (%s)"
                        % type(e).__name__)
            return "ignored"
        return "x-embed" if claimed else "ignored"

    def handle_reaction_event(self, event, data):
        """No reaction roles in this bot."""
        return False

    # -- loops ---------------------------------------------------------
    def x_embed_loop(self):
        """The only periodic loop: X recovery/verify sweep."""
        while not self.stop.is_set():
            try:
                self.x_embed_tick()
            except Exception as e:
                monitor.log("x-embed tick error: %s"
                            % type(e).__name__)
            self.stop.wait(1.0)

    def schedule_loop(self):
        # Defensive: even if a caller starts the generic schedule
        # loop, this profile only ever runs the X sweep.
        self.x_embed_loop()


def acquire_instance_lock(run_dir):
    """Non-blocking exclusive lock for this bot process.

    Returns the open lock file (keep it referenced for the process
    lifetime), or None when another instance already holds it.
    monitor.FileLock is a blocking context manager for short IO
    sections, not a process-lifetime instance lock."""
    lock_file = open(os.path.join(run_dir, "monitor.lock"), "a+")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return None
    return lock_file


def main(argv=None):
    cfg_dir = config_dir()
    run_dir = runtime_dir()
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(run_dir, 0o700)
    except OSError:
        pass
    monitor.set_log_path(os.path.join(run_dir, "monitor.log"))
    try:
        config, token = load_dedicated_config(cfg_dir, run_dir)
    except (OSError, ValueError, RuntimeError) as e:
        monitor.log(
            "x-embed-bot: cannot start: %s (run "
            "bin/connect-x-embed-bot.py first)" % e)
        return 2
    monitor._TOKEN[0] = token
    lock = acquire_instance_lock(run_dir)
    if lock is None:
        monitor.log("x-embed-bot already running (lock held); exiting")
        return 0
    bot = XEmbedOnlyMonitor(config, token)
    pid_path = os.path.join(run_dir, "monitor.pid")
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()) + "\n")

    def on_signal(signum, frame):
        monitor.log("x-embed-bot: signal %d; shutting down" % signum)
        bot.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    threading.Thread(target=bot.x_embed_loop, daemon=True).start()
    monitor.log(
        "x-embed-bot starting (muse-fluxer %s, instance %s, "
        "all guild channels/threads)"
        % (monitor.VERSION,
           config.get("instance") or monitor.DEFAULT_INSTANCE))
    exit_code = 0
    try:
        asyncio.run(monitor._run_gateway(bot))
    except monitor.TokenRejected:
        monitor.log("x-embed-bot: TOKEN REJECTED")
        exit_code = 3
    except monitor.GatewayStuck:
        exit_code = 4
    except KeyboardInterrupt:
        pass
    finally:
        bot.stop.set()
        bot._maybe_flush_gateway_state(force=True)
        try:
            with open(pid_path, encoding="utf-8") as f:
                if f.read().strip() == str(os.getpid()):
                    os.unlink(pid_path)
        except OSError:
            pass
    monitor.log("x-embed-bot stopped")
    if exit_code == 4:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(4)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
