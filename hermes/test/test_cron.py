"""Real Hermes contracts, isolated from any paired home. Set MOONSTONE_HERMES_SOURCE to run."""
import asyncio
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest


class CronContractTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('MOONSTONE_HERMES_SOURCE'), 'Set MOONSTONE_HERMES_SOURCE to the Hermes source checkout')
    def test_scheduled_results_and_routing(self):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), 'probe'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class Store:
    """Turn leases and compression, which Hermes 0.23 moved off `SessionDB` to its storage interface."""

    def __init__(self, home):
        try:
            from persistence_assembly import open_persistence, profile_scope
        except ImportError:
            from hermes_state_registry import acquire
            self.db, self.store = acquire(home / 'state.db'), None
        else:
            self.db, self.store = None, open_persistence(profile_scope(home=home))

    def hold_turn(self, session, holder):
        if self.store is None:
            return self.db.try_acquire_session_turn_lease(session, holder)
        return self.store.coordination.try_acquire_turn_lease(session_id=session, holder=holder)

    def release_turn(self, session, holder):
        if self.store is None:
            return self.db.release_session_turn_lease(session, holder)
        self.store.coordination.release_turn_lease(session_id=session, holder=holder)

    def compress(self, parent, child, handoff):
        holder = 'compression-test'
        if self.store is None:
            assert self.db.try_acquire_compression_lock(parent, holder)
            self.db.publish_compression_child(parent_session_id=parent, child_session_id=child, source='moonstone',
                                              messages=[{'role': 'user', 'content': handoff}], compression_lock_holder=holder)
            return
        from persistence.conversation.lineage import CompressionChild
        from persistence.conversation.messages import NewMessage
        assert self.store.coordination.try_acquire_compression_lock(session_id=parent, holder=holder)
        self.store.lineage.publish_compression_child(parent, CompressionChild(session_id=child, source='moonstone'),
                                                     [NewMessage(role='user', content=handoff)], compression_lock_holder=holder)

    def hide(self, session):
        if self.store is None:
            return self.db.set_session_hidden(session, True)
        self.store.sessions.set_hidden(session, True)

    def entitle(self, session, title):
        if self.store is None:
            return self.db.set_session_title(session, title)
        self.store.sessions.set_title(session, title)

    def delegate(self, session, parent, source):
        """A delegate child as Hermes makes one: its parent's source, marked in model_config."""
        config = {'_delegate_from': parent}
        if self.store is None:
            return self.db.create_session(session, source, parent_session_id=parent, model_config=config)
        self.store.sessions.create_exclusive(session, source=source, model_config=config)

    def close(self):
        if self.store is None:
            from hermes_state_registry import release_or_close
            release_or_close(self.db)
        else:
            self.store.close()


async def check_terminal_reset(home, db, store, delivery, alerts):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local import create_local_session
    try:
        from gateway.session_contract import SessionActor
    except ImportError:
        from gateway.session_contract import Principal as SessionActor

    sessions = SessionStore(home / 'sessions', GatewayConfig())
    if store.store is None:
        sessions._db = db
        handle = db
    else:
        handle = sessions.persistence
    runner = SimpleNamespace(session_store=sessions, _session_db=handle, adapters={}, _draining=False)
    with patch.object(run, '_load_gateway_config', return_value={'platform_toolsets': {'cli': []}}):
        authority = await initialize_session_authority(runner, profile_id='default', instance_id='cron-reset')
        actor = SessionActor('uid:1000', 'default', frozenset({'session:create'}), 'native')
        ref = create_local_session(authority, actor, dict(request_id='terminal-reset', source='cli',
                                   cwd=str(home), model='fixture', toolsets=[]))

    original = ref.session_id
    route = authority.sessions[original].route
    db.append_message(original, 'user', 'Before reset')
    # Resolve queued results at write time, even if the chat reset after admission.
    assert (await delivery.send(None, original, 'Queued before reset'))['success']
    previous = sessions.reset_session(route).session_id
    db.append_message(previous, 'user', 'Between resets')
    current = sessions.reset_session(route).session_id
    db.append_message(current, 'user', 'After reset')
    for segment in (original, previous, current):
        assert (await delivery.send(None, segment, f'Result for {segment}'))['success']
    delivery.flush()

    expected = ['After reset', 'Queued before reset', *(f'Result for {sid}' for sid in (original, previous, current))]
    actual = [row['content'] for row in db.get_messages(current)]
    assert actual == expected, ('results must follow the reset', actual)
    assert [row['content'] for row in db.get_messages(original)] == ['Before reset']
    assert [row['content'] for row in db.get_messages(previous)] == ['Between resets']
    assert [alert['sessionKey'] for alert in alerts[-4:]] == [f'agent:default:{current}'] * 4
    # A binding the plugin can't read falls back to compression lineage rather than failing the send.
    cron = sys.modules[type(delivery).__module__]
    broken = RuntimeError('storage_unavailable')
    with patch.object(cron._Sessions, 'local_target', side_effect=broken), \
            patch.object(cron._LegacySessions, 'local_target', side_effect=broken):
        assert (await delivery.send(None, current, 'Through lineage'))['success']
        delivery.flush()
    assert db.get_messages(current)[-1]['content'] == 'Through lineage'
    if store.store is not None:
        sessions.close_all_db_handles()


async def check_webapp_chats(plugin, home, db, store, delivery):
    """The gateway Webapp (Hermes 1.0) stores the chats Moonstone makes as `local`, named only by the
    client label in their creation receipt. A `local:<chat>` leg naming one is refused by an agent
    run's preflight, so it goes through this plugin's platform, at create time and in stored jobs."""
    from cron import jobs
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_context import set_session_vars
    from gateway.session_local import create_local_session
    from gateway.session_contract import SessionActor
    from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

    sessions = SessionStore(home / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=sessions, _session_db=sessions.persistence, adapters={}, _draining=False)
    with patch.object(run, '_load_gateway_config', return_value={'platform_toolsets': {'cli': []}}):
        authority = await initialize_session_authority(runner, profile_id='default', instance_id='cron-webapp')
        actor = SessionActor('uid:1000', 'default', frozenset({'session:create'}), 'native')
        app_chat = create_local_session(authority, actor, dict(request_id='moonstone-chat', source='gui', cwd=str(home), model='fixture',
                                        toolsets=[], client={'name': 'moonstone', 'version': '0.31', 'kind': 'mobile'})).session_id
        desktop_chat = create_local_session(authority, actor, dict(request_id='desktop-chat', source='gui', cwd=str(home),
                                            model='fixture', toolsets=[])).session_id
    assert db.get_session(app_chat)['source'] != 'moonstone', "only its client label says it is the app's"
    # Asked from any turn, an explicit `local:<chat>` naming the app's chat goes through the plugin.
    set_session_vars(source='', session_id='x', session_key='x', platform='', chat_id='', cron_session='')
    for chat, expected in ((app_chat, 'moonstone:' + app_chat), (desktop_chat, 'local:' + desktop_chat)):
        args = dict(action='create', prompt='Safe result', schedule='every 1h', deliver='local:' + chat)
        changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id='x')[1] or args
        assert changed['deliver'] == expected, (chat, changed)
    # One saved without the hook (`hermes cron create` in the terminal) is repaired by the next sweep.
    made = jobs.create_job('Safe result', 'every 1h', deliver='local:' + app_chat)['id']
    kept = jobs.create_job('Safe result', 'every 1h', deliver='local:' + desktop_chat)['id']
    delivery.after_tool(tool_name='read_file')
    assert not delivery.sweep.is_set(), 'only a tool that can save a job sweeps early'
    delivery.after_tool(tool_name='terminal', args={}, result='')
    assert delivery.sweep.is_set() and delivery.wake.is_set()
    delivery.repair_jobs()
    assert jobs.get_job(made)['deliver'] == 'moonstone:' + app_chat
    assert jobs.get_job(kept)['deliver'] == 'local:' + desktop_chat
    from cron.scheduler_preflight import _preflight_check_delivery
    assert _preflight_check_delivery(jobs.get_job(made)) is None
    # A chat known to be the app's is never looked up again; one that wasn't is, on every pass.
    jobs.remove_job(kept)
    again = jobs.create_job('Safe result', 'every 1h', deliver='local:' + app_chat)['id']
    with patch.object(plugin.cron, '_sessions', side_effect=AssertionError('looked up a known chat again')):
        assert delivery.repair_jobs()
    assert jobs.get_job(again)['deliver'] == 'moonstone:' + app_chat
    # A chat the app makes after a pass saw no such chat is repaired on the next one.
    later = jobs.create_job('Safe result', 'every 1h', deliver='local:moonstone-later')['id']
    delivery.repair_jobs()
    assert jobs.get_job(later)['deliver'] == 'local:moonstone-later'
    db.create_session('moonstone-later', source='moonstone')
    delivery.repair_jobs()
    assert jobs.get_job(later)['deliver'] == 'moonstone:moonstone-later'
    # A receipt Hermes can't read names no client: it neither refuses a create nor stops the repair
    # of another job, even one whose stored origin is that chat.
    import sqlite3
    with sqlite3.connect(home / 'state.db') as raw:
        raw.execute("UPDATE state_meta SET value = '{' WHERE key = ?", ('gateway.local_policy.v1:' + desktop_chat,))
    args = dict(action='create', prompt='Safe result', schedule='every 1h', deliver='local:' + desktop_chat)
    block, changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id='x')
    assert block is None and (changed or args)['deliver'] == 'local:' + desktop_chat, (block, changed)
    beside = jobs.create_job('Safe result', 'every 1h', deliver='local:' + app_chat + ',telegram:1',
                             origin={'platform': 'local', 'chat_id': desktop_chat})['id']
    delivery.known.clear()
    assert delivery.repair_jobs()
    assert jobs.get_job(beside)['deliver'] == f'moonstone:{app_chat},telegram:1'
    for job_id in (made, again, later, beside):
        jobs.remove_job(job_id)
    sessions.close_all_db_handles()


def probe():
    sys.path.insert(0, os.environ['MOONSTONE_HERMES_SOURCE'])
    with tempfile.TemporaryDirectory(prefix='moonstone-cron-') as folder:
        home = Path(folder)
        os.environ['HERMES_HOME'] = folder
        os.environ.pop('HERMES_PROFILE', None)
        from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager, _dispatch_pre_tool_call_hooks
        from gateway.session_context import set_session_vars
        from hermes_state_registry import acquire, release_or_close
        from cron.scheduler_delivery import _deliver_result, _is_known_delivery_platform
        from cron.delivery_queue import enqueue, drain, get_status
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location('moonstone_cron_contract', root / '__init__.py', submodule_search_locations=[str(root)])
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = plugin
        spec.loader.exec_module(plugin)
        # Drain explicitly for deterministic fault injection; the live app proof exercises the worker.
        work = plugin.CronDelivery._work
        plugin.CronDelivery._work = lambda self: self.first_pass.set()
        manager = get_plugin_manager()
        manager.discover_and_load()
        ctx = PluginContext(PluginManifest(name='moonstone-contract', key='moonstone-contract', source='user'), manager)
        plugin.register(ctx)
        assert _is_known_delivery_platform('moonstone'), 'cron preflight must recognize the platform'
        from agent.system_prompt import platform_hint
        assert platform_hint(SimpleNamespace(platform='moonstone')) == plugin.PLATFORM_HINT, \
            "a Moonstone chat's system prompt must say how to send a file"
        observer = plugin._notifications
        alerts = []
        observer.delivery.submit = alerts.append
        db = acquire(home / 'state.db')
        store = Store(home)
        # The plugin's adapter for this Hermes's session store, where faults are injected.
        with plugin.cron._sessions(home) as state:
            notes, contention = type(state), state.contention[0]
        sid = 'moonstone-original'
        db.create_session(sid, source='moonstone')
        db.append_message(sid, 'user', content='Schedule this')
        db.create_session('telegram-session', source='telegram')
        db.create_session('terminal-session', source='cli')
        db.create_session('cron-session', source='cron')
        db.create_session('room-session', source='bot_room')
        store.hide('room-session')
        # The standing chat Hermes's own apps keep with an agent, hidden as they make it.
        db.create_session('bot-chat-session', source='cli')
        store.entitle('bot-chat-session', 'Bot Chat')
        store.hide('bot-chat-session')
        # Hermes's own delegate child keeps its parent's source and says what it is in model_config.
        store.delegate('delegate-session', 'terminal-session', 'cli')
        # (deliver, routed from a Moonstone chat, routed from any other surface). Hermes's own
        # `local:<chat>` lane refuses a dashboard chat at every fire (no gateway receipt).
        cases = [(None, 'moonstone:' + sid, None), ('origin', 'moonstone:' + sid, 'origin'), ('local', 'local', 'local'),
                 ('telegram:123', 'telegram:123', 'telegram:123'),
                 ('origin,telegram:123', f'moonstone:{sid},telegram:123', 'origin,telegram:123'),
                 ('local:' + sid, 'moonstone:' + sid, 'moonstone:' + sid),
                 (f' local:{sid} ,telegram:123', f'moonstone:{sid},telegram:123', f'moonstone:{sid},telegram:123'),
                 (f'local:{sid},origin', 'moonstone:' + sid, f'moonstone:{sid},origin'),
                 ('local:telegram-session', 'local:telegram-session', 'local:telegram-session'),
                 ('local:missing-session', 'local:missing-session', 'local:missing-session')]
        # Each surface's turn as Hermes binds it: a messaging app and the terminal name their own
        # lane; a dashboard turn names none, so one in the Moonstone chat that lost its source (a resume
        # without it) is the Moonstone chat's too.
        turns = dict(moonstone=dict(source='moonstone', session_key=sid), resumed=dict(source='tui', session_key=sid, ui_session_id='tab'),
                     # An editor's ACP turn names no lane either, but no dashboard tab: Hermes's own fallback.
                     acp=dict(source='', session_key=sid),
                     telegram=dict(platform='telegram', chat_id='123', source='telegram', session_key='agent:main:telegram:dm:123'),
                     terminal=dict(platform='local', chat_id='terminal-session', source='cli',
                                   session_key='agent:main:local:dm:terminal-session'))
        for surface, turn in turns.items():
            set_session_vars(session_id=sid, cron_session='', **turn)
            for delivery, from_moonstone, from_other in cases:
                args = dict(action='create', prompt='Safe result', schedule='every 1h')
                if delivery is not None:
                    args['deliver'] = delivery
                block, changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=sid)
                changed = changed or args
                expected = from_moonstone if surface in ('moonstone', 'resumed') else from_other
                if surface == 'acp' and delivery == 'local:' + sid:
                    expected = from_moonstone  # an explicit Moonstone chat reroutes from any turn
                assert changed.get('deliver') == expected, (surface, delivery, changed)
                assert changed['prompt'] == args['prompt'] and block is None
        # Asked from Moonstone in a chat begun elsewhere, a dashboard turn with no lane of its own: the
        # result goes into that chat, never into one of Hermes's own sessions or one that's gone.
        for chat, expected in (('terminal-session', 'moonstone:terminal-session'), ('telegram-session', 'moonstone:telegram-session'),
                               ('bot-chat-session', 'moonstone:bot-chat-session'),
                               ('cron-session', None), ('room-session', None), ('delegate-session', None),
                               ('missing-session', None)):
            set_session_vars(source='tui', session_id=chat, session_key=chat, ui_session_id='tab', cron_session='')
            args = dict(action='create', prompt='Safe result', schedule='every 1h', failure_deliver='origin')
            changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=chat)[1] or args
            assert changed.get('deliver') == expected, (chat, changed)
            assert changed['failure_deliver'] == (expected or 'origin'), (chat, changed)
        # A scheduled run's own turn never routes.
        set_session_vars(source='tui', session_id='terminal-session', session_key='terminal-session', cron_session='1')
        args = dict(action='create', prompt='Safe result', schedule='every 1h')
        assert (_dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id='terminal-session')[1] or args) == args
        # A Moonstone chat's turn the gateway owner runs binds it as a local chat with no source.
        for chat, expected in ((sid, 'moonstone:' + sid), ('telegram-session', None), ('missing-session', None)):
            set_session_vars(platform='local', chat_id=chat, session_id=chat, session_key='agent:main:local:' + chat,
                             source='', cron_session='')
            args = dict(action='create', prompt='Safe result', schedule='every 1h', failure_deliver='origin')
            changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=chat)[1] or args
            assert changed.get('deliver') == expected, (chat, changed)
            assert changed['failure_deliver'] == (expected or 'origin'), (chat, changed)
        # The gateway Webapp stores a chat Moonstone created as `local`, like the terminal's: the
        # chat's client label names it, and Hermes would send its `origin` to the Inbox.
        set_session_vars(platform='local', chat_id='terminal-session', session_id='terminal-session',
                         session_key='agent:main:local:terminal-session', source='', cron_session='')
        for label, expected in ((True, 'moonstone:terminal-session'), (False, None)):
            with patch.object(plugin.cron, '_created_by_moonstone', return_value=label):
                args = dict(action='create', prompt='Safe result', schedule='every 1h', deliver='origin')
                changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id='terminal-session')[1] or args
            assert changed.get('deliver') == (expected or 'origin'), (label, changed)
        # A store it can't read refuses the create rather than saving a route that never delivers.
        set_session_vars(platform='local', chat_id=sid, session_id=sid, session_key='agent:main:local:' + sid,
                         source='', cron_session='')
        with patch.object(plugin.cron, '_sessions', side_effect=OSError('store unavailable')):
            block, _ = _dispatch_pre_tool_call_hooks('cronjob_manage', dict(action='create', schedule='every 1h'), session_id=sid)
        assert block, 'an unreadable store must refuse the create'
        set_session_vars(platform='', chat_id='', source='moonstone', session_id=sid, session_key=sid, cron_session='')
        for value in ('', ' Origin ', ['origin']):
            args = dict(action=' Create ', deliver=value)
            changed = _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=sid)[1]
            assert changed['deliver'] == 'moonstone:' + sid, changed
        args = dict(action='update', job_id='anything', deliver='origin')
        assert (_dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=sid)[1] or args) == args
        # Updating a job that delivers to `local:<chat>` repairs it.
        args = dict(action='update', job_id='anything', deliver=['local:' + sid])
        assert _dispatch_pre_tool_call_hooks('cronjob_manage', args, session_id=sid)[1]['deliver'] == 'moonstone:' + sid
        # No YAML platform configuration: enabling this plugin is enough.
        (home / 'config.yaml').write_text('cron:\n  wrap_response: false\n')
        from cron.scheduler_preflight import _preflight_check_delivery
        job = dict(id='job', name='Safe reminder', deliver='moonstone:' + sid, execution_id='run-1')
        assert _preflight_check_delivery(job) is None, _preflight_check_delivery(job)
        holder = '{"pid":' + str(os.getpid()) + '}'
        assert store.hold_turn(sid, holder)
        enqueue('run-1', job, 'Same result')
        assert drain(lambda j, text, failed: _deliver_result(j, text, adapters={}, for_failure=failed)) == 1
        assert get_status('run-1')['status'] == 'delivered'
        observer.cron.flush()
        assert len(db.get_messages(sid)) == 1, 'busy chat must wait'
        # A fresh plugin instance must recover the accepted result after a restart.
        observer.close()
        store.release_turn(sid, holder)
        # A restarted process starts without the first instance's prompt section, which Hermes
        # refuses to register twice.
        manager._system_prompt_sections.pop('moonstone', None)
        plugin.register(ctx)
        observer = plugin._notifications
        observer.delivery.submit = alerts.append
        observer.cron.flush()
        rows = db.get_messages(sid)
        assert len(rows) == 2, rows
        assert rows[-1]['role'] == 'user' and rows[-1]['display_metadata']['moonstone_automation'] is True
        assert rows[-1]['content'] == 'Same result'
        assert alerts[-1]['sessionKey'] == 'agent:default:' + sid and alerts[-1]['kind'] == 'reply'
        observer.cron.flush()
        assert len(db.get_messages(sid)) == 2
        # A second occurrence with identical words must remain a separate post.
        assert _deliver_result(dict(job, execution_id='run-2'), 'Same result', adapters={}) is None
        observer.cron.flush()
        assert len(db.get_messages(sid)) == 3
        # A crash after the note commits replays its admission, never the text twice.
        observer.cron._enqueue(sid, 'Crash recovery')
        original = notes.note
        def written_then_crashed(*args):
            original(*args)
            raise RuntimeError('simulated exit after note commit')
        with patch.object(notes, 'note', written_then_crashed):
            try:
                observer.cron.flush()
            except RuntimeError:
                pass
        assert len(db.get_messages(sid)) == 4
        observer.cron.flush()
        assert len(db.get_messages(sid)) == 4
        # Compression moves the physical transcript while the original delivery route stays stable.
        store.compress(sid, 'moonstone-tip', 'Compacted handoff')
        assert _deliver_result(dict(job, execution_id='run-3'), 'After compression', adapters={}) is None
        observer.cron.flush()
        assert db.get_messages('moonstone-tip')[-1]['content'] == 'After compression'
        assert alerts[-1]['sessionKey'] == 'agent:default:moonstone-tip'
        # A sibling profile with the same session id writes only its own state and push route.
        sibling = home / 'profiles' / 'writer'
        sibling.mkdir(parents=True)
        other = acquire(sibling / 'state.db')
        other.create_session(sid, source='moonstone')
        other_alerts = []
        sender = plugin.CronDelivery(sibling, lambda *args, **kwargs: other_alerts.append((args, kwargs)))
        assert asyncio.run(sender.send(None, sid, 'Writer only'))['success']
        sender.flush()
        assert other.get_messages(sid)[-1]['content'] == 'Writer only'
        assert db.get_messages('moonstone-tip')[-1]['content'] == 'After compression'
        assert len(other_alerts) == 1
        # Jobs saved before the hook routed them name a Moonstone chat through `local:`, directly or as
        # their origin. Each profile repairs its own store, and only those legs.
        from cron import jobs
        local = {'platform': 'local', 'chat_id': sid}
        saved = dict(origin=(dict(deliver='origin', origin=local), 'moonstone:' + sid, None),
                     explicit=(dict(deliver='local:' + sid, failure_deliver='origin', origin=local), 'moonstone:' + sid, 'moonstone:' + sid),
                     mixed=(dict(deliver='origin,telegram:123', origin=local), f'moonstone:{sid},telegram:123', None),
                     paused=(dict(deliver='origin', origin=local, paused=True), 'moonstone:' + sid, None),
                     host=(dict(deliver='local', origin=local), 'local', None),
                     foreign=(dict(deliver='origin', origin=dict(local, chat_id='telegram-session')), 'origin', None),
                     telegram=(dict(deliver='origin', origin={'platform': 'telegram', 'chat_id': '123'}), 'origin', None),
                     missing=(dict(deliver='local:missing-session'), 'local:missing-session', None),
                     repeated=(dict(deliver='telegram:123,telegram:123'), None, None))
        made = {name: jobs.create_job('Safe result', 'every 1h', name=name, **fields)['id']
                for name, (fields, _, _) in saved.items()}
        # Records `update_job` would refuse (a past one-shot with no next run) or reschedule (a
        # recurring job with none) get only their route changed.
        for name, schedule in (('stale', {'kind': 'once', 'run_at': '2020-01-01T00:00:00+00:00', 'display': 'once'}),
                               ('unscheduled', None)):
            made[name] = jobs.create_job('Safe result', 'every 1h', name=name, deliver='origin', origin=local)['id']
            saved[name] = (None, 'moonstone:' + sid, None)
            with jobs._jobs_lock():
                records = jobs.load_jobs()
                record = next(job for job in records if job['id'] == made[name])
                record.update(next_run_at=None, **({'schedule': schedule} if schedule else {}))
                jobs.save_jobs(records)
        with jobs.use_cron_store(sibling):
            writer_job = jobs.create_job('Safe result', 'every 1h', deliver='origin', origin=local)['id']
        before = {name: jobs.get_job(job_id) for name, job_id in made.items()}
        # Each process repairs as it loads the plugin, before the scheduler can claim a due job.
        with patch.object(plugin.CronDelivery, '_work', work):
            plugin.CronDelivery(sibling, lambda *args, **kwargs: None).close()
            assert {name: jobs.get_job(job_id) for name, job_id in made.items()} == before, 'a profile repaired another profile\'s jobs'
            with jobs.use_cron_store(sibling):
                assert jobs.get_job(writer_job)['deliver'] == 'moonstone:' + sid
            # A busy job lock delays the repair, never the plugin's registration.
            held, release = threading.Event(), threading.Event()
            def hold():
                with jobs._jobs_lock():
                    held.set()
                    release.wait(10)
            holder = threading.Thread(target=hold)
            holder.start()
            assert held.wait(5)
            started = time.monotonic()
            fresh = plugin.CronDelivery(home, lambda *args, **kwargs: None)
            assert time.monotonic() - started < 4, 'a busy job lock held up registration'
            assert jobs.get_job(made['origin'])['deliver'] == 'origin'
            release.set()
            holder.join(5)
            assert fresh.first_pass.wait(10)
            fresh.close()
        for name, (_, deliver, failure) in saved.items():
            stored = jobs.get_job(made[name])
            deliver = deliver or before[name]['deliver']  # None: as stored, untouched
            assert (stored['deliver'], stored.get('failure_deliver') or None) == (deliver, failure), (name, stored)
            for key in ('enabled', 'state', 'schedule', 'next_run_at', 'origin', 'prompt'):
                assert stored.get(key) == before[name].get(key), (name, key, stored)
        settled = jobs.JOBS_FILE.stat().st_mtime_ns
        observer.cron.repair_jobs()
        assert jobs.JOBS_FILE.stat().st_mtime_ns == settled, 'a repaired store must not be rewritten'
        for job_id in made.values():
            jobs.remove_job(job_id)
        with patch.object(plugin.cron, '_sessions', side_effect=AssertionError('opened state.db with nothing to repair')):
            assert observer.cron.repair_jobs()
        sender.close()
        release_or_close(other)
        # A chat begun in the terminal gets the same automation post and push as a Moonstone chat.
        assert asyncio.run(observer.cron.send(None, 'terminal-session', 'Check the basil'))['success']
        observer.cron.flush()
        posted = db.get_messages('terminal-session')[-1]
        assert posted['content'] == 'Check the basil' and posted['display_metadata']['moonstone_automation'] is True
        assert alerts[-1]['sessionKey'] == 'agent:default:terminal-session' and alerts[-1]['kind'] == 'reply'
        # Moonstone opens the hidden Bot Chat from its agent's face, so results land there too, and
        # still do once a compaction carries it on.
        assert asyncio.run(observer.cron.send(None, 'bot-chat-session', 'Water the fern'))['success']
        observer.cron.flush()
        assert 'Water the fern' in db.get_messages('bot-chat-session')[-1]['content']
        assert alerts[-1]['sessionKey'] == 'agent:default:bot-chat-session' and alerts[-1]['kind'] == 'reply'
        store.compress('bot-chat-session', 'bot-chat-next', 'Earlier: the fern')
        store.entitle('bot-chat-next', 'Bot Chat')  # Hermes hands the title on with it.
        assert asyncio.run(observer.cron.send(None, 'bot-chat-session', 'Repot the fern'))['success']
        observer.cron.flush()
        assert 'Repot the fern' in db.get_messages('bot-chat-next')[-1]['content']
        asyncio.run(check_terminal_reset(home, db, store, observer.cron, alerts))
        if importlib.util.find_spec('gateway.session_client'):  # The client label, Hermes 0.23.5 on.
            asyncio.run(check_webapp_chats(plugin, home, db, store, observer.cron))
        # Hermes's own sessions and missing ones must never get a note or push.
        for target in ('missing-session', 'cron-session', 'room-session', 'delegate-session'):
            assert asyncio.run(observer.cron.send(None, target, 'Wrong chat')).get('error')
        assert len(db.get_messages('cron-session')) == 0 and len(db.get_messages('room-session')) == 0
        # Both scheduler lanes must preserve images; the live lane sends text and media separately.
        from gateway.config import load_gateway_config, Platform
        image = (home / 'chart.png').resolve()
        image.write_bytes(b'\x89PNG\r\n\x1a\n' + bytes(64))
        assert _deliver_result(dict(job, execution_id='image-standalone'), f'Chart\nMEDIA:{image}', adapters={}) is None
        observer.cron.flush()
        assert f'[Image attached at: {image}]' in db.get_messages('moonstone-tip')[-1]['content']
        assert _deliver_result(dict(job, execution_id='image-only'), f'MEDIA:{image}', adapters={}) is None
        observer.cron.flush()
        assert f'[Image attached at: {image}]' in db.get_messages('moonstone-tip')[-1]['content']
        assert alerts[-1]['body'] == 'Image', alerts[-1]
        assert str(image) not in alerts[-1]['body']
        loop = asyncio.new_event_loop()
        runner = threading.Thread(target=loop.run_forever)
        runner.start()
        config = load_gateway_config().platforms[Platform('moonstone')]
        live = plugin.cron_adapter(observer.cron, config)
        try:
            asyncio.run_coroutine_threadsafe(live.connect(), loop).result(5)
            assert _deliver_result(dict(job, execution_id='image-live'), f'Live chart\nMEDIA:{image}',
                                   adapters={Platform('moonstone'): live}, loop=loop) is None
            observer.cron.flush()
            last = db.get_messages('moonstone-tip')[-2:]
            assert any('Live chart' in row['content'] for row in last)
            assert any(f'[Image attached at: {image}]' in row['content'] for row in last)
            assert not any("Couldn't deliver" in row['content'] for row in last)
            # A report past Hermes's 4,000-character cap for adapters that don't split reaches the
            # chat whole, in one note, on both lanes.
            report = '\n'.join(f'{n}. Inbox item {n}: ' + ' '.join(['details'] * 12) for n in range(1, 200))
            assert len(report) > 4000 * 4
            for lane, adapters in (('live', {Platform('moonstone'): live}), ('standalone', {})):
                before = len(db.get_messages('moonstone-tip'))
                assert _deliver_result(dict(job, execution_id=f'long-{lane}'), report, adapters=adapters, loop=loop) is None
                observer.cron.flush()
                rows = db.get_messages('moonstone-tip')
                assert len(rows) == before + 1 and rows[-1]['content'] == report, lane
        finally:
            loop.call_soon_threadsafe(loop.stop)
            runner.join(5)
            loop.close()
        # A failure on a later note cannot replay an earlier push.
        def fail_second(self, target, receipt, content):
            if content == 'Second':
                raise contention('injected write failure')
            return original(self, target, receipt, content)
        observer.cron._enqueue(sid, 'First')
        observer.cron._enqueue(sid, 'Second')
        before = len(alerts)
        stopped = 0
        with patch.object(notes, 'note', fail_second):
            for _ in range(3):
                try:
                    observer.cron.flush()
                except contention:  # A locked store stops the pass for every row.
                    stopped += 1
        assert stopped == 3, 'a locked store must end the pass, not wait on it again for each row'
        assert len(alerts) == before + 1, 'later failure replayed an earlier push'
        observer.cron.flush()
        assert len(alerts) == before + 2
        # A state-store write stall must not hold the inbox's writer lock.
        entered, resume = threading.Event(), threading.Event()
        observer.cron._enqueue(sid, 'Stalled')
        def stalled(*args, **kwargs):
            entered.set()
            assert resume.wait(10)
            return original(*args, **kwargs)
        with patch.object(notes, 'note', stalled):
            writer = threading.Thread(target=observer.cron.flush)
            writer.start()
            try:
                assert entered.wait(5)
                observer.cron._enqueue(sid, 'Accepted during stall')
            finally:
                resume.set()
                writer.join(10)
        observer.cron.flush()
        # Competing flushers append once and only the remover submits the push.
        observer.cron._enqueue(sid, 'Concurrent')
        barrier = threading.Barrier(2)
        errors = []
        def concurrent(*args, **kwargs):
            barrier.wait(5)
            return original(*args, **kwargs)
        def flush_thread():
            try:
                observer.cron.flush()
            except Exception as error:
                errors.append(error)
        before = len(alerts)
        with patch.object(notes, 'note', concurrent):
            writers = [threading.Thread(target=flush_thread) for _ in range(2)]
            for writer in writers: writer.start()
            for writer in writers: writer.join(10)
        assert not errors, errors
        assert len(alerts) == before + 1
        # An unexpected bad row cannot starve a later result.
        observer.cron._enqueue(sid, 'Poisoned')
        observer.cron._enqueue(sid, 'Still delivered')
        def poisoned(self, target, receipt, content):
            if content == 'Poisoned':
                raise RuntimeError('injected row-specific failure')
            return original(self, target, receipt, content)
        with patch.object(notes, 'note', poisoned):
            observer.cron.flush()
        assert db.get_messages('moonstone-tip')[-1]['content'] == 'Still delivered'
        observer.cron.flush()
        # Empty inboxes never acquire the Hermes store or rewrite the inbox file.
        idle_mtime = observer.cron.file.stat().st_mtime_ns
        with patch.object(plugin.cron, '_sessions', side_effect=AssertionError('empty inbox opened state.db')):
            observer.cron.flush()
        assert observer.cron.file.stat().st_mtime_ns == idle_mtime
        observer.close()
        store.close()
        release_or_close(db)
        print('PASS: routing, chats begun elsewhere, job repair, queued sender, busy chat, restart, repeated output, push, foreign targets')


if __name__ == '__main__':
    if sys.argv[-1:] == ['probe']:
        probe()
    else:
        unittest.main()
